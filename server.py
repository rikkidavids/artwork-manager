#!/usr/bin/env python3
"""Artwork Manager.

Runs inside Docker/Container Manager on a Synology/NAS.  The Mac app sends
artwork write and deep-check jobs here so files are modified locally on the NAS
instead of through SMB/VPN.
"""
from __future__ import annotations

import base64
import difflib
import hashlib
import json
import mimetypes
import os
import re
import shutil
import sqlite3
import threading
import time
import unicodedata
import uuid
from collections import Counter, deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from pathlib import Path
from typing import Any, Dict, List, Tuple
from urllib.parse import parse_qs, quote, quote_plus, unquote, urlparse

import requests
from PIL import Image, ImageOps
from mutagen.id3 import ID3, APIC, ID3NoHeaderError
from mutagen.flac import FLAC, Picture
from mutagen.mp4 import MP4, MP4Cover

WORKER_BUILD = '5.70'
APP_BUILD = '5.70'
WORKER_API = 5
MINIMUM_MAC_APP_WORKER_API = 4
VERSION = f'Artwork Manager {WORKER_BUILD} / app build {APP_BUILD}'
MUSIC_EXTENSIONS = ('.mp3', '.flac', '.m4a', '.mp4')
IMAGE_EXTENSIONS = ('.jpg', '.jpeg', '.png', '.webp')
YEAR_RE = re.compile(r'(19|20)\d{2}')
UPDATE_HINT = (
    'If this is not the build you expected, Synology is probably still running '
    'an older cached Docker image/container. Pull the latest GHCR image and recreate the container. Build 5.70 adds Bandcamp, fanart.tv and Last.fm as cover sources, and bigger Deezer covers.'
)


def env_roots() -> List[Path]:
    raw = os.environ.get('AMW_MUSIC_ROOTS') or os.environ.get('AMW_MUSIC_ROOT') or '/music'
    roots = []
    for part in raw.split(':'):
        part = part.strip()
        if part:
            roots.append(Path(part).resolve())
    return roots or [Path('/music').resolve()]


MUSIC_ROOTS = env_roots()
BACKUP_ROOT = Path(os.environ.get('AMW_BACKUP_DIR') or '/backups').resolve()
DATA_ROOT = Path(os.environ.get('AMW_DATA_DIR') or '/data').resolve()
DB_PATH = DATA_ROOT / 'artwork_manager.sqlite3'
WEB_ROOT = Path(__file__).resolve().parent / 'web'
TEMP_CANDIDATE_DIR = DATA_ROOT / 'temporary_candidates'
API_TOKEN = os.environ.get('AMW_TOKEN') or ''
HOST = os.environ.get('AMW_HOST') or '0.0.0.0'
PORT = int(os.environ.get('AMW_PORT') or '8765')
SERVER_STARTED_AT = time.monotonic()
RECENT_JOBS = deque(maxlen=int(os.environ.get('AMW_RECENT_JOBS') or '50'))
ACTIVE_JOBS = {}
# album folder -> kinds of the jobs currently working on it
ACTIVE_ALBUMS: Dict[str, List[str]] = {}
JOB_LOCKED_FOLDERS: Dict[str, List[str]] = {}
# A cover that is already saved can be approved while the same album is still
# searching for more options; the search then leaves the finished album alone.
JOBS_ALLOWED_DURING_SEARCH = {'approve-embed'}
JOB_LOCK = threading.RLock()


class WorkerBusyError(RuntimeError):
    pass


def now() -> str:
    return datetime.now().isoformat(timespec='seconds')


def duration_seconds(started: float) -> float:
    try:
        return round(max(0.0, time.monotonic() - float(started)), 3)
    except Exception:
        return 0.0


def path_status(path: Path, check_write: bool = False) -> Dict[str, Any]:
    """Return cheap filesystem diagnostics for mounted NAS paths."""
    out = {
        'path': str(path),
        'exists': False,
        'is_dir': False,
        'readable': False,
        'writable': False,
    }
    try:
        out['exists'] = path.exists()
        out['is_dir'] = path.is_dir()
        out['readable'] = os.access(path, os.R_OK)
        out['writable'] = os.access(path, os.W_OK)
        if check_write and out['is_dir'] and out['writable']:
            probe = path / '.amw_write_test'
            try:
                probe.write_text(now(), encoding='utf-8')
                probe.unlink(missing_ok=True)
                out['write_test_ok'] = True
            except Exception as exc:
                out['write_test_ok'] = False
                out['write_test_error'] = str(exc)
    except Exception as exc:
        out['error'] = str(exc)
    return out


def job_album_label(payload: Dict[str, Any]) -> str:
    artist = str(payload.get('artist') or '').strip()
    album = str(payload.get('album') or '').strip()
    if artist and album:
        return f'{artist} — {album}'
    if album:
        return album
    path = str(payload.get('album_folder') or '').rstrip('/')
    return Path(path).name if path else 'album'


def begin_job(kind: str, payload: Dict[str, Any]) -> Tuple[str, float, str]:
    album_folder = str(safe_path(payload.get('album_folder') or ''))
    job_id = uuid.uuid4().hex[:12]
    started_mono = time.monotonic()
    record = {
        'job_id': job_id,
        'kind': kind,
        'album_folder': album_folder,
        'album_key': str(payload.get('album_key') or ''),
        'label': job_album_label(payload),
        'started_at': now(),
        '_started_mono': started_mono,
        'duration_seconds': 0.0,
        'ok': None,
    }
    # Every folder this job may write to: its album, plus every album in a
    # batch or every folder a restore puts files back into.
    folders = [album_folder] + [str(safe_path(f)) for f in (payload.get('lock_folders') or []) if f]
    folders = list(dict.fromkeys(f for f in folders if f))
    with JOB_LOCK:
        for folder in folders:
            for running_folder, running in list(ACTIVE_ALBUMS.items()):
                if not running or not _job_folders_conflict(kind, folder, running, running_folder):
                    continue
                overlap_ok = kind in JOBS_ALLOWED_DURING_SEARCH and all(k in SEARCH_JOB_KINDS for k in running)
                if not overlap_ok:
                    raise WorkerBusyError(f'Album is already being processed by the NAS worker: {running_folder}')
        for folder in folders:
            ACTIVE_ALBUMS.setdefault(folder, []).append(kind)
        JOB_LOCKED_FOLDERS[job_id] = folders  # kept out of the record so status replies stay small
        ACTIVE_JOBS[job_id] = record
    return job_id, started_mono, album_folder


SEARCH_JOB_KINDS = {'artwork-search', 'batch-artwork-search'}


def _job_folders_conflict(kind: str, folder: str, running_kinds: List[str], running_folder: str) -> bool:
    """Two jobs clash on the same folder, or when one folder is inside the other.

    The library scan registers the library root but only reads files, so for
    it (and against it) only the exact same folder counts.
    """
    a, b = path_resume_key(folder), path_resume_key(running_folder)
    if a == b:
        return True
    if kind == 'scan-library' or 'scan-library' in running_kinds:
        return False
    return a.startswith(b.rstrip('/') + '/') or b.startswith(a.rstrip('/') + '/')


# Jobs that can be stopped between albums. A stop request is a flag the job
# checks before starting its next album: work already in progress finishes,
# so no music file is ever left half-written.
STOPPABLE_JOB_KINDS = {'scan-library', 'batch-artwork-search', 'batch-convert-current'}


def request_job_stop(job_id: str = '') -> Dict[str, Any]:
    with JOB_LOCK:
        targets = [rec for jid, rec in ACTIVE_JOBS.items()
                   if (not job_id or jid == job_id) and rec.get('kind') in STOPPABLE_JOB_KINDS]
        for rec in targets:
            rec['stop_requested'] = True
            rec['label'] = f"Stopping after the current album: {rec.get('label') or ''}".strip()
    if job_id and not targets:
        raise ValueError('That job has already finished or cannot be stopped.')
    return {'ok': True, 'stopping': [rec['job_id'] for rec in targets]}


def job_stop_requested(job_id: str) -> bool:
    if not job_id:
        return False
    with JOB_LOCK:
        return bool((ACTIVE_JOBS.get(job_id) or {}).get('stop_requested'))


def update_job(job_id: str, **fields: Any) -> None:
    if not job_id:
        return
    with JOB_LOCK:
        record = ACTIVE_JOBS.get(job_id)
        if not record:
            return
        record.update(fields)
        started = record.get('_started_mono') or 0.0
        record['duration_seconds'] = duration_seconds(started)
        record['updated_at'] = now()


def finish_job(job_id: str, started_mono: float, ok: bool, result: Dict[str, Any] | None = None, error: str = '') -> Dict[str, Any]:
    result = result or {}
    summary = {
        'job_id': job_id,
        'worker_build': WORKER_BUILD,
        'worker_api': WORKER_API,
        'api': WORKER_API,
        'duration_seconds': duration_seconds(started_mono),
        'finished_at': now(),
    }
    with JOB_LOCK:
        record = ACTIVE_JOBS.pop(job_id, None) or {'job_id': job_id}
        for album_folder in JOB_LOCKED_FOLDERS.pop(job_id, None) or ([record.get('album_folder')] if record.get('album_folder') else []):
            kinds = ACTIVE_ALBUMS.get(album_folder) or []
            if record.get('kind') in kinds:
                kinds.remove(record.get('kind'))
            if not kinds:
                ACTIVE_ALBUMS.pop(album_folder, None)
        record.pop('_started_mono', None)
        record.update(summary)
        record['ok'] = bool(ok)
        if error:
            record['error'] = str(error)
        if isinstance(result, dict):
            if 'updated' in result:
                record['updated'] = result.get('updated')
            if 'total' in result:
                record['total'] = result.get('total')
            scan_keys = ('processed_albums', 'changed_albums', 'queued_albums', 'skipped_unchanged', 'fingerprints_backfilled')
            if any(key in result for key in scan_keys):
                for key in scan_keys:
                    if key in result:
                        record[key] = result.get(key)
                progress = dict(record.get('scan_progress') or {})
                progress.update({
                    'phase': 'complete' if ok else 'failed',
                    'processed_albums': result.get('processed_albums', progress.get('processed_albums', 0)),
                    'changed_albums': result.get('changed_albums', progress.get('changed_albums', 0)),
                    'queued_albums': result.get('queued_albums', progress.get('queued_albums', 0)),
                    'skipped_unchanged': result.get('skipped_unchanged', progress.get('skipped_unchanged', 0)),
                    'fingerprints_backfilled': result.get('fingerprints_backfilled', progress.get('fingerprints_backfilled', 0)),
                })
                record['scan_progress'] = progress
            if 'failed' in result:
                try:
                    record['failed_count'] = len(result.get('failed') or [])
                except Exception:
                    record['failed_count'] = 0
            for key in ('checked', 'changed', 'skipped', 'unavailable', 'removed', 'affected_albums', 'reclassified'):
                if key in result:
                    record[key] = result.get(key)
            for key in ('candidate_count', 'saved_candidate_ids', 'status', 'reason', 'stopped', 'dry_run'):
                if key in result:
                    record[key] = result.get(key)
            deep = result.get('deep_file_check') if isinstance(result.get('deep_file_check'), dict) else None
            if deep:
                record['checked_files'] = deep.get('checked_files')
                record['requires_action'] = bool(deep.get('requires_action'))
        RECENT_JOBS.appendleft(record)
    return summary


def status_payload(public: bool = False) -> Dict[str, Any]:
    with JOB_LOCK:
        active = []
        for value in ACTIVE_JOBS.values():
            item = dict(value)
            item['duration_seconds'] = duration_seconds(item.get('_started_mono') or 0.0)
            item.pop('_started_mono', None)
            active.append(item)
        recent = [dict(v) for v in list(RECENT_JOBS)]
    payload = {
        'ok': True,
        'service': 'Artwork Manager',
        'version': VERSION,
        'worker_build': WORKER_BUILD,
        'app_build': APP_BUILD,
        'worker_api': WORKER_API,
        'api': WORKER_API,
        'minimum_mac_app_worker_api': MINIMUM_MAC_APP_WORKER_API,
        'token_required': bool(API_TOKEN),
        'music_roots': [str(x) for x in MUSIC_ROOTS],
        'backup_root': str(BACKUP_ROOT),
        'time': now(),
        'uptime_seconds': duration_seconds(SERVER_STARTED_AT),
        'busy': bool(active),
        'active_jobs': active,
        'recent_jobs': recent,
        'recent_job_count': len(recent),
        'endpoints': [
            'GET /app/', 'GET /', 'GET /version', 'GET /health', 'GET /status',
            'GET /api/app/status', 'GET /api/settings', 'GET /api/diagnostics', 'GET /api/albums',
            'GET /api/candidates', 'GET /api/album/problems',
            'GET /api/artwork/current', 'GET /api/artwork/candidate', 'GET /api/backups',
            'POST /api/settings', 'POST /api/scan/start', 'POST /api/library/clear', 'POST /api/artwork/search',
            'POST /api/artwork/import', 'POST /api/artwork/approve', 'POST /api/artwork/convert-current',
            'POST /api/artwork/reject', 'POST /api/artwork/reject-all', 'POST /api/album/recheck', 'POST /api/album/skip',
            'POST /api/album/mark-good', 'POST /api/batch/artwork/search', 'POST /api/batch/convert-current',
            'POST /api/batch/mark-good', 'POST /api/batch/skip', 'POST /api/backup/restore',
            'POST /api/maintenance/clean-stale-candidates', 'POST /api/maintenance/repair-queue',
            'POST /scan-library', 'POST /deep-check',
            'POST /path-check',
        ],
        'update_hint': UPDATE_HINT,
        'build_marker': f'amw-worker-{WORKER_BUILD}-api-{WORKER_API}',
    }
    if not public:
        payload['filesystem'] = {
            'music_roots': [path_status(x) for x in MUSIC_ROOTS],
            'backup_root': path_status(BACKUP_ROOT),
        }
    return payload


def _unicode_forms(value: str) -> Tuple[str, str]:
    raw = str(value or '')
    try:
        return unicodedata.normalize('NFC', raw), unicodedata.normalize('NFD', raw)
    except Exception:
        return raw, raw


def _unicode_component_equal(left: str, right: str) -> bool:
    if left == right:
        return True
    left_nfc, left_nfd = _unicode_forms(left)
    right_nfc, right_nfd = _unicode_forms(right)
    return left_nfc == right_nfc or left_nfd == right_nfd


def _resolve_unicode_equivalent_path(path: Path, root: Path) -> Tuple[Path, bool]:
    """Resolve a path under root, matching components by Unicode equivalence.

    macOS/SMB may send decomposed Unicode names (for example Zoe + combining
    diaeresis) while Synology/Linux often stores the visually identical folder
    using composed Unicode (Zoë).  pathlib's exact lookup treats those as
    different names.  This walks each component and substitutes the actual
    on-disk name when NFC/NFD-normalized forms match.
    """
    try:
        rel = path.relative_to(root)
    except ValueError:
        return path, False
    candidate = root
    changed = False
    for part in rel.parts:
        exact = candidate / part
        if exact.exists():
            candidate = exact
            continue
        if not candidate.is_dir():
            candidate = exact
            continue
        try:
            children = list(candidate.iterdir())
        except Exception:
            candidate = exact
            continue
        matches = [child for child in children if _unicode_component_equal(child.name, part)]
        if not matches:
            candidate = exact
            continue
        # Prefer a directory match when walking album folders, then deterministic name order.
        matches.sort(key=lambda child: (not child.is_dir(), alpha_key(child.name)))
        candidate = matches[0]
        changed = True
    return candidate, changed


def safe_path(value: str) -> Path:
    if not value:
        raise ValueError('Missing path')
    try:
        p = Path(value).resolve(strict=False)
    except TypeError:
        p = Path(value).resolve()
    for root in MUSIC_ROOTS:
        root_resolved = root.resolve(strict=False)
        try:
            p.relative_to(root_resolved)
        except ValueError:
            continue
        resolved, _changed = _resolve_unicode_equivalent_path(p, root_resolved)
        try:
            final = resolved.resolve(strict=False)
        except TypeError:
            final = resolved.resolve()
        try:
            final.relative_to(root_resolved)
        except ValueError:
            raise ValueError(f'Path resolves outside allowed music roots: {final}')
        return final
    raise ValueError(f'Path is outside allowed music roots: {p}')


def fold_text(value: Any) -> str:
    text = unicodedata.normalize('NFKD', str(value or ''))
    text = ''.join(ch for ch in text if not unicodedata.combining(ch))
    return text.casefold()


def alpha_key(name: Any):
    parts = re.split(r'(\d+)', fold_text(name))
    return [int(part) if part.isdigit() else part for part in parts]


def sort_names(names):
    try:
        return sorted(list(names), key=alpha_key)
    except Exception:
        return list(names)


def path_resume_key(path: Any) -> str:
    try:
        return os.path.normcase(os.path.abspath(os.path.normpath(str(path or ''))))
    except Exception:
        return str(path or '')


def clean_album_name(name: str) -> str:
    name = str(name or '')
    name = re.sub(r'^\(\d{4}\)\s*-\s*', '', name)
    name = re.sub(r'^\d{4}\s*-\s*', '', name)
    return name.strip()


def normalize_for_match(name: str) -> str:
    name = fold_text(clean_album_name(name))
    name = re.sub(r'[^a-z0-9]+', ' ', name)
    return ' '.join(name.split())


def as_text_list(value: Any) -> List[str]:
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return [str(x).strip() for x in value if str(x).strip()]
    return [str(value).strip()] if str(value).strip() else []


def tag_values(tags: Any, *keys: str) -> List[str]:
    vals = []
    for key in keys:
        try:
            value = tags.get(key)
        except Exception:
            value = None
        if value is None:
            continue
        vals.extend(as_text_list(value))
    return vals


def id3_text(audio: Any, *frame_ids: str) -> List[str]:
    out = []
    for frame_id in frame_ids:
        frame = audio.get(frame_id)
        if frame is None:
            continue
        text = getattr(frame, 'text', None)
        out.extend(as_text_list(text if text is not None else str(frame)))
    return out


def id3_txxx(audio: Any, *descriptions: str) -> List[str]:
    wanted = {d.lower() for d in descriptions}
    out = []
    for key, frame in audio.items():
        if not str(key).startswith('TXXX'):
            continue
        desc = str(getattr(frame, 'desc', '') or '').lower()
        if desc in wanted:
            out.extend(as_text_list(getattr(frame, 'text', None)))
    return out


def mp4_values(tags: Any, *keys: str) -> List[str]:
    out = []
    for key in keys:
        value = tags.get(key)
        if value is None:
            continue
        if isinstance(value, (list, tuple)):
            for item in value:
                if isinstance(item, bytes):
                    try:
                        item = item.decode('utf-8', errors='ignore')
                    except Exception:
                        item = ''
                out.extend(as_text_list(item))
        else:
            out.extend(as_text_list(value))
    return out


def read_track_metadata(path: Path) -> Dict[str, List[str]]:
    ext = path.suffix.lower()
    data = {
        'artist': [], 'albumartist': [], 'album': [], 'year': [],
        'mb_release_id': [], 'mb_releasegroup_id': [],
    }
    try:
        if ext == '.mp3':
            audio = ID3(str(path))
            data['artist'].extend(id3_text(audio, 'TPE1'))
            data['albumartist'].extend(id3_text(audio, 'TPE2'))
            data['album'].extend(id3_text(audio, 'TALB'))
            data['year'].extend(id3_text(audio, 'TDRC', 'TDOR', 'TYER', 'TDAT'))
            data['mb_release_id'].extend(id3_txxx(audio, 'MusicBrainz Album Id', 'MusicBrainz Release Id', 'MusicBrainz AlbumID'))
            data['mb_releasegroup_id'].extend(id3_txxx(audio, 'MusicBrainz Release Group Id', 'MusicBrainz Release GroupID'))
        elif ext == '.flac':
            audio = FLAC(str(path))
            tags = audio.tags or {}
            data['artist'].extend(tag_values(tags, 'artist'))
            data['albumartist'].extend(tag_values(tags, 'albumartist', 'album artist'))
            data['album'].extend(tag_values(tags, 'album'))
            data['year'].extend(tag_values(tags, 'date', 'year', 'originaldate', 'originalyear'))
            data['mb_release_id'].extend(tag_values(tags, 'musicbrainz_albumid', 'musicbrainz release id'))
            data['mb_releasegroup_id'].extend(tag_values(tags, 'musicbrainz_releasegroupid', 'musicbrainz release group id'))
        elif ext in ('.m4a', '.mp4'):
            audio = MP4(str(path))
            tags = audio.tags or {}
            data['artist'].extend(mp4_values(tags, '©ART'))
            data['albumartist'].extend(mp4_values(tags, 'aART'))
            data['album'].extend(mp4_values(tags, '©alb'))
            data['year'].extend(mp4_values(tags, '©day'))
            data['mb_release_id'].extend(mp4_values(tags, '----:com.apple.iTunes:MusicBrainz Album Id', '----:com.apple.iTunes:MusicBrainz Release Id'))
            data['mb_releasegroup_id'].extend(mp4_values(tags, '----:com.apple.iTunes:MusicBrainz Release Group Id'))
    except Exception:
        pass
    return data


def common_value(values: List[str]) -> str:
    values = [str(v).strip() for v in values if str(v).strip()]
    if not values:
        return ''
    return Counter(values).most_common(1)[0][0]


def parse_folder_identity(folder: Path, library_root: Path) -> Dict[str, str]:
    rel = os.path.relpath(str(folder), str(library_root))
    parts = rel.split(os.sep)
    artist = parts[0] if len(parts) >= 1 and parts[0] != '.' else ''
    # The album is the folder itself (Artist/Album, or Artist/Albums/Album).
    album_part = parts[-1] if len(parts) >= 2 else (parts[0] if parts and parts[0] != '.' else '')
    year = ''
    album = album_part
    match = re.match(r'^\((\d{4})\)\s*-\s*(.+)$', album_part)
    if match:
        year, album = match.group(1), match.group(2)
    else:
        match = re.match(r'^(\d{4})\s*-\s*(.+)$', album_part)
        if match:
            year, album = match.group(1), match.group(2)
        else:
            match = re.match(r'^(.+?)\s*\((\d{4})\)$', album_part)
            if match:
                album, year = match.group(1), match.group(2)
    return {
        'folder_artist': artist.strip(),
        'folder_album': clean_album_name(album).strip(),
        'folder_year': year,
    }


def inspect_album_identity(folder: Path, library_root: Path, music_names: List[str]) -> Dict[str, Any]:
    folder_meta = parse_folder_identity(folder, library_root)
    tag_artists: List[str] = []
    tag_albumartists: List[str] = []
    tag_albums: List[str] = []
    tag_years: List[str] = []
    mb_release_ids: List[str] = []
    mb_releasegroup_ids: List[str] = []
    for name in music_names[:10]:
        meta = read_track_metadata(folder / name)
        tag_artists.extend(meta.get('artist', []))
        tag_albumartists.extend(meta.get('albumartist', []))
        tag_albums.extend(meta.get('album', []))
        tag_years.extend(meta.get('year', []))
        mb_release_ids.extend(meta.get('mb_release_id', []))
        mb_releasegroup_ids.extend(meta.get('mb_releasegroup_id', []))

    artist_from_tags = common_value(tag_albumartists) or common_value(tag_artists)
    album_from_tags = common_value(tag_albums)
    year_from_tags = common_value([YEAR_RE.search(v).group(0) for v in tag_years if YEAR_RE.search(v)])
    search_artist = artist_from_tags or folder_meta['folder_artist']
    search_album = album_from_tags or folder_meta['folder_album']
    year = year_from_tags or folder_meta['folder_year'] or ''
    artist_agree = not (artist_from_tags and folder_meta['folder_artist']) or normalize_for_match(artist_from_tags) == normalize_for_match(folder_meta['folder_artist'])
    album_agree = not (album_from_tags and folder_meta['folder_album']) or normalize_for_match(album_from_tags) == normalize_for_match(folder_meta['folder_album'])
    if artist_from_tags and album_from_tags and artist_agree and album_agree:
        confidence = 'High'
        source_summary = 'tags + folder agreement'
    elif (artist_from_tags or album_from_tags) and (artist_agree or album_agree):
        confidence = 'Medium'
        source_summary = 'tags supported by folder structure'
    elif search_artist or search_album:
        confidence = 'Low'
        source_summary = 'folder structure and partial tags'
    else:
        confidence = 'Low'
        source_summary = 'weak metadata'
    if (artist_from_tags and folder_meta['folder_artist'] and not artist_agree) or (album_from_tags and folder_meta['folder_album'] and not album_agree):
        source_summary = 'tags/folder mismatch'
        confidence = 'Low'
    return {
        'artist': search_artist or folder_meta['folder_artist'],
        'album': search_album or folder_meta['folder_album'],
        'search_artist': search_artist or folder_meta['folder_artist'],
        'search_album': search_album or folder_meta['folder_album'],
        'year': year,
        'mb_release_id': common_value(mb_release_ids),
        'mb_releasegroup_id': common_value(mb_releasegroup_ids),
        'identity_confidence': confidence,
        'track_count': len(music_names),
        'notes': {
            'source_summary': source_summary,
            'folder_artist': folder_meta['folder_artist'],
            'folder_album': folder_meta['folder_album'],
            'folder_year': folder_meta['folder_year'],
            'tag_artist': artist_from_tags,
            'tag_album': album_from_tags,
            'tag_year': year_from_tags,
        },
    }


# Folders that hold one disc of a bigger album: CD1, CD 2, Disc 1, Disc 2 - Live,
# Disk01, DVD, Side A, or just "1" / "02".
DISC_FOLDER_RE = re.compile(
    r'^\s*(?:'
    r'(?:cd|disc|disk|dvd)\s*[-_.#]?\s*\d{1,3}\s*(?:$|[-\u2013:(\[])'   # CD1, Disc 2 - Live, Disk01 (not "CD 100 Hits")
    r'|(?:cd|disc|disk)\s+(?:one|two|three|four|five|six)\s*(?:$|[-\u2013:(\[])'  # Disc One
    r'|side\s*[-_.]?\s*[a-h](?![a-z0-9])'                      # Side A
    r'|\d{1,2}\s*$'                                            # 1, 02
    r')',
    re.IGNORECASE,
)


def is_disc_folder(name: str) -> bool:
    return bool(DISC_FOLDER_RE.match(str(name or '')))


def _is_music_name(name: str) -> bool:
    return not name.startswith('._') and str(name).lower().endswith(MUSIC_EXTENSIONS)


def album_music_relpaths(album_folder: Path) -> List[str]:
    """An album's own tracks, relative to the album folder.

    That's the tracks directly in the folder plus those in disc subfolders
    (Album/CD1, Album/CD2), and nothing else. Any other subfolder is a different
    album: an artist folder holding album folders must never count as one
    album, or approving a cover would write it into every album inside.
    """
    out: List[str] = []
    try:
        names = sort_names(os.listdir(album_folder))
    except OSError:
        return out
    for name in names:
        if (album_folder / name).is_file() and _is_music_name(name):
            out.append(name)
    for name in names:
        if name.startswith('.') or name == '@eaDir' or not is_disc_folder(name):
            continue
        disc = album_folder / name
        if not disc.is_dir():
            continue
        try:
            disc_names = sort_names(os.listdir(disc))
        except OSError:
            continue
        for track in disc_names:
            if (disc / track).is_file() and _is_music_name(track):
                out.append(os.path.join(name, track))
    return out


def album_folder_for(folder: Path, library_root: Path) -> Path:
    """The album a folder of tracks belongs to: its parent for a disc folder, else itself."""
    parent = folder.parent
    try:
        parent_inside_library = path_resume_key(parent) != path_resume_key(library_root) and parent.is_relative_to(library_root)
    except Exception:
        parent_inside_library = False
    if is_disc_folder(folder.name) and parent_inside_library:
        return parent
    return folder


def scan_rules_fingerprint(settings: Dict[str, Any]) -> Dict[str, Any]:
    scan_min = int(settings.get('scan_min_artwork_size') or 1000)
    rules = {
        'version': 1,
        'include_missing': bool(settings.get('include_missing', True)),
        'deep_scan_all_files': bool(settings.get('deep_scan_all_files')),
        'scan_min_artwork_size': scan_min,
        'preferred_artwork_size': int(settings.get('preferred_artwork_size') or scan_min),
        'target_size_match_mode': 'Strict' if str(settings.get('target_size_match_mode') or '').strip().lower() == 'strict' else 'Relaxed',
        'save_approved_artwork_to_album_folder': bool(settings.get('save_approved_artwork_to_album_folder')),
    }
    payload = json.dumps(rules, sort_keys=True, separators=(',', ':'))
    rules['digest'] = hashlib.sha1(payload.encode('utf-8')).hexdigest()
    return rules


def folder_music_fingerprint(folder: Path, music_names: List[str], scan_rules: Dict[str, Any] | None = None) -> Dict[str, Any]:
    parts = []
    total_size = 0
    max_mtime_ns = 0
    for name in sort_names(music_names or []):
        try:
            st = (folder / name).stat()
            size = int(getattr(st, 'st_size', 0) or 0)
            mtime_ns = int(getattr(st, 'st_mtime_ns', int(getattr(st, 'st_mtime', 0) * 1000000000)) or 0)
        except Exception:
            size = -1
            mtime_ns = -1
        total_size += max(0, size)
        max_mtime_ns = max(max_mtime_ns, mtime_ns)
        parts.append(f'{name}\0{size}\0{mtime_ns}')
    digest = hashlib.sha1('\0'.join(parts).encode('utf-8', errors='ignore')).hexdigest()
    return {
        'version': 2 if scan_rules else 1,
        'file_count': len(music_names or []),
        'total_size': total_size,
        'max_mtime_ns': max_mtime_ns,
        'digest': digest,
        'scan_rules': scan_rules or {},
    }


def fingerprint_matches(saved: Any, current: Any) -> bool:
    if not isinstance(saved, dict) or not isinstance(current, dict):
        return False
    return (
        int(saved.get('version') or 0) == int(current.get('version') or 0) and
        int(saved.get('file_count') or -1) == int(current.get('file_count') or -2) and
        int(saved.get('total_size') or -1) == int(current.get('total_size') or -2) and
        int(saved.get('max_mtime_ns') or -1) == int(current.get('max_mtime_ns') or -2) and
        str(saved.get('digest') or '') == str(current.get('digest') or '') and
        str((saved.get('scan_rules') or {}).get('digest') or '') == str((current.get('scan_rules') or {}).get('digest') or '')
    )


WEB_SCHEMA = '''
CREATE TABLE IF NOT EXISTS albums (
  album_key TEXT PRIMARY KEY,
  artist TEXT,
  album TEXT,
  album_path TEXT,
  status TEXT DEFAULT 'pending',
  width INTEGER,
  height INTEGER,
  example_file TEXT,
  search_artist TEXT,
  search_album TEXT,
  year TEXT,
  mb_release_id TEXT,
  mb_releasegroup_id TEXT,
  identity_confidence TEXT,
  track_count INTEGER,
  notes TEXT,
  last_scanned TEXT
);
CREATE TABLE IF NOT EXISTS history (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  album_key TEXT,
  action TEXT,
  payload TEXT,
  created_at TEXT
);
CREATE TABLE IF NOT EXISTS candidates (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  album_key TEXT,
  source TEXT,
  image_path TEXT,
  width INTEGER,
  height INTEGER,
  source_url TEXT,
  source_detail TEXT,
  release_title TEXT,
  release_mbid TEXT,
  source_meta TEXT,
  warnings TEXT,
  score INTEGER DEFAULT 0,
  score_summary TEXT,
  rejected INTEGER DEFAULT 0,
  approved INTEGER DEFAULT 0,
  candidate_state TEXT DEFAULT 'available',
  state_reason TEXT,
  state_updated_at TEXT,
  created_at TEXT
);
CREATE TABLE IF NOT EXISTS app_settings (
  id INTEGER PRIMARY KEY CHECK(id=1),
  payload TEXT,
  updated_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_albums_status_artist_album ON albums(status, artist, album);
CREATE INDEX IF NOT EXISTS idx_albums_path ON albums(album_path);
CREATE INDEX IF NOT EXISTS idx_candidates_album_flags ON candidates(album_key, approved, rejected);
CREATE INDEX IF NOT EXISTS idx_candidates_source_url ON candidates(album_key, source, source_url);
CREATE INDEX IF NOT EXISTS idx_candidates_score ON candidates(album_key, score);
'''

