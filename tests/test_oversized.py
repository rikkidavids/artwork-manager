"""Covers far bigger than the embed limit are flagged 'Too Big' and Resize Current fixes them."""
import time

from conftest import jpeg


def _wait_idle(mod):
    end = time.time() + 20
    while time.time() < end:
        with mod.JOB_LOCK:
            if not mod.ACTIVE_JOBS:
                return
        time.sleep(0.05)


def _scan(mod):
    mod.start_web_scan({'resume': False})
    _wait_idle(mod)
    return mod.web_query_albums({})['albums'][0]


def test_oversized_cover_is_flagged_and_resized(nas, make_album):
    mod, music = nas
    make_album(music, 'DJ/Big', {'': jpeg((3000, 3000))})
    mod.web_save_settings({'preferred_artwork_size': 1200, 'max_embedded_artwork_size': 0})
    album = _scan(mod)
    assert album['status'] == 'oversized_artwork'
    assert album['bucket'] == 'Needs Work'
    assert 'bigger than 1200' in album['status_reason']
    result = mod.web_convert_current_artwork(album['album_key'])
    assert result['ok']
    after = mod.web_get_album(album['album_key'])
    assert (after['width'], after['height']) == (1200, 1200)
    assert after['status'] == 'already_good'


def test_close_enough_and_setting_off_stay_good(nas, make_album):
    mod, music = nas
    make_album(music, 'DJ/Near', {'': jpeg((1210, 1210))})
    mod.web_save_settings({'preferred_artwork_size': 1200, 'max_embedded_artwork_size': 0})
    album = _scan(mod)
    assert album['status'] == 'already_good', 'a few pixels over is fine'
    mod.web_save_settings({'max_embedded_artwork_size': 1000})
    assert mod.web_get_album(album['album_key'])['status'] == 'oversized_artwork'
    mod.web_save_settings({'flag_oversized_artwork': False})
    assert mod.web_get_album(album['album_key'])['status'] == 'already_good'


def test_small_covers_are_never_enlarged(nas):
    mod, _music = nas
    from conftest import jpeg
    out, _ = mod.prepare_jpeg_bytes_from_bytes(jpeg((600, 600)), max_size=1200, make_square=True)
    assert mod.image_dimensions_from_bytes(out) == (600, 600)
    out, _ = mod.prepare_jpeg_bytes_from_bytes(jpeg((3000, 3000)), max_size=1200, make_square=True)
    assert mod.image_dimensions_from_bytes(out) == (1200, 1200)
    out, _ = mod.prepare_jpeg_bytes_from_bytes(jpeg((800, 600)), max_size=1200, make_square=True)
    assert mod.image_dimensions_from_bytes(out) == (800, 800)
