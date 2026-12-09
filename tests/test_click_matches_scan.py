"""Clicking an album (which runs a closer file check) must agree with the scan."""
import time

from conftest import jpeg


def _wait(mod):
    end = time.time() + 20
    while time.time() < end:
        with mod.JOB_LOCK:
            if not mod.ACTIVE_JOBS:
                return
        time.sleep(0.05)


def _scan(mod):
    mod.start_web_scan({'resume': False})
    _wait(mod)
    return mod.web_query_albums({})['albums'][0]


def test_missing_cover_jpg_stays_convert_after_clicking(nas, make_album):
    mod, music = nas
    make_album(music, 'Prodigy/Charly', {'': jpeg((1200, 1200))})
    mod.web_save_settings({'preferred_artwork_size': 1200, 'save_approved_artwork_to_album_folder': True})
    album = _scan(mod)
    assert album['status'] == 'incompatible_artwork'
    mod.web_album_problem_files(album['album_key'])  # what clicking the album does
    assert mod.web_get_album(album['album_key'])['status'] == 'incompatible_artwork', 'no vanishing on click'
    mod.web_convert_current_artwork(album['album_key'])
    assert (music / 'Prodigy/Charly/cover.jpg').is_file()
    mod.web_album_problem_files(album['album_key'])
    assert mod.web_get_album(album['album_key'])['bucket'] == 'Done'
    assert _scan(mod)['bucket'] == 'Done', 'and the next scan agrees'


def test_clicking_keeps_mark_good(nas, make_album):
    mod, music = nas
    make_album(music, 'A/Low', {'': jpeg((500, 500))})
    album = _scan(mod)
    mod.web_album_simple_action(album['album_key'], 'already_good', 'Marked good.', 'web_mark_good')
    mod.web_album_problem_files(album['album_key'])
    assert mod.web_get_album(album['album_key'])['bucket'] == 'Done'
    assert _scan(mod)['bucket'] == 'Done'
