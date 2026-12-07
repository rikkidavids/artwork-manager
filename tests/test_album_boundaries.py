"""One cover must only ever reach one album's tracks.

A report: every album by one artist ended up with the same picture. Older
builds treated Artist/Albums/<album> and an artist folder holding a loose track
as a single album, and embedding walked every subfolder.
"""
import shutil
import time

import pytest
from conftest import jpeg


def _wait(mod):
    end = time.time() + 20
    while time.time() < end:
        with mod.JOB_LOCK:
            if not mod.ACTIVE_JOBS:
                return
        time.sleep(0.05)


def _scan(mod, resume=False):
    mod.start_web_scan({'resume': resume})
    _wait(mod)
    return {a['album_path'].split('/music/')[-1]: a for a in mod.web_query_albums({})['albums']}


def _covers(folder):
    """Embedded picture bytes for every track directly in the folder."""
    from mutagen.flac import FLAC
    return {p.name: (FLAC(p).pictures[0].data if FLAC(p).pictures else b'') for p in sorted(folder.rglob('*.flac'))}


def test_each_nested_album_is_its_own_album(nas, make_album):
    mod, music = nas
    make_album(music, 'Prodigy/Albums/Charly', {'': jpeg((300, 300))})
    make_album(music, 'Prodigy/Albums/Experience', {'': jpeg((300, 300))})
    make_album(music, 'Shadow/Endtroducing', {'': jpeg((300, 300))})
    make_album(music, 'Shadow/Private Press', {'': jpeg((300, 300))})
    shutil.copy(next((music / 'Shadow/Endtroducing').glob('*.flac')), music / 'Shadow' / 'loose single.flac')
    make_album(music, 'Pink Floyd/The Wall', {'CD1': jpeg((300, 300)), 'CD2': jpeg((300, 300))})
    albums = _scan(mod)
    assert set(albums) == {
        'Prodigy/Albums/Charly', 'Prodigy/Albums/Experience',
        'Shadow', 'Shadow/Endtroducing', 'Shadow/Private Press',
        'Pink Floyd/The Wall',
    }
    assert albums['Shadow']['track_count'] == 1, 'the loose track only, not every album below it'
    assert albums['Pink Floyd/The Wall']['track_count'] == 4, 'disc folders still belong to their album'
    assert albums['Prodigy/Albums/Charly']['notes']['folder_album'] == 'Charly'


def test_embedding_the_artist_folder_never_touches_its_albums(nas, make_album):
    mod, music = nas
    make_album(music, 'Shadow/Endtroducing', {'': jpeg((300, 300))})
    shutil.copy(next((music / 'Shadow/Endtroducing').glob('*.flac')), music / 'Shadow' / 'loose single.flac')
    albums = _scan(mod)
    before = _covers(music / 'Shadow/Endtroducing')
    key = albums['Shadow']['album_key']
    cid = mod.web_add_manual_candidate({'album_key': key, 'image_b64': __import__('base64').b64encode(jpeg((1200, 1200))).decode(), 'filename': 'x.jpg'})['candidate_id']
    mod.web_approve_candidate(key, cid)
    assert _covers(music / 'Shadow/Endtroducing') == before, 'the album folder below was not changed'


def test_old_merged_entries_are_removed_by_a_full_scan(nas, make_album):
    mod, music = nas
    make_album(music, 'Prodigy/Albums/Charly', {'': jpeg((300, 300))})
    _scan(mod)
    # Simulate the row an older build created for the merged folder.
    with mod.db_connect() as conn:
        conn.execute("INSERT INTO albums (album_key, album_path, artist, album, status) VALUES (?, ?, 'Prodigy', 'Albums', 'needs_review')",
                     ('oldmerged', str(music / 'Prodigy/Albums')))
    albums = _scan(mod, resume=True)
    assert 'Prodigy/Albums' not in albums and 'Prodigy/Albums/Charly' in albums
    assert any(e['action'] == 'web_remove_vanished_albums' for e in mod.web_history_page({})['entries'])


def test_nothing_removed_when_most_of_the_library_is_missing(nas, make_album):
    mod, music = nas
    for i in range(30):
        make_album(music, f'Artist{i}/Album', {'': jpeg((300, 300))})
    _scan(mod)
    for i in range(25):
        shutil.rmtree(music / f'Artist{i}')
    albums = _scan(mod, resume=True)
    assert len(albums) == 30, 'a mostly-missing library looks like an unmounted share, so nothing is removed'


