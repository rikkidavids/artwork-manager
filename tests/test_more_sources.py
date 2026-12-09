"""Bandcamp, fanart.tv, Last.fm and bigger Deezer covers, against fake replies."""
import io
import json

import pytest
import requests
from PIL import Image


def _jpeg(size):
    buf = io.BytesIO()
    Image.new('RGB', (size, size), (30, 60, 90)).save(buf, 'JPEG')
    return buf.getvalue()


class _Resp:
    def __init__(self, status=200, data=None, content=b'', ctype='application/json'):
        self.status_code = status
        self._data = data
        self.content = content or (json.dumps(data).encode() if data is not None else b'')
        self.headers = {'Content-Type': ctype}
        self.text = self.content.decode('latin-1')

    def json(self):
        if self._data is None:
            raise ValueError('no json')
        return self._data


@pytest.fixture
def fake_web(monkeypatch):
    routes = {}
    calls = []

    def handler(url, method):
        calls.append((method, url))
        for prefix, reply in routes.items():
            if url.startswith(prefix):
                return reply(url) if callable(reply) else reply
        return _Resp(404, {})

    monkeypatch.setattr(requests.Session, 'get', lambda self, url, **kw: handler(url, 'GET'))
    monkeypatch.setattr(requests.Session, 'post', lambda self, url, **kw: handler(url, 'POST'))
    return routes, calls


ALBUM = {'album_key': 'k1', 'artist': 'Hunter Root', 'album': 'Crooked Home', 'year': '2025'}
SETTINGS = {'preferred_artwork_size': 1200, 'scan_min_artwork_size': 1200, 'target_size_match_mode': 'lenient'}


def test_bandcamp_takes_the_biggest_copy(nas, fake_web):
    mod, _ = nas
    routes, calls = fake_web
    routes[mod.BANDCAMP_SEARCH_URL] = _Resp(data={'auto': {'results': [
        {'type': 'a', 'id': 1, 'art_id': 123, 'name': 'Crooked Home', 'band_name': 'Hunter Root', 'item_url_path': 'https://hunterroot.bandcamp.com/album/crooked-home'},
        {'type': 'a', 'id': 2, 'art_id': 456, 'name': 'Something Else', 'band_name': 'Other Band'},
    ]}})
    routes['https://f4.bcbits.com/img/a0000000123_0.jpg'] = _Resp(content=_jpeg(3000), ctype='image/jpeg')
    out = mod.web_bandcamp_candidates(ALBUM, 5, SETTINGS)
    assert len(out) == 1, 'only the matching album'
    assert out[0]['source'] == 'Bandcamp' and out[0]['width'] == 3000
    assert not any('a0000000456' in url for _m, url in calls), 'the other album is never downloaded'


def test_fanart_uses_the_musicbrainz_release_group(nas, fake_web, monkeypatch):
    mod, _ = nas
    routes, _calls = fake_web
    monkeypatch.setattr(mod, 'web_mb_search_releases', lambda *a, **k: [{'id': 'r1', 'release-group': {'id': 'rg-1'}}])
    routes['https://webservice.fanart.tv/v3/music/albums/rg-1'] = _Resp(data={'albums': {'rg-1': {'albumcover': [
        {'url': 'https://assets.fanart.tv/a.jpg', 'likes': '1'},
        {'url': 'https://assets.fanart.tv/b.jpg', 'likes': '5'},
    ]}}})
    routes['https://assets.fanart.tv/'] = _Resp(content=_jpeg(1400), ctype='image/jpeg')
    assert mod.web_fanart_candidates(ALBUM, 5, SETTINGS) == [], 'no key, no search'
    out = mod.web_fanart_candidates(ALBUM, 5, {**SETTINGS, 'fanart_api_key': 'k'})
    assert [c['source_url'] for c in out] == ['https://assets.fanart.tv/b.jpg', 'https://assets.fanart.tv/a.jpg'], 'most liked first'


def test_lastfm_asks_for_the_original_upload(nas, fake_web):
    mod, _ = nas
    routes, _calls = fake_web
    routes['https://ws.audioscrobbler.com/2.0/'] = _Resp(data={'album': {
        'name': 'Crooked Home', 'artist': 'Hunter Root', 'url': 'https://www.last.fm/music/x',
        'image': [{'#text': 'https://lastfm.freetls.fastly.net/i/u/34s/abc.png', 'size': 'small'},
                  {'#text': 'https://lastfm.freetls.fastly.net/i/u/300x300/abc.png', 'size': 'mega'}],
    }})
    routes['https://lastfm.freetls.fastly.net/i/u/abc.png'] = _Resp(content=_jpeg(1500), ctype='image/png')
    out = mod.web_lastfm_candidates(ALBUM, 5, {**SETTINGS, 'lastfm_api_key': 'k'})
    assert len(out) == 1 and out[0]['source_url'] == 'https://lastfm.freetls.fastly.net/i/u/abc.png'


def test_deezer_prefers_its_bigger_copy(nas, fake_web):
    mod, _ = nas
    routes, _calls = fake_web
    xl = 'https://cdn-images.dzcdn.net/images/cover/abc/1000x1000-000000-80-0-0.jpg'
    routes['https://api.deezer.com/search/album'] = _Resp(data={'data': [
        {'id': 9, 'title': 'Crooked Home', 'artist': {'name': 'Hunter Root'}, 'cover_xl': xl, 'cover_big': '', 'cover_medium': ''},
    ]})
    routes[xl.replace('1000x1000', '1800x1800')] = _Resp(content=_jpeg(1800), ctype='image/jpeg')
    routes[xl] = _Resp(content=_jpeg(1000), ctype='image/jpeg')
    out = mod.web_deezer_candidates(ALBUM, 5, {**SETTINGS, 'scan_min_artwork_size': 1000})
    assert [c['width'] for c in out] == [1800], 'the same cover is not offered twice'


def test_keys_are_never_sent_back_and_sources_need_them(nas):
    mod, _ = nas
    mod.web_save_settings({'fanart_api_key': 'secret-1', 'lastfm_api_key': 'secret-2'})
    public = mod.web_public_settings(mod.web_get_settings())
    assert public['fanart_api_key'] == '' and public['fanart_api_key_set'] is True
    assert public['lastfm_api_key'] == '' and public['lastfm_api_key_set'] is True
    settings = mod.web_get_settings()
    assert mod.web_provider_ready('fanart', settings) and mod.web_provider_ready('bandcamp', settings)
    mod.web_save_settings({'fanart_api_key_clear': True})
    assert not mod.web_provider_ready('fanart', mod.web_get_settings())
    assert mod.web_provider_order({'provider_order': ['discogs', 'deezer']})[:2] == ['discogs', 'deezer'], 'saved order kept, new sources added after'