WEB_TABLE_ADDITIONS = {
    'candidates': [
        ('source_url', 'TEXT'),
        ('source_detail', 'TEXT'),
        ('release_title', 'TEXT'),
        ('release_mbid', 'TEXT'),
        ('source_meta', 'TEXT'),
        ('warnings', 'TEXT'),
        ('score', 'INTEGER DEFAULT 0'),
        ('score_summary', 'TEXT'),
        ('rejected', 'INTEGER DEFAULT 0'),
        ('approved', 'INTEGER DEFAULT 0'),
        ('candidate_state', "TEXT DEFAULT 'available'"),
        ('state_reason', 'TEXT'),
        ('state_updated_at', 'TEXT'),
        ('created_at', 'TEXT'),
    ],
}


def init_web_db() -> None:
    DATA_ROOT.mkdir(parents=True, exist_ok=True)
    TEMP_CANDIDATE_DIR.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        configure_db_connection(conn)
        try:
            conn.execute('PRAGMA journal_mode=WAL')
            conn.execute('PRAGMA synchronous=NORMAL')
        except Exception:
            pass
        conn.executescript(WEB_SCHEMA)
        for table, additions in WEB_TABLE_ADDITIONS.items():
            cols = {r['name'] for r in conn.execute(f'PRAGMA table_info({table})').fetchall()}
            for col, typ in additions:
                if col not in cols:
                    conn.execute(f'ALTER TABLE {table} ADD COLUMN {col} {typ}')


def configure_db_connection(conn: sqlite3.Connection) -> None:
    try:
        conn.create_function('amw_fold', 1, fold_text, deterministic=True)
    except TypeError:
        conn.create_function('amw_fold', 1, fold_text)
    except Exception:
        pass


def db_connect() -> sqlite3.Connection:
    init_web_db()
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    configure_db_connection(conn)
    try:
        conn.execute('PRAGMA busy_timeout=5000')
        conn.execute('PRAGMA synchronous=NORMAL')
    except Exception:
        pass
    return conn


# Recommended order. Sources added later are appended to a saved order.
PROVIDER_KEYS = ('deezer', 'itunes', 'bandcamp', 'musicbrainz', 'fanart', 'discogs', 'lastfm')
# Sources that only run once their key or token is saved in Settings.
PROVIDER_KEY_SETTINGS = {'discogs': 'discogs_token', 'fanart': 'fanart_api_key', 'lastfm': 'lastfm_api_key'}


def web_provider_ready(key: str, settings: Dict[str, Any]) -> bool:
    if not web_bool(settings.get(f'{key}_enabled'), True):
        return False
    needed = PROVIDER_KEY_SETTINGS.get(key)
    return not needed or bool(str(settings.get(needed) or '').strip())


def web_provider_order(settings: Dict[str, Any]) -> List[str]:
    """The user's source order, cleaned up: known sources only, each once, none missing."""
    raw = settings.get('provider_order')
    if isinstance(raw, str):
        raw = [part.strip() for part in raw.split(',')]
    order = [str(item).strip().lower() for item in (raw or []) if str(item).strip().lower() in PROVIDER_KEYS]
    order = list(dict.fromkeys(order))
    return order + [key for key in PROVIDER_KEYS if key not in order]


def web_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return bool(default)
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in {'1', 'true', 'yes', 'on'}:
        return True
    if text in {'0', 'false', 'no', 'off'}:
        return False
    return bool(default)


def web_int(value: Any, default: int, minimum: int, maximum: int) -> int:
    try:
        out = int(value)
    except Exception:
        out = int(default)
    return max(int(minimum), min(int(maximum), out))


def web_default_settings() -> Dict[str, Any]:
    scan_min = web_int(os.environ.get('AMW_SCAN_MIN_ARTWORK_SIZE') or 1000, 1000, 200, 5000)
    preferred = web_int(os.environ.get('AMW_PREFERRED_ARTWORK_SIZE') or scan_min, scan_min, 200, 5000)
    root = str(MUSIC_ROOTS[0]) if MUSIC_ROOTS else '/music'
    return {
        'library_root': root,
        'resume_scans': True,
        'include_missing': True,
        'deep_scan_all_files': web_bool(os.environ.get('AMW_DEEP_SCAN_ALL_FILES'), False),
        'scan_worker_threads': web_int(os.environ.get('AMW_SCAN_WORKERS') or 8, 8, 1, 32),
        'scan_min_artwork_size': scan_min,
        'preferred_artwork_size': preferred,
        'target_size_match_mode': os.environ.get('AMW_TARGET_SIZE_MATCH_MODE') or 'Relaxed',
        'save_approved_artwork_to_album_folder': web_bool(os.environ.get('AMW_SAVE_FOLDER_COVER'), False),
        'max_embedded_artwork_size': web_int(os.environ.get('AMW_MAX_EMBEDDED_ARTWORK_SIZE') or 0, 0, 0, 5000),
        'backup_before_embed': True,
        'dry_run_embeds': False,
        'warn_low_confidence': True,
        'flag_oversized_artwork': True,
        'max_candidates_per_album': web_int(os.environ.get('AMW_MAX_CANDIDATES_PER_ALBUM') or 5, 5, 1, 25),
        'parallel_provider_workers': web_int(os.environ.get('AMW_PROVIDER_WORKERS') or 2, 2, 1, 4),
        'deezer_enabled': web_bool(os.environ.get('AMW_DEEZER_ENABLED'), True),
        'itunes_enabled': web_bool(os.environ.get('AMW_ITUNES_ENABLED'), True),
        'musicbrainz_enabled': web_bool(os.environ.get('AMW_MUSICBRAINZ_ENABLED'), True),
        'discogs_enabled': web_bool(os.environ.get('AMW_DISCOGS_ENABLED'), True),
        'provider_order': list(PROVIDER_KEYS),
        'discogs_token': (os.environ.get('AMW_DISCOGS_TOKEN') or '').strip(),
        'bandcamp_enabled': True,
        'fanart_enabled': True,
        'fanart_api_key': (os.environ.get('AMW_FANART_API_KEY') or '').strip(),
        'lastfm_enabled': True,
        'lastfm_api_key': (os.environ.get('AMW_LASTFM_API_KEY') or '').strip(),
        'theme_mode': os.environ.get('AMW_THEME_MODE') or 'Auto',
    }


def web_get_settings() -> Dict[str, Any]:
    settings = web_default_settings()
    with db_connect() as conn:
        row = conn.execute('SELECT payload FROM app_settings WHERE id=1').fetchone()
    if row and row['payload']:
        try:
            stored = json.loads(row['payload'])
            if isinstance(stored, dict):
                settings.update(stored)
        except Exception:
            pass
    settings['library_root'] = str(settings.get('library_root') or (str(MUSIC_ROOTS[0]) if MUSIC_ROOTS else '/music'))
    settings['resume_scans'] = web_bool(settings.get('resume_scans'), True)
    settings['include_missing'] = web_bool(settings.get('include_missing'), True)
    settings['deep_scan_all_files'] = web_bool(settings.get('deep_scan_all_files'), False)
    settings['scan_worker_threads'] = web_int(settings.get('scan_worker_threads'), 8, 1, 32)
    settings['scan_min_artwork_size'] = web_int(settings.get('scan_min_artwork_size'), 1000, 200, 5000)
    settings['preferred_artwork_size'] = web_int(settings.get('preferred_artwork_size'), settings['scan_min_artwork_size'], 200, 5000)
    if str(settings.get('target_size_match_mode') or '').strip().lower() not in {'relaxed', 'strict'}:
        settings['target_size_match_mode'] = 'Relaxed'
    settings['target_size_match_mode'] = 'Strict' if str(settings.get('target_size_match_mode')).lower() == 'strict' else 'Relaxed'
    settings['save_approved_artwork_to_album_folder'] = web_bool(settings.get('save_approved_artwork_to_album_folder'), False)
    settings['max_embedded_artwork_size'] = web_int(settings.get('max_embedded_artwork_size'), 0, 0, 5000)
    settings['backup_before_embed'] = web_bool(settings.get('backup_before_embed'), True)
    settings['dry_run_embeds'] = web_bool(settings.get('dry_run_embeds'), False)
    settings['warn_low_confidence'] = web_bool(settings.get('warn_low_confidence'), True)
    settings['flag_oversized_artwork'] = web_bool(settings.get('flag_oversized_artwork'), True)
    settings['max_candidates_per_album'] = web_int(settings.get('max_candidates_per_album'), 5, 1, 25)
    settings['parallel_provider_workers'] = web_int(settings.get('parallel_provider_workers'), 2, 1, 4)
    settings['deezer_enabled'] = web_bool(settings.get('deezer_enabled'), True)
    settings['itunes_enabled'] = web_bool(settings.get('itunes_enabled'), True)
    settings['musicbrainz_enabled'] = web_bool(settings.get('musicbrainz_enabled'), True)
    settings['discogs_enabled'] = web_bool(settings.get('discogs_enabled'), True)
    settings['discogs_token'] = str(settings.get('discogs_token') or '').strip()
    for key in ('bandcamp', 'fanart', 'lastfm'):
        settings[f'{key}_enabled'] = web_bool(settings.get(f'{key}_enabled'), True)
    settings['fanart_api_key'] = str(settings.get('fanart_api_key') or '').strip()
    settings['lastfm_api_key'] = str(settings.get('lastfm_api_key') or '').strip()
    settings['provider_order'] = web_provider_order(settings)
    theme = str(settings.get('theme_mode') or 'Auto').strip().lower()
    settings['theme_mode'] = {'light': 'Light', 'dark': 'Dark', 'auto': 'Auto'}.get(theme, 'Auto')
    return settings


def web_save_settings(payload: Dict[str, Any]) -> Dict[str, Any]:
    current = web_get_settings()
    allowed = {
        'library_root',
        'resume_scans',
        'include_missing',
        'deep_scan_all_files',
        'scan_worker_threads',
        'scan_min_artwork_size',
        'preferred_artwork_size',
        'target_size_match_mode',
        'save_approved_artwork_to_album_folder',
        'max_embedded_artwork_size',
        'backup_before_embed',
        'dry_run_embeds',
        'warn_low_confidence',
        'flag_oversized_artwork',
        'max_candidates_per_album',
        'parallel_provider_workers',
        'deezer_enabled',
        'itunes_enabled',
        'musicbrainz_enabled',
        'discogs_enabled',
        'bandcamp_enabled',
        'fanart_enabled',
        'lastfm_enabled',
        'provider_order',
        'theme_mode',
    }
    for key in allowed:
        if key in payload:
            current[key] = payload.get(key)
    # The token is never sent back to the browser, so a blank field means
    # "keep the saved token". Clearing it needs an explicit request.
    new_token = str(payload.get('discogs_token') or '').strip()
    if new_token:
        current['discogs_token'] = new_token
    elif web_bool(payload.get('discogs_token_clear'), False):
        current['discogs_token'] = ''
    # fanart.tv and Last.fm keys work the same way: kept on the NAS, never sent back.
    for name in ('fanart_api_key', 'lastfm_api_key'):
        new_value = str(payload.get(name) or '').strip()
        if new_value:
            current[name] = new_value
        elif web_bool(payload.get(f'{name}_clear'), False):
            current[name] = ''
    current = {**web_default_settings(), **current}
    # Validate through the normal getter path by temporarily applying coercions here.
    current['resume_scans'] = web_bool(current.get('resume_scans'), True)
    current['include_missing'] = web_bool(current.get('include_missing'), True)
    current['deep_scan_all_files'] = web_bool(current.get('deep_scan_all_files'), False)
    current['scan_worker_threads'] = web_int(current.get('scan_worker_threads'), 8, 1, 32)
    current['scan_min_artwork_size'] = web_int(current.get('scan_min_artwork_size'), 1000, 200, 5000)
    current['preferred_artwork_size'] = web_int(current.get('preferred_artwork_size'), current['scan_min_artwork_size'], 200, 5000)
    current['target_size_match_mode'] = 'Strict' if str(current.get('target_size_match_mode') or '').strip().lower() == 'strict' else 'Relaxed'
    current['save_approved_artwork_to_album_folder'] = web_bool(current.get('save_approved_artwork_to_album_folder'), False)
    current['max_embedded_artwork_size'] = web_int(current.get('max_embedded_artwork_size'), 0, 0, 5000)
    current['backup_before_embed'] = web_bool(current.get('backup_before_embed'), True)
    current['dry_run_embeds'] = web_bool(current.get('dry_run_embeds'), False)
    current['warn_low_confidence'] = web_bool(current.get('warn_low_confidence'), True)
    current['flag_oversized_artwork'] = web_bool(current.get('flag_oversized_artwork'), True)
    current['max_candidates_per_album'] = web_int(current.get('max_candidates_per_album'), 5, 1, 25)
    current['parallel_provider_workers'] = web_int(current.get('parallel_provider_workers'), 2, 1, 4)
    current['deezer_enabled'] = web_bool(current.get('deezer_enabled'), True)
    current['itunes_enabled'] = web_bool(current.get('itunes_enabled'), True)
    current['musicbrainz_enabled'] = web_bool(current.get('musicbrainz_enabled'), True)
    current['discogs_enabled'] = web_bool(current.get('discogs_enabled'), True)
    current['discogs_token'] = str(current.get('discogs_token') or '').strip()
    current['provider_order'] = web_provider_order(current)
    theme = str(current.get('theme_mode') or 'Auto').strip().lower()
    current['theme_mode'] = {'light': 'Light', 'dark': 'Dark', 'auto': 'Auto'}.get(theme, 'Auto')
    with db_connect() as conn:
        conn.execute(
            'INSERT INTO app_settings(id, payload, updated_at) VALUES(1, ?, ?) ON CONFLICT(id) DO UPDATE SET payload=excluded.payload, updated_at=excluded.updated_at',
            (json.dumps(current), now()),
        )
    return current


def web_public_settings(settings: Dict[str, Any] | None = None) -> Dict[str, Any]:
    """Settings safe to send to the browser: secrets replaced by a 'set' flag."""
    out = dict(settings if settings is not None else web_get_settings())
    out['discogs_token_set'] = bool(out.get('discogs_token'))
    out['discogs_token'] = ''
    for name in ('fanart_api_key', 'lastfm_api_key'):
        out[f'{name}_set'] = bool(out.get(name))
        out[name] = ''
    return out


def web_album_key(album_path: Any) -> str:
    value = path_resume_key(album_path)
    digest = hashlib.sha1(value.encode('utf-8', errors='ignore')).hexdigest()
    return digest[:20]


REVIEW_STATUSES = ('candidate_found',)
DONE_STATUSES = ('already_good', 'approved', 'reviewed_skipped', 'ignored')
LIVE_SIZE_STATUSES = {'already_good', 'approved'}
MANUAL_STATUS_OVERRIDE_KEY = 'manual_status_override'
# Statuses you set yourself that checks leave alone. Ignored and Rework also
# survive rescans of the folder; Skipped is only "for now".
USER_HELD_STATUSES = {'reviewed_skipped', 'ignored', 'rework'}
SCAN_PRESERVED_STATUSES = ('ignored', 'rework')


def web_effective_artwork_target(settings: Dict[str, Any] | None = None) -> int:
    settings = settings or web_get_settings()
    scan_min = web_int(settings.get('scan_min_artwork_size'), 1000, 200, 5000)
    return web_int(settings.get('preferred_artwork_size') or scan_min, scan_min, 200, 5000)


def web_embed_size_limit(settings: Dict[str, Any]) -> int:
    """Largest cover the app embeds: Max embedded size, or the Preferred size when that's 0."""
    try:
        limit = int(settings.get('max_embedded_artwork_size') or 0)
    except (TypeError, ValueError):
        limit = 0
    return limit or web_effective_artwork_target(settings)


def web_is_oversized(width: Any, height: Any, settings: Dict[str, Any]) -> bool:
    """True when the current cover is clearly bigger than the app would embed (e.g. 3000px with a 1200 limit)."""
    if not web_bool(settings.get('flag_oversized_artwork'), True):
        return False
    try:
        side = max(int(width or 0), int(height or 0))
    except (TypeError, ValueError):
        return False
    limit = web_embed_size_limit(settings)
    # Same leeway as the 'below target' check, the other way round.
    return bool(limit and side > limit / target_tolerance(settings.get('target_size_match_mode')))


def web_manual_override_status(notes: Dict[str, Any], settings: Dict[str, Any]) -> str:
    override = notes.get(MANUAL_STATUS_OVERRIDE_KEY) if isinstance(notes, dict) else {}
    if not isinstance(override, dict):
        return ''
    status = str(override.get('status') or '').strip()
    if status not in DONE_STATUSES:
        return ''
    try:
        override_target = int(override.get('target_size') or 0)
    except Exception:
        override_target = 0
    current_target = web_effective_artwork_target(settings)
    if override_target and current_target and override_target != current_target:
        return ''
    return status


def web_deep_count(deep: Dict[str, Any], key: str) -> int:
    try:
        return int((deep or {}).get(key) or 0)
    except Exception:
        return 0


def web_deep_status_override(notes: Dict[str, Any], settings: Dict[str, Any] | None = None) -> Tuple[str, str]:
    deep = notes.get('deep_file_check') if isinstance(notes, dict) and isinstance(notes.get('deep_file_check'), dict) else {}
    if not deep:
        return '', ''
    checked = web_deep_count(deep, 'checked_files')
    summary = deep_check_summary(deep)
    if checked <= 0 and ('checked_files' in deep or deep.get('enabled')):
        return 'missing_artwork', summary or 'No supported music files were checked'
    if web_deep_count(deep, 'missing_count') or web_deep_count(deep, 'unreadable_count'):
        return 'missing_artwork', summary or 'Artwork is missing from at least one track'
    if web_deep_count(deep, 'incompatible_count'):
        return 'incompatible_artwork', summary or 'Artwork needs conversion'
    if web_deep_count(deep, 'non_square_count'):
        return 'not_square_artwork', summary or 'Artwork is not square'
    if web_deep_count(deep, 'below_target_count'):
        if settings is not None:
            try:
                current_target = int(web_effective_artwork_target(settings) or 0)
                checked_target = int(deep.get('target_size') or 0)
            except Exception:
                current_target = 0
                checked_target = 0
            if current_target and checked_target and current_target != checked_target:
                return '', ''
        return 'needs_review', summary or 'Artwork is below target'
    return '', ''


def web_live_status(status: Any, width: Any, height: Any, settings: Dict[str, Any], notes: Dict[str, Any] | None = None) -> str:
    status = str(status or '').strip() or 'pending'
    manual_status = web_manual_override_status(notes or {}, settings)
    if manual_status and manual_status == status:
        return manual_status
    if status not in {'candidate_found', 'reviewed_skipped', 'ignored', 'no_candidate', 'searching', 'rework'}:
        deep_status, _deep_reason = web_deep_status_override(notes or {}, settings)
        if deep_status:
            return deep_status
    if status not in LIVE_SIZE_STATUSES:
        return status
    if width in (None, '', 'Missing') or height in (None, '', 'Missing'):
        return 'missing_artwork'
    try:
        w = int(width or 0)
        h = int(height or 0)
    except Exception:
        return 'missing_artwork'
    if w <= 0 or h <= 0:
        return 'missing_artwork'
    if w != h:
        return 'not_square_artwork'
    target = web_effective_artwork_target(settings)
    tolerance = target_tolerance(settings.get('target_size_match_mode'))
    if not scan_artwork_meets_target_size(w, h, target, tolerance):
        return 'needs_review'
    if status == 'already_good' and web_is_oversized(w, h, settings):
        return 'oversized_artwork'
    return status


def web_live_status_reason(status: str, raw_status: str, width: Any, height: Any, settings: Dict[str, Any], notes: Dict[str, Any]) -> str:
    manual_status = web_manual_override_status(notes or {}, settings)
    if manual_status and status == manual_status:
        return notes.get('status_reason') or 'Marked good'
    deep_status, deep_reason = web_deep_status_override(notes or {}, settings)
    if deep_status and status == deep_status:
        return deep_reason
    if status == raw_status:
        return notes.get('status_reason') or ''
    if status == 'missing_artwork':
        return 'Current cover is missing'
    if status == 'not_square_artwork':
        return 'Current cover is not square'
    if status == 'needs_review':
        target = web_effective_artwork_target(settings)
        size = f'{width} x {height}' if width and height else 'current cover'
        return f'{size} is below target {target}'
    if status == 'oversized_artwork':
        return f'{width} x {height} is bigger than {web_embed_size_limit(settings)}. Resize Current scales it down.'
    return notes.get('status_reason') or ''


def web_status_bucket(status: Any) -> str:
    status = str(status or '').strip()
    if status in REVIEW_STATUSES:
        return 'Review'
    if status in DONE_STATUSES:
        return 'Done'
    if status in {'needs_review', 'missing_artwork', 'not_square_artwork', 'incompatible_artwork', 'oversized_artwork', 'no_candidate', 'pending', 'searching', 'rework'}:
        return 'Needs Work'
    return 'Needs Work' if status else 'Needs Work'


def web_status_label(status: Any) -> str:
    status = str(status or '').strip()
    return {
        'already_good': 'Good',
        'approved': 'Done',
        'candidate_found': 'Review',
        'ignored': 'Ignored',
        'incompatible_artwork': 'Convert',
        'missing_artwork': 'Missing',
        'needs_review': 'Low Res',
        'no_candidate': 'No Match',
        'not_square_artwork': 'Shape',
        'oversized_artwork': 'Too Big',
        'pending': 'Pending',
        'rework': 'Rework',
        'reviewed_skipped': 'Skipped',
        'searching': 'Searching',
    }.get(status, status.replace('_', ' ').title() if status else 'Pending')


def web_status_for_scan_item(item: Dict[str, Any]) -> Tuple[str, str]:
    if not bool(item.get('requires_action')):
        return 'already_good', 'No action needed'
    identity = item.get('identity') if isinstance(item.get('identity'), dict) else {}
    notes = identity.get('notes') if isinstance(identity.get('notes'), dict) else {}
    deep_status, deep_reason = web_deep_status_override(notes)
    if deep_status:
        return deep_status, deep_reason
    width = item.get('width')
    height = item.get('height')
    compat = notes.get('artwork_compatibility') if isinstance(notes.get('artwork_compatibility'), dict) else {}
    folder = notes.get('album_folder_cover') if isinstance(notes.get('album_folder_cover'), dict) else {}
    if width in (None, '', 'Missing') or height in (None, '', 'Missing'):
        return 'missing_artwork', 'Embedded artwork is missing from at least one track'
    if compat.get('needs_conversion') or folder.get('needs_save'):
        issue = compat.get('issue') or compat.get('format') or folder.get('issue') or 'Artwork needs rewriting'
        return 'incompatible_artwork', str(issue)
    try:
        if int(width or 0) != int(height or 0):
            return 'not_square_artwork', 'Current artwork is not square'
    except Exception:
        pass
    return 'needs_review', 'Current artwork needs a better cover'


def web_decode_notes(value: Any) -> Dict[str, Any]:
    if isinstance(value, dict):
        return dict(value)
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            pass
    return {}


def web_existing_album_resume_info() -> List[Dict[str, Any]]:
    out = []
    with db_connect() as conn:
        rows = conn.execute('SELECT album_key, album_path, notes FROM albums WHERE album_path IS NOT NULL AND album_path<>""').fetchall()
    for row in rows:
        notes = web_decode_notes(row['notes'])
        out.append({
            'album_key': row['album_key'],
            'album_path': row['album_path'],
            'scan_fingerprint': notes.get('scan_fingerprint') if isinstance(notes.get('scan_fingerprint'), dict) else None,
        })
    return out


def web_existing_album_key_by_path(album_path: Any) -> str:
    path = str(album_path or '')
    if not path:
        return ''
    key = path_resume_key(path)
    with db_connect() as conn:
        rows = conn.execute('SELECT album_key, album_path FROM albums WHERE album_path IS NOT NULL AND album_path<>""').fetchall()
    for row in rows:
        if path_resume_key(row['album_path']) == key:
            return str(row['album_key'] or '')
    return ''


# Notes the scan measures afresh each time. Everything else in an album's notes
# (Mark Good, last approval for Undo, search notes...) is kept across rescans.
SCAN_MEASURED_NOTES = {'deep_file_check', 'artwork_compatibility', 'album_folder_cover', 'status_reason', 'scan_fingerprint'}


def web_merge_scan_with_existing(album_key: str, status: str, notes: Dict[str, Any], width: Any, height: Any) -> Tuple[str, Dict[str, Any]]:
    """Combine a fresh scan with what the user has already decided about the album."""
    with db_connect() as conn:
        row = conn.execute('SELECT status, notes FROM albums WHERE album_key=?', (album_key,)).fetchone()
    if not row:
        return status, notes
    old_status = str(row['status'] or '')
    old_notes = web_decode_notes(row['notes'])
    merged = {k: v for k, v in old_notes.items() if k not in SCAN_MEASURED_NOTES}
    merged.update(notes)
    if old_status in SCAN_PRESERVED_STATUSES:
        return old_status, merged  # Ignored / Rework: the scan's verdict doesn't override yours
    scan_says_fine = status == 'already_good'
    override = merged.get(MANUAL_STATUS_OVERRIDE_KEY)
    if not scan_says_fine and isinstance(override, dict) and override.get('status') in DONE_STATUSES:
        same_cover = not override.get('width') or (override.get('width'), override.get('height')) == (width, height)
        if same_cover:
            merged['status_reason'] = 'Marked good by you'
            return str(override['status']), merged
        merged.pop(MANUAL_STATUS_OVERRIDE_KEY, None)  # the cover has changed since you marked it
    if not scan_says_fine and old_status == 'candidate_found' and web_active_candidate_count(album_key):
        merged['status_reason'] = old_notes.get('status_reason') or 'Options ready to review'
        return old_status, merged  # covers are still waiting for review
    return status, merged


def web_upsert_album(item: Dict[str, Any]) -> str:
    album_path = str(item.get('album_path') or '')
    album_key = str(item.get('album_key') or '') or web_existing_album_key_by_path(album_path) or web_album_key(album_path)
    identity = item.get('identity') if isinstance(item.get('identity'), dict) else {}
    notes = dict(identity.get('notes') or {}) if isinstance(identity.get('notes'), dict) else {}
    fingerprint = item.get('scan_fingerprint')
    if fingerprint:
        notes['scan_fingerprint'] = fingerprint
    status, reason = web_status_for_scan_item(item)
    notes['status_reason'] = reason
    width = item.get('width')
    height = item.get('height')
    width = None if width in (None, '', 'Missing') else int(width)
    height = None if height in (None, '', 'Missing') else int(height)
    status, notes = web_merge_scan_with_existing(album_key, status, notes, width, height)
    with db_connect() as conn:
        conn.execute(
            '''
            INSERT INTO albums(
              album_key, artist, album, album_path, status, width, height, example_file,
              search_artist, search_album, year, mb_release_id, mb_releasegroup_id,
              identity_confidence, track_count, notes, last_scanned
            )
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(album_key) DO UPDATE SET
              artist=excluded.artist,
              album=excluded.album,
              album_path=excluded.album_path,
              status=CASE WHEN albums.status IN ('ignored', 'rework') THEN albums.status ELSE excluded.status END,
              width=excluded.width,
              height=excluded.height,
              example_file=excluded.example_file,
              search_artist=excluded.search_artist,
              search_album=excluded.search_album,
              year=excluded.year,
              mb_release_id=excluded.mb_release_id,
              mb_releasegroup_id=excluded.mb_releasegroup_id,
              identity_confidence=excluded.identity_confidence,
              track_count=excluded.track_count,
              notes=excluded.notes,
              last_scanned=excluded.last_scanned
            ''',
            (
                album_key,
                str(item.get('artist') or 'Unknown Artist'),
                str(item.get('album') or 'Unknown Album'),
                album_path,
                status,
                width,
                height,
                str(item.get('example_file') or ''),
                str(item.get('search_artist') or item.get('artist') or ''),
                str(item.get('search_album') or item.get('album') or ''),
                str(item.get('year') or ''),
                str(item.get('mb_release_id') or ''),
                str(item.get('mb_releasegroup_id') or ''),
                str(item.get('identity_confidence') or ''),
                item.get('track_count'),
                json.dumps(notes),
                now(),
            ),
        )
    return album_key


def web_apply_scan_result(result: Dict[str, Any]) -> Dict[str, Any]:
    updated = 0
    for update in result.get('fingerprint_updates') or []:
        if not isinstance(update, dict):
            continue
        album_key = str(update.get('album_key') or '')
        fingerprint = update.get('scan_fingerprint')
        if not album_key or not isinstance(fingerprint, dict):
            continue
        with db_connect() as conn:
            row = conn.execute('SELECT notes FROM albums WHERE album_key=?', (album_key,)).fetchone()
            if not row:
                continue
            notes = web_decode_notes(row['notes'])
            notes['scan_fingerprint'] = fingerprint
            conn.execute('UPDATE albums SET notes=?, last_scanned=? WHERE album_key=?', (json.dumps(notes), now(), album_key))
            updated += 1
    for item in result.get('albums') or []:
        if isinstance(item, dict):
            web_upsert_album(item)
            updated += 1
    removed = web_remove_vanished_albums(result)
    return {'updated_rows': updated, 'removed_albums': removed, 'counts': web_queue_counts()}


def web_remove_vanished_albums(result: Dict[str, Any]) -> Dict[str, Any]:
    """After a full scan, drop albums whose folder is gone or is no longer an album.

    Older builds could list a folder holding several albums (Artist/Albums, or
    an artist folder with a loose track) as one album. Those entries, and
    albums deleted or moved on disk, are removed along with their downloaded
    options. History is kept. If a large part of the library seems to have
    vanished (say the music share isn't mounted) nothing is removed.
    """
    seen = result.get('seen_album_paths')
    if not result.get('complete') or not isinstance(seen, list) or not seen:
        return {'removed': 0, 'skipped': 'scan did not cover the whole library'}
    seen_keys = set(str(p) for p in seen)
    root = str(result.get('library_root') or '')
    root_key = path_resume_key(root) if root else ''
    with db_connect() as conn:
        rows = conn.execute('SELECT album_key, album_path, artist, album FROM albums').fetchall()
    gone = []
    for row in rows:
        path = str(row['album_path'] or '')
        key = path_resume_key(path)
        if root_key and not (key == root_key or key.startswith(root_key.rstrip('/') + '/')):
            continue  # outside the scanned library; leave it alone
        if key not in seen_keys:
            gone.append(row)
    if not gone:
        return {'removed': 0}
    if len(gone) > 20 and len(gone) > len(rows) * 0.25:
        return {'removed': 0, 'skipped': f'{len(gone)} of {len(rows)} albums were not found; '
                'not removing them in case the music folder is only partly available'}
    names = []
    for row in gone:
        web_delete_album_candidates(row['album_key'], include_rejected=True)
        with db_connect() as conn:
            conn.execute('DELETE FROM albums WHERE album_key=?', (row['album_key'],))
        names.append(f"{row['artist'] or ''} - {row['album'] or ''} ({row['album_path']})")
    web_add_history('', 'web_remove_vanished_albums', {'removed': len(gone), 'albums': names[:200]})
    return {'removed': len(gone), 'albums': names[:50]}


def web_block_if_busy(action: str) -> None:
    with JOB_LOCK:
        if ACTIVE_JOBS:
            raise WorkerBusyError(f'Wait for the current job to finish before running {action}.')


def web_table_counts() -> Dict[str, int]:
    with db_connect() as conn:
        out = {}
        for table in ('albums', 'candidates', 'history'):
            row = conn.execute(f'SELECT COUNT(*) AS n FROM {table}').fetchone()
            out[table] = int(row['n'] if row else 0)
        return out


def web_candidate_state_counts() -> Dict[str, int]:
    with db_connect() as conn:
        rows = conn.execute(
            '''
            SELECT
              CASE
                WHEN approved=1 THEN 'approved'
                WHEN rejected=1 THEN COALESCE(candidate_state, 'rejected')
                ELSE COALESCE(candidate_state, 'available')
              END AS state,
              COUNT(*) AS n
            FROM candidates
            GROUP BY state
            '''
        ).fetchall()
    return {str(row['state'] or 'unknown'): int(row['n'] or 0) for row in rows}


def web_setting_snapshot() -> Dict[str, Any]:
    settings = dict(web_get_settings())
    for key in list(settings):
        if 'token' in key.lower() or 'secret' in key.lower():
            settings[key] = 'set (hidden)' if settings.get(key) else ''
    return settings