def test_mixed_album_tags_stop_the_embed(nas, make_album):
    mod, music = nas
    folder = make_album(music, 'Various/Dump', {'': jpeg((300, 300))}, tracks=4)
    from mutagen.flac import FLAC
    for i, path in enumerate(sorted(folder.glob('*.flac'))):
        tags = FLAC(path)
        tags['album'] = 'First Album' if i < 2 else 'Second Album'
        tags.save()
    albums = _scan(mod)
    key = albums['Various/Dump']['album_key']
    album = mod.web_get_album(key)
    with pytest.raises(mod.MixedAlbumsError):
        mod.web_check_single_album(album)
    mod.web_check_single_album(album, {'allow_mixed_albums': True})
    # Disc suffixes don't count as different albums.
    for i, path in enumerate(sorted(folder.glob('*.flac'))):
        tags = FLAC(path)
        tags['album'] = 'Big Album (Disc 1)' if i < 2 else 'Big Album [CD 2]'
        tags.save()
    mod.web_check_single_album(album)


def test_resize_keeps_each_discs_own_picture(nas, make_album):
    mod, music = nas
    from PIL import Image
    import io

    def coloured(colour, size=2000):
        buf = io.BytesIO()
        Image.new('RGB', (size, size), colour).save(buf, 'JPEG')
        return buf.getvalue()

    make_album(music, 'Band/Double', {'CD1': coloured((200, 0, 0)), 'CD2': coloured((0, 0, 200))})
    mod.web_save_settings({'preferred_artwork_size': 1000, 'max_embedded_artwork_size': 0})
    albums = _scan(mod)
    key = albums['Band/Double']['album_key']
    mod.web_convert_current_artwork(key)
    from mutagen.flac import FLAC
    for disc, expect_red in (('CD1', True), ('CD2', False)):
        for path in sorted((music / 'Band/Double' / disc).glob('*.flac')):
            img = Image.open(io.BytesIO(FLAC(path).pictures[0].data))
            assert img.size == (1000, 1000)
            r, g, b = img.convert('RGB').getpixel((10, 10))
            assert (r > b) == expect_red, f'{disc} kept its own picture'


def test_no_folder_cover_written_over_other_albums(nas, make_album):
    mod, music = nas
    make_album(music, 'Shadow/Endtroducing', {'': jpeg((300, 300))})
    shutil.copy(next((music / 'Shadow/Endtroducing').glob('*.flac')), music / 'Shadow' / 'loose single.flac')
    mod.web_save_settings({'save_approved_artwork_to_album_folder': True})
    albums = _scan(mod)
    key = albums['Shadow']['album_key']
    cid = mod.web_add_manual_candidate({'album_key': key, 'image_b64': __import__('base64').b64encode(jpeg((1200, 1200))).decode(), 'filename': 'x.jpg'})['candidate_id']
    result = mod.web_approve_candidate(key, cid)
    assert not (music / 'Shadow' / 'cover.jpg').exists()
    assert 'skipped' in result['result']['album_artwork_copy']


def test_old_spread_embed_is_flagged_and_restores_every_album(nas, make_album, monkeypatch):
    """Simulate the old bug: one embed wrote into two albums. Safety lists it and Restore fixes both."""
    mod, music = nas
    make_album(music, 'Prodigy/Albums/Charly', {'': jpeg((300, 300))})
    make_album(music, 'Prodigy/Albums/Experience', {'': jpeg((310, 310))})
    _scan(mod)
    before = {**_covers(music / 'Prodigy/Albums/Charly'), **{('E' + k): v for k, v in _covers(music / 'Prodigy/Albums/Experience').items()}}
    files = sorted((music / 'Prodigy/Albums').rglob('*.flac'))
    result = {'album_folder': str(music / 'Prodigy/Albums'), 'failed': []}
    # Rewrite the result the way an old build would have recorded it: every file under Prodigy/Albums.
    stamp = mod.backup_stamp()
    old_backups = [{'file': str(f), 'backup': mod.backup_file(f, 'oldmerged2', album_folder=music / 'Prodigy/Albums', stamp=stamp)} for f in files]
    for f in files:
        mod.embed_file(f, *mod.prepare_jpeg_bytes_from_bytes(jpeg((1200, 1200))))
    mod.web_add_history('oldmerged', 'web_approve_embed', {'result': {**result, 'backups': old_backups, 'updated': len(files), 'total': len(files)}})
    listing = mod.web_list_backup_history()
    assert listing['spread_count'] == 1
    bad = [b for b in listing['backups'] if len(b['album_folders']) == 2][0]
    out = mod.web_restore_backup_history(bad['history_id'])
    assert out['restored'] == len(files)
    after = {**_covers(music / 'Prodigy/Albums/Charly'), **{('E' + k): v for k, v in _covers(music / 'Prodigy/Albums/Experience').items()}}
    assert after == before
    assert mod.web_list_backup_history()['spread_count'] == 0