def web_recent_history(limit: int = 15) -> List[Dict[str, Any]]:
    with db_connect() as conn:
        rows = conn.execute(
            '''
            SELECT h.id, h.album_key, h.action, h.created_at, a.artist, a.album
            FROM history h LEFT JOIN albums a ON a.album_key=h.album_key
            ORDER BY h.id DESC
            LIMIT ?
            ''',
            (max(1, min(int(limit or 15), 100)),),
        ).fetchall()
    return [dict(row) for row in rows]


HISTORY_KINDS = {
    'embeds': ('web_approve_embed', 'web_convert_current', 'web_restore_backup'),
    'searches': ('web_artwork_search', 'web_manual_import', 'web_release_import'),
    'reviews': ('web_reject_candidate', 'web_reject_all_candidates', 'web_skip_album', 'web_mark_good',
                'web_ignore_album', 'web_rework_album', 'web_recheck_album'),
    'maintenance': ('web_repair_queue', 'web_cleanup_stale_candidates', 'web_storage_cleanup', 'web_remove_vanished_albums'),
}


def _plural(n: Any, word: str) -> str:
    try:
        n = int(n or 0)
    except (TypeError, ValueError):
        n = 0
    return f'{n} {word}' + ('' if n == 1 else 's')


def web_history_summary(action: str, data: Dict[str, Any]) -> Tuple[str, str]:
    """(short label, one-line detail) for a history row, in plain words."""
    result = data.get('result') if isinstance(data.get('result'), dict) else {}
    if action == 'web_approve_embed':
        if result.get('dry_run'):
            return 'Dry run (nothing changed)', f"Approve & Embed would change {_plural(result.get('updated'), 'file')}"
        failed = len(result.get('failed') or [])
        detail = f"Cover written to {_plural(result.get('updated'), 'file')}"
        return 'Approved & embedded', detail + (f', {failed} failed' if failed else '')
    if action == 'web_convert_current':
        return 'Converted current cover', f"{_plural(result.get('updated'), 'file')} updated"
    if action == 'web_restore_backup':
        return 'Restored backup', f"{_plural(data.get('restored'), 'file')} restored" + (f", {len(data.get('failed') or [])} failed" if data.get('failed') else '')
    if action == 'web_artwork_search':
        return 'Searched for artwork', f"{_plural(data.get('candidate_count'), 'option')} found"
    if action == 'web_manual_import':
        return 'Added artwork', 'From a link' if data.get('source_url') else f"Uploaded {data.get('filename') or 'an image'}"
    if action == 'web_release_import':
        return 'Chose a release', f"{_plural(len(data.get('candidate_ids') or []), 'option')} added"
    if action == 'web_reject_candidate':
        return 'Rejected an option', f"{_plural(data.get('remaining_candidates'), 'option')} left"
    if action == 'web_reject_all_candidates':
        return 'Rejected all options', _plural(data.get('rejected'), 'option') + ' rejected'
    if action == 'web_skip_album':
        return 'Skipped', ''
    if action == 'web_mark_good':
        return 'Marked good', ''
    if action == 'web_ignore_album':
        return 'Ignored', ''
    if action == 'web_rework_album':
        return 'Sent back to rework', ''
    if action == 'web_recheck_album':
        return 'Rechecked', str(data.get('reason') or '')[:120]
    if action == 'web_repair_queue':
        return 'Repaired queue', ''
    if action == 'web_cleanup_stale_candidates':
        return 'Cleaned stale options', _plural(data.get('removed'), 'option') + ' removed'
    if action == 'web_remove_vanished_albums':
        return 'Removed albums no longer found', _plural(data.get('removed'), 'album') + ' removed from the queue after a scan'
    if action == 'web_storage_cleanup':
        freed = int(data.get('freed_bytes') or 0)
        return 'Cleared storage', f"{_plural(data.get('removed_files'), 'file')}, {freed / (1024 * 1024):.1f} MB freed"
    return action.replace('web_', '').replace('_', ' ').capitalize(), ''


def web_history_page(params: Dict[str, Any]) -> Dict[str, Any]:
    try:
        limit = max(1, min(int(params.get('limit') or 50), 200))
        offset = max(0, int(params.get('offset') or 0))
    except (TypeError, ValueError):
        limit, offset = 50, 0
    kind = str(params.get('kind') or '').strip()
    album_key = str(params.get('album_key') or '').strip()
    query = str(params.get('q') or '').strip().lower()
    where, args = [], []
    if kind in HISTORY_KINDS:
        actions = HISTORY_KINDS[kind]
        where.append('h.action IN (' + ','.join('?' * len(actions)) + ')')
        args.extend(actions)
    if album_key:
        where.append('h.album_key=?')
        args.append(album_key)
    if query:
        where.append("(LOWER(COALESCE(a.artist,'')) LIKE ? OR LOWER(COALESCE(a.album,'')) LIKE ?)")
        args.extend([f'%{query}%', f'%{query}%'])
    clause = ('WHERE ' + ' AND '.join(where)) if where else ''
    with db_connect() as conn:
        total = conn.execute(f'SELECT COUNT(*) FROM history h LEFT JOIN albums a ON a.album_key=h.album_key {clause}', args).fetchone()[0]
        rows = conn.execute(
            f'''SELECT h.id, h.album_key, h.action, h.payload, h.created_at, a.artist, a.album
                FROM history h LEFT JOIN albums a ON a.album_key=h.album_key {clause}
                ORDER BY h.id DESC LIMIT ? OFFSET ?''',
            [*args, limit, offset],
        ).fetchall()
    entries = []
    for row in rows:
        try:
            data = json.loads(row['payload'] or '{}')
            if not isinstance(data, dict):
                data = {}
        except Exception:
            data = {}
        label, detail = web_history_summary(str(row['action'] or ''), data)
        entries.append({
            'id': row['id'],
            'album_key': row['album_key'] or '',
            'artist': row['artist'] or '',
            'album': row['album'] or '',
            'action': row['action'],
            'label': label,
            'detail': detail,
            'created_at': row['created_at'],
            'can_restore': row['action'] == 'web_approve_embed' and bool((data.get('result') or {}).get('backups')) if isinstance(data.get('result'), dict) else False,
        })
    return {'ok': True, 'total': total, 'offset': offset, 'limit': limit, 'entries': entries}


def web_diagnostics_payload(album_key: str = '') -> Dict[str, Any]:
    selected = web_get_album(album_key) if album_key else None
    status = status_payload(public=False)
    return {
        'generated_at': now(),
        'worker': {
            'build': WORKER_BUILD,
            'app_build': APP_BUILD,
            'api': WORKER_API,
            'uptime_seconds': status.get('uptime_seconds'),
            'busy': status.get('busy'),
            'token_required': bool(API_TOKEN),
        },
        'paths': {
            'music_roots': [path_status(path) for path in MUSIC_ROOTS],
            'backup_root': path_status(BACKUP_ROOT),
            'data_root': path_status(DATA_ROOT),
            'candidate_temp': path_status(TEMP_CANDIDATE_DIR),
        },
        'queue_counts': web_queue_counts(),
        'database_counts': web_table_counts(),
        'candidate_states': web_candidate_state_counts(),
        'settings': web_setting_snapshot(),
        'selected_album': selected or {},
        'selected_candidates': [web_public_candidate(c) for c in web_list_candidates(album_key, include_rejected=True)] if album_key else [],
        'active_jobs': status.get('active_jobs') or [],
        'recent_jobs': status.get('recent_jobs') or [],
        'recent_history': web_recent_history(),
    }


def web_diagnostics_text(album_key: str = '') -> str:
    payload = web_diagnostics_payload(album_key)
    lines = [
        'Artwork Manager diagnostics',
        f"Generated: {payload.get('generated_at')}",
        f"Build: {WORKER_BUILD}",
        f"API: {WORKER_API}",
        '',
    ]
    for title, key in (
        ('Worker', 'worker'),
        ('Paths', 'paths'),
        ('Queue Counts', 'queue_counts'),
        ('Database Counts', 'database_counts'),
        ('Candidate States', 'candidate_states'),
        ('Settings', 'settings'),
        ('Selected Album', 'selected_album'),
        ('Selected Candidates', 'selected_candidates'),
        ('Active Jobs', 'active_jobs'),
        ('Recent Jobs', 'recent_jobs'),
        ('Recent History', 'recent_history'),
    ):
        lines.append(title + ':')
        lines.append(json.dumps(payload.get(key), indent=2, sort_keys=True, default=str))
        lines.append('')
    return '\n'.join(lines)


def web_delete_candidate_ids(candidate_ids: List[Any]) -> int:
    ids = []
    for value in candidate_ids or []:
        try:
            ids.append(int(value))
        except Exception:
            pass
    if not ids:
        return 0
    placeholders = ','.join('?' for _ in ids)
    with db_connect() as conn:
        cur = conn.execute(f'DELETE FROM candidates WHERE id IN ({placeholders})', ids)
        return int(cur.rowcount or 0)


def web_cleanup_stale_candidates() -> Dict[str, Any]:
    web_block_if_busy('stale option cleanup')
    with db_connect() as conn:
        # Only options still waiting for review. Rejected and approved rows are
        # kept even without an image file: they remember which covers you've
        # already handled, so searches don't offer them again.
        rows = conn.execute('SELECT id, album_key, image_path FROM candidates '
                            'WHERE COALESCE(rejected, 0)=0 AND COALESCE(approved, 0)=0').fetchall()
    stale_ids = []
    affected = set()
    for row in rows:
        path_text = str(row['image_path'] or '').strip()
        missing = False
        if not path_text:
            missing = True
        else:
            try:
                path = web_data_path(path_text)
                missing = not path.is_file()
            except Exception:
                missing = True
        if missing:
            stale_ids.append(row['id'])
            if row['album_key']:
                affected.add(str(row['album_key']))
    removed = web_delete_candidate_ids(stale_ids)
    reclassified = 0
    for album_key in affected:
        album = web_get_album(album_key)
        if not album:
            continue
        if album.get('stored_status') == 'candidate_found' and web_active_candidate_count(album_key) <= 0:
            web_set_album_status(album_key, 'no_candidate', 'Saved artwork options were missing; search again.')
            reclassified += 1
    web_add_history('', 'web_cleanup_stale_candidates', {
        'removed': removed,
        'affected_albums': len(affected),
        'reclassified': reclassified,
    })
    return {
        'ok': True,
        'removed': removed,
        'affected_albums': len(affected),
        'reclassified': reclassified,
        'counts': web_queue_counts(),
    }


def web_dir_size(path: Path) -> Tuple[int, int]:
    total = files = 0
    if not path.exists():
        return 0, 0
    for root, _dirs, names in os.walk(path):
        for name in names:
            try:
                total += (Path(root) / name).stat().st_size
                files += 1
            except OSError:
                pass
    return total, files


def web_storage_scan() -> Dict[str, List[Path]]:
    """Sort downloaded artwork files into: waiting for review, handled, leftover."""
    with db_connect() as conn:
        rows = conn.execute(
            'SELECT c.image_path, c.approved, c.rejected, a.status FROM candidates c '
            'LEFT JOIN albums a ON a.album_key=c.album_key'
        ).fetchall()
    known: Dict[str, str] = {}
    for row in rows:
        try:
            path = str(web_data_path(row['image_path']).resolve()) if row['image_path'] else ''
        except Exception:
            path = ''
        if not path:
            continue
        handled = bool(row['approved']) or bool(row['rejected']) or str(row['status'] or '') in DONE_STATUSES
        # A file shared by several rows counts as waiting if any row still needs it.
        if known.get(path) != 'waiting':
            known[path] = 'handled' if handled else 'waiting'
    out: Dict[str, List[Path]] = {'waiting': [], 'handled': [], 'leftover': []}
    if TEMP_CANDIDATE_DIR.exists():
        for root, _dirs, names in os.walk(TEMP_CANDIDATE_DIR):
            for name in names:
                file_path = Path(root) / name
                out[known.get(str(file_path.resolve()), 'leftover')].append(file_path)
    return out


def web_storage_report() -> Dict[str, Any]:
    groups = web_storage_scan()

    def summary(paths: List[Path]) -> Dict[str, int]:
        size = 0
        for path in paths:
            try:
                size += path.stat().st_size
            except OSError:
                pass
        return {'bytes': size, 'files': len(paths)}

    backups_bytes, backup_files = web_dir_size(BACKUP_ROOT)
    db_bytes = sum(p.stat().st_size for p in DATA_ROOT.glob('artwork_manager.sqlite3*') if p.is_file())
    return {
        'ok': True,
        'waiting': summary(groups['waiting']),
        'handled': summary(groups['handled']),
        'leftover': summary(groups['leftover']),
        'backups': {'bytes': backups_bytes, 'files': backup_files},
        'database': {'bytes': db_bytes},
    }


def web_storage_cleanup(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Delete handled and/or leftover artwork downloads. Covers waiting for review are never touched."""
    kinds = [k for k in (payload.get('kinds') or ['handled', 'leftover']) if k in ('handled', 'leftover')]
    if not kinds:
        raise ValueError('Nothing to clean up was chosen.')
    web_block_if_busy('storage cleanup')
    groups = web_storage_scan()
    freed = removed = 0
    for kind in kinds:
        for path in groups[kind]:
            try:
                size = path.stat().st_size
                path.unlink()
                freed += size
                removed += 1
            except OSError:
                pass
    # Tidy empty per-album folders.
    if TEMP_CANDIDATE_DIR.exists():
        for child in TEMP_CANDIDATE_DIR.iterdir():
            try:
                if child.is_dir() and not any(child.iterdir()):
                    child.rmdir()
            except OSError:
                pass
    web_add_history('', 'web_storage_cleanup', {'kinds': kinds, 'removed_files': removed, 'freed_bytes': freed})
    return {'ok': True, 'removed_files': removed, 'freed_bytes': freed, 'storage': web_storage_report()}


def web_recheck_album_row(row: sqlite3.Row, settings: Dict[str, Any]) -> Dict[str, Any]:
    album_key = str(row['album_key'] or '')
    album_path = str(row['album_path'] or '')
    raw_status = str(row['status'] or '')
    if raw_status in USER_HELD_STATUSES:
        return {'album_key': album_key, 'skipped': True, 'reason': 'User-handled album left alone.'}
    folder = safe_path(album_path)
    if not folder.is_dir():
        raise FileNotFoundError('Album folder is unavailable.')
    target = web_effective_artwork_target(settings)
    deep_result = deep_check(
        folder,
        target,
        problem_files=False,
        tolerance=target_tolerance(settings.get('target_size_match_mode')),
    )
    deep = deep_result.get('deep_file_check') or {}
    status, reason = web_status_from_deep_check(deep)
    active_candidates = web_active_candidate_count(album_key)
    if status != 'already_good' and active_candidates:
        status = 'candidate_found'
        reason = f'{active_candidates} saved artwork option(s) ready.'
    notes = web_decode_notes(row['notes'])
    notes.pop(MANUAL_STATUS_OVERRIDE_KEY, None)
    notes.update({
        'status_reason': reason,
        'deep_file_check': deep,
        'last_queue_repair': {
            'checked_at': now(),
            'target_size': target,
        },
    })
    width = deep.get('example_width') or deep.get('min_width')
    height = deep.get('example_height') or deep.get('min_height')
    example = deep.get('example_file') or deep.get('first_issue_file') or row['example_file'] or ''
    changed = (
        status != raw_status or
        str(width or '') != str(row['width'] or '') or
        str(height or '') != str(row['height'] or '')
    )
    with db_connect() as conn:
        conn.execute(
            'UPDATE albums SET status=?, width=?, height=?, example_file=?, notes=?, last_scanned=? WHERE album_key=?',
            (status, width, height, example, json.dumps(notes), now(), album_key),
        )
    return {
        'album_key': album_key,
        'status': status,
        'reason': reason,
        'changed': bool(changed),
        'checked_files': deep.get('checked_files') or 0,
    }


def web_recheck_album(album_key: str) -> Dict[str, Any]:
    album_key = str(album_key or '').strip()
    if not album_key:
        raise ValueError('Missing album key')
    web_block_if_busy('album recheck')
    settings = web_get_settings()
    with db_connect() as conn:
        row = conn.execute('SELECT * FROM albums WHERE album_key=?', (album_key,)).fetchone()
    if not row:
        raise ValueError('Album not found')
    result = web_recheck_album_row(row, settings)
    web_add_history(album_key, 'web_recheck_album', result)
    return {
        'ok': True,
        'result': result,
        'album': web_get_album(album_key),
        'counts': web_queue_counts(settings),
    }


def web_repair_queue_statuses(job_id: str = '') -> Dict[str, Any]:
    settings = web_get_settings()
    with db_connect() as conn:
        rows = conn.execute('SELECT * FROM albums ORDER BY amw_fold(artist), amw_fold(album), amw_fold(album_path)').fetchall()
    total = len(rows)
    checked = 0
    changed = 0
    skipped = 0
    unavailable = 0
    failed = []
    for index, row in enumerate(rows, 1):
        label = f"{row['artist'] or 'Unknown'} - {row['album'] or 'Unknown'}"
        update_job(job_id, label=f'Rechecking {index}/{total}: {label}', processed_albums=checked, total=total)
        try:
            result = web_recheck_album_row(row, settings)
            if result.get('skipped'):
                skipped += 1
            else:
                checked += 1
                if result.get('changed'):
                    changed += 1
        except Exception as exc:
            unavailable += 1
            failed.append({'album_key': row['album_key'], 'album': label, 'error': str(exc)})
    summary = {
        'ok': True,
        'total': total,
        'checked': checked,
        'changed': changed,
        'skipped': skipped,
        'unavailable': unavailable,
        'failed': failed[:50],
        'failed_count': len(failed),
        'counts': web_queue_counts(settings),
    }
    web_add_history('', 'web_repair_queue', summary)
    return summary


def start_web_repair_queue(payload: Dict[str, Any]) -> Dict[str, Any]:
    web_block_if_busy('queue repair')
    settings = web_get_settings()
    library_root = safe_path(str(settings.get('library_root') or (str(MUSIC_ROOTS[0]) if MUSIC_ROOTS else '/music')))
    job_id, started_mono, _album_folder = begin_job('repair-queue', {
        'album_folder': str(library_root),
        'artist': 'Maintenance',
        'album': 'Repair Queue',
    })

    def worker() -> None:
        try:
            result = web_repair_queue_statuses(job_id=job_id)
            finish_job(job_id, started_mono, bool(result.get('ok')), result=result)
        except Exception as exc:
            finish_job(job_id, started_mono, False, error=str(exc))

    threading.Thread(target=worker, name=f'ArtworkManagerRepairQueue-{job_id}', daemon=True).start()
    return {'ok': True, 'job_id': job_id, 'message': 'Queue repair started on the NAS.'}


def web_clear_queue_database() -> Dict[str, Any]:
    with JOB_LOCK:
        if ACTIVE_JOBS:
            raise WorkerBusyError('Wait for the current job to finish before clearing the queue database.')
    init_web_db()
    with db_connect() as conn:
        album_count = int((conn.execute('SELECT COUNT(*) AS n FROM albums').fetchone() or {'n': 0})['n'])
        candidate_count = int((conn.execute('SELECT COUNT(*) AS n FROM candidates').fetchone() or {'n': 0})['n'])
        history_count = int((conn.execute('SELECT COUNT(*) AS n FROM history').fetchone() or {'n': 0})['n'])
        conn.execute('DELETE FROM candidates')
        conn.execute('DELETE FROM history')
        conn.execute('DELETE FROM albums')
        conn.execute("DELETE FROM sqlite_sequence WHERE name IN ('candidates', 'history')")

    removed_candidate_files = 0
    if TEMP_CANDIDATE_DIR.exists():
        for child in list(TEMP_CANDIDATE_DIR.iterdir()):
            try:
                if child.is_dir():
                    removed_candidate_files += sum(1 for item in child.rglob('*') if item.is_file())
                    shutil.rmtree(child)
                elif child.is_file():
                    child.unlink()
                    removed_candidate_files += 1
            except Exception:
                pass
    TEMP_CANDIDATE_DIR.mkdir(parents=True, exist_ok=True)
    return {
        'cleared': True,
        'albums_removed': album_count,
        'candidates_removed': candidate_count,
        'history_removed': history_count,
        'candidate_files_removed': removed_candidate_files,
        'counts': web_queue_counts(),
    }


def web_queue_counts(settings: Dict[str, Any] | None = None) -> Dict[str, int]:
    counts = {'All': 0, 'Needs Work': 0, 'Review': 0, 'Done': 0}
    settings = settings or web_get_settings()
    with db_connect() as conn:
        rows = conn.execute('SELECT status, width, height, notes FROM albums').fetchall()
    for row in rows:
        notes = web_decode_notes(row['notes'])
        live_status = web_live_status(row['status'], row['width'], row['height'], settings, notes)
        counts['All'] += 1
        bucket = web_status_bucket(live_status)
        counts[bucket] = counts.get(bucket, 0) + 1
    return counts


def web_album_from_row(row: sqlite3.Row, settings: Dict[str, Any] | None = None) -> Dict[str, Any]:
    settings = settings or web_get_settings()
    notes = web_decode_notes(row['notes'])
    width = row['width']
    height = row['height']
    if width and height:
        size = f'{width} x {height}'
    else:
        size = 'Missing'
    raw_status = row['status'] or 'pending'
    status = web_live_status(raw_status, width, height, settings, notes)
    return {
        'album_key': row['album_key'],
        'artist': row['artist'] or 'Unknown Artist',
        'album': row['album'] or 'Unknown Album',
        'album_path': row['album_path'] or '',
        'stored_status': raw_status,
        'status': status,
        'status_label': web_status_label(status),
        'bucket': web_status_bucket(status),
        'status_reason': web_live_status_reason(status, raw_status, width, height, settings, notes),
        'width': width,
        'height': height,
        'size_label': size,
        'example_file': row['example_file'] or '',
        'search_artist': row['search_artist'] or row['artist'] or '',
        'search_album': row['search_album'] or row['album'] or '',
        'year': row['year'] or '',
        'track_count': row['track_count'] or 0,
        'last_scanned': row['last_scanned'] or '',
        'notes': notes,
        'candidate_count': int(web_row_get(row, 'candidate_count', 0) or 0),
    }


def web_query_albums(params: Dict[str, List[str]]) -> Dict[str, Any]:
    bucket = (params.get('bucket') or ['All'])[0]
    query = fold_text(((params.get('q') or [''])[0] or '').strip())
    raw_limit = ((params.get('limit') or ['0'])[0] or '0').strip()
    try:
        limit = max(0, min(int(raw_limit), 50000))
    except Exception:
        limit = 0
    settings = web_get_settings()
    where = []
    args: List[Any] = []
    if query:
        where.append(
            "amw_fold(COALESCE(a.artist,'') || ' ' || COALESCE(a.album,'') || ' ' || COALESCE(a.album_path,'')) LIKE ?"
        )
        args.append(f'%{query}%')
    where_sql = f"WHERE {' AND '.join(where)}" if where else ''
    with db_connect() as conn:
        rows = conn.execute(
            f'''
            SELECT a.*, COUNT(CASE WHEN c.approved=0 AND c.rejected=0 THEN 1 END) AS candidate_count
            FROM albums a LEFT JOIN candidates c ON c.album_key=a.album_key
            {where_sql}
            GROUP BY a.album_key
            ORDER BY amw_fold(a.artist), amw_fold(a.album), amw_fold(a.album_path)
            ''',
            args,
        ).fetchall()
    items = [web_album_from_row(row, settings) for row in rows]
    # 'keep' is the album the user is working on. It stays listed after it
    # moves to another bucket (say Needs Work -> Review once covers are found),
    # so the screen doesn't jump to a different album mid-task.
    keep = ((params.get('keep') or [''])[0] or '').strip()
    if bucket in {'Needs Work', 'Review', 'Done'}:
        items = [item for item in items if item.get('bucket') == bucket or (keep and item.get('album_key') == keep)]
    if limit:
        items = items[:limit]
    return {'ok': True, 'albums': items, 'counts': web_queue_counts(settings), 'shown': len(items)}


def web_get_album(album_key: str) -> Dict[str, Any] | None:
    settings = web_get_settings()
    with db_connect() as conn:
        row = conn.execute(
            '''
            SELECT a.*, COUNT(CASE WHEN c.approved=0 AND c.rejected=0 THEN 1 END) AS candidate_count
            FROM albums a LEFT JOIN candidates c ON c.album_key=a.album_key
            WHERE a.album_key=?
            GROUP BY a.album_key
            ''',
            (album_key,),
        ).fetchone()
    return web_album_from_row(row, settings) if row else None


def web_persist_album_deep_check(row: sqlite3.Row, settings: Dict[str, Any], deep_result: Dict[str, Any], source: str) -> Dict[str, Any] | None:
    album_key = str(row['album_key'] or '')
    if not album_key:
        return None
    raw_status = str(row['status'] or '')
    if raw_status in USER_HELD_STATUSES | {'searching'}:
        return web_get_album(album_key)
    deep = deep_result.get('deep_file_check') if isinstance(deep_result, dict) else {}
    if not isinstance(deep, dict):
        deep = {}
    status, reason = web_status_from_deep_check(deep)
    notes = web_decode_notes(row['notes'])
    # The scan also requires a good cover.jpg when "save to album folder" is on.
    # Check it here too, or clicking an album marks it Good and the next scan
    # puts it straight back in Needs Work.
    if status == 'already_good':
        folder_issue = web_folder_cover_problem(row['album_path'] or '', settings)
        if folder_issue:
            status, reason = 'incompatible_artwork', folder_issue
            notes['album_folder_cover'] = {'needs_save': True, 'issue': folder_issue, 'checked_at': now()}
        else:
            notes.pop('album_folder_cover', None)
            notes.pop('artwork_compatibility', None)
    # Keep Mark Good while the cover is the one you looked at.
    override = notes.get(MANUAL_STATUS_OVERRIDE_KEY)
    if status != 'already_good' and isinstance(override, dict) and web_manual_override_status(notes, settings):
        ow, oh = override.get('width'), override.get('height')
        dw, dh = deep.get('example_width') or deep.get('min_width'), deep.get('example_height') or deep.get('min_height')
        if not ow or (int(ow), int(oh or 0)) == (int(dw or 0), int(dh or 0)):
            status, reason = str(override.get('status')), 'Marked good by you'
    active_candidates = web_active_candidate_count(album_key)
    if raw_status == 'candidate_found' and status != 'already_good' and active_candidates:
        status = 'candidate_found'
        reason = f'{active_candidates} saved artwork option(s) ready.'
    elif raw_status == 'no_candidate' and status != 'already_good':
        status = 'no_candidate'
        reason = str(notes.get('status_reason') or 'No saved covers yet')
    if status != str((notes.get(MANUAL_STATUS_OVERRIDE_KEY) or {}).get('status') or ''):
        notes.pop(MANUAL_STATUS_OVERRIDE_KEY, None)
    notes.update({
        'status_reason': reason,
        'deep_file_check': deep,
        'last_deep_check': {
            'checked_at': now(),
            'source': source,
            'target_size': web_effective_artwork_target(settings),
        },
    })
    width = deep.get('example_width') or deep.get('min_width')
    height = deep.get('example_height') or deep.get('min_height')
    example = deep.get('example_file') or deep.get('first_issue_file') or row['example_file'] or ''
    with db_connect() as conn:
        conn.execute(
            'UPDATE albums SET status=?, width=?, height=?, example_file=?, notes=?, last_scanned=? WHERE album_key=?',
            (status, width, height, example, json.dumps(notes), now(), album_key),
        )
    return web_get_album(album_key)


def web_folder_cover_problem(album_path: str, settings: Dict[str, Any]) -> str:
    """Why the album's cover.jpg needs saving, when that setting is on ('' if fine or not needed)."""
    if not settings.get('save_approved_artwork_to_album_folder') or not album_path:
        return ''
    try:
        folder = safe_path(album_path)
    except ValueError:
        return ''
    if not folder.is_dir() or web_folder_holds_other_albums(folder):
        return ''
    status = album_folder_cover_status(folder, web_effective_artwork_target(settings), None,
                                       target_tolerance(settings.get('target_size_match_mode')))
    return '' if status.get('ok') else str(status.get('issue') or 'folder cover missing')


def web_album_problem_files(album_key: str) -> Dict[str, Any]:
    settings = web_get_settings()
    with db_connect() as conn:
        row = conn.execute('SELECT * FROM albums WHERE album_key=?', (album_key,)).fetchone()
    if not row:
        raise ValueError('Album not found')
    album = web_album_from_row(row, settings)
    album_path = safe_path(album.get('album_path') or '')
    target = web_effective_artwork_target(settings)
    result = deep_check(
        album_path,
        target,
        problem_files=True,
        tolerance=target_tolerance(settings.get('target_size_match_mode')),
    )
    updated_album = web_persist_album_deep_check(row, settings, result, 'problem_files')
    try:
        folder_cover = album_folder_cover_status(album_path, target, None, target_tolerance(settings.get('target_size_match_mode')))
        if folder_cover.get('path'):
            folder_cover['name'] = Path(folder_cover['path']).name
            folder_cover.pop('path', None)
    except Exception as exc:
        folder_cover = {'ok': False, 'issue': str(exc)}
    folder_cover['expected'] = bool(settings.get('save_approved_artwork_to_album_folder'))
    return {
        'ok': True,
        'album_key': album_key,
        'target_size': target,
        'folder_cover': folder_cover,
        'album': updated_album or web_get_album(album_key),
        'counts': web_queue_counts(settings),
        **result,
        'worker_build': WORKER_BUILD,
        'api': WORKER_API,
        'worker_api': WORKER_API,
    }


def web_row_get(row: sqlite3.Row, key: str, default: Any = None) -> Any:
    try:
        if hasattr(row, 'keys') and key not in row.keys():
            return default
        return row[key]
    except Exception:
        return default


def web_add_history(album_key: str, action: str, payload: Dict[str, Any]) -> None:
    with db_connect() as conn:
        conn.execute(
            'INSERT INTO history(album_key, action, payload, created_at) VALUES(?,?,?,?)',
            (album_key, action, json.dumps(payload or {}), now()),
        )


def web_decode_history_payload(value: Any) -> Dict[str, Any]:
    if isinstance(value, dict):
        return dict(value)
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            pass
    return {}


def web_history_row(history_id: Any) -> sqlite3.Row | None:
    try:
        hid = int(history_id)
    except Exception:
        return None
    with db_connect() as conn:
        return conn.execute('SELECT * FROM history WHERE id=?', (hid,)).fetchone()


def web_backup_payload(payload: Dict[str, Any]) -> Dict[str, Any]:
    result = payload.get('result')
    if isinstance(result, dict):
        return result
    return payload


def web_backup_items_from_payload(payload: Dict[str, Any]) -> List[Dict[str, str]]:
    result = web_backup_payload(payload)
    backups = result.get('backups') if isinstance(result, dict) else []
    out = []
    for item in backups or []:
        if not isinstance(item, dict):
            continue
        file_path = str(item.get('file') or '').strip()
        backup_path = str(item.get('backup') or '').strip()
        if file_path and backup_path:
            out.append({'file': file_path, 'backup': backup_path})
    return out


def web_album_label_for_backup(row: sqlite3.Row, payload: Dict[str, Any]) -> str:
    artist = str(web_row_get(row, 'artist', '') or '').strip()
    album = str(web_row_get(row, 'album', '') or '').strip()
    if artist and album:
        return f'{artist} - {album}'
    result = web_backup_payload(payload)
    folder = str(result.get('album_folder') or payload.get('album_folder') or '').rstrip('/')
    return Path(folder).name if folder else 'Unknown album'


def web_album_folders_touched(file_paths: List[str]) -> List[str]:
    """Album folders a set of written files belong to (disc folders count as their album)."""
    folders = set()
    for value in file_paths:
        try:
            parent = Path(str(value)).parent
        except Exception:
            continue
        if is_disc_folder(parent.name):
            parent = parent.parent
        folders.add(str(parent))
    return sorted(folders)


def web_list_backup_history(album_key: str = '', limit: Any = 100) -> Dict[str, Any]:
    try:
        limit_int = max(1, min(int(limit or 100), 500))
    except Exception:
        limit_int = 100
    actions = ('web_approve_embed', 'web_convert_current', 'embed')
    args: List[Any] = list(actions)
    where = f"h.action IN ({','.join('?' for _ in actions)})"
    if album_key:
        where += ' AND h.album_key=?'
        args.append(album_key)
    args.append(limit_int)
    with db_connect() as conn:
        rows = conn.execute(
            f'''
            SELECT h.*, a.artist, a.album, a.album_path
            FROM history h LEFT JOIN albums a ON a.album_key=h.album_key
            WHERE {where}
            ORDER BY h.id DESC
            LIMIT ?
            ''',
            args,
        ).fetchall()
    with db_connect() as conn:
        restore_rows = conn.execute("SELECT payload, created_at FROM history WHERE action='web_restore_backup'").fetchall()
    restored_at: Dict[int, str] = {}
    for restore in restore_rows:
        try:
            source_id = int(json.loads(restore['payload'] or '{}').get('from_history_id') or 0)
        except Exception:
            continue
        if source_id:
            restored_at[source_id] = max(restored_at.get(source_id, ''), restore['created_at'] or '')
    items = []
    for row in rows:
        payload = web_decode_history_payload(row['payload'])
        result = web_backup_payload(payload)
        backups = web_backup_items_from_payload(payload)
        if not backups:
            continue
        first_backup = backups[0].get('backup') or ''
        backup_dir = str(Path(first_backup).parent) if first_backup else ''
        missing = 0
        for item in backups:
            try:
                if not Path(item['backup']).is_file():
                    missing += 1
            except Exception:
                missing += 1
        items.append({
            'history_id': row['id'],
            'album_key': row['album_key'] or '',
            'album_label': web_album_label_for_backup(row, payload),
            'album_folder': result.get('album_folder') or payload.get('album_folder') or web_row_get(row, 'album_path', '') or '',
            'created_at': row['created_at'] or '',
            'action': row['action'] or '',
            'action_label': 'Approved artwork' if row['action'] == 'web_approve_embed' else ('Converted current artwork' if row['action'] == 'web_convert_current' else 'Embedded artwork'),
            'updated': int(result.get('updated') or 0),
            'total': int(result.get('total') or len(backups) or 0),
            'failed_count': len(result.get('failed') or []),
            'backup_count': len(backups),
            'missing_backup_count': missing,
            'backup_dir': backup_dir,
            'restorable': bool(backups and missing == 0),
            'restored_at': restored_at.get(int(row['id']), ''),
            # Older builds could write one cover into several albums at once.
            'album_folders': web_album_folders_touched([b.get('file') or '' for b in backups]),
        })
    spread = sum(1 for item in items if len(item['album_folders']) > 1 and not item['restored_at'])
    return {'ok': True, 'backups': items, 'count': len(items), 'spread_count': spread}


def safe_backup_path(value: str) -> Path:
    if not value:
        raise ValueError('Missing backup path')
    try:
        path = Path(value).resolve(strict=False)
    except TypeError:
        path = Path(value).resolve()
    root = BACKUP_ROOT.resolve(strict=False)
    try:
        path.relative_to(root)
    except ValueError:
        raise ValueError(f'Backup path is outside the backup folder: {path}')
    return path


def web_status_from_deep_check(deep: Dict[str, Any]) -> Tuple[str, str]:
    checked = web_deep_count(deep, 'checked_files')
    summary = deep_check_summary(deep)
    if checked <= 0:
        return 'missing_artwork', 'No supported music files were checked'
    if web_deep_count(deep, 'missing_count') or web_deep_count(deep, 'unreadable_count'):
        return 'missing_artwork', summary or 'Artwork is missing from at least one track'
    if web_deep_count(deep, 'incompatible_count'):
        return 'incompatible_artwork', summary or 'Artwork needs conversion'
    if web_deep_count(deep, 'non_square_count'):
        return 'not_square_artwork', summary or 'Artwork is not square'
    if web_deep_count(deep, 'below_target_count'):
        return 'needs_review', summary or 'Artwork is below target'
    return 'already_good', summary or 'Artwork verified'


def web_restore_backup_history(history_id: Any, job_id: str = '') -> Dict[str, Any]:
    row = web_history_row(history_id)
    if not row:
        raise ValueError('Backup history entry not found')
    payload = web_decode_history_payload(row['payload'])
    backups = web_backup_items_from_payload(payload)
    if not backups:
        raise ValueError('This history entry does not contain restorable backups')
    album_key = str(row['album_key'] or '')
    restored = 0
    current_backups = []
    failed = []
    restore_stamp = backup_stamp()
    try:
        restore_base = Path(os.path.commonpath([str(Path(item.get('file') or '').parent) for item in backups]))
    except ValueError:
        restore_base = None
    for index, item in enumerate(backups, 1):
        update_job(job_id, label=f'Restoring backup {index}/{len(backups)}')
        try:
            target = safe_path(item.get('file') or '')
            source = safe_backup_path(item.get('backup') or '')
            if not source.is_file():
                raise FileNotFoundError(f'Backup file is missing: {source}')
            if target.exists():
                current_backups.append({'file': str(target), 'backup': backup_file(target, f'{album_key}_before_restore', album_folder=restore_base, stamp=restore_stamp)})
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
            restored += 1
        except Exception as exc:
            failed.append({'file': item.get('file') or '', 'error': str(exc)})

    album = web_get_album(album_key) if album_key else None
    deep: Dict[str, Any] = {}
    status = ''
    reason = ''
    if album and album.get('album_path'):
        settings = web_get_settings()
        target_size = web_effective_artwork_target(settings)
        result = deep_check(
            safe_path(album.get('album_path') or ''),
            target_size,
            problem_files=False,
            tolerance=target_tolerance(settings.get('target_size_match_mode')),
        )
        deep = result.get('deep_file_check') or {}
        status, reason = web_status_from_deep_check(deep)
        notes_update = {
            'status_reason': reason,
            'deep_file_check': deep,
            'last_restore': {
                'from_history_id': int(row['id']),
                'restored': restored,
                'failed_count': len(failed),
                'restored_at': now(),
            },
        }
        with db_connect() as conn:
            existing = conn.execute('SELECT notes FROM albums WHERE album_key=?', (album_key,)).fetchone()
            notes = web_decode_notes(existing['notes']) if existing else {}
            notes.update(notes_update)
            # The embed has been undone, so there's no 'last approval' to undo any more.
            notes.pop('last_approval', None)
            conn.execute(
                'UPDATE albums SET status=?, width=?, height=?, example_file=COALESCE(?, example_file), notes=?, last_scanned=? WHERE album_key=?',
                (
                    status,
                    deep.get('example_width') or deep.get('min_width') or album.get('width'),
                    deep.get('example_height') or deep.get('min_height') or album.get('height'),
                    deep.get('example_file') or deep.get('first_issue_file') or None,
                    json.dumps(notes),
                    now(),
                    album_key,
                ),
            )
    web_add_history(album_key, 'web_restore_backup', {
        'from_history_id': int(row['id']),
        'restored': restored,
        'failed': failed,
        'current_backups': current_backups,
        'deep_file_check': deep,
        'status': status,
        'reason': reason,
    })
    # A restore can put back files in other albums' folders (older builds wrote
    # one cover into several albums). Recheck those albums so the queue matches.
    rechecked = 0
    touched = set(path_resume_key(p) for p in web_album_folders_touched([b.get('file') or '' for b in backups]))
    if touched:
        with db_connect() as conn:
            rows = conn.execute('SELECT album_key, album_path FROM albums').fetchall()
        for other in rows:
            if other['album_key'] != album_key and path_resume_key(other['album_path']) in touched:
                try:
                    web_recheck_album(other['album_key'])
                    rechecked += 1
                except Exception:
                    pass
    return {
        'ok': bool(restored and not failed),
        'rechecked_albums': rechecked,
        'restored': restored,
        'failed': failed,
        'current_backups': current_backups,
        'status': status,
        'reason': reason,
        'deep_file_check': deep,
        'album': web_get_album(album_key) if album_key else None,
    }


def start_web_restore_backup(payload: Dict[str, Any]) -> Dict[str, Any]:
    history_id = payload.get('history_id')
    row = web_history_row(history_id)
    if not row:
        raise ValueError('Backup history entry not found')
    payload_data = web_decode_history_payload(row['payload'])
    result = web_backup_payload(payload_data)
    album_key = str(row['album_key'] or '')
    album = web_get_album(album_key) if album_key else None
    album_folder = str((album or {}).get('album_path') or result.get('album_folder') or '')
    if not album_folder:
        raise ValueError('Backup history entry does not include an album folder')
    job_id, started_mono, _album_folder = begin_job('restore-backup', {
        'album_folder': album_folder,
        'lock_folders': web_album_folders_touched([b.get('file') or '' for b in web_backup_items_from_payload(payload_data)]),
        'album_key': album_key,
        'artist': (album or {}).get('artist') or '',
        'album': (album or {}).get('album') or '',
    })

    def worker() -> None:
        try:
            result_payload = web_restore_backup_history(history_id, job_id=job_id)
            finish_job(job_id, started_mono, bool(result_payload.get('ok')), result=result_payload)
        except Exception as exc:
            finish_job(job_id, started_mono, False, error=str(exc))

    threading.Thread(target=worker, name=f'ArtworkManagerRestore-{job_id}', daemon=True).start()
    return {'ok': True, 'job_id': job_id, 'message': 'Restore started on the NAS.'}


def web_set_album_status(album_key: str, status: str, reason: str = '', updates: Dict[str, Any] | None = None) -> Dict[str, Any]:
    if not album_key:
        raise ValueError('Missing album key')
    updates = dict(updates or {})
    with db_connect() as conn:
        row = conn.execute('SELECT notes FROM albums WHERE album_key=?', (album_key,)).fetchone()
        notes = web_decode_notes(row['notes']) if row else {}
        if reason:
            notes['status_reason'] = reason
        notes.update(updates)
        conn.execute(
            'UPDATE albums SET status=?, notes=?, last_scanned=? WHERE album_key=?',
            (status, json.dumps(notes), now(), album_key),
        )
    return {'status': status, 'reason': reason}


def web_active_candidate_count(album_key: str) -> int:
    if not album_key:
        return 0
    with db_connect() as conn:
        row = conn.execute(
            'SELECT COUNT(*) AS n FROM candidates WHERE album_key=? AND approved=0 AND rejected=0',
            (album_key,),
        ).fetchone()
    return int(row['n'] if row else 0)


def web_decode_candidate_row(row: sqlite3.Row) -> Dict[str, Any]:
    d = dict(row)
    d['candidate_id'] = d.get('id')
    try:
        d['warnings'] = json.loads(d.get('warnings') or '[]')
        if not isinstance(d['warnings'], list):
            d['warnings'] = []
    except Exception:
        d['warnings'] = []
    try:
        d['source_meta_json'] = json.loads(d.get('source_meta') or '{}')
        if not isinstance(d['source_meta_json'], dict):
            d['source_meta_json'] = {}
    except Exception:
        d['source_meta_json'] = {}
    d['score'] = int(d.get('score') or 0)
    d['source_detail'] = d.get('source_detail') or ''
    d['score_summary'] = d.get('score_summary') or ''
    d['release_title'] = d.get('release_title') or ''
    d['release_mbid'] = d.get('release_mbid') or ''
    d['candidate_state'] = d.get('candidate_state') or ('approved' if d.get('approved') else ('rejected' if d.get('rejected') else 'available'))
    d['state_reason'] = d.get('state_reason') or ''
    d['state_updated_at'] = d.get('state_updated_at') or ''
    d['album_folder'] = web_row_get(row, 'album_folder', d.get('album_path') or '')
    d['artist'] = web_row_get(row, 'artist', '')
    d['album'] = web_row_get(row, 'album', '')
    return d


def web_public_candidate(candidate: Dict[str, Any]) -> Dict[str, Any]:
    meta = candidate.get('source_meta_json') or {}
    source_page = meta.get('source_page') or meta.get('collectionViewUrl') or meta.get('link') or ''
    warnings = [str(w) for w in (candidate.get('warnings') or []) if str(w).strip()]
    return {
        'candidate_id': candidate.get('candidate_id') or candidate.get('id'),
        'album_key': candidate.get('album_key') or '',
        'source': candidate.get('source') or '',
        'source_detail': candidate.get('source_detail') or '',
        'width': candidate.get('width') or 0,
        'height': candidate.get('height') or 0,
        'size_label': f"{candidate.get('width') or '?'} x {candidate.get('height') or '?'}",
        'source_url': candidate.get('source_url') or '',
        'source_page': source_page,
        'release_title': candidate.get('release_title') or '',
        'release_mbid': candidate.get('release_mbid') or '',
        'source_meta': meta,
        'warnings': warnings,
        'score': int(candidate.get('score') or 0),
        'score_summary': candidate.get('score_summary') or '',
        'candidate_state': candidate.get('candidate_state') or 'available',
        'state_reason': candidate.get('state_reason') or '',
        'created_at': candidate.get('created_at') or '',
    }


def web_list_candidates(album_key: str, include_rejected: bool = False) -> List[Dict[str, Any]]:
    if not album_key:
        return []
    query = '''
        SELECT c.*, a.artist, a.album, a.album_path AS album_folder
        FROM candidates c LEFT JOIN albums a ON a.album_key=c.album_key
        WHERE c.album_key=? AND c.approved=0
    '''
    args: List[Any] = [album_key]
    if not include_rejected:
        query += ' AND c.rejected=0'
    query += ' ORDER BY COALESCE(c.score,0) DESC, c.id ASC'
    with db_connect() as conn:
        rows = conn.execute(query, args).fetchall()
    return [web_decode_candidate_row(row) for row in rows]


def web_get_candidate(candidate_id: Any) -> Dict[str, Any] | None:
    try:
        cid = int(candidate_id)
    except Exception:
        return None
    with db_connect() as conn:
        row = conn.execute(
            '''
            SELECT c.*, a.artist, a.album, a.album_path AS album_folder
            FROM candidates c LEFT JOIN albums a ON a.album_key=c.album_key
            WHERE c.id=?
            ''',
            (cid,),
        ).fetchone()
    return web_decode_candidate_row(row) if row else None


def web_data_path(value: Any) -> Path:
    path = Path(str(value or '')).resolve(strict=False)
    root = DATA_ROOT.resolve(strict=False)
    try:
        path.relative_to(root)
    except ValueError:
        raise ValueError('Candidate file is outside the app data folder')
    return path


def web_candidate_artwork(candidate_id: Any) -> Tuple[bytes, str]:
    candidate = web_get_candidate(candidate_id)
    if not candidate:
        raise FileNotFoundError('candidate not found')
    path = web_data_path(candidate.get('image_path'))
    if not path.is_file():
        raise FileNotFoundError('candidate artwork file is missing')
    mime = mimetypes.guess_type(str(path))[0] or 'image/jpeg'
    if mime not in {'image/jpeg', 'image/png', 'image/webp'}:
        mime = 'image/jpeg'
    return path.read_bytes(), mime


THUMB_CACHE: Dict[Tuple[str, int, float], bytes] = {}
THUMB_CACHE_LOCK = threading.Lock()


def web_candidate_thumbnail(candidate_id: Any, size: Any) -> Tuple[bytes, str]:
    """A small JPEG of a cover option for the options grid (cached in memory)."""
    try:
        px = max(48, min(int(size), 400))
    except (TypeError, ValueError):
        px = 160
    candidate = web_get_candidate(candidate_id)
    if not candidate:
        raise FileNotFoundError('candidate not found')
    path = web_data_path(candidate.get('image_path'))
    if not path.is_file():
        raise FileNotFoundError('candidate artwork file is missing')
    key = (str(path), px, path.stat().st_mtime)
    with THUMB_CACHE_LOCK:
        cached = THUMB_CACHE.get(key)
    if cached is None:
        with Image.open(path) as im:
            im = ImageOps.exif_transpose(im).convert('RGB')
            im.thumbnail((px, px), Image.LANCZOS)
            buf = BytesIO()
            im.save(buf, 'JPEG', quality=82)
            cached = buf.getvalue()
        with THUMB_CACHE_LOCK:
            if len(THUMB_CACHE) > 600:
                THUMB_CACHE.clear()
            THUMB_CACHE[key] = cached
    return cached, 'image/jpeg'


def web_mark_candidate(candidate_id: Any, approved: bool | None = None, rejected: bool | None = None, state_reason: str = '') -> None:
    sets = []
    vals: List[Any] = []
    if approved is not None:
        sets.append('approved=?')
        vals.append(1 if approved else 0)
    if rejected is not None:
        sets.append('rejected=?')
        vals.append(1 if rejected else 0)
    state = ''
    reason = state_reason or ''
    if approved is True:
        state = 'approved'
        reason = reason or 'Approved by user'
    elif rejected is True:
        state = 'superseded' if 'superseded' in reason.lower() else 'rejected'
        reason = reason or 'Rejected by user'
    elif approved is False and rejected is False:
        state = 'available'
        reason = reason or 'Available for review'
    if state:
        sets.extend(['candidate_state=?', 'state_reason=?', 'state_updated_at=?'])
        vals.extend([state, reason, now()])
    if not sets:
        return
    vals.append(int(candidate_id))
    with db_connect() as conn:
        conn.execute(f'UPDATE candidates SET {", ".join(sets)} WHERE id=?', vals)


def web_mark_album_candidates(album_key: str, approved: bool | None = None, rejected: bool | None = None, except_candidate_id: Any = None, state_reason: str = '') -> None:
    sets = []
    vals: List[Any] = []
    if approved is not None:
        sets.append('approved=?')
        vals.append(1 if approved else 0)
    if rejected is not None:
        sets.append('rejected=?')
        vals.append(1 if rejected else 0)
    state = ''
    reason = state_reason or ''
    if approved is True:
        state = 'approved'
        reason = reason or 'Approved by user'
    elif rejected is True:
        state = 'superseded' if 'superseded' in reason.lower() else 'rejected'
        reason = reason or 'Rejected by user'
    elif approved is False and rejected is False:
        state = 'available'
        reason = reason or 'Available for review'
    if state:
        sets.extend(['candidate_state=?', 'state_reason=?', 'state_updated_at=?'])
        vals.extend([state, reason, now()])
    if not sets:
        return
    query = f'UPDATE candidates SET {", ".join(sets)} WHERE album_key=?'
    vals.append(album_key)
    if except_candidate_id is not None:
        query += ' AND id<>?'
        vals.append(int(except_candidate_id))
    with db_connect() as conn:
        conn.execute(query, vals)


def web_add_candidate(album_key: str, candidate: Dict[str, Any]) -> int:
    candidate = dict(candidate or {})
    source = str(candidate.get('source') or '').strip()
    source_url = str(candidate.get('source_url') or '').strip()
    image_path = str(candidate.get('image_path') or '').strip()
    if not album_key or not source or not image_path:
        raise ValueError('Candidate is missing required fields')
    source_meta = candidate.get('source_meta') or {}
    if not isinstance(source_meta, str):
        source_meta = json.dumps(source_meta)
    with db_connect() as conn:
        if source_url:
            existing = conn.execute(
                'SELECT id, rejected, approved FROM candidates WHERE album_key=? AND source=? AND source_url=?',
                (album_key, source, source_url),
            ).fetchone()
            if existing:
                if int(existing['rejected'] or 0) or int(existing['approved'] or 0):
                    # Searches never re-download covers you've handled (they're
                    # skipped by URL), so getting here means you picked this
                    # cover again yourself: bring it back as an option.
                    conn.execute(
                        'UPDATE candidates SET rejected=0, approved=0, image_path=?, candidate_state=?, state_reason=?, state_updated_at=? WHERE id=?',
                        (image_path, 'available', str(candidate.get('state_reason') or 'Added again by you'), now(), existing['id']),
                    )
                return int(existing['id'])
        existing = conn.execute(
            'SELECT id FROM candidates WHERE album_key=? AND source=? AND image_path=?',
            (album_key, source, image_path),
        ).fetchone()
        if existing:
            return int(existing['id'])
        state_now = now()
        conn.execute(
            '''
            INSERT INTO candidates(
              album_key, source, image_path, width, height, source_url, source_detail,
              release_title, release_mbid, source_meta, warnings, score, score_summary,
              candidate_state, state_reason, state_updated_at, created_at
            )
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ''',
            (
                album_key,
                source,
                image_path,
                candidate.get('width'),
                candidate.get('height'),
                source_url,
                candidate.get('source_detail') or '',
                candidate.get('release_title') or '',
                candidate.get('release_mbid') or '',
                source_meta,
                json.dumps(candidate.get('warnings') or []),
                int(candidate.get('score') or 0),
                candidate.get('score_summary') or '',
                candidate.get('candidate_state') or 'available',
                candidate.get('state_reason') or 'Downloaded and ready for review',
                state_now,
                state_now,
            ),
        )
        return int(conn.execute('SELECT last_insert_rowid()').fetchone()[0])


def web_safe_filename(value: Any) -> str:
    value = unicodedata.normalize('NFKD', str(value or '')).encode('ascii', 'ignore').decode('ascii')
    value = re.sub(r'[^A-Za-z0-9._ -]+', '_', value).strip(' ._-')
    value = re.sub(r'\s+', ' ', value)
    return value[:140] or 'artwork'


def web_word_set(value: Any) -> set[str]:
    return {part for part in normalize_for_match(str(value or '')).split() if part}


def web_text_matches(found: Any, wanted: Any, *, loose: bool = False) -> bool:
    found_n = normalize_for_match(clean_album_name(str(found or '')))
    wanted_n = normalize_for_match(clean_album_name(str(wanted or '')))
    if not wanted_n:
        return True
    if not found_n:
        return False
    if found_n == wanted_n or wanted_n in found_n or found_n in wanted_n:
        return True
    found_words = web_word_set(found_n)
    wanted_words = web_word_set(wanted_n)
    if len(wanted_words) >= 2 and wanted_words.issubset(found_words):
        return True
    ratio = difflib.SequenceMatcher(None, found_n, wanted_n).ratio()
    return ratio >= (0.78 if loose else 0.84)


def web_artist_matches(found: Any, wanted: Any) -> bool:
    if web_text_matches(found, wanted, loose=True):
        return True
    found_words = web_word_set(found)
    wanted_words = web_word_set(wanted)
    return bool(wanted_words and wanted_words.issubset(found_words))


def web_year_matches(found_year: Any, wanted_year: Any) -> bool:
    if not wanted_year or not found_year:
        return True
    try:
        return abs(int(str(found_year)[:4]) - int(str(wanted_year)[:4])) <= 2
    except Exception:
        return True


def web_release_matches(found_artist: Any, found_album: Any, found_year: Any, album: Dict[str, Any]) -> bool:
    artist = album.get('search_artist') or album.get('artist') or ''
    title = album.get('search_album') or album.get('album') or ''
    wanted_year = album.get('year') or ''
    if not web_text_matches(found_album, title, loose=True):
        return False
    if not web_artist_matches(found_artist, artist):
        return False
    return web_year_matches(found_year, wanted_year)


def web_quality_for_image(path: Path, width: int, height: int, target_size: int) -> Dict[str, Any]:
    warnings = []
    score = 35
    min_side = min(int(width or 0), int(height or 0))
    max_side = max(int(width or 0), int(height or 0))
    if width and height:
        score += min(34, int((min_side / max(1, target_size)) * 34))
    if width == height and width:
        score += 18
    else:
        warnings.append('Not square')
        score -= 12
    if not scan_artwork_meets_target_size(width, height, target_size, target_tolerance('Relaxed')):
        warnings.append(f'Below target {target_size}px')
        score -= 18
    if min_side and max_side and min_side < max(1, int(max_side * 0.85)):
        warnings.append('Very rectangular')
        score -= 8
    try:
        if path.stat().st_size < 55_000:
            warnings.append('Small file')
            score -= 6
    except Exception:
        pass
    score = max(0, min(100, score))
    summary = f'{width} x {height} - {score}/100'
    return {'warnings': warnings, 'score': score, 'score_summary': summary}


class SourceUnreachable(Exception):
    """An artwork source could not be contacted (network down, DNS, timeout)."""


def web_http_json(session: requests.Session, url: str, timeout: int = 12, raise_unreachable: bool = False) -> Dict[str, Any] | None:
    """GET JSON with retries. Returns None for 'no usable answer'.

    With raise_unreachable, a source that never answered at all raises
    SourceUnreachable, so a search can tell 'offline' apart from 'no covers'.
    """
    network_error: Exception | None = None
    for attempt in range(3):
        try:
            response = session.get(url, timeout=timeout)
        except requests.RequestException as exc:
            network_error = exc
            time.sleep(0.8 * (attempt + 1))
            continue
        except Exception:
            time.sleep(0.8 * (attempt + 1))
            continue
        network_error = None
        if response.status_code in (429, 503):
            time.sleep(1.2 * (attempt + 1))
            continue
        if response.status_code != 200:
            return None
        try:
            data = response.json()
        except Exception:
            return None
        return data if isinstance(data, dict) else None
    if raise_unreachable and network_error is not None:
        raise SourceUnreachable(str(network_error))
    return None


def web_candidate_extension(content_type: str, url: str) -> str:
    ctype = (content_type or '').lower()
    if 'png' in ctype:
        return '.png'
    if 'webp' in ctype:
        return '.webp'
    suffix = Path(urlparse(url).path).suffix.lower()
    if suffix in IMAGE_EXTENSIONS:
        return suffix
    return '.jpg'


def web_download_candidate_image(
    session: requests.Session,
    album: Dict[str, Any],
    source: str,
    source_detail: str,
    image_url: str,
    release_title: str,
    release_mbid: str,
    source_meta: Dict[str, Any],
    settings: Dict[str, Any],
    option_index: int,
) -> Dict[str, Any] | None:
    if not image_url or image_url in (settings.get('_skip_urls') or ()):
        return None
    try:
        response = session.get(image_url, timeout=20)
    except Exception:
        return None
    if response.status_code != 200 or not response.content:
        return None
    dims = image_dimensions_from_bytes(response.content)
    if not dims:
        return None
    width, height = int(dims[0] or 0), int(dims[1] or 0)
    target = int(settings.get('preferred_artwork_size') or settings.get('scan_min_artwork_size') or 1000)
    fetch_min = int(settings.get('scan_min_artwork_size') or target)
    if not scan_artwork_meets_target_size(width, height, fetch_min, target_tolerance(settings.get('target_size_match_mode'))):
        return None
    album_key = str(album.get('album_key') or '')
    dest_dir = TEMP_CANDIDATE_DIR / album_key
    dest_dir.mkdir(parents=True, exist_ok=True)
    ext = web_candidate_extension(response.headers.get('Content-Type') or '', image_url)
    base = web_safe_filename(f"{album.get('artist')} - {clean_album_name(album.get('album') or '')} - {source} - {option_index}")
    dest = dest_dir / f'{base}{ext}'
    counter = 1
    while dest.exists():
        dest = dest_dir / f'{base}_{counter}{ext}'
        counter += 1
    dest.write_bytes(response.content)
    quality = web_quality_for_image(dest, width, height, target)
    return {
        'source': source,
        'image_path': str(dest),
        'width': width,
        'height': height,
        'source_url': image_url,
        'source_detail': source_detail,
        'release_title': release_title,
        'release_mbid': release_mbid,
        'source_meta': source_meta,
        'warnings': quality['warnings'],
        'score': quality['score'],
        'score_summary': quality['score_summary'],
    }


def web_import_image_bytes(payload: Dict[str, Any]) -> Tuple[bytes, str, str, str]:
    filename = str(payload.get('filename') or '').strip()
    content_type = str(payload.get('mime') or '').strip()
    source_url = str(payload.get('source_url') or '').strip()
    image_b64 = str(payload.get('image_b64') or '').strip()
    if image_b64:
        if image_b64.startswith('data:') and ',' in image_b64:
            header, image_b64 = image_b64.split(',', 1)
            content_type = content_type or header[5:].split(';', 1)[0]
        try:
            data = base64.b64decode(image_b64, validate=True)
        except Exception as exc:
            raise ValueError(f'Image upload could not be read: {exc}') from exc
    elif source_url:
        session = requests.Session()
        session.headers.update({'User-Agent': f'ArtworkManager/{WORKER_BUILD}', 'Accept': 'image/*,*/*;q=0.8'})
        response = session.get(source_url, timeout=25)
        if response.status_code != 200 or not response.content:
            raise ValueError('Image URL could not be downloaded')
        data = response.content
        content_type = content_type or response.headers.get('Content-Type') or ''
        filename = filename or Path(urlparse(source_url).path).name
    else:
        raise ValueError('Choose an image to import')
    if len(data) > 25_000_000:
        raise ValueError('Image is too large for import')
    if not image_dimensions_from_bytes(data):
        raise ValueError('That file is not readable artwork')
    return data, filename, content_type, source_url


def web_image_extension(data: bytes, content_type: str, fallback_name: str) -> str:
    fmt = str((image_format_info(data) or {}).get('format') or '').upper()
    ext = {'JPEG': '.jpg', 'PNG': '.png', 'WEBP': '.webp'}.get(fmt)
    if ext:
        return ext
    return web_candidate_extension(content_type, fallback_name)


def web_add_manual_candidate(payload: Dict[str, Any]) -> Dict[str, Any]:
    album_key = str(payload.get('album_key') or '').strip()
    album = web_get_album(album_key)
    if not album:
        raise ValueError('Album not found')
    data, filename, content_type, source_url = web_import_image_bytes(payload)
    dims = image_dimensions_from_bytes(data)
    if not dims:
        raise ValueError('That file is not readable artwork')
    width, height = int(dims[0] or 0), int(dims[1] or 0)
    settings = web_get_settings()
    target = web_effective_artwork_target(settings)
    dest_dir = TEMP_CANDIDATE_DIR / album_key
    dest_dir.mkdir(parents=True, exist_ok=True)
    ext = web_image_extension(data, content_type, filename or source_url)
    if ext not in IMAGE_EXTENSIONS:
        ext = '.jpg'
    label = filename or 'Imported image'
    base = web_safe_filename(f"{album.get('artist')} - {clean_album_name(album.get('album') or '')} - Import")
    dest = dest_dir / f'{base}{ext}'
    counter = 1
    while dest.exists():
        dest = dest_dir / f'{base}_{counter}{ext}'
        counter += 1
    dest.write_bytes(data)
    quality = web_quality_for_image(dest, width, height, target)
    candidate_id = web_add_candidate(album_key, {
        'source': 'Import',
        'image_path': str(dest),
        'width': width,
        'height': height,
        'source_url': source_url,
        'source_detail': 'Manual image',
        'release_title': label,
        'release_mbid': '',
        'source_meta': {
            'filename': filename,
            'source_page': source_url,
            'imported_at': now(),
        },
        'warnings': quality['warnings'],
        'score': quality['score'],
        'score_summary': quality['score_summary'],
        'state_reason': 'Imported and ready for review',
    })
    count = web_active_candidate_count(album_key)
    web_set_album_status(album_key, 'candidate_found', f'{count} artwork option(s) ready.', {'last_manual_import_at': now()})
    web_add_history(album_key, 'web_manual_import', {
        'candidate_id': candidate_id,
        'filename': filename,
        'source_url': source_url,
        'width': width,
        'height': height,
    })
    candidates = [web_public_candidate(c) for c in web_list_candidates(album_key)]
    return {
        'ok': True,
        'candidate_id': candidate_id,
        'candidate_count': count,
        'candidates': candidates,
        'album': web_get_album(album_key),
    }


def web_cleanup_candidate_file(candidate: Dict[str, Any]) -> None:
    try:
        path = web_data_path(candidate.get('image_path'))
        if path.is_file():
            path.unlink()
    except Exception:
        pass


def web_deezer_candidates(album: Dict[str, Any], max_candidates: int, settings: Dict[str, Any]) -> List[Dict[str, Any]]:
    session = requests.Session()
    session.headers.update({'User-Agent': f'ArtworkManager/{WORKER_BUILD}', 'Accept': 'application/json'})
    artist = album.get('search_artist') or album.get('artist') or ''
    title = album.get('search_album') or album.get('album') or ''
    term = quote_plus(' '.join(x for x in (artist, clean_album_name(title)) if x).strip())
    if not term:
        return []
    data = web_http_json(session, f'https://api.deezer.com/search/album?q={term}&limit=15', raise_unreachable=True)
    results = data.get('data') if isinstance(data, dict) else []
    out: List[Dict[str, Any]] = []
    seen_urls = set()
    for item in results or []:
        if len(out) >= max_candidates:
            break
        item_artist = ((item.get('artist') or {}) if isinstance(item.get('artist'), dict) else {}).get('name') or ''
        item_title = item.get('title') or ''
        item_year = str(item.get('release_date') or item.get('release_year') or '')[:4]
        if not web_release_matches(item_artist, item_title, item_year, album):
            continue
        xl = item.get('cover_xl') or ''
        # Deezer's image server makes other sizes on request; ask for 1800px
        # first and fall back to its standard 1000px "XL" cover.
        bigger = xl.replace('/1000x1000-', '/1800x1800-') if '/1000x1000-' in xl else ''
        got_bigger = False
        for detail, image_url in (
            ('Large XL cover', bigger),
            ('XL cover', xl),
            ('Large cover', item.get('cover_big') or ''),
            ('Medium cover', item.get('cover_medium') or ''),
        ):
            if len(out) >= max_candidates:
                break
            if not image_url or image_url in seen_urls:
                continue
            if detail == 'XL cover' and got_bigger:
                continue  # same picture, already saved at a bigger size
            seen_urls.add(image_url)
            cand = web_download_candidate_image(
                session,
                album,
                'Deezer',
                detail,
                image_url,
                item_title + (f' ({item_year})' if item_year else ''),
                f"deezer:{item.get('id')}" if item.get('id') else '',
                {
                    'source_artist': item_artist,
                    'source_title': item_title,
                    'source_year': item_year,
                    'source_page': item.get('link') or '',
                    'explicit': item.get('explicit_lyrics'),
                },
                settings,
                len(out) + 1,
            )
            if cand:
                out.append(cand)
                if detail == 'Large XL cover':
                    got_bigger = True
    return out


def web_itunes_artwork_variants(url: str) -> List[Tuple[str, str]]:
    out = []
    if not url:
        return out
    for size in (1400, 1200, 1000, 600):
        variant = re.sub(r'\d+x\d+(bb|cc|bf|sr)?\.(jpg|jpeg|png|webp)$', f'{size}x{size}bb.\\2', url)
        if variant == url:
            variant = re.sub(r'\d+x\d+', f'{size}x{size}', url)
        if variant and variant not in [v for _label, v in out]:
            out.append((f'{size}px artwork', variant))
    if url not in [v for _label, v in out]:
        out.append(('API artwork', url))
    return out


def web_itunes_candidates(album: Dict[str, Any], max_candidates: int, settings: Dict[str, Any]) -> List[Dict[str, Any]]:
    session = requests.Session()
    session.headers.update({'User-Agent': f'ArtworkManager/{WORKER_BUILD}', 'Accept': 'application/json'})
    artist = album.get('search_artist') or album.get('artist') or ''
    title = album.get('search_album') or album.get('album') or ''
    term = quote_plus(' '.join(x for x in (artist, clean_album_name(title)) if x).strip())
    if not term:
        return []
    data = web_http_json(session, f'https://itunes.apple.com/search?term={term}&media=music&entity=album&limit=15', raise_unreachable=True)
    results = data.get('results') if isinstance(data, dict) else []
    out: List[Dict[str, Any]] = []
    seen_urls = set()
    for item in results or []:
        if len(out) >= max_candidates:
            break
        if item.get('wrapperType') not in ('collection', None):
            continue
        item_artist = item.get('artistName') or ''
        item_title = item.get('collectionName') or ''
        release_date = item.get('releaseDate') or ''
        item_year = str(release_date)[:4]
        if not web_release_matches(item_artist, item_title, item_year, album):
            continue
        for detail, image_url in web_itunes_artwork_variants(item.get('artworkUrl100') or ''):
            if len(out) >= max_candidates:
                break
            if not image_url or image_url in seen_urls:
                continue
            seen_urls.add(image_url)
            cand = web_download_candidate_image(
                session,
                album,
                'iTunes',
                detail,
                image_url,
                item_title + (f' ({item_year})' if item_year else ''),
                f"itunes:{item.get('collectionId')}" if item.get('collectionId') else '',
                {
                    'source_artist': item_artist,
                    'source_title': item_title,
                    'source_year': item_year,
                    'release_date': release_date,
                    'country': item.get('country') or '',
                    'genre': item.get('primaryGenreName') or '',
                    'track_count': item.get('trackCount') or '',
                    'source_page': item.get('collectionViewUrl') or '',
                },
                settings,
                len(out) + 1,
            )
            if cand:
                out.append(cand)
    return out


def web_mb_artist_name(release: Dict[str, Any]) -> str:
    try:
        credits = release.get('artist-credit') or []
        names = [str(item.get('artist', {}).get('name') or '').strip() for item in credits if isinstance(item, dict)]
        return ' / '.join(name for name in names if name)
    except Exception:
        return ''


def web_mb_artist_variants(artist: Any) -> List[str]:
    raw = ' '.join(str(artist or '').split())
    if not raw:
        return []
    values = [
        raw,
        re.sub(r'["“”‘’][^"“”‘’]+["“”‘’]', ' ', raw),
        re.sub(r'\([^)]*\)', ' ', raw),
        re.sub(r'\[[^\]]*\]', ' ', raw),
    ]
    words = raw.split()
    if len(words) >= 3:
        values.append(f'{words[0]} {words[-1]}')
    out = []
    seen = set()
    for value in values:
        value = ' '.join(str(value or '').split())
        key = normalize_for_match(value)
        if value and key and key not in seen:
            out.append(value)
            seen.add(key)
    return out


def web_mb_artist_strength(found: Any, wanted: Any) -> int:
    found_n = normalize_for_match(str(found or ''))
    if not wanted:
        return 2
    if not found_n:
        return 0
    best = 0
    for variant in web_mb_artist_variants(wanted) or [str(wanted or '')]:
        want_n = normalize_for_match(variant)
        if not want_n:
            continue
        if found_n == want_n:
            best = max(best, 3)
        elif want_n in found_n or found_n in want_n:
            best = max(best, 2)
        elif web_word_set(want_n) and web_word_set(want_n).issubset(web_word_set(found_n)):
            best = max(best, 2)
    return best


def web_mb_title_matches(found: Any, wanted: Any) -> bool:
    found_n = normalize_for_match(clean_album_name(str(found or '')))
    wanted_n = normalize_for_match(clean_album_name(str(wanted or '')))
    if not wanted_n:
        return True
    if not found_n:
        return False
    if found_n == wanted_n:
        return True
    return bool(len(wanted_n) >= 6 and (wanted_n in found_n or found_n in wanted_n))


def web_mb_release_matches(release: Dict[str, Any], artist: Any, title: Any, year: Any = '') -> bool:
    title_ok = web_mb_title_matches(release.get('title') or '', title)
    artist_strength = web_mb_artist_strength(web_mb_artist_name(release), artist)
    if not (title_ok and artist_strength):
        return False
    release_year = str(release.get('date') or '')[:4]
    if web_year_matches(release_year, year):
        return True
    exact_title = normalize_for_match(clean_album_name(str(release.get('title') or ''))) == normalize_for_match(clean_album_name(str(title or '')))
    return bool(exact_title and artist_strength >= 2)


def web_mb_release_score(release: Dict[str, Any], artist: Any, title: Any, year: Any = '') -> int:
    try:
        score = int(release.get('score') or 0)
    except Exception:
        score = 0
    mb_title = normalize_for_match(str(release.get('title') or ''))
    wanted_title = normalize_for_match(clean_album_name(str(title or '')))
    if mb_title == wanted_title:
        score += 80
    elif wanted_title and wanted_title in mb_title:
        score += 35
    strength = web_mb_artist_strength(web_mb_artist_name(release), artist)
    score += {3: 65, 2: 42, 1: 25}.get(strength, 0)
    release_year = str(release.get('date') or '')[:4]
    if year and release_year:
        score += 20 if release_year == str(year) else -8
    if str(release.get('status') or '').lower() == 'official':
        score += 4
    return score


def web_mb_search_releases(session: requests.Session, artist: Any, title: Any, year: Any = '', limit: int = 12) -> List[Dict[str, Any]]:
    clean_title = clean_album_name(str(title or ''))
    queries: List[str] = []

    def add_query(value: str) -> None:
        if value and value not in queries:
            queries.append(value)

    for variant in web_mb_artist_variants(artist) or ([str(artist or '')] if artist else []):
        if clean_title and year:
            add_query(f'artist:"{variant}" AND release:"{clean_title}" AND date:{year}')
        if clean_title:
            add_query(f'artist:"{variant}" AND release:"{clean_title}"')
    if not artist and clean_title:
        if year:
            add_query(f'release:"{clean_title}" AND date:{year}')
        add_query(f'release:"{clean_title}"')

    releases = []
    seen_ids = set()
    for query in queries:
        data = web_http_json(session, f'https://musicbrainz.org/ws/2/release/?query={quote(query)}&fmt=json&limit={int(limit)}', raise_unreachable=True)
        for release in (data or {}).get('releases') or []:
            mbid = release.get('id')
            if not mbid or mbid in seen_ids:
                continue
            if not web_mb_release_matches(release, artist, clean_title, year):
                continue
            release['_local_score'] = web_mb_release_score(release, artist, clean_title, year)
            releases.append(release)
            seen_ids.add(mbid)
        time.sleep(0.2)
    releases.sort(key=lambda item: int(item.get('_local_score') or 0), reverse=True)
    return releases[:limit]


def web_mb_fetch_release(session: requests.Session, mbid: Any) -> Dict[str, Any] | None:
    mbid = str(mbid or '').strip()
    if not mbid:
        return None
    data = web_http_json(session, f'https://musicbrainz.org/ws/2/release/{quote(mbid)}?inc=artist-credits+recordings&fmt=json', timeout=15)
    if isinstance(data, dict) and data.get('id'):
        data['_local_score'] = 9999
        return data
    return None


def web_mb_release_candidates(
    session: requests.Session,
    album: Dict[str, Any],
    release: Dict[str, Any],
    max_candidates: int,
    settings: Dict[str, Any],
    offset: int = 0,
) -> List[Dict[str, Any]]:
    mbid = str(release.get('id') or '').strip()
    if not mbid:
        return []
    data = web_http_json(session, f'https://coverartarchive.org/release/{quote(mbid)}', timeout=15)
    images = (data or {}).get('images') if isinstance(data, dict) else []
    fronts = [item for item in (images or []) if isinstance(item, dict) and item.get('front') is True] or [item for item in (images or []) if isinstance(item, dict)]
    out: List[Dict[str, Any]] = []
    seen_urls = set()
    release_title = str(release.get('title') or album.get('album') or '')
    release_year = str(release.get('date') or '')[:4]
    for image in fronts:
        thumbs = image.get('thumbnails') or {}
        url_options = [
            ('Original', image.get('image') or ''),
            ('1200px thumbnail', thumbs.get('1200') or ''),
            ('500px thumbnail', thumbs.get('500') or ''),
            ('Large thumbnail', thumbs.get('large') or ''),
        ]
        for detail, image_url in url_options:
            if len(out) >= max_candidates:
                return out
            if not image_url or image_url in seen_urls:
                continue
            seen_urls.add(image_url)
            cand = web_download_candidate_image(
                session,
                album,
                'MusicBrainz',
                detail,
                image_url,
                release_title + (f' ({release_year})' if release_year else ''),
                mbid,
                {
                    'source_artist': web_mb_artist_name(release),
                    'source_title': release_title,
                    'source_year': release_year,
                    'release_date': release.get('date') or '',
                    'country': release.get('country') or '',
                    'status': release.get('status') or '',
                    'packaging': release.get('packaging') or '',
                    'track_count': sum(len(media.get('tracks') or []) for media in (release.get('media') or []) if isinstance(media, dict)),
                    'source_page': f'https://musicbrainz.org/release/{mbid}',
                },
                settings,
                offset + len(out) + 1,
            )
            if cand:
                out.append(cand)
    return out


def web_musicbrainz_candidates(album: Dict[str, Any], max_candidates: int, settings: Dict[str, Any]) -> List[Dict[str, Any]]:
    session = requests.Session()
    session.headers.update({'User-Agent': f'ArtworkManager/{WORKER_BUILD} ( https://github.com/rikkidavids/artwork-manager )', 'Accept': 'application/json'})
    artist = album.get('search_artist') or album.get('artist') or ''
    title = album.get('search_album') or album.get('album') or ''
    year = album.get('year') or ''
    releases: List[Dict[str, Any]] = []
    direct_mbid = str(album.get('mb_release_id') or '').strip()
    if direct_mbid:
        release = web_mb_fetch_release(session, direct_mbid)
        if release:
            releases.append(release)
    known = {release.get('id') for release in releases if release.get('id')}
    for release in web_mb_search_releases(session, artist, title, year=year, limit=12):
        if release.get('id') not in known:
            releases.append(release)
            known.add(release.get('id'))
    out: List[Dict[str, Any]] = []
    for release in releases:
        if len(out) >= max_candidates:
            break
        out.extend(web_mb_release_candidates(session, album, release, max_candidates - len(out), settings, offset=len(out)))
    return out[:max_candidates]


DISCOGS_API = 'https://api.discogs.com'
# Discogs allows 60 authenticated requests a minute, so only look inside the
# best few matching releases rather than every search result.
DISCOGS_MAX_RELEASE_LOOKUPS = 4


def web_discogs_session(settings: Dict[str, Any]) -> requests.Session | None:
    token = str(settings.get('discogs_token') or '').strip()
    if not token:
        return None
    session = requests.Session()
    session.headers.update({
        'User-Agent': f'ArtworkManager/{WORKER_BUILD} +https://github.com/rikkidavids/artwork-manager',
        'Accept': 'application/json',
        'Authorization': f'Discogs token={token}',
    })
    return session


def web_discogs_split_title(value: Any) -> Tuple[str, str]:
    """Discogs search titles look like 'Artist - Album'."""
    text = str(value or '')
    if ' - ' in text:
        artist, title = text.split(' - ', 1)
        return artist.strip(), title.strip()
    return '', text.strip()


def web_discogs_release_images(session: requests.Session, release_id: Any) -> List[Dict[str, Any]]:
    data = web_http_json(session, f'{DISCOGS_API}/releases/{release_id}', timeout=15)
    images = data.get('images') if isinstance(data, dict) else None
    out = []
    for image in images or []:
        if isinstance(image, dict) and image.get('uri'):
            out.append(image)
    # Primary (front cover) first, then the largest images.
    out.sort(key=lambda img: (img.get('type') != 'primary', -int(img.get('width') or 0) * int(img.get('height') or 0)))
    return out


def web_discogs_candidates(album: Dict[str, Any], max_candidates: int, settings: Dict[str, Any]) -> List[Dict[str, Any]]:
    session = web_discogs_session(settings)
    if session is None:
        return []
    artist = album.get('search_artist') or album.get('artist') or ''
    title = clean_album_name(album.get('search_album') or album.get('album') or '')
    if not title:
        return []
    query = f'type=release&per_page=15&release_title={quote_plus(title)}'
    if artist:
        query += f'&artist={quote_plus(artist)}'
    search_url = f'{DISCOGS_API}/database/search?{query}'
    try:
        probe = session.get(search_url, timeout=15)
    except requests.RequestException as exc:
        raise SourceUnreachable(f'Discogs could not be reached: {exc}') from exc
    if probe.status_code == 401:
        raise ValueError('Discogs rejected the saved token. Check it in Settings > Artwork.')
    if probe.status_code == 200:
        try:
            data = probe.json()
        except Exception:
            data = None
    else:
        # 429/503 and friends: let the shared helper back off and retry.
        data = web_http_json(session, search_url, timeout=15)
    results = data.get('results') if isinstance(data, dict) else []
    fetch_min = int(settings.get('scan_min_artwork_size') or settings.get('preferred_artwork_size') or 1000)
    tolerance = target_tolerance(settings.get('target_size_match_mode'))
    out: List[Dict[str, Any]] = []
    seen_urls = set()
    lookups = 0
    for item in results or []:
        if len(out) >= max_candidates or lookups >= DISCOGS_MAX_RELEASE_LOOKUPS:
            break
        if not isinstance(item, dict) or not item.get('id'):
            continue
        item_artist, item_title = web_discogs_split_title(item.get('title'))
        item_year = str(item.get('year') or '')[:4]
        if not web_release_matches(item_artist, item_title, item_year, album):
            continue
        lookups += 1
        release_id = item.get('id')
        images = web_discogs_release_images(session, release_id)
        if not images and item.get('cover_image'):
            images = [{'type': 'primary', 'uri': item.get('cover_image')}]
        meta = {
            'source_artist': item_artist,
            'source_title': item_title,
            'source_year': item_year,
            'country': item.get('country') or '',
            'format': ', '.join(str(x) for x in (item.get('format') or [])),
            'label': ', '.join(str(x) for x in (item.get('label') or [])[:2]),
            'source_page': f'https://www.discogs.com/release/{release_id}',
        }
        release_label = item_title + (f' ({item_year})' if item_year else '')
        for image in images:
            if len(out) >= max_candidates:
                break
            url = str(image.get('uri') or '')
            if not url or 'spacer.gif' in url or url in seen_urls:
                continue
            seen_urls.add(url)
            w, h = int(image.get('width') or 0), int(image.get('height') or 0)
            # Skip downloads Discogs already tells us are too small.
            if w and h and not scan_artwork_meets_target_size(w, h, fetch_min, tolerance):
                continue
            detail = 'Front cover' if image.get('type') == 'primary' else 'Release image'
            extra = ' / '.join(x for x in (meta['country'], meta['format']) if x)
            cand = web_download_candidate_image(
                session, album, 'Discogs', f'{detail}{" - " + extra if extra else ""}', url,
                release_label, f'discogs:{release_id}', meta, settings, len(out) + 1,
            )
            if cand:
                out.append(cand)
    return out


# ---------------------------------------------------------------------------
# Bandcamp, fanart.tv and Last.fm
# ---------------------------------------------------------------------------

BANDCAMP_SEARCH_URL = 'https://bandcamp.com/api/bcsearch_public_api/1/autocomplete_elastic'


def web_bandcamp_image_urls(item: Dict[str, Any]) -> List[str]:
    """Biggest Bandcamp copies of an album's art: the original (_0), then 1200px (_10)."""
    urls: List[str] = []
    art_id = item.get('art_id')
    try:
        art_number = int(art_id) if art_id not in (None, '') else 0
    except (TypeError, ValueError):
        art_number = 0
    if art_number:
        base = f'https://f4.bcbits.com/img/a{art_number:010d}'
        urls += [f'{base}_0.jpg', f'{base}_10.jpg']
    img = str(item.get('img') or item.get('image') or '')
    if img and re.search(r'_\d+\.(?:jpg|png)$', img):
        urls += [re.sub(r'_\d+\.(jpg|png)$', r'_0.\1', img), re.sub(r'_\d+\.(jpg|png)$', r'_10.\1', img)]
    return list(dict.fromkeys(urls))


def web_bandcamp_candidates(album: Dict[str, Any], max_candidates: int, settings: Dict[str, Any]) -> List[Dict[str, Any]]:
    session = requests.Session()
    session.headers.update({'User-Agent': f'ArtworkManager/{WORKER_BUILD}', 'Accept': 'application/json'})
    artist = album.get('search_artist') or album.get('artist') or ''
    title = clean_album_name(album.get('search_album') or album.get('album') or '')
    if not title:
        return []
    text = ' '.join(x for x in (artist, title) if x).strip()
    try:
        response = session.post(BANDCAMP_SEARCH_URL, timeout=15, json={
            'search_text': text, 'search_filter': 'a', 'full_page': False, 'fan_id': None,
        })
    except requests.RequestException as exc:
        raise SourceUnreachable(f'Bandcamp could not be reached: {exc}') from exc
    if response.status_code != 200:
        return []
    try:
        data = response.json()
    except ValueError:
        return []
    results: List[Any] = []
    if isinstance(data, dict):
        results = (data.get('auto') or {}).get('results') or data.get('results') or []
    out: List[Dict[str, Any]] = []
    for item in results:
        if len(out) >= max_candidates:
            break
        if not isinstance(item, dict) or str(item.get('type') or 'a') != 'a':
            continue
        item_artist = str(item.get('band_name') or item.get('artist') or '')
        item_title = str(item.get('name') or item.get('title') or '')
        if not web_release_matches(item_artist, item_title, '', album):
            continue
        page = str(item.get('item_url_path') or item.get('url') or '')
        for url in web_bandcamp_image_urls(item):
            cand = web_download_candidate_image(
                session, album, 'Bandcamp', 'Album art', url, item_title,
                f"bandcamp:{item.get('id') or ''}",
                {'source_artist': item_artist, 'source_title': item_title, 'source_page': page},
                settings, len(out) + 1,
            )
            if cand:
                out.append(cand)
                break  # one copy per album: the biggest that downloads
    return out


def web_fanart_candidates(album: Dict[str, Any], max_candidates: int, settings: Dict[str, Any]) -> List[Dict[str, Any]]:
    """fanart.tv covers, found through the album's MusicBrainz release group."""
    key = str(settings.get('fanart_api_key') or '').strip()
    if not key:
        return []
    mb = requests.Session()
    mb.headers.update({'User-Agent': f'ArtworkManager/{WORKER_BUILD} ( https://github.com/rikkidavids/artwork-manager )', 'Accept': 'application/json'})
    artist = album.get('search_artist') or album.get('artist') or ''
    title = album.get('search_album') or album.get('album') or ''
    year = str(album.get('year') or '')[:4]
    groups: List[str] = []
    for release in web_mb_search_releases(mb, artist, title, year=year, limit=8):
        group = (release.get('release-group') or {}).get('id')
        if group and group not in groups:
            groups.append(group)
    session = requests.Session()
    session.headers.update({'User-Agent': f'ArtworkManager/{WORKER_BUILD}', 'Accept': 'application/json'})
    out: List[Dict[str, Any]] = []
    for group in groups[:3]:
        if len(out) >= max_candidates:
            break
        try:
            response = session.get(f'https://webservice.fanart.tv/v3/music/albums/{quote(group)}?api_key={quote(key)}', timeout=15)
        except requests.RequestException as exc:
            raise SourceUnreachable(f'fanart.tv could not be reached: {exc}') from exc
        if response.status_code == 401:
            raise ValueError('fanart.tv rejected the saved API key. Check it in Settings > Artwork.')
        if response.status_code != 200:
            continue
        try:
            albums = (response.json() or {}).get('albums') or {}
        except ValueError:
            continue
        entry = (albums.get(group) or next(iter(albums.values()), {})) if isinstance(albums, dict) else {}
        covers = sorted(entry.get('albumcover') or [], key=lambda c: -int(str(c.get('likes') or 0) or 0))
        for cover in covers:
            if len(out) >= max_candidates:
                break
            cand = web_download_candidate_image(
                session, album, 'fanart.tv', 'Album cover', str(cover.get('url') or ''), str(title),
                f'mbrg:{group}', {'source_page': f'https://musicbrainz.org/release-group/{group}', 'likes': cover.get('likes')},
                settings, len(out) + 1,
            )
            if cand:
                out.append(cand)
    return out


def web_lastfm_candidates(album: Dict[str, Any], max_candidates: int, settings: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Last.fm's cover for the album, at the size it was originally uploaded."""
    key = str(settings.get('lastfm_api_key') or '').strip()
    artist = str(album.get('search_artist') or album.get('artist') or '')
    title = clean_album_name(album.get('search_album') or album.get('album') or '')
    if not key or not artist or not title:
        return []
    session = requests.Session()
    session.headers.update({'User-Agent': f'ArtworkManager/{WORKER_BUILD}', 'Accept': 'application/json'})
    url = ('https://ws.audioscrobbler.com/2.0/?method=album.getinfo&autocorrect=1&format=json'
           f'&api_key={quote(key)}&artist={quote(artist)}&album={quote(title)}')
    try:
        response = session.get(url, timeout=15)
    except requests.RequestException as exc:
        raise SourceUnreachable(f'Last.fm could not be reached: {exc}') from exc
    try:
        data = response.json()
    except ValueError:
        return []
    if isinstance(data, dict) and data.get('error') in (10, 26):
        raise ValueError('Last.fm rejected the saved API key. Check it in Settings > Artwork.')
    info = data.get('album') if isinstance(data, dict) else None
    if not isinstance(info, dict) or not web_release_matches(str(info.get('artist') or ''), str(info.get('name') or ''), '', album):
        return []
    images = [str(img.get('#text') or '') for img in info.get('image') or [] if isinstance(img, dict)]
    images = [img for img in images if img]
    if not images:
        return []
    # Sized copies live under /i/u/300x300/ and similar; without the size it's the original.
    original = re.sub(r'/i/u/(?:\d+x\d+|\d+s|ar0)/', '/i/u/', images[-1])
    for image_url in dict.fromkeys([original, images[-1]]):
        cand = web_download_candidate_image(
            session, album, 'Last.fm', 'Album cover', image_url, str(info.get('name') or title), 'lastfm',
            {'source_artist': info.get('artist') or '', 'source_title': info.get('name') or '', 'source_page': info.get('url') or ''},
            settings, 1,
        )
        if cand:
            return [cand][:max_candidates]
    return []


# ---------------------------------------------------------------------------
# Exact releases: "Choose Release" and importing from a pasted link.
# Unlike a normal search, the user has picked this release themselves, so its
# covers are kept even when they're below the minimum size (they still get
# the usual low-resolution warning) and no artist/album matching is applied.
# ---------------------------------------------------------------------------

RELEASE_SOURCE_LABELS = {'deezer': 'Deezer', 'itunes': 'Apple/iTunes', 'musicbrainz': 'MusicBrainz', 'discogs': 'Discogs'}
MB_UUID = r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}'


def web_json_session() -> requests.Session:
    session = requests.Session()
    session.headers.update({'User-Agent': f'ArtworkManager/{WORKER_BUILD} +https://github.com/rikkidavids/artwork-manager',
                            'Accept': 'application/json'})
    return session


def web_unwrap_link(raw: Any) -> List[str]:
    """The pasted text plus any URL wrapped inside it (Google/Bing redirects, share links)."""
    text = str(raw or '').strip().strip('<>"\'')
    out: List[str] = []

    def add(value: Any) -> None:
        value = str(value or '').strip()
        if value and value not in out:
            out.append(value)

    add(text)
    add(unquote(text))
    for value in list(out):
        try:
            query = parse_qs(urlparse(value).query or '')
        except Exception:
            continue
        for key in ('imgurl', 'url', 'u', 'q', 'mediaurl'):
            for nested in query.get(key, []):
                if nested.startswith('http'):
                    add(nested)
                    add(unquote(nested))
    return out


def web_parse_release_link(raw: Any, session: requests.Session | None = None) -> Dict[str, str]:
    """Work out what a pasted link points at.

    Returns {'kind': 'release', 'source': ..., 'id': ...}, {'kind': 'image', 'url': ...}
    or raises ValueError with a plain explanation.
    """
    values = web_unwrap_link(raw)
    if not values or not values[0]:
        raise ValueError('Paste a link first.')
    joined = ' '.join(values)
    lower = joined.lower()

    # Deezer short share links (deezer.page.link/..., link.deezer.com/...) redirect to the album page.
    if ('deezer.page.link' in lower or 'link.deezer.com' in lower) and 'deezer.com/' not in lower.replace('link.deezer.com', ''):
        try:
            sess = session or web_json_session()
            final = sess.get(values[0], timeout=15, allow_redirects=True).url
            values.append(final)
            joined, lower = ' '.join(values), ' '.join(values).lower()
        except Exception:
            pass

    for value in values:
        try:
            parsed = urlparse(value)
        except Exception:
            continue
        if parsed.scheme in ('http', 'https') and (parsed.path or '').lower().endswith(IMAGE_EXTENSIONS):
            return {'kind': 'image', 'url': value}

    m = re.search(r'deezer\.com/(?:[a-z]{2}(?:-[a-z]{2})?/)?album/(\d+)', joined, re.I)
    if m:
        return {'kind': 'release', 'source': 'deezer', 'id': m.group(1)}
    if 'music.apple.com' in lower or 'itunes.apple.com' in lower:
        m = re.search(r'/album/(?:[^/?#]+/)?(?:id)?(\d{5,})', joined, re.I) or re.search(r'[?&]id=(\d{5,})', joined, re.I)
        if m:
            return {'kind': 'release', 'source': 'itunes', 'id': m.group(1)}
        raise ValueError('That Apple Music link has no album ID in it. Open the album page and copy its link.')
    m = re.search(rf'musicbrainz\.org/release-group/({MB_UUID})', joined, re.I)
    if m:
        return {'kind': 'release', 'source': 'musicbrainz-group', 'id': m.group(1).lower()}
    m = re.search(rf'musicbrainz\.org/release/({MB_UUID})', joined, re.I)
    if m:
        return {'kind': 'release', 'source': 'musicbrainz', 'id': m.group(1).lower()}
    m = re.search(r'discogs\.com/(?:[a-z]{2}/)?(?:[^/?#]+/)?(release|master)/(\d+)', joined, re.I)
    if m:
        return {'kind': 'release', 'source': 'discogs' if m.group(1).lower() == 'release' else 'discogs-master', 'id': m.group(2)}
    if re.fullmatch(MB_UUID, values[0], re.I):
        return {'kind': 'release', 'source': 'musicbrainz', 'id': values[0].lower()}
    for value in values:
        if urlparse(value).scheme in ('http', 'https'):
            # Unknown page: treat it as an image link and let the download decide.
            return {'kind': 'image', 'url': value}
    raise ValueError('That doesn\'t look like a link. Paste an album page from Deezer, Apple Music, MusicBrainz or Discogs, or an image link.')


def web_release_settings(settings: Dict[str, Any]) -> Dict[str, Any]:
    """Settings for an explicitly chosen release: keep small covers (they're flagged, not dropped)."""
    relaxed = dict(settings)
    relaxed['scan_min_artwork_size'] = 1
    return relaxed


def web_release_cover_candidates(source: str, release_id: str, album: Dict[str, Any], settings: Dict[str, Any], limit: int = 6) -> List[Dict[str, Any]]:
    """Download the covers of one exact release from one source."""
    session = web_json_session()
    relaxed = web_release_settings(settings)
    release_id = str(release_id or '').strip()
    out: List[Dict[str, Any]] = []
    if not release_id:
        raise ValueError('That release has no ID.')

    if source == 'deezer':
        item = web_http_json(session, f'https://api.deezer.com/album/{quote(release_id)}', raise_unreachable=True)
        if not isinstance(item, dict) or item.get('error') or not item.get('id'):
            raise ValueError('Deezer has no album with that link.')
        artist = ((item.get('artist') or {}) if isinstance(item.get('artist'), dict) else {}).get('name') or ''
        title = item.get('title') or ''
        year = str(item.get('release_date') or '')[:4]
        meta = {'source_artist': artist, 'source_title': title, 'source_year': year, 'source_page': item.get('link') or '',
                'label': item.get('label') or '', 'track_count': item.get('nb_tracks') or ''}
        for detail, url in (('XL cover', item.get('cover_xl')), ('Large cover', item.get('cover_big'))):
            if url and len(out) < limit:
                cand = web_download_candidate_image(session, album, 'Deezer', detail, url, title + (f' ({year})' if year else ''),
                                                    f'deezer:{item.get("id")}', meta, relaxed, len(out) + 1)
                if cand:
                    out.append(cand)
                    break  # XL is enough when it downloads; Large is the fallback.
        return out

    if source == 'itunes':
        data = web_http_json(session, f'https://itunes.apple.com/lookup?id={quote(release_id)}&entity=album', raise_unreachable=True)
        results = data.get('results') if isinstance(data, dict) else []
        item = next((row for row in results or [] if row.get('collectionId') and row.get('wrapperType') in ('collection', None)), None)
        if not item:
            raise ValueError('Apple Music has no album with that link.')
        title = item.get('collectionName') or ''
        year = str(item.get('releaseDate') or '')[:4]
        meta = {'source_artist': item.get('artistName') or '', 'source_title': title, 'source_year': year,
                'country': item.get('country') or '', 'track_count': item.get('trackCount') or '',
                'source_page': item.get('collectionViewUrl') or ''}
        for detail, url in web_itunes_artwork_variants(item.get('artworkUrl100') or ''):
            if len(out) >= limit:
                break
            cand = web_download_candidate_image(session, album, 'iTunes', detail, url, title + (f' ({year})' if year else ''),
                                                f'itunes:{item.get("collectionId")}', meta, relaxed, len(out) + 1)
            if cand:
                out.append(cand)
                break  # the first (largest) size that downloads is the one to offer
        return out

    if source in ('musicbrainz', 'musicbrainz-group'):
        if source == 'musicbrainz':
            release = web_mb_fetch_release(session, release_id)
            if not release:
                raise ValueError('MusicBrainz has no release with that link.')
            out = web_mb_release_candidates(session, album, release, 2, relaxed)
            if not out:
                raise ValueError('That MusicBrainz release has no cover art in the Cover Art Archive.')
            return out
        data = web_http_json(session, f'https://musicbrainz.org/ws/2/release?release-group={quote(release_id)}&fmt=json&limit=25', raise_unreachable=True)
        for release in (data or {}).get('releases') or []:
            out = web_mb_release_candidates(session, album, release, 2, relaxed)
            if out:
                return out
        raise ValueError('None of the releases in that MusicBrainz group have cover art.')

    if source in ('discogs', 'discogs-master'):
        dsession = web_discogs_session(settings)
        if dsession is None:
            raise ValueError('Discogs links need a Discogs token. Add one in Settings > Artwork.')
        if source == 'discogs-master':
            master = web_http_json(dsession, f'{DISCOGS_API}/masters/{quote(release_id)}', raise_unreachable=True)
            release_id = str((master or {}).get('main_release') or '')
            if not release_id:
                raise ValueError('Discogs has no master release with that link.')
        info = web_http_json(dsession, f'{DISCOGS_API}/releases/{quote(release_id)}', raise_unreachable=True) or {}
        images = [img for img in (info.get('images') or []) if isinstance(img, dict) and img.get('uri')]
        images.sort(key=lambda img: (img.get('type') != 'primary', -int(img.get('width') or 0) * int(img.get('height') or 0)))
        if not images:
            raise ValueError('That Discogs release has no images.')
        title = info.get('title') or ''
        year = str(info.get('year') or '')[:4]
        artists = ', '.join(a.get('name', '') for a in (info.get('artists') or []) if isinstance(a, dict))
        meta = {'source_artist': artists, 'source_title': title, 'source_year': year, 'country': info.get('country') or '',
                'format': ', '.join(f.get('name', '') for f in (info.get('formats') or []) if isinstance(f, dict)),
                'source_page': f'https://www.discogs.com/release/{release_id}'}
        for image in images:
            if len(out) >= min(limit, 3):
                break
            detail = 'Front cover' if image.get('type') == 'primary' else 'Release image'
            cand = web_download_candidate_image(dsession, album, 'Discogs', detail, image['uri'], title + (f' ({year})' if year else ''),
                                                f'discogs:{release_id}', meta, relaxed, len(out) + 1)
            if cand:
                out.append(cand)
        return out

    raise ValueError(f'Unknown source: {source}')


def web_save_release_candidates(album_key: str, candidates: List[Dict[str, Any]], how: str) -> Tuple[List[int], int]:
    """Save downloaded covers as options, skipping ones the album already has."""
    known = {str(c.get('source_url') or '') for c in web_list_candidates(album_key, include_rejected=False)}
    saved: List[int] = []
    duplicates = 0
    for cand in candidates:
        if str(cand.get('source_url') or '') in known:
            duplicates += 1
            web_cleanup_candidate_file(cand)
            continue
        cand['state_reason'] = how
        saved.append(web_add_candidate(album_key, cand))
        known.add(str(cand.get('source_url') or ''))
    return saved, duplicates


def web_finish_release_import(album_key: str, saved: List[int], duplicates: int, source_label: str, history: Dict[str, Any]) -> Dict[str, Any]:
    if not saved and duplicates:
        raise ValueError(f'That cover from {source_label} is already one of this album\'s options.')
    if not saved:
        raise ValueError(f'{source_label} didn\'t return a usable cover for that release.')
    count = web_active_candidate_count(album_key)
    web_set_album_status(album_key, 'candidate_found', f'{count} artwork option(s) ready.', {'last_manual_import_at': now()})
    web_add_history(album_key, 'web_release_import', {**history, 'candidate_ids': saved})
    return {
        'ok': True,
        'added': len(saved),
        'source': source_label,
        'candidate_id': saved[0],
        'candidate_count': count,
        'candidates': [web_public_candidate(c) for c in web_list_candidates(album_key)],
        'album': web_get_album(album_key),
    }


def web_import_release(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Import the covers of a release chosen in the Choose Release list."""
    album_key = str(payload.get('album_key') or '').strip()
    album = web_get_album(album_key)
    if not album:
        raise ValueError('Album not found')
    source = str(payload.get('source') or '').strip().lower()
    release_id = str(payload.get('id') or '').strip()
    settings = web_get_settings()
    try:
        cands = web_release_cover_candidates(source, release_id, album, settings)
    except SourceUnreachable as exc:
        raise ValueError(f'{RELEASE_SOURCE_LABELS.get(source.split("-")[0], source)} couldn\'t be reached. Check the NAS internet connection.') from exc
    label = RELEASE_SOURCE_LABELS.get(source.split('-')[0], source)
    saved, duplicates = web_save_release_candidates(album_key, cands, f'Chosen release from {label}')
    return web_finish_release_import(album_key, saved, duplicates, label, {'source': source, 'id': release_id})


def web_import_from_link(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Import a cover from any pasted link: an album page or a direct image."""
    album_key = str(payload.get('album_key') or '').strip()
    if not web_get_album(album_key):
        raise ValueError('Album not found')
    target = web_parse_release_link(payload.get('url'))
    if target['kind'] == 'image':
        return web_add_manual_candidate({'album_key': album_key, 'source_url': target['url']})
    return web_import_release({'album_key': album_key, 'source': target['source'], 'id': target['id']})


def web_release_row(source: str, rid: Any, title: Any, artist: Any, year: Any, album: Dict[str, Any], **extra: Any) -> Dict[str, Any]:
    row = {
        'source': source,
        'source_label': RELEASE_SOURCE_LABELS.get(source, source),
        'id': str(rid or ''),
        'title': str(title or ''),
        'artist': str(artist or ''),
        'year': str(year or '')[:4],
        'country': str(extra.get('country') or ''),
        'format': str(extra.get('format') or ''),
        'label': str(extra.get('label') or ''),
        'tracks': extra.get('tracks') or '',
        'thumb': str(extra.get('thumb') or ''),
        'page': str(extra.get('page') or ''),
    }
    row['match'] = bool(web_release_matches(row['artist'], row['title'], row['year'], album))
    return row


def web_search_releases_from(source: str, artist: str, title: str, album: Dict[str, Any], settings: Dict[str, Any]) -> List[Dict[str, Any]]:
    term = quote_plus(' '.join(x for x in (artist, title) if x).strip())
    session = web_json_session()
    rows: List[Dict[str, Any]] = []
    if source == 'deezer':
        data = web_http_json(session, f'https://api.deezer.com/search/album?q={term}&limit=15', raise_unreachable=True)
        for item in (data or {}).get('data') or []:
            artist_name = ((item.get('artist') or {}) if isinstance(item.get('artist'), dict) else {}).get('name')
            rows.append(web_release_row('deezer', item.get('id'), item.get('title'), artist_name, item.get('release_date'), album,
                                        tracks=item.get('nb_tracks'), thumb=item.get('cover_medium'), page=item.get('link'),
                                        format=str(item.get('record_type') or '').title()))
    elif source == 'itunes':
        data = web_http_json(session, f'https://itunes.apple.com/search?term={term}&media=music&entity=album&limit=15', raise_unreachable=True)
        for item in (data or {}).get('results') or []:
            if item.get('wrapperType') not in ('collection', None):
                continue
            rows.append(web_release_row('itunes', item.get('collectionId'), item.get('collectionName'), item.get('artistName'),
                                        item.get('releaseDate'), album, country=item.get('country'), tracks=item.get('trackCount'),
                                        thumb=item.get('artworkUrl100'), page=item.get('collectionViewUrl')))
    elif source == 'musicbrainz':
        for release in web_mb_search_releases(session, artist, title, year=album.get('year') or '', limit=15):
            media = release.get('media') or []
            fmt = ', '.join(sorted({str(m.get('format') or '') for m in media if isinstance(m, dict) and m.get('format')}))
            label = ', '.join(str((li.get('label') or {}).get('name') or '') for li in (release.get('label-info') or [])[:2] if isinstance(li, dict))
            rows.append(web_release_row('musicbrainz', release.get('id'), release.get('title'), web_mb_artist_name(release),
                                        release.get('date'), album, country=release.get('country'), format=fmt, label=label,
                                        tracks=release.get('track-count') or '',
                                        thumb=f'https://coverartarchive.org/release/{release.get("id")}/front-250',
                                        page=f'https://musicbrainz.org/release/{release.get("id")}'))
    elif source == 'discogs':
        dsession = web_discogs_session(settings)
        if dsession is None:
            return []
        query = f'type=release&per_page=15&release_title={quote_plus(title)}' + (f'&artist={quote_plus(artist)}' if artist else '')
        data = web_http_json(dsession, f'{DISCOGS_API}/database/search?{query}', raise_unreachable=True)
        for item in (data or {}).get('results') or []:
            item_artist, item_title = web_discogs_split_title(item.get('title'))
            rows.append(web_release_row('discogs', item.get('id'), item_title, item_artist, item.get('year'), album,
                                        country=item.get('country'), format=', '.join(str(x) for x in (item.get('format') or [])[:3]),
                                        label=', '.join(str(x) for x in (item.get('label') or [])[:2]), thumb=item.get('thumb'),
                                        page=f'https://www.discogs.com/release/{item.get("id")}'))
    return rows


def web_search_releases(payload: Dict[str, Any]) -> Dict[str, Any]:
    """List releases from every enabled source for the user to choose from (no images downloaded)."""
    album_key = str(payload.get('album_key') or '').strip()
    album = web_get_album(album_key)
    if not album:
        raise ValueError('Album not found')
    artist = str(payload.get('artist') or album.get('search_artist') or album.get('artist') or '').strip()
    title = clean_album_name(str(payload.get('album') or album.get('search_album') or album.get('album') or '').strip())
    if not title:
        raise ValueError('Enter an album title to search for.')
    settings = web_get_settings()
    # Choose Release lists releases; only these sources have release pages to pick from.
    sources = [s for s in web_provider_order(settings)
               if s in RELEASE_SOURCE_LABELS and web_provider_ready(s, settings)]
    rows: List[Dict[str, Any]] = []
    unreachable: List[str] = []
    with ThreadPoolExecutor(max_workers=max(1, len(sources))) as pool:
        futures = {pool.submit(web_search_releases_from, s, artist, title, album, settings): s for s in sources}
        for future, source in futures.items():
            try:
                rows.extend(future.result())
            except Exception:
                unreachable.append(RELEASE_SOURCE_LABELS[source])
    order = {s: i for i, s in enumerate(sources)}
    seen = set()
    unique = []
    for row in rows:
        key = (row['source'], row['id'])
        if row['id'] and key not in seen:
            seen.add(key)
            unique.append(row)
    unique.sort(key=lambda r: (not r['match'], order.get(r['source'], 9)))
    return {'ok': True, 'artist': artist, 'album': title, 'releases': unique[:60], 'unreachable_sources': unreachable}


WEB_SOURCE_LABELS = {'iTunes': 'Apple/iTunes'}


def web_album_finished(album_key: str) -> bool:
    with db_connect() as conn:
        row = conn.execute('SELECT status FROM albums WHERE album_key=?', (album_key,)).fetchone()
    return bool(row and str(row['status'] or '') in DONE_STATUSES)


def web_search_artwork_for_album(album_key: str, max_candidates: Any = None, job_id: str = '', more: bool = False) -> Dict[str, Any]:
    album = web_get_album(album_key)
    if not album:
        raise ValueError('Album not found')
    settings = web_get_settings()
    per_search = web_int(max_candidates or settings.get('max_candidates_per_album'), 5, 1, 25)
    existing = web_list_candidates(album_key, include_rejected=False)
    # "Find More" looks for another batch on top of the options already saved.
    target_total = min(25, len(existing) + per_search) if more else per_search
    if len(existing) >= target_total:
        web_set_album_status(album_key, 'candidate_found', f'{len(existing)} artwork option(s) ready.')
        return {'ok': True, 'candidate_count': len(existing), 'candidates': [web_public_candidate(c) for c in existing]}
    web_set_album_status(album_key, 'searching', 'Searching artwork providers.')
    update_job(job_id, label=f"Searching {album.get('artist')} — {album.get('album')}", candidate_count=len(existing))

    available = {
        'deezer': ('Deezer', web_deezer_candidates),
        'itunes': ('iTunes', web_itunes_candidates),
        'musicbrainz': ('MusicBrainz', web_musicbrainz_candidates),
        'discogs': ('Discogs', web_discogs_candidates),
        'bandcamp': ('Bandcamp', web_bandcamp_candidates),
        'fanart': ('fanart.tv', web_fanart_candidates),
        'lastfm': ('Last.fm', web_lastfm_candidates),
    }
    # Sources run, and their covers are saved, in the order chosen in Settings.
    providers = [available[key] for key in web_provider_order(settings)
                 if web_provider_ready(key, settings)]
    if not providers:
        web_set_album_status(album_key, 'no_candidate', 'No artwork providers are enabled.')
        return {'ok': True, 'candidate_count': len(existing), 'candidates': [web_public_candidate(c) for c in existing], 'message': 'No artwork providers are enabled.'}

    provider_limit = max(1, target_total - len(existing))
    # Skip covers this album already has or you rejected, so sources dig
    # further into their results instead of offering the same images again.
    provider_settings = dict(settings)
    provider_settings['_skip_urls'] = {str(c.get('source_url') or '') for c in web_list_candidates(album_key, include_rejected=True)} - {''}
    fetched: List[Dict[str, Any]] = []
    unreachable: List[str] = []
    failed: List[str] = []
    max_workers = max(1, min(len(providers), int(settings.get('parallel_provider_workers') or 2)))
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = {
            executor.submit(provider, album, provider_limit, provider_settings): name
            for name, provider in providers
        }
        for future, name in list(futures.items()):
            try:
                items = future.result()
            except SourceUnreachable as exc:
                unreachable.append(WEB_SOURCE_LABELS.get(name, name))
                update_job(job_id, last_provider_error=f'{name}: {exc}')
                items = []
            except Exception as exc:
                failed.append(f'{WEB_SOURCE_LABELS.get(name, name)}: {exc}')
                update_job(job_id, last_provider_error=f'{name}: {exc}')
                items = []
            fetched.extend(items or [])
            update_job(job_id, candidate_count=len(existing) + len(fetched), last_provider=name)

    if web_album_finished(album_key):
        # Approved (or marked good/skipped) while this search was running:
        # don't add options or move it back to Review.
        for cand in fetched:
            web_cleanup_candidate_file(cand)
        update_job(job_id, candidate_count=0, finished_during_search=True)
        return {'ok': True, 'candidate_count': 0, 'saved_candidate_ids': [], 'finished_during_search': True,
                'unreachable_sources': unreachable, 'failed_sources': failed, 'candidates': []}

    known_urls = {str(c.get('source_url') or '') for c in web_list_candidates(album_key, include_rejected=True)}
    saved_ids = []
    for cand in sorted(fetched, key=lambda item: int(item.get('score') or 0), reverse=True):
        if web_active_candidate_count(album_key) >= target_total:
            web_cleanup_candidate_file(cand)
            continue
        source_url = str(cand.get('source_url') or '')
        if source_url and source_url in known_urls:
            web_cleanup_candidate_file(cand)
            continue
        try:
            cid = web_add_candidate(album_key, cand)
            saved_ids.append(cid)
            if source_url:
                known_urls.add(source_url)
        except Exception:
            web_cleanup_candidate_file(cand)

    candidates = web_list_candidates(album_key, include_rejected=False)
    if web_album_finished(album_key):
        update_job(job_id, candidate_count=len(candidates), finished_during_search=True)
        return {'ok': True, 'candidate_count': len(candidates), 'saved_candidate_ids': saved_ids, 'finished_during_search': True,
                'unreachable_sources': unreachable, 'failed_sources': failed, 'candidates': [web_public_candidate(c) for c in candidates]}
    search_notes = {
        'last_search_at': now(),
        'last_search_saved': len(saved_ids),
        # Always overwritten, so a later successful search clears old warnings.
        'last_search_unreachable': unreachable,
        'last_search_failed': failed,
        'last_search_all_failed': bool(providers) and len(unreachable) + len(failed) >= len(providers),
        'last_search_more': bool(more),
    }
    if candidates:
        reason = f'{len(candidates)} artwork option(s) ready.'
        web_set_album_status(album_key, 'candidate_found', reason, search_notes)
    elif search_notes['last_search_all_failed']:
        reason = 'No artwork sources could be reached. Check the NAS internet connection, then search again.'
        web_set_album_status(album_key, 'no_candidate', reason, search_notes)
    else:
        reason = 'No suitable artwork found. Try Google Images or lower the minimum artwork size.'
        web_set_album_status(album_key, 'no_candidate', reason, search_notes)
    web_add_history(album_key, 'web_artwork_search', {'saved_candidate_ids': saved_ids, 'candidate_count': len(candidates)})
    update_job(job_id, candidate_count=len(candidates), saved_candidate_ids=saved_ids, unreachable_sources=unreachable)
    return {'ok': True, 'candidate_count': len(candidates), 'saved_candidate_ids': saved_ids, 'unreachable_sources': unreachable,
            'failed_sources': failed, 'candidates': [web_public_candidate(c) for c in candidates]}


def start_web_artwork_search(payload: Dict[str, Any]) -> Dict[str, Any]:
    album_key = str(payload.get('album_key') or '').strip()
    album = web_get_album(album_key)
    if not album:
        raise ValueError('Album not found')
    job_id, started_mono, _album_folder = begin_job('artwork-search', {
        'album_folder': album.get('album_path') or '',
        'album_key': album_key,
        'artist': album.get('artist') or '',
        'album': album.get('album') or '',
    })

    def worker() -> None:
        try:
            result = web_search_artwork_for_album(album_key, max_candidates=payload.get('max_candidates'), job_id=job_id,
                                                  more=web_bool(payload.get('more'), False))
            finish_job(job_id, started_mono, True, result=result)
        except Exception as exc:
            try:
                web_set_album_status(album_key, 'needs_review', f'Artwork search failed: {exc}')
            except Exception:
                pass
            finish_job(job_id, started_mono, False, error=str(exc))

    threading.Thread(target=worker, name=f'ArtworkManagerSearch-{job_id}', daemon=True).start()
    return {'ok': True, 'job_id': job_id, 'message': 'Artwork search started on the NAS.'}


def web_approve_candidate(album_key: str, candidate_id: Any, job_id: str = '') -> Dict[str, Any]:
    album = web_get_album(album_key)
    candidate = web_get_candidate(candidate_id)
    if not album:
        raise ValueError('Album not found')
    if not candidate or str(candidate.get('album_key') or '') != str(album_key):
        raise ValueError('Candidate not found for this album')
    if int(candidate.get('rejected') or 0):
        raise ValueError('Candidate has already been rejected')
    image_bytes, _mime = web_candidate_artwork(candidate_id)
    settings = web_get_settings()
    folder = safe_path(album.get('album_path') or '')
    target = int(settings.get('preferred_artwork_size') or settings.get('scan_min_artwork_size') or 1000)
    max_embed = int(settings.get('max_embedded_artwork_size') or target or 0)
    if settings.get('dry_run_embeds'):
        return web_dry_run_embed(album, candidate, image_bytes, folder, settings, max_embed, job_id)
    update_job(job_id, label=f"Embedding {album.get('artist')} — {album.get('album')}")
    result = embed_album_job({
        'album_folder': str(folder),
        'album_key': album_key,
        'image_b64': base64.b64encode(image_bytes).decode('ascii'),
        'backup': bool(settings.get('backup_before_embed')),
        'save_folder_cover': bool(settings.get('save_approved_artwork_to_album_folder')),
        'embed': True,
        'max_artwork_size': max_embed or None,
        'make_square': True,
    })
    failed = result.get('failed') or []
    total = int(result.get('total') or 0)
    updated = int(result.get('updated') or 0)
    if total <= 0:
        raise ValueError('No supported audio files found in this album folder')
    deep_result = deep_check(folder, target, problem_files=False, tolerance=target_tolerance(settings.get('target_size_match_mode')))
    deep = deep_result.get('deep_file_check') or {}
    ok = bool(updated and not failed and not deep.get('requires_action'))
    if ok:
        status = 'approved'
        reason = f'Embedded {updated}/{total} tracks.'
    elif failed:
        status = 'incompatible_artwork'
        reason = f'Updated {updated}/{total} tracks; {len(failed)} file(s) failed.'
    else:
        status, reason = web_status_from_deep_check(deep)
        reason = reason or deep_check_summary(deep) or 'Artwork embedded, but a follow-up check still found an issue.'
    notes_update = {
        'status_reason': reason,
        'deep_file_check': deep,
        'last_approval': {
            'candidate_id': int(candidate_id),
            'source': candidate.get('source') or '',
            'release_title': candidate.get('release_title') or '',
            'score': int(candidate.get('score') or 0),
            'width': candidate.get('width'),
            'height': candidate.get('height'),
            'updated': updated,
            'total': total,
            'approved_at': now(),
        },
    }
    with db_connect() as conn:
        row = conn.execute('SELECT notes FROM albums WHERE album_key=?', (album_key,)).fetchone()
        notes = web_decode_notes(row['notes']) if row else {}
        notes.update(notes_update)
        conn.execute(
            'UPDATE albums SET status=?, width=?, height=?, notes=?, last_scanned=? WHERE album_key=?',
            (
                status,
                result.get('image_width') or candidate.get('width'),
                result.get('image_height') or candidate.get('height'),
                json.dumps(notes),
                now(),
                album_key,
            ),
        )
    web_mark_candidate(candidate_id, approved=True, rejected=False, state_reason='Approved and embedded')
    web_mark_album_candidates(album_key, rejected=True, except_candidate_id=candidate_id, state_reason='Superseded by approved artwork')
    web_add_history(album_key, 'web_approve_embed', {'candidate_id': int(candidate_id), 'result': result, 'deep_file_check': deep})
    return {
        'ok': ok,
        'status': status,
        'reason': reason,
        'result': result,
        'deep_file_check': deep,
        'album': web_get_album(album_key),
    }


def web_dry_run_embed(album: Dict[str, Any], candidate: Dict[str, Any], image_bytes: bytes, folder: Path,
                      settings: Dict[str, Any], max_embed: int, job_id: str = '') -> Dict[str, Any]:
    """Work out what Approve & Embed would do, without changing any file or the album's status."""
    update_job(job_id, label=f"Dry run: {album.get('artist')} — {album.get('album')}")
    if not folder.is_dir():
        raise ValueError('Album folder does not exist inside the container')
    files = list(iter_music_files(folder))
    if not files:
        raise ValueError('No supported audio files found in this album folder')
    prepared, _mime = prepare_jpeg_bytes_from_bytes(image_bytes, max_size=max_embed or None, make_square=True)
    width, height = image_dimensions_from_bytes(prepared) or (None, None)
    parts = [f'Dry run, nothing changed. Would embed a {width}×{height} JPEG into {len(files)} track' + ('' if len(files) == 1 else 's')]
    parts.append('after backing them up' if settings.get('backup_before_embed') else 'without a backup')
    reason = ', '.join(parts) + '.'
    if settings.get('save_approved_artwork_to_album_folder'):
        reason += ' Would also save cover.jpg in the album folder.'
    result = {'dry_run': True, 'updated': len(files), 'total': len(files), 'image_width': width, 'image_height': height,
              'failed': [], 'backups': []}
    web_add_history(album.get('album_key') or '', 'web_approve_embed', {'candidate_id': int(candidate.get('id') or candidate.get('candidate_id') or 0), 'result': result})
    return {'ok': True, 'dry_run': True, 'status': album.get('status') or '', 'reason': reason, 'result': result,
            'album': web_get_album(album.get('album_key') or '')}


def web_convert_current_artwork(album_key: str, job_id: str = '') -> Dict[str, Any]:
    album = web_get_album(album_key)
    if not album:
        raise ValueError('Album not found')
    image_bytes, _mime = web_current_artwork(album_key)
    settings = web_get_settings()
    folder = safe_path(album.get('album_path') or '')
    target = int(settings.get('preferred_artwork_size') or settings.get('scan_min_artwork_size') or 1000)
    max_embed = int(settings.get('max_embedded_artwork_size') or target or 0)
    update_job(job_id, label=f"Converting {album.get('artist')} — {album.get('album')}")
    result = embed_album_job({
        'album_folder': str(folder),
        'album_key': album_key,
        'keep_each_files_own_cover': True,
        'image_b64': base64.b64encode(image_bytes).decode('ascii'),
        'backup': bool(settings.get('backup_before_embed')),
        'save_folder_cover': bool(settings.get('save_approved_artwork_to_album_folder')),
        'embed': True,
        'max_artwork_size': max_embed or None,
        'make_square': True,
    })
    failed = result.get('failed') or []
    total = int(result.get('total') or 0)
    updated = int(result.get('updated') or 0)
    if total <= 0:
        raise ValueError('No supported audio files found in this album folder')
    deep_result = deep_check(folder, target, problem_files=False, tolerance=target_tolerance(settings.get('target_size_match_mode')))
    deep = deep_result.get('deep_file_check') or {}
    ok = bool(updated and not failed and not deep.get('requires_action'))
    if ok:
        status = 'already_good'
        reason = f'Converted current artwork for {updated}/{total} tracks.'
    elif failed:
        status = 'incompatible_artwork'
        reason = f'Converted {updated}/{total} tracks; {len(failed)} file(s) failed.'
    else:
        status, reason = web_status_from_deep_check(deep)
        reason = reason or deep_check_summary(deep) or 'Current artwork was converted, but a follow-up check still found an issue.'
    notes_update = {
        'status_reason': reason,
        'deep_file_check': deep,
        'last_convert_current': {
            'updated': updated,
            'total': total,
            'converted_at': now(),
            'target': target,
            'image_width': result.get('image_width'),
            'image_height': result.get('image_height'),
        },
    }
    with db_connect() as conn:
        row = conn.execute('SELECT notes FROM albums WHERE album_key=?', (album_key,)).fetchone()
        notes = web_decode_notes(row['notes']) if row else {}
        notes.update(notes_update)
        conn.execute(
            'UPDATE albums SET status=?, width=?, height=?, notes=?, last_scanned=? WHERE album_key=?',
            (
                status,
                result.get('image_width') or album.get('width'),
                result.get('image_height') or album.get('height'),
                json.dumps(notes),
                now(),
                album_key,
            ),
        )
    web_add_history(album_key, 'web_convert_current', {'result': result, 'deep_file_check': deep})
    return {
        'ok': ok,
        'status': status,
        'reason': reason,
        'result': result,
        'deep_file_check': deep,
        'album': web_get_album(album_key),
    }


DISC_SUFFIX_RE = re.compile(r'[\(\[][^\)\]]*[\)\]]|\b(?:cd|disc|disk)\s*\d+\b', re.IGNORECASE)


def web_album_tag_groups(album_folder: Path) -> List[Tuple[str, int]]:
    """How the tracks about to be written are tagged, as (album name, track count), biggest first."""
    counts: Dict[str, int] = {}
    shown: Dict[str, str] = {}
    for path in iter_music_files(album_folder):
        names = read_track_metadata(path).get('album') or []
        raw = str(names[0]).strip() if names else ''
        key = normalize_for_match(DISC_SUFFIX_RE.sub(' ', raw))
        if not key:
            continue
        counts[key] = counts.get(key, 0) + 1
        shown.setdefault(key, raw)
    return sorted(((shown[k], n) for k, n in counts.items()), key=lambda item: -item[1])


class MixedAlbumsError(ValueError):
    pass


def web_check_single_album(album: Dict[str, Any], payload: Dict[str, Any] | None = None) -> None:
    """Refuse to write one cover into tracks tagged as two or more different albums.

    The folder rules already keep albums apart; this catches a folder that
    still mixes albums (copied in together, or an odd layout). Disc and
    edition suffixes like "(Disc 2)" or "[Deluxe]" are ignored. The user can
    override it for a folder they know is one album.
    """
    if web_bool((payload or {}).get('allow_mixed_albums'), False):
        return
    folder = safe_path(album.get('album_path') or '')
    if not folder.is_dir():
        return
    groups = web_album_tag_groups(folder)
    if len(groups) >= 2 and groups[1][1] >= 2:
        names = ', '.join(f'"{name}" ({count} tracks)' for name, count in groups[:4])
        more = f' and {len(groups) - 4} more' if len(groups) > 4 else ''
        raise MixedAlbumsError(
            f'Stopped: the tracks in this folder are tagged as {len(groups)} different albums: {names}{more}. '
            'One cover would be written into all of them, so nothing was changed. '
            'If this really is one album, you can embed anyway.'
        )


def start_web_convert_current(payload: Dict[str, Any]) -> Dict[str, Any]:
    album_key = str(payload.get('album_key') or '').strip()
    album = web_get_album(album_key)
    if not album:
        raise ValueError('Album not found')
    web_check_single_album(album, payload)
    job_id, started_mono, _album_folder = begin_job('convert-current', {
        'album_folder': album.get('album_path') or '',
        'album_key': album_key,
        'artist': album.get('artist') or '',
        'album': album.get('album') or '',
    })

    def worker() -> None:
        try:
            result = web_convert_current_artwork(album_key, job_id=job_id)
            finish_job(job_id, started_mono, True, result=result)
        except Exception as exc:
            finish_job(job_id, started_mono, False, error=str(exc))

    threading.Thread(target=worker, name=f'ArtworkManagerConvertCurrent-{job_id}', daemon=True).start()
    return {'ok': True, 'job_id': job_id, 'message': 'Convert current artwork started on the NAS.'}


def start_web_approve(payload: Dict[str, Any]) -> Dict[str, Any]:
    album_key = str(payload.get('album_key') or '').strip()
    candidate_id = payload.get('candidate_id')
    album = web_get_album(album_key)
    if not album:
        raise ValueError('Album not found')
    web_check_single_album(album, payload)
    job_id, started_mono, _album_folder = begin_job('approve-embed', {
        'album_folder': album.get('album_path') or '',
        'album_key': album_key,
        'artist': album.get('artist') or '',
        'album': album.get('album') or '',
    })

    def worker() -> None:
        try:
            result = web_approve_candidate(album_key, candidate_id, job_id=job_id)
            finish_job(job_id, started_mono, True, result=result)
        except Exception as exc:
            finish_job(job_id, started_mono, False, error=str(exc))

    threading.Thread(target=worker, name=f'ArtworkManagerApprove-{job_id}', daemon=True).start()
    return {'ok': True, 'job_id': job_id, 'message': 'Approve and embed started on the NAS.'}


def web_reject_candidate(payload: Dict[str, Any]) -> Dict[str, Any]:
    album_key = str(payload.get('album_key') or '').strip()
    candidate_id = payload.get('candidate_id')
    candidate = web_get_candidate(candidate_id)
    if not candidate or str(candidate.get('album_key') or '') != album_key:
        raise ValueError('Candidate not found for this album')
    web_mark_candidate(candidate_id, approved=False, rejected=True, state_reason='Rejected in web app')
    remaining = web_active_candidate_count(album_key)
    if remaining:
        web_set_album_status(album_key, 'candidate_found', f'{remaining} artwork option(s) ready.')
    else:
        web_set_album_status(album_key, 'no_candidate', 'No saved artwork options left.')
    web_add_history(album_key, 'web_reject_candidate', {'candidate_id': int(candidate_id), 'remaining_candidates': remaining})
    return {'ok': True, 'remaining_candidates': remaining, 'candidates': [web_public_candidate(c) for c in web_list_candidates(album_key)]}


def web_reject_all_candidates(payload: Dict[str, Any]) -> Dict[str, Any]:
    album_key = str(payload.get('album_key') or '').strip()
    if not album_key:
        raise ValueError('Missing album key')
    album = web_get_album(album_key)
    if not album:
        raise ValueError('Album not found')
    web_block_if_busy('rejecting saved artwork options')
    stamp = now()
    reason = 'Rejected in web app'
    with db_connect() as conn:
        row = conn.execute(
            'SELECT COUNT(*) AS n FROM candidates WHERE album_key=? AND approved=0 AND rejected=0',
            (album_key,),
        ).fetchone()
        rejected = int(row['n'] if row else 0)
        if rejected:
            conn.execute(
                '''
                UPDATE candidates
                SET approved=0, rejected=1, candidate_state='rejected', state_reason=?, state_updated_at=?
                WHERE album_key=? AND approved=0 AND rejected=0
                ''',
                (reason, stamp, album_key),
            )
    recheck: Dict[str, Any] = {}
    if rejected or str(album.get('stored_status') or '') == 'candidate_found':
        recheck = web_recheck_album(album_key)
    web_add_history(album_key, 'web_reject_all_candidates', {'rejected': rejected})
    return {
        'ok': True,
        'rejected': rejected,
        'album': web_get_album(album_key),
        'counts': web_queue_counts(),
        'candidates': [web_public_candidate(c) for c in web_list_candidates(album_key)],
        'recheck': recheck.get('result') if isinstance(recheck, dict) else {},
    }


def web_album_simple_action(album_key: str, status: str, reason: str, action: str) -> Dict[str, Any]:
    album = web_get_album(album_key)
    if not album:
        raise ValueError('Album not found')
    updates: Dict[str, Any] = {}
    if action in {'web_mark_good', 'web_batch_mark_good'}:
        settings = web_get_settings()
        updates[MANUAL_STATUS_OVERRIDE_KEY] = {
            'status': status,
            'target_size': web_effective_artwork_target(settings),
            # The cover you looked at; if it changes, the album is checked again.
            'width': album.get('width'),
            'height': album.get('height'),
            'created_at': now(),
        }
        reason = reason.rstrip('.')
    web_set_album_status(album_key, status, reason, updates)
    web_add_history(album_key, action, {'status': status, 'reason': reason})
    return {'ok': True, 'album': web_get_album(album_key)}


def web_delete_album_candidates(album_key: str, include_rejected: bool) -> int:
    """Remove an album's saved options and their downloaded files."""
    cands = web_list_candidates(album_key, include_rejected=include_rejected)
    for cand in cands:
        web_cleanup_candidate_file(cand)
    with db_connect() as conn:
        if include_rejected:
            conn.execute('DELETE FROM candidates WHERE album_key=?', (album_key,))
        else:
            conn.execute('DELETE FROM candidates WHERE album_key=? AND COALESCE(rejected, 0)=0', (album_key,))
    return len(cands)


def web_ignore_album(album_key: str) -> Dict[str, Any]:
    """Take an album out of the workflow for good (compilations, audiobooks...)."""
    album = web_get_album(album_key)
    if not album:
        raise ValueError('Album not found')
    removed = web_delete_album_candidates(album_key, include_rejected=False)
    web_set_album_status(album_key, 'ignored', 'Ignored by you. Rework the album to bring it back.', {'ignored_at': now()})
    web_add_history(album_key, 'web_ignore_album', {'removed_options': removed})
    return {'ok': True, 'removed_options': removed, 'album': web_get_album(album_key)}


def web_rework_album(album_key: str) -> Dict[str, Any]:
    """Send an album back to Needs Work for a new cover. Music files aren't touched."""
    album = web_get_album(album_key)
    if not album:
        raise ValueError('Album not found')
    # Rejected covers are cleared too, so a fresh search can offer them again.
    removed = web_delete_album_candidates(album_key, include_rejected=True)
    with db_connect() as conn:
        row = conn.execute('SELECT notes FROM albums WHERE album_key=?', (album_key,)).fetchone()
        notes = web_decode_notes(row['notes'] if row else '')
        notes.pop(MANUAL_STATUS_OVERRIDE_KEY, None)
        notes.pop('ignored_at', None)
        conn.execute('UPDATE albums SET notes=? WHERE album_key=?', (json.dumps(notes), album_key))
    web_set_album_status(album_key, 'rework', 'Sent back to find a new cover.', {'reworked_at': now()})
    web_add_history(album_key, 'web_rework_album', {'removed_options': removed, 'previous_status': album.get('status')})
    return {'ok': True, 'removed_options': removed, 'album': web_get_album(album_key)}


def web_batch_album_action(payload: Dict[str, Any], action, kind: str = '') -> Dict[str, Any]:
    album_keys = web_payload_album_keys(payload)
    web_block_if_busy('batch album action')
    if kind:
        albums, _missing = web_albums_for_keys(album_keys)
        album_keys = [a['album_key'] for a in web_batch_filter(kind, albums)[0]]
    updated = 0
    failed: List[Dict[str, str]] = []
    for album_key in album_keys:
        try:
            action(album_key)
            updated += 1
        except Exception as exc:
            failed.append({'album_key': album_key, 'error': str(exc)})
    return {'ok': not failed, 'total': len(album_keys), 'updated': updated, 'failed': failed, 'counts': web_queue_counts()}


def web_payload_album_keys(payload: Dict[str, Any], max_items: int = 50000) -> List[str]:
    raw = payload.get('album_keys') or payload.get('albums') or []
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        raise ValueError('Expected album_keys to be a list')
    keys: List[str] = []
    seen = set()
    for value in raw:
        key = str(value or '').strip()
        if not key or key in seen:
            continue
        seen.add(key)
        keys.append(key)
        if len(keys) >= max_items:
            break
    if not keys:
        raise ValueError('Select at least one album')
    return keys


def web_albums_for_keys(album_keys: List[str]) -> Tuple[List[Dict[str, Any]], List[str]]:
    albums: List[Dict[str, Any]] = []
    missing: List[str] = []
    for album_key in album_keys:
        album = web_get_album(album_key)
        if album:
            albums.append(album)
        else:
            missing.append(album_key)
    if not albums:
        raise ValueError('No selected albums were found in the database')
    return albums, missing


def web_batch_label(prefix: str, album: Dict[str, Any], index: int, total: int) -> str:
    artist = str(album.get('artist') or '').strip()
    title = str(album.get('album') or '').strip()
    name = f'{artist} — {title}'.strip(' —') or 'album'
    return f'{prefix} {index}/{total}: {name}'


CONVERTIBLE_STATUSES = ('incompatible_artwork', 'not_square_artwork', 'oversized_artwork')


def web_batch_applies(action: str, album: Dict[str, Any]) -> bool:
    """Which ticked albums a batch action is for (matches the counts in the Actions menu)."""
    bucket = str(album.get('bucket') or '')
    status = str(album.get('status') or '')
    if action in ('search', 'mark_good', 'skip'):
        return bucket != 'Done'
    if action == 'convert':
        return status in CONVERTIBLE_STATUSES
    if action == 'rework':
        return bucket == 'Done'
    if action == 'ignore':
        return status != 'ignored'
    return True


def web_batch_filter(action: str, albums: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], int]:
    kept = [a for a in albums if web_batch_applies(action, a)]
    if not kept:
        raise ValueError('None of the selected albums need that action.')
    return kept, len(albums) - len(kept)


def start_web_batch_artwork_search(payload: Dict[str, Any]) -> Dict[str, Any]:
    album_keys = web_payload_album_keys(payload)
    albums, missing = web_albums_for_keys(album_keys)
    albums, not_applicable = web_batch_filter('search', albums)
    web_block_if_busy('batch artwork search')
    total = len(albums)
    first = albums[0]
    job_id, started_mono, _album_folder = begin_job('batch-artwork-search', {
        'album_folder': first.get('album_path') or '',
        'lock_folders': [a.get('album_path') or '' for a in albums],
        'album_key': first.get('album_key') or '',
        'artist': 'Selected albums',
        'album': f'{total} artwork searches',
    })
    max_candidates = payload.get('max_candidates')

    def worker() -> None:
        checked = 0
        changed = 0
        saved_total = 0
        failed: List[Dict[str, str]] = []
        try:
            for index, album in enumerate(albums, 1):
                if job_stop_requested(job_id):
                    break
                update_job(job_id, label=web_batch_label('Searching', album, index, total), checked=checked, total=total)
                try:
                    result = web_search_artwork_for_album(str(album.get('album_key') or ''), max_candidates=max_candidates, job_id=job_id)
                    candidates = int(result.get('candidate_count') or 0)
                    saved_ids = result.get('saved_candidate_ids') or []
                    saved_total += len(saved_ids)
                    if candidates:
                        changed += 1
                except Exception as exc:
                    failed.append({'album_key': str(album.get('album_key') or ''), 'error': str(exc)})
                checked += 1
                update_job(job_id, checked=checked, total=total, changed=changed, failed=failed)
            finish_job(job_id, started_mono, not failed, result={
                'total': total,
                'checked': checked,
                'changed': changed,
                'failed': failed,
                'stopped': checked < total,
                'candidate_count': saved_total,
                'missing_album_keys': missing,
            })
        except Exception as exc:
            finish_job(job_id, started_mono, False, error=str(exc), result={
                'total': total,
                'checked': checked,
                'changed': changed,
                'failed': failed,
                'missing_album_keys': missing,
            })

    threading.Thread(target=worker, name=f'ArtworkManagerBatchSearch-{job_id}', daemon=True).start()
    return {'ok': True, 'job_id': job_id, 'total': total, 'skipped': not_applicable, 'missing_album_keys': missing, 'message': f'Artwork search started for {total} selected album(s).'}


def start_web_batch_convert_current(payload: Dict[str, Any]) -> Dict[str, Any]:
    album_keys = web_payload_album_keys(payload)
    albums, missing = web_albums_for_keys(album_keys)
    albums, not_applicable = web_batch_filter('convert', albums)
    web_block_if_busy('batch convert current artwork')
    total = len(albums)
    first = albums[0]
    job_id, started_mono, _album_folder = begin_job('batch-convert-current', {
        'album_folder': first.get('album_path') or '',
        'lock_folders': [a.get('album_path') or '' for a in albums],
        'album_key': first.get('album_key') or '',
        'artist': 'Selected albums',
        'album': f'{total} current cover conversions',
    })

    def worker() -> None:
        checked = 0
        changed = 0
        failed: List[Dict[str, str]] = []
        try:
            for index, album in enumerate(albums, 1):
                if job_stop_requested(job_id):
                    break
                update_job(job_id, label=web_batch_label('Converting', album, index, total), checked=checked, total=total)
                try:
                    web_check_single_album(album)  # mixed folders are skipped and listed as failed
                    result = web_convert_current_artwork(str(album.get('album_key') or ''), job_id=job_id)
                    if result.get('ok') or result.get('status'):
                        changed += 1
                except Exception as exc:
                    failed.append({'album_key': str(album.get('album_key') or ''), 'error': str(exc)})
                checked += 1
                update_job(job_id, checked=checked, total=total, changed=changed, failed=failed)
            finish_job(job_id, started_mono, not failed, result={
                'total': total,
                'checked': checked,
                'changed': changed,
                'failed': failed,
                'stopped': checked < total,
                'missing_album_keys': missing,
            })
        except Exception as exc:
            finish_job(job_id, started_mono, False, error=str(exc), result={
                'total': total,
                'checked': checked,
                'changed': changed,
                'failed': failed,
                'missing_album_keys': missing,
            })

    threading.Thread(target=worker, name=f'ArtworkManagerBatchConvert-{job_id}', daemon=True).start()
    return {'ok': True, 'job_id': job_id, 'total': total, 'missing_album_keys': missing, 'skipped': not_applicable, 'message': f'Convert current artwork started for {total} selected album(s).'}


def web_batch_album_simple_action(payload: Dict[str, Any], status: str, reason: str, action: str) -> Dict[str, Any]:
    album_keys = web_payload_album_keys(payload)
    web_block_if_busy('batch album action')
    kind = {'web_batch_mark_good': 'mark_good', 'web_batch_skip': 'skip', 'web_mark_good': 'mark_good', 'web_skip_album': 'skip'}.get(action, '')
    if kind:
        albums, _missing = web_albums_for_keys(album_keys)
        album_keys = [a['album_key'] for a in web_batch_filter(kind, albums)[0]]
    updated = 0
    failed: List[Dict[str, str]] = []
    for album_key in album_keys:
        try:
            web_album_simple_action(album_key, status, reason, action)
            updated += 1
        except Exception as exc:
            failed.append({'album_key': album_key, 'error': str(exc)})
    return {
        'ok': not failed,
        'total': len(album_keys),
        'updated': updated,
        'failed': failed,
        'counts': web_queue_counts(),
    }


def web_current_artwork(album_key: str) -> Tuple[bytes, str]:
    album = web_get_album(album_key)
    if not album:
        raise FileNotFoundError('album not found')
    folder = safe_path(album.get('album_path') or '')
    if not folder.is_dir():
        raise FileNotFoundError('album folder not found')
    candidates = []
    example = str(album.get('example_file') or '')
    if example:
        candidates.append(folder / example)
    candidates.extend(iter_music_files(folder))
    seen = set()
    for path in candidates:
        key = str(path)
        if key in seen or not path.is_file():
            continue
        seen.add(key)
        for art in embedded_artwork(path):
            data = art.get('bytes')
            if data:
                fmt = str(art.get('format') or '').upper()
                mime = 'image/png' if fmt == 'PNG' else 'image/jpeg'
                return data, mime
    raise FileNotFoundError('no embedded artwork')


def web_default_scan_payload(payload: Dict[str, Any]) -> Dict[str, Any]:
    settings = web_get_settings()
    scan_min = web_int(payload.get('scan_min_artwork_size') or settings.get('scan_min_artwork_size'), 1000, 200, 5000)
    preferred = web_int(payload.get('preferred_artwork_size') or settings.get('preferred_artwork_size') or scan_min, scan_min, 200, 5000)
    root = str(payload.get('library_root') or settings.get('library_root') or (str(MUSIC_ROOTS[0]) if MUSIC_ROOTS else '/music'))
    deep_scan = web_bool(payload.get('deep_scan_all_files'), web_bool(settings.get('deep_scan_all_files'), False))
    resume = web_bool(payload.get('resume'), web_bool(settings.get('resume_scans'), True))
    return {
        'library_root': root,
        'album_folder': root,
        'include_missing': web_bool(payload.get('include_missing'), web_bool(settings.get('include_missing'), True)),
        'resume': resume,
        'deep_scan_all_files': deep_scan,
        'scan_min_artwork_size': scan_min,
        'preferred_artwork_size': preferred,
        'target_size_match_mode': payload.get('target_size_match_mode') or settings.get('target_size_match_mode') or 'Relaxed',
        'save_approved_artwork_to_album_folder': web_bool(payload.get('save_approved_artwork_to_album_folder'), web_bool(settings.get('save_approved_artwork_to_album_folder'), False)),
        'max_workers': web_int(payload.get('max_workers') or settings.get('scan_worker_threads'), 8, 1, 32),
        'known_albums': [] if deep_scan or not resume else web_existing_album_resume_info(),
    }


def start_web_scan(payload: Dict[str, Any]) -> Dict[str, Any]:
    scan_payload = web_default_scan_payload(payload)
    root = safe_path(scan_payload.get('library_root') or '')
    scan_payload['library_root'] = str(root)
    scan_payload['album_folder'] = str(root)
    reset_result: Dict[str, Any] = {}
    if web_bool(payload.get('fresh_database'), False):
        reset_result = web_clear_queue_database()
        scan_payload['resume'] = False
        scan_payload['known_albums'] = []
        scan_payload['fresh_database'] = True
    job_id, started_mono, _album = begin_job('scan-library', scan_payload)

    def worker() -> None:
        try:
            result = scan_library_job(scan_payload, job_id=job_id)
            applied = web_apply_scan_result(result)
            result['web_queue'] = applied
            finish_job(job_id, started_mono, True, result=result)
        except Exception as exc:
            finish_job(job_id, started_mono, False, error=str(exc))

    threading.Thread(target=worker, name=f'ArtworkManagerWebScan-{job_id}', daemon=True).start()
    return {
        'ok': True,
        'job_id': job_id,
        'database_reset': reset_result,
        'message': 'Fresh scan started on the NAS worker.' if reset_result else 'Scan started on the NAS worker.',
    }


PLACEHOLDER_TOKENS = {'change-me', 'changeme', 'use-a-private-token-here', 'password', 'token', 'secret'}


def token_warning() -> str:
    """Plain-language warning when the API token doesn't protect anything."""
    token = (API_TOKEN or '').strip()
    if not token:
        return ('No access token is set, so anyone on your network can change your music files. '
                'Set AMW_TOKEN in .env and recreate the container.')
    if token.lower() in PLACEHOLDER_TOKENS:
        return (f'Your access token is still the placeholder "{token}", so anyone on your network could change '
                'your music files. Set a private AMW_TOKEN in .env and recreate the container.')
    if len(token) < 12:
        return 'Your access token is very short and easy to guess. Use at least 12 characters for AMW_TOKEN in .env.'
    return ''


def web_status_payload() -> Dict[str, Any]:
    payload = status_payload(public=False)
    payload['web_app'] = {
        'enabled': True,
        'data_root': str(DATA_ROOT),
        'db_path': str(DB_PATH),
        'counts': web_queue_counts(),
        'music_roots': [str(path) for path in MUSIC_ROOTS],
        'backup_root': str(BACKUP_ROOT),
        'settings': web_public_settings(),
        'token_required': bool(API_TOKEN),
        'token_warning': token_warning(),
    }
    return payload


def target_tolerance(mode: Any) -> float:
    return 1.0 if str(mode or '').strip().lower() == 'strict' else 0.98


def scan_artwork_meets_target_size(width: Any, height: Any, target_size: Any, tolerance: float = 1.0) -> bool:
    try:
        w, h, target = int(width or 0), int(height or 0), int(target_size or 0)
    except Exception:
        return False
    if target <= 0:
        return True
    if w <= 0 or h <= 0:
        return False
    if w >= target and h >= target:
        return True
    if max(w, h) >= target and min(w, h) >= int(round(target * float(tolerance or 1.0))):
        return True
    return False


def image_dimensions_path(path: Path):
    try:
        with Image.open(path) as img:
            return img.size
    except Exception:
        return None


def album_folder_cover_status(album_path: Path, target_size: int, folder_files: List[str] | None, tolerance: float) -> Dict[str, Any]:
    candidate_names = ('cover.jpg', 'cover.jpeg', 'cover.png', 'cover.webp')
    if folder_files is not None:
        by_lower = {str(name).lower(): str(name) for name in folder_files}
        existing_name = next((by_lower.get(name) for name in candidate_names if by_lower.get(name)), '')
        existing = album_path / existing_name if existing_name else None
    else:
        if not album_path.is_dir():
            return {'ok': False, 'issue': 'album folder unavailable', 'path': ''}
        existing = next((album_path / name for name in candidate_names if (album_path / name).is_file()), None)
    if not existing:
        return {'ok': False, 'issue': 'folder cover missing', 'path': ''}
    dims = image_dimensions_path(existing)
    try:
        compat = image_format_info(existing.read_bytes())
    except Exception as exc:
        compat = {'compatible': False, 'issue': f'cannot read file: {exc}'}
    if existing.suffix.lower() != '.jpg':
        return {'ok': False, 'issue': f'folder cover is {existing.suffix.lstrip(".").upper() or "non-JPG"}', 'path': str(existing), 'dimensions': dims}
    if not compat.get('compatible'):
        return {'ok': False, 'issue': f'folder cover {compat.get("issue") or "not baseline JPEG"}', 'path': str(existing), 'dimensions': dims}
    if not dims:
        return {'ok': False, 'issue': 'folder cover unreadable', 'path': str(existing)}
    if not scan_artwork_meets_target_size(dims[0], dims[1], target_size, tolerance):
        return {'ok': False, 'issue': f'folder cover below target ({dims[0]}×{dims[1]})', 'path': str(existing), 'dimensions': dims}
    return {'ok': True, 'issue': '', 'path': str(existing), 'dimensions': dims}


def web_folder_holds_other_albums(folder: Path) -> bool:
    """True when a non-disc subfolder of this folder contains music (it's another album)."""
    try:
        names = os.listdir(folder)
    except OSError:
        return False
    for name in names:
        sub = folder / name
        if name.startswith('.') or name == '@eaDir' or is_disc_folder(name) or not sub.is_dir():
            continue
        for _root, _dirs, files in os.walk(sub):
            if any(_is_music_name(f) for f in files):
                return True
    return False


def iter_music_files(album_folder: Path):
    """The tracks an album's cover is written to: its own tracks and disc folders only.

    This used to walk every subfolder, so an 'album' that was really an artist
    folder (or Artist/Albums) had one cover written into all the albums inside.
    """
    for rel in album_music_relpaths(album_folder):
        yield album_folder / rel


def image_dimensions_from_bytes(data: bytes):
    try:
        with Image.open(BytesIO(data)) as img:
            return img.size
    except Exception:
        return None


def image_format_info(data: bytes) -> Dict[str, Any]:
    try:
        with Image.open(BytesIO(data)) as img:
            fmt = (img.format or '').upper()
            is_jpeg = fmt == 'JPEG'
            progressive = bool(img.info.get('progressive') or img.info.get('progression'))
            baseline = bool(is_jpeg and not progressive)
            return {
                'format': fmt,
                'is_baseline_jpeg': baseline,
                'is_progressive_jpeg': bool(is_jpeg and progressive),
                'compatible': baseline,
                'issue': '' if baseline else ('progressive JPEG' if is_jpeg and progressive else (fmt or 'not JPEG')),
            }
    except Exception:
        return {'format': '', 'is_baseline_jpeg': False, 'is_progressive_jpeg': False, 'compatible': False, 'issue': 'unreadable artwork'}


def fit_to_square_canvas(img: Image.Image, target: int) -> Image.Image:
    target = max(1, int(target or max(img.size)))
    work = ImageOps.exif_transpose(img).convert('RGB')
    w, h = work.size
    scale = min(target / max(1, w), target / max(1, h))
    new_w = max(1, int(round(w * scale)))
    new_h = max(1, int(round(h * scale)))
    if (new_w, new_h) != (w, h):
        resample = getattr(Image.Resampling, 'LANCZOS', getattr(Image, 'LANCZOS', 3))
        work = work.resize((new_w, new_h), resample)
    canvas = Image.new('RGB', (target, target), (255, 255, 255))
    canvas.paste(work, ((target - new_w) // 2, (target - new_h) // 2))
    return canvas


def prepare_jpeg_bytes_from_bytes(source: bytes, max_size: int | None = None, make_square: bool = False) -> Tuple[bytes, str]:
    with Image.open(BytesIO(source)) as img:
        img = ImageOps.exif_transpose(img).convert('RGB')
        # Only ever scale down. Enlarging a 600px cover to 1200px makes it blurry
        # and hides that it's low resolution.
        if make_square:
            target = min(int(max_size), max(img.size)) if max_size else max(img.size)
            img = fit_to_square_canvas(img, target)
        elif max_size:
            max_size = int(max_size)
            w, h = img.size
            if max(w, h) > max_size:
                scale = max_size / max(1, max(w, h))
                new = (max(1, int(round(w * scale))), max(1, int(round(h * scale))))
                resample = getattr(Image.Resampling, 'LANCZOS', getattr(Image, 'LANCZOS', 3))
                img = img.resize(new, resample)
        out = BytesIO()
        # optimize=False avoids Pillow writing progressive JPEGs unless asked.
        img.save(out, format='JPEG', quality=95, progressive=False, optimize=False)
        return out.getvalue(), 'image/jpeg'


def artwork_item(data: bytes):
    dims = image_dimensions_from_bytes(data)
    if not dims:
        return None
    compat = image_format_info(data)
    return {
        'width': dims[0],
        'height': dims[1],
        'bytes': data,
        'format': compat.get('format') or '',
        'is_baseline_jpeg': bool(compat.get('is_baseline_jpeg')),
        'is_progressive_jpeg': bool(compat.get('is_progressive_jpeg')),
        'compatible': bool(compat.get('compatible')),
        'compatibility_issue': compat.get('issue') or '',
    }


def embedded_artwork(path: Path):
    ext = path.suffix.lower()
    out = []
    try:
        if ext == '.mp3':
            audio = ID3(str(path))
            for tag in audio.values():
                if getattr(tag, 'FrameID', None) == 'APIC':
                    item = artwork_item(tag.data)
                    if item:
                        out.append(item)
        elif ext == '.flac':
            audio = FLAC(str(path))
            for pic in audio.pictures:
                item = artwork_item(pic.data)
                if item:
                    out.append(item)
        elif ext in ('.m4a', '.mp4'):
            audio = MP4(str(path))
            covr = audio.tags.get('covr', []) if audio.tags else []
            for cover in covr:
                item = artwork_item(bytes(cover))
                if item:
                    out.append(item)
    except Exception:
        pass
    return out


def embed_file(path: Path, image_bytes: bytes, mime='image/jpeg') -> bool:
    ext = path.suffix.lower()
    if ext == '.mp3':
        try:
            audio = ID3(str(path))
        except ID3NoHeaderError:
            audio = ID3()
        audio.delall('APIC')
        audio.add(APIC(encoding=3, mime=mime, type=3, desc='Cover', data=image_bytes))
        audio.save(str(path), v2_version=3)
        return True
    if ext == '.flac':
        audio = FLAC(str(path))
        audio.clear_pictures()
        pic = Picture()
        pic.type = 3
        pic.mime = mime
        pic.desc = 'Cover'
        pic.data = image_bytes
        try:
            with Image.open(BytesIO(image_bytes)) as img:
                pic.width, pic.height = img.size
                pic.depth = len(img.getbands()) * 8
        except Exception:
            pass
        audio.add_picture(pic)
        audio.save()
        return True
    if ext in ('.m4a', '.mp4'):
        audio = MP4(str(path))
        if audio.tags is None:
            audio.add_tags()
        audio.tags['covr'] = [MP4Cover(image_bytes, imageformat=MP4Cover.FORMAT_JPEG)]
        audio.save()
        return True
    return False


def backup_stamp() -> str:
    # Microseconds keep two quick jobs on the same album from sharing a folder.
    return datetime.now().strftime('%Y%m%d_%H%M%S_%f')


def backup_file(path: Path, album_key: str, album_folder: Path | None = None, stamp: str | None = None) -> str:
    """Copy a music file into the backup area before it is rewritten.

    The path relative to ``album_folder`` is kept, so multi-disc albums
    (CD1/01.flac and CD2/01.flac) get separate backups instead of the second
    overwriting the first. Pass one ``stamp`` per job so its files share a folder.
    """
    stamp = stamp or backup_stamp()
    safe = ''.join(ch if ch.isalnum() or ch in ' ._-' else '_' for ch in (album_key or 'album'))[:120]
    dest_dir = BACKUP_ROOT / safe / stamp
    rel = Path(path.name)
    if album_folder is not None:
        try:
            rel = Path(path).relative_to(album_folder)
        except ValueError:
            rel = Path(path.name)
    dest = dest_dir / rel
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        raise FileExistsError(f'Backup already exists, refusing to overwrite: {dest}')
    shutil.copy2(path, dest)
    return str(dest)


def save_cover(album_folder: Path, image_bytes: bytes, max_size: int | None = None, make_square: bool = False) -> str:
    data, _ = prepare_jpeg_bytes_from_bytes(image_bytes, max_size=max_size, make_square=make_square)
    out = album_folder / 'cover.jpg'
    out.write_bytes(data)
    for stale_name in ('cover.jpeg', 'cover.png', 'cover.webp'):
        stale = album_folder / stale_name
        if stale.exists() and stale.is_file():
            try:
                stale.unlink()
            except Exception:
                pass
    return str(out)


def embed_album_job(payload: Dict[str, Any]) -> Dict[str, Any]:
    album_folder = safe_path(payload.get('album_folder') or '')
    if not album_folder.is_dir():
        raise ValueError('Album folder does not exist inside the container')
    source = base64.b64decode(payload.get('image_b64') or '')
    max_size = payload.get('max_artwork_size') or None
    make_square = bool(payload.get('make_square'))
    embed = bool(payload.get('embed', True))
    backup = bool(payload.get('backup'))
    save_folder = bool(payload.get('save_folder_cover'))
    album_key = payload.get('album_key') or str(album_folder)
    # Convert/Resize keeps each track's own picture (discs or tracks can carry
    # different art); the album cover is only used for tracks that have none.
    keep_own = bool(payload.get('keep_each_files_own_cover'))
    prepared, mime = prepare_jpeg_bytes_from_bytes(source, max_size=max_size, make_square=make_square)
    dims = image_dimensions_from_bytes(prepared) or (None, None)
    prepared_by_digest: Dict[str, Tuple[bytes, str]] = {}

    def picture_for(fp: Path) -> Tuple[bytes, str]:
        if not keep_own:
            return prepared, mime
        own = b''
        try:
            for art in embedded_artwork(fp):
                if art.get('bytes'):
                    own = art['bytes']
                    break
        except Exception:
            own = b''
        if not own:
            return prepared, mime
        digest = hashlib.sha1(own).hexdigest()
        if digest not in prepared_by_digest:
            prepared_by_digest[digest] = prepare_jpeg_bytes_from_bytes(own, max_size=max_size, make_square=make_square)
        return prepared_by_digest[digest]

    files = list(iter_music_files(album_folder))
    backups = []
    failed = []
    updated = 0
    if embed:
        if not files:
            return {
                'album_folder': str(album_folder), 'updated': 0, 'total': 0, 'failed': [], 'backups': [],
                'image_width': dims[0], 'image_height': dims[1], 'no_audio_files': True,
                'message': 'No supported audio files found in album folder',
            }
        stamp = backup_stamp()
        for fp in files:
            try:
                if backup:
                    backups.append({'file': str(fp), 'backup': backup_file(fp, album_key, album_folder=album_folder, stamp=stamp)})
                picture, picture_mime = picture_for(fp)
                if embed_file(fp, picture, picture_mime):
                    updated += 1
            except Exception as exc:
                failed.append({'file': str(fp), 'error': str(exc)})
    album_artwork_copy = ''
    if save_folder and web_folder_holds_other_albums(album_folder):
        # Writing cover.jpg here would show this album's cover for the albums
        # in its subfolders (and as the artist picture in some players).
        save_folder = False
        album_artwork_copy = 'skipped: this folder also holds other albums'
    if save_folder:
        try:
            album_artwork_copy = save_cover(album_folder, source, max_size=max_size, make_square=make_square)
        except Exception as exc:
            failed.append({'file': str(album_folder), 'error': f'Folder cover copy failed: {exc}'})
    return {
        'album_folder': str(album_folder),
        'updated': updated,
        'total': len(files) if embed else 0,
        'failed': failed,
        'backups': backups,
        'image_width': dims[0],
        'image_height': dims[1],
        'album_artwork_copy': album_artwork_copy,
    }


def artwork_meets_target_size(w: int, h: int, target: int, tolerance: float = 1.0) -> bool:
    return scan_artwork_meets_target_size(w, h, target, tolerance)


def deep_check(album_folder: Path, target_size: int, problem_files: bool = False, tolerance: float = 1.0) -> Dict[str, Any]:
    files = list(iter_music_files(album_folder))
    result = {
        'enabled': True,
        'target_size': target_size,
        'checked_files': 0,
        'missing_count': 0,
        'below_target_count': 0,
        'incompatible_count': 0,
        'unreadable_count': 0,
        'non_square_count': 0,
        'ok_count': 0,
        'first_issue_file': '',
        'first_issue': '',
        'first_non_square_file': '',
        'first_non_square_dimensions': '',
        'min_width': None,
        'min_height': None,
        'example_file': '',
        'example_width': None,
        'example_height': None,
        'checked_at': now(),
        'source': 'nas-worker',
    }
    problems = []

    def note_issue(fn: str, issue: str):
        if not result['first_issue_file']:
            result['first_issue_file'] = fn
            result['first_issue'] = issue

    for fp in files:
        # Keep the disc folder in the name (CD2/01 Track.flac) so multi-disc
        # albums don't list two identical-looking '01 Track.flac' problems.
        try:
            fn = str(fp.relative_to(album_folder))
        except ValueError:
            fn = fp.name
        issues = []
        result['checked_files'] += 1
        arts = embedded_artwork(fp)
        if not arts:
            result['missing_count'] += 1
            note_issue(fn, 'missing embedded artwork')
            issues.append('missing embedded artwork')
            if problem_files:
                problems.append({'file': fn, 'dimensions': '', 'issues': issues})
            continue
        best = None
        file_incompatible = False
        file_incompat_issue = ''
        for art in arts:
            try:
                area = int(art.get('width') or 0) * int(art.get('height') or 0)
            except Exception:
                area = 0
            if best is None or area > int(best.get('width') or 0) * int(best.get('height') or 0):
                best = art
            if not art.get('compatible'):
                file_incompatible = True
                file_incompat_issue = file_incompat_issue or art.get('compatibility_issue') or 'not baseline JPEG'
        if file_incompatible:
            result['incompatible_count'] += 1
            note_issue(fn, file_incompat_issue)
            issues.append(file_incompat_issue)
        if not best:
            result['unreadable_count'] += 1
            note_issue(fn, 'unreadable embedded artwork')
            issues.append('unreadable embedded artwork')
            if problem_files:
                problems.append({'file': fn, 'dimensions': '', 'issues': issues})
            continue
        w, h = int(best.get('width') or 0), int(best.get('height') or 0)
        dims = f'{w}×{h}' if w and h else ''
        if w <= 0 or h <= 0:
            result['unreadable_count'] += 1
            note_issue(fn, 'unreadable embedded artwork')
            issues.append('unreadable embedded artwork')
            if problem_files:
                problems.append({'file': fn, 'dimensions': dims, 'issues': issues})
            continue
        if result['example_width'] is None:
            result['example_file'] = fn
            result['example_width'] = w
            result['example_height'] = h
        if result['min_width'] is None or min(w, h) < min(int(result['min_width'] or 0), int(result['min_height'] or 0)):
            result['min_width'] = w
            result['min_height'] = h
            result['example_file'] = fn
            result['example_width'] = w
            result['example_height'] = h
        file_not_square = (w != h)
        file_below = not artwork_meets_target_size(w, h, target_size, tolerance)
        if file_not_square:
            result['non_square_count'] += 1
            if not result['first_non_square_file']:
                result['first_non_square_file'] = fn
                result['first_non_square_dimensions'] = dims
            issues.append('not square')
        if file_below:
            result['below_target_count'] += 1
            note_issue(fn, f'below target ({dims})')
            issues.append(f'below target {target_size}px')
        if not file_incompatible and not file_not_square and not file_below:
            result['ok_count'] += 1
        elif problem_files:
            problems.append({'file': fn, 'dimensions': dims, 'issues': issues})
    result['requires_action'] = bool(result['missing_count'] or result['below_target_count'] or result['non_square_count'] or result['incompatible_count'] or result['unreadable_count'])
    return {'deep_file_check': result, 'problem_files': problems}


def deep_check_summary(check: Dict[str, Any]) -> str:
    if not check:
        return ''
    bits = []
    checked = int(check.get('checked_files') or 0)
    if check.get('missing_count'):
        bits.append(f"{check.get('missing_count')}/{checked} missing")
    if check.get('below_target_count'):
        bits.append(f"{check.get('below_target_count')}/{checked} below target")
    if check.get('non_square_count'):
        bits.append(f"{check.get('non_square_count')}/{checked} not square")
    if check.get('incompatible_count'):
        bits.append(f"{check.get('incompatible_count')}/{checked} not baseline")
    if check.get('unreadable_count'):
        bits.append(f"{check.get('unreadable_count')}/{checked} unreadable")
    return '; '.join(bits) or f'{checked} file(s) OK'


def analyze_scan_album(
    folder: Path,
    library_root: Path,
    files: List[str],
    music: List[str],
    fingerprint: Dict[str, Any],
    settings: Dict[str, Any],
) -> Dict[str, Any]:
    include_missing = bool(settings.get('include_missing', True))
    deep_scan_enabled = bool(settings.get('deep_scan_all_files'))
    scan_min = int(settings.get('scan_min_artwork_size') or 1000)
    preferred = int(settings.get('preferred_artwork_size') or scan_min or 1000)
    min_artwork_size = preferred if deep_scan_enabled else scan_min
    tolerance = target_tolerance(settings.get('target_size_match_mode'))
    identity = inspect_album_identity(folder, library_root, music)
    notes = dict(identity.get('notes') or {})
    notes['scan_fingerprint'] = fingerprint
    identity['notes'] = notes
    artist = str(identity.get('artist') or '')
    album = str(identity.get('album') or '')
    album_path = folder  # the scan passes the album folder itself

    album_low = False
    album_incompatible = False
    album_not_square = False
    folder_cover_issue = ''
    folder_cover_status: Dict[str, Any] | None = None
    compatibility_issue = ''
    example = ''
    dims: Tuple[Any, Any] = (None, None)

    if deep_scan_enabled:
        deep = deep_check(folder, preferred, problem_files=False, tolerance=tolerance).get('deep_file_check') or {}
        notes = dict(identity.get('notes') or {})
        notes['deep_file_check'] = deep
        identity['notes'] = notes
        example = deep.get('first_issue_file') or deep.get('example_file') or (music[0] if music else '')
        dims = (
            deep.get('example_width') or deep.get('min_width'),
            deep.get('example_height') or deep.get('min_height'),
        )
        if deep.get('missing_count') or deep.get('unreadable_count'):
            album_low = True
            if deep.get('missing_count') and not dims[0]:
                dims = (None, None)
        if deep.get('below_target_count'):
            album_low = True
        if deep.get('non_square_count'):
            album_not_square = True
        if deep.get('incompatible_count'):
            album_incompatible = True
            compatibility_issue = deep_check_summary(deep) or 'embedded artwork needs conversion'
    else:
        for name in music:
            arts = embedded_artwork(folder / name)
            if not arts:
                example = example or name
                if include_missing:
                    album_low = True
                    dims = (None, None)
                continue
            for art in arts:
                w, h = art['width'], art['height']
                if dims == (None, None):
                    dims = (w, h)
                    example = example or name
                if not scan_artwork_meets_target_size(w, h, min_artwork_size, tolerance):
                    album_low = True
                    example = name
                    dims = (w, h)
                    break
                if w != h:
                    album_not_square = True
                    example = name
                    dims = (w, h)
                    break
                if not art.get('compatible'):
                    album_incompatible = True
                    example = name
                    dims = (w, h)
                    compatibility_issue = art.get('compatibility_issue') or 'not baseline JPEG'
                    break
            if album_low or album_not_square or album_incompatible:
                break

    if settings.get('save_approved_artwork_to_album_folder') and not web_folder_holds_other_albums(album_path):
        cover_files = files if path_resume_key(folder) == path_resume_key(album_path) else None
        folder_cover_status = album_folder_cover_status(album_path, preferred, cover_files, tolerance)
        if not folder_cover_status.get('ok'):
            album_incompatible = True
            folder_cover_issue = folder_cover_status.get('issue') or 'folder cover missing'
            compatibility_issue = compatibility_issue or folder_cover_issue

    notes = dict(identity.get('notes') or {})
    if album_incompatible:
        notes['artwork_compatibility'] = {
            'issue': compatibility_issue or 'one or more files need baseline JPEG conversion',
            'needs_conversion': True,
            'format': compatibility_issue or 'scan check',
        }
    if folder_cover_issue:
        notes['album_folder_cover'] = {
            'needs_save': True,
            'issue': folder_cover_issue,
            'path': (folder_cover_status or {}).get('path') or '',
            'checked_at': now(),
        }
    identity['notes'] = notes
    requires_action = bool(album_low or album_not_square or album_incompatible)
    return {
        'artist': artist,
        'album': album,
        'album_path': str(album_path),
        'search_artist': identity.get('search_artist') or artist,
        'search_album': identity.get('search_album') or album,
        'year': identity.get('year') or '',
        'mb_release_id': identity.get('mb_release_id') or '',
        'mb_releasegroup_id': identity.get('mb_releasegroup_id') or '',
        'identity_confidence': identity.get('identity_confidence') or '',
        'track_count': identity.get('track_count') or len(music),
        'width': dims[0],
        'height': dims[1],
        'example_file': example or '',
        'requires_action': requires_action,
        'scan_fingerprint': fingerprint,
        'identity': identity,
    }


def scan_library_job(payload: Dict[str, Any], job_id: str = '') -> Dict[str, Any]:
    library_root = safe_path(payload.get('library_root') or '')
    if not library_root.is_dir():
        raise ValueError('Library root does not exist inside the container')
    resume = bool(payload.get('resume', True))
    deep_scan = bool(payload.get('deep_scan_all_files'))
    settings = {
        'include_missing': bool(payload.get('include_missing', True)),
        'deep_scan_all_files': deep_scan,
        'scan_min_artwork_size': int(payload.get('scan_min_artwork_size') or 1000),
        'preferred_artwork_size': int(payload.get('preferred_artwork_size') or payload.get('scan_min_artwork_size') or 1000),
        'target_size_match_mode': payload.get('target_size_match_mode') or 'Relaxed',
        'save_approved_artwork_to_album_folder': bool(payload.get('save_approved_artwork_to_album_folder')),
    }
    scan_rules = scan_rules_fingerprint(settings)
    known_by_path: Dict[str, Dict[str, Any]] = {}
    if resume and not deep_scan:
        for item in payload.get('known_albums') or []:
            if not isinstance(item, dict):
                continue
            album_path = str(item.get('album_path') or '')
            if not album_path:
                continue
            known_by_path[album_path] = item
            known_by_path[path_resume_key(album_path)] = item

    max_workers = max(1, min(int(payload.get('max_workers') or 4), 32))
    if deep_scan:
        max_workers = min(max_workers, 8)
    max_pending = max(1, max_workers * 3)
    max_albums = int(payload.get('max_albums') or 0)
    submitted_paths = set()
    albums: List[Dict[str, Any]] = []
    fingerprint_updates: List[Dict[str, Any]] = []
    processed = 0
    skipped = 0
    backfilled = 0
    queued = 0
    changed = 0
    last_action_label = ''
    current_album_path = ''
    progress_last = 0.0

    def publish_progress(phase: str = 'scanning', force: bool = False) -> None:
        nonlocal progress_last
        if not job_id:
            return
        now_mono = time.monotonic()
        if not force and now_mono - progress_last < 1.0:
            return
        progress_last = now_mono
        progress = {
            'phase': phase,
            'processed_albums': processed,
            'changed_albums': changed,
            'queued_albums': queued,
            'skipped_unchanged': skipped,
            'fingerprints_backfilled': backfilled,
            'pending_albums': len(pending),
            'current_album_path': current_album_path,
            'last_action_label': last_action_label,
            'deep_scan': deep_scan,
            'max_workers': max_workers,
        }
        update_job(
            job_id,
            scan_progress=progress,
            processed_albums=processed,
            changed_albums=changed,
            queued_albums=queued,
            skipped_unchanged=skipped,
            fingerprints_backfilled=backfilled,
            label=f'Scanning {library_root.name or library_root}',
        )

    def collect_done(done) -> None:
        nonlocal queued, changed, last_action_label
        for fut in done:
            item = fut.result()
            albums.append(item)
            changed += 1
            if item.get('requires_action'):
                queued += 1
                artist = str(item.get('artist') or '').strip()
                album = str(item.get('album') or '').strip()
                if artist and album:
                    last_action_label = f'{artist} - {album}'
                else:
                    last_action_label = str(item.get('album_path') or '')
            publish_progress('scanning', force=True)

    pending = set()
    stopped = False
    limited = False
    publish_progress('starting', force=True)
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        for root_text, dirs, files in os.walk(library_root):
            if job_stop_requested(job_id):
                # Albums already being checked finish and are saved; the next
                # scan skips them and carries on from here.
                stopped = True
                break
            dirs[:] = sort_names(dirs)
            files = sort_names(files)
            music = [name for name in files if str(name).lower().endswith(MUSIC_EXTENSIONS)]
            if not music:
                continue
            folder = Path(root_text)
            album_path = album_folder_for(folder, library_root)
            album_path_key = path_resume_key(album_path)
            if album_path_key in submitted_paths:
                continue
            submitted_paths.add(album_path_key)
            if path_resume_key(folder) != album_path_key or any(is_disc_folder(d) for d in dirs):
                # Disc subfolders: treat the album folder and its discs as one unit.
                # Plain single-folder albums skip this, so their saved
                # fingerprints stay identical and they are not rescanned.
                try:
                    album_music = album_music_relpaths(album_path)
                    album_files = sort_names(os.listdir(album_path))
                except OSError:
                    album_music = []
                if album_music:
                    folder, music, files = album_path, album_music, album_files
            if max_albums and processed >= max_albums:
                limited = True
                break
            processed += 1
            current_album_path = str(album_path)
            publish_progress('walking')

            existing = known_by_path.get(str(album_path)) or known_by_path.get(album_path_key)
            fingerprint = None
            if existing and resume and not deep_scan:
                saved_fingerprint = existing.get('scan_fingerprint')
                fingerprint = folder_music_fingerprint(folder, music, scan_rules)
                if saved_fingerprint:
                    if fingerprint_matches(saved_fingerprint, fingerprint):
                        skipped += 1
                        publish_progress('walking')
                        continue
                else:
                    album_key = str(existing.get('album_key') or '')
                    if album_key:
                        fingerprint_updates.append({
                            'fingerprint_update': True,
                            'album_key': album_key,
                            'album_path': str(album_path),
                            'scan_fingerprint': fingerprint,
                        })
                    backfilled += 1
                    publish_progress('walking')
                    continue
            if fingerprint is None:
                fingerprint = folder_music_fingerprint(folder, music, scan_rules)

            pending.add(executor.submit(analyze_scan_album, folder, library_root, files, music, fingerprint, settings))
            if len(pending) >= max_pending:
                done, pending = wait(pending, return_when=FIRST_COMPLETED)
                collect_done(done)

        while pending:
            done, pending = wait(pending, return_when=FIRST_COMPLETED)
            collect_done(done)

    albums.sort(key=lambda item: (alpha_key(item.get('artist')), alpha_key(item.get('album')), alpha_key(item.get('album_path'))))
    publish_progress('finishing', force=True)
    return {
        'library_root': str(library_root),
        'processed_albums': processed,
        'changed_albums': len(albums),
        'queued_albums': queued,
        'skipped_unchanged': skipped,
        'fingerprints_backfilled': backfilled,
        'stopped': stopped,
        # Every album folder found, so albums that no longer exist can be
        # removed from the queue. Only trusted when the whole library was walked.
        'complete': not stopped and not limited,
        'seen_album_paths': sorted(submitted_paths),
        'albums': albums,
        'fingerprint_updates': fingerprint_updates,
        'worker_build': WORKER_BUILD,
        'api': WORKER_API,
        'worker_api': WORKER_API,
        'source': 'nas-worker-scan',
    }


def path_check(album_folder: Path, requested_album_folder: str = '') -> Dict[str, Any]:
    """Cheap mapping/read/write self-test for one album folder."""
    result = {
        'requested_album_folder': str(requested_album_folder or ''),
        'album_folder': str(album_folder),
        'unicode_normalized_match': bool(requested_album_folder and str(requested_album_folder) != str(album_folder)),
        'exists': False,
        'is_dir': False,
        'readable': False,
        'writable': False,
        'write_test_ok': False,
        'file_count': 0,
        'supported_music_file_count': 0,
        'sample_files': [],
        'music_roots': [str(x) for x in MUSIC_ROOTS],
        'checked_at': now(),
    }
    try:
        result['exists'] = album_folder.exists()
        result['is_dir'] = album_folder.is_dir()
        result['readable'] = os.access(album_folder, os.R_OK)
        result['writable'] = os.access(album_folder, os.W_OK)
        names = []
        if result['is_dir'] and result['readable']:
            names = sorted(os.listdir(album_folder), key=lambda x: x.lower())
            result['file_count'] = len(names)
            samples = []
            music_count = 0
            for name in names:
                fp = album_folder / name
                if fp.is_file() and name.lower().endswith(MUSIC_EXTENSIONS):
                    music_count += 1
                    if len(samples) < 8:
                        samples.append(name)
            result['supported_music_file_count'] = music_count
            result['sample_files'] = samples
        if result['is_dir'] and result['writable']:
            probe = album_folder / '.amw_path_check_write_test'
            try:
                probe.write_text(now(), encoding='utf-8')
                probe.unlink(missing_ok=True)
                result['write_test_ok'] = True
            except Exception as exc:
                result['write_test_error'] = str(exc)
    except Exception as exc:
        result['error'] = str(exc)
    return result


class Handler(BaseHTTPRequestHandler):
    server_version = f'ArtworkManagerNASWorker/{WORKER_BUILD}'

    def _send(self, status: int, obj: Dict[str, Any]):
        data = json.dumps(obj, indent=2, sort_keys=True).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Artwork-Worker-Build', WORKER_BUILD)
        self.send_header('X-Artwork-Worker-API', str(WORKER_API))
        self.end_headers()
        self.wfile.write(data)

    def _send_bytes(self, status: int, data: bytes, content_type: str, cache: str = 'no-store') -> None:
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', cache)
        self.send_header('X-Artwork-Worker-Build', WORKER_BUILD)
        self.send_header('X-Artwork-Worker-API', str(WORKER_API))
        self.end_headers()
        self.wfile.write(data)

    def _redirect(self, location: str) -> None:
        self.send_response(302)
        self.send_header('Location', location)
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()

    def _wants_html(self) -> bool:
        accept = self.headers.get('Accept') or ''
        return 'text/html' in accept or 'application/xhtml+xml' in accept

    def _send_web_asset(self, route: str) -> None:
        if route in ('/app', '/app/'):
            rel = 'index.html'
        else:
            rel = unquote(route[5:] if route.startswith('/app/') else route).strip('/')
        if not rel:
            rel = 'index.html'
        target = (WEB_ROOT / rel).resolve(strict=False)
        root = WEB_ROOT.resolve(strict=False)
        try:
            target.relative_to(root)
        except ValueError:
            self._send(404, {'ok': False, 'error': 'not found', 'worker_build': WORKER_BUILD, 'api': WORKER_API, 'worker_api': WORKER_API})
            return
        if not target.is_file():
            self._send(404, {'ok': False, 'error': 'not found', 'worker_build': WORKER_BUILD, 'api': WORKER_API, 'worker_api': WORKER_API})
            return
        content_type = mimetypes.guess_type(str(target))[0] or 'application/octet-stream'
        if target.name == 'index.html':
            content_type = 'text/html; charset=utf-8'
        elif target.suffix == '.css':
            content_type = 'text/css; charset=utf-8'
        elif target.suffix == '.js':
            content_type = 'application/javascript; charset=utf-8'
        self._send_bytes(200, target.read_bytes(), content_type, cache='no-cache')

    def do_HEAD(self):
        parsed = urlparse(self.path)
        raw_route = parsed.path or '/'
        if raw_route == '/' and self._wants_html():
            self.send_response(302)
            self.send_header('Location', '/app/')
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            return
        self.send_response(200 if raw_route in ('/', '/version', '/app/') else 404)
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()

    def _auth_ok(self):
        if not API_TOKEN:
            return True
        return self.headers.get('X-Artwork-Worker-Token') == API_TOKEN

    def _read_json(self) -> Dict[str, Any]:
        length = int(self.headers.get('Content-Length') or 0)
        raw = self.rfile.read(length) if length else b'{}'
        return json.loads(raw.decode('utf-8') or '{}')

    def do_GET(self):
        parsed = urlparse(self.path)
        raw_route = parsed.path or '/'
        route = raw_route.rstrip('/') or '/'
        params = parse_qs(parsed.query)
        if route == '/favicon.ico':
            self.send_response(204)
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            return
        if raw_route == '/app':
            self._redirect('/app/')
            return
        if raw_route == '/' and self._wants_html():
            self._redirect('/app/')
            return
        if raw_route == '/app/' or raw_route.startswith('/app/'):
            self._send_web_asset(raw_route)
            return
        if route == '/api/app/status':
            if not self._auth_ok():
                self._send(401, {'ok': False, 'error': 'unauthorized', 'worker_build': WORKER_BUILD, 'api': WORKER_API, 'worker_api': WORKER_API})
                return
            self._send(200, web_status_payload())
            return
        if route == '/api/settings':
            if not self._auth_ok():
                self._send(401, {'ok': False, 'error': 'unauthorized', 'worker_build': WORKER_BUILD, 'api': WORKER_API, 'worker_api': WORKER_API})
                return
            self._send(200, {
                'ok': True,
                'settings': web_public_settings(),
                'music_roots': [str(path) for path in MUSIC_ROOTS],
                'backup_root': str(BACKUP_ROOT),
                'data_root': str(DATA_ROOT),
                'token_required': bool(API_TOKEN),
                'worker_build': WORKER_BUILD,
                'api': WORKER_API,
                'worker_api': WORKER_API,
            })
            return
        if route == '/api/diagnostics':
            if not self._auth_ok():
                self._send(401, {'ok': False, 'error': 'unauthorized', 'worker_build': WORKER_BUILD, 'api': WORKER_API, 'worker_api': WORKER_API})
                return
            album_key = (params.get('album_key') or [''])[0]
            self._send_bytes(200, web_diagnostics_text(album_key).encode('utf-8'), 'text/plain; charset=utf-8', cache='no-store')
            return
        if route == '/api/albums':
            if not self._auth_ok():
                self._send(401, {'ok': False, 'error': 'unauthorized', 'worker_build': WORKER_BUILD, 'api': WORKER_API, 'worker_api': WORKER_API})
                return
            self._send(200, web_query_albums(params))
            return
        if route == '/api/candidates':
            if not self._auth_ok():
                self._send(401, {'ok': False, 'error': 'unauthorized', 'worker_build': WORKER_BUILD, 'api': WORKER_API, 'worker_api': WORKER_API})
                return
            album_key = (params.get('album_key') or [''])[0]
            include_rejected = web_bool((params.get('include_rejected') or ['false'])[0], False)
            candidates = [web_public_candidate(c) for c in web_list_candidates(album_key, include_rejected=include_rejected)]
            self._send(200, {'ok': True, 'album_key': album_key, 'candidates': candidates, 'candidate_count': len(candidates)})
            return
        if route == '/api/album/problems':
            if not self._auth_ok():
                self._send(401, {'ok': False, 'error': 'unauthorized', 'worker_build': WORKER_BUILD, 'api': WORKER_API, 'worker_api': WORKER_API})
                return
            album_key = (params.get('album_key') or [''])[0]
            try:
                self._send(200, web_album_problem_files(album_key))
            except Exception as exc:
                self._send(404, {'ok': False, 'error': str(exc), 'worker_build': WORKER_BUILD, 'api': WORKER_API, 'worker_api': WORKER_API})
            return
        if route == '/api/backups':
            if not self._auth_ok():
                self._send(401, {'ok': False, 'error': 'unauthorized', 'worker_build': WORKER_BUILD, 'api': WORKER_API, 'worker_api': WORKER_API})
                return
            album_key = (params.get('album_key') or [''])[0]
            limit = (params.get('limit') or ['100'])[0]
            self._send(200, {
                **web_list_backup_history(album_key=album_key, limit=limit),
                'worker_build': WORKER_BUILD,
                'api': WORKER_API,
                'worker_api': WORKER_API,
            })
            return
        if route == '/api/artwork/current':
            if not self._auth_ok():
                self._send(401, {'ok': False, 'error': 'unauthorized', 'worker_build': WORKER_BUILD, 'api': WORKER_API, 'worker_api': WORKER_API})
                return
            album_key = (params.get('album_key') or [''])[0]
            try:
                data, mime = web_current_artwork(album_key)
            except Exception as exc:
                self._send(404, {'ok': False, 'error': str(exc), 'worker_build': WORKER_BUILD, 'api': WORKER_API, 'worker_api': WORKER_API})
                return
            self._send_bytes(200, data, mime)
            return
        if route == '/api/history':
            if not self._auth_ok():
                self._send(401, {'ok': False, 'error': 'unauthorized', 'worker_build': WORKER_BUILD, 'api': WORKER_API, 'worker_api': WORKER_API})
                return
            params = {k: v[-1] for k, v in parse_qs(urlparse(self.path).query).items()}
            self._send(200, web_history_page(params))
            return
        if route == '/api/storage':
            if not self._auth_ok():
                self._send(401, {'ok': False, 'error': 'unauthorized', 'worker_build': WORKER_BUILD, 'api': WORKER_API, 'worker_api': WORKER_API})
                return
            self._send(200, web_storage_report())
            return
        if route == '/api/artwork/candidate':
            if not self._auth_ok():
                self._send(401, {'ok': False, 'error': 'unauthorized', 'worker_build': WORKER_BUILD, 'api': WORKER_API, 'worker_api': WORKER_API})
                return
            candidate_id = (params.get('candidate_id') or [''])[0]
            thumb = (params.get('thumb') or [''])[0]
            try:
                data, mime = web_candidate_thumbnail(candidate_id, thumb) if thumb else web_candidate_artwork(candidate_id)
            except Exception as exc:
                self._send(404, {'ok': False, 'error': str(exc), 'worker_build': WORKER_BUILD, 'api': WORKER_API, 'worker_api': WORKER_API})
                return
            self._send_bytes(200, data, mime)
            return
        if route in ('/', '/version'):
            payload = status_payload(public=True)
            payload['message'] = 'Worker is running. Open /app/ in a browser for the NAS web UI, or use /status with the API token for authenticated checks.'
            self._send(200, payload)
            return
        if route in ('/health', '/status'):
            if not self._auth_ok():
                self._send(401, {'ok': False, 'error': 'unauthorized', 'worker_build': WORKER_BUILD, 'api': WORKER_API, 'worker_api': WORKER_API, 'message': 'Worker is running, but this endpoint requires the API token. Use Test NAS Worker in the Mac app.'})
                return
            self._send(200, status_payload(public=False))
            return
        self._send(404, {'ok': False, 'error': 'not found', 'worker_build': WORKER_BUILD, 'api': WORKER_API, 'worker_api': WORKER_API, 'message': 'Worker is running, but this endpoint does not exist.', 'endpoints': status_payload(public=True)['endpoints']})

    def do_POST(self):
        if not self._auth_ok():
            self._send(401, {'ok': False, 'error': 'unauthorized', 'worker_build': WORKER_BUILD, 'api': WORKER_API, 'worker_api': WORKER_API})
            return
        job_id = ''
        started_mono = 0.0
        try:
            payload = self._read_json()
            route = self.path.rstrip('/')
            route = urlparse(route).path.rstrip('/')
            if route == '/api/settings':
                settings = web_save_settings(payload)
                self._send(200, {'ok': True, 'settings': web_public_settings(settings), 'worker_build': WORKER_BUILD, 'api': WORKER_API, 'worker_api': WORKER_API})
                return
            if route == '/api/scan/start':
                result = start_web_scan(payload)
                self._send(200, result)
                return
            if route == '/api/library/clear':
                result = web_clear_queue_database()
                self._send(200, {'ok': True, **result, 'worker_build': WORKER_BUILD, 'api': WORKER_API, 'worker_api': WORKER_API})
                return
            if route == '/api/artwork/search':
                result = start_web_artwork_search(payload)
                self._send(200, result)
                return
            if route == '/api/artwork/import':
                result = web_add_manual_candidate(payload)
                self._send(200, result)
                return
            if route == '/api/artwork/import-link':
                self._send(200, web_import_from_link(payload))
                return
            if route == '/api/releases/search':
                self._send(200, web_search_releases(payload))
                return
            if route == '/api/releases/import':
                self._send(200, web_import_release(payload))
                return
            if route == '/api/artwork/approve':
                result = start_web_approve(payload)
                self._send(200, result)
                return
            if route == '/api/artwork/convert-current':
                result = start_web_convert_current(payload)
                self._send(200, result)
                return
            if route == '/api/artwork/reject':
                result = web_reject_candidate(payload)
                self._send(200, result)
                return
            if route == '/api/artwork/reject-all':
                result = web_reject_all_candidates(payload)
                self._send(200, result)
                return
            if route == '/api/batch/artwork/search':
                result = start_web_batch_artwork_search(payload)
                self._send(200, result)
                return
            if route == '/api/batch/convert-current':
                result = start_web_batch_convert_current(payload)
                self._send(200, result)
                return
            if route == '/api/batch/mark-good':
                result = web_batch_album_simple_action(payload, 'already_good', 'Marked good.', 'web_batch_mark_good')
                self._send(200, result)
                return
            if route == '/api/batch/skip':
                result = web_batch_album_simple_action(payload, 'reviewed_skipped', 'Skipped for now.', 'web_batch_skip')
                self._send(200, result)
                return
            if route == '/api/album/recheck':
                album_key = str(payload.get('album_key') or '').strip()
                result = web_recheck_album(album_key)
                self._send(200, result)
                return
            if route == '/api/album/skip':
                album_key = str(payload.get('album_key') or '').strip()
                result = web_album_simple_action(album_key, 'reviewed_skipped', 'Skipped for now.', 'web_skip_album')
                self._send(200, result)
                return
            if route == '/api/storage/cleanup':
                self._send(200, web_storage_cleanup(payload))
                return
            if route == '/api/jobs/stop':
                self._send(200, request_job_stop(str(payload.get('job_id') or '').strip()))
                return
            if route == '/api/album/ignore':
                self._send(200, web_ignore_album(str(payload.get('album_key') or '').strip()))
                return
            if route == '/api/album/rework':
                self._send(200, web_rework_album(str(payload.get('album_key') or '').strip()))
                return
            if route == '/api/batch/ignore':
                self._send(200, web_batch_album_action(payload, web_ignore_album, 'ignore'))
                return
            if route == '/api/batch/rework':
                self._send(200, web_batch_album_action(payload, web_rework_album, 'rework'))
                return
            if route == '/api/album/mark-good':
                album_key = str(payload.get('album_key') or '').strip()
                result = web_album_simple_action(album_key, 'already_good', 'Marked good.', 'web_mark_good')
                self._send(200, result)
                return
            if route == '/api/backup/restore':
                result = start_web_restore_backup(payload)
                self._send(200, result)
                return
            if route == '/api/maintenance/clean-stale-candidates':
                result = web_cleanup_stale_candidates()
                self._send(200, {'worker_build': WORKER_BUILD, 'api': WORKER_API, 'worker_api': WORKER_API, **result})
                return
            if route == '/api/maintenance/repair-queue':
                result = start_web_repair_queue(payload)
                self._send(200, {'worker_build': WORKER_BUILD, 'api': WORKER_API, 'worker_api': WORKER_API, **result})
                return
            if route == '/path-check':
                album_folder = safe_path(payload.get('album_folder') or '')
                result = path_check(album_folder, requested_album_folder=str(payload.get('album_folder') or ''))
                self._send(200, {'ok': True, 'result': result, 'worker_build': WORKER_BUILD, 'api': WORKER_API, 'worker_api': WORKER_API})
                return
            if route == '/scan-library':
                scan_payload = dict(payload)
                scan_payload['album_folder'] = scan_payload.get('library_root') or ''
                job_id, started_mono, _album = begin_job('scan-library', scan_payload)
                result = scan_library_job(payload, job_id=job_id)
                worker = finish_job(job_id, started_mono, True, result=result)
                result['remote_worker'] = True
                result['remote_worker_job_id'] = job_id
                result['remote_worker_build'] = WORKER_BUILD
                result['remote_worker_api'] = WORKER_API
                result['remote_worker_duration_seconds'] = worker.get('duration_seconds')
                self._send(200, {'ok': True, 'result': result, 'worker': worker})
                return
            if route == '/embed':
                # Retired: the old Mac app sent any folder here and the cover was
                # written into everything below it, with none of the web app's
                # checks. All embedding now goes through the web app.
                self._send(410, {'ok': False, 'error': 'The Mac app embed endpoint has been retired. Use the web app.',
                                 'worker_build': WORKER_BUILD, 'api': WORKER_API, 'worker_api': WORKER_API})
                return
            if route == '/deep-check':
                job_id, started_mono, album_folder = begin_job('deep-check', payload)
                target = int(payload.get('target_size') or 1000)
                result = deep_check(Path(album_folder), target, problem_files=bool(payload.get('problem_files')))
                worker = finish_job(job_id, started_mono, True, result=result)
                self._send(200, {'ok': True, **result, 'worker': worker})
                return
            self._send(404, {'ok': False, 'error': 'not found', 'worker_build': WORKER_BUILD, 'api': WORKER_API, 'worker_api': WORKER_API})
        except WorkerBusyError as exc:
            self._send(409, {'ok': False, 'error': str(exc), 'busy': True, 'status': status_payload(public=False)})
        except ValueError as exc:
            # Something the user can fix (a bad link, an album that's gone): not a server fault.
            if job_id:
                finish_job(job_id, started_mono, False, error=str(exc))
            self._send(400, {'ok': False, 'error': str(exc), 'mixed_albums': isinstance(exc, MixedAlbumsError),
                             'worker_build': WORKER_BUILD, 'api': WORKER_API, 'worker_api': WORKER_API})
        except Exception as exc:
            if job_id:
                finish_job(job_id, started_mono, False, error=str(exc))
            self._send(500, {'ok': False, 'error': str(exc), 'worker_build': WORKER_BUILD, 'api': WORKER_API, 'worker_api': WORKER_API})

    def log_message(self, fmt, *args):
        if os.environ.get('AMW_VERBOSE'):
            super().log_message(fmt, *args)


if __name__ == '__main__':
    BACKUP_ROOT.mkdir(parents=True, exist_ok=True)
    DATA_ROOT.mkdir(parents=True, exist_ok=True)
    init_web_db()
    print(f'{VERSION} listening on {HOST}:{PORT}', flush=True)
    print('Music roots: ' + ', '.join(str(x) for x in MUSIC_ROOTS), flush=True)
    print(f'Web UI: http://{HOST}:{PORT}/app/  Data: {DATA_ROOT}', flush=True)
    print(UPDATE_HINT, flush=True)
    if token_warning():
        print('WARNING: ' + token_warning(), flush=True)
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()
