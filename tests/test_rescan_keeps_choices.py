"""A rescan must not undo what you decided: Mark Good, covers waiting for review, Undo history."""
import base64
import time

from conftest import jpeg


def _wait(mod):
    end = time.time() + 20
    while time.time() < end:
        with mod.JOB_LOCK:
            if not mod.ACTIVE_JOBS:
                return
        time.sleep(0.05)


def _full_scan(mod):
    mod.start_web_scan({'resume': False})
    _wait(mod)


def _only(mod):
    return mod.web_query_albums({})['albums'][0]


def test_mark_good_survives_a_full_rescan(nas, make_album):
    mod, music = nas
    make_album(music, 'A/Low', {'': jpeg((500, 500))})
    _full_scan(mod)
    key = _only(mod)['album_key']
    assert _only(mod)['bucket'] == 'Needs Work'
    mod.web_album_simple_action(key, 'already_good', 'Marked good.', 'web_mark_good')
    _full_scan(mod)
    assert _only(mod)['status'] == 'already_good'
    assert _only(mod)['bucket'] == 'Done'


def test_mark_good_is_dropped_when_the_cover_changes(nas, make_album):
    mod, music = nas
    folder = make_album(music, 'A/Low', {'': jpeg((500, 500))})
    _full_scan(mod)
    key = _only(mod)['album_key']
    mod.web_album_simple_action(key, 'already_good', 'Marked good.', 'web_mark_good')
    from mutagen.flac import FLAC, Picture
    for path in folder.glob('*.flac'):
        tags = FLAC(path)
        tags.clear_pictures()
        pic = Picture(); pic.type = 3; pic.mime = 'image/jpeg'; pic.data = jpeg((400, 400))
        tags.add_picture(pic)
        tags.save()
    _full_scan(mod)
    assert _only(mod)['bucket'] == 'Needs Work'


def test_options_waiting_and_undo_survive_a_rescan(nas, make_album):
    mod, music = nas
    make_album(music, 'A/Review', {'': jpeg((500, 500))})
    _full_scan(mod)
    key = _only(mod)['album_key']
    mod.web_add_manual_candidate({'album_key': key, 'image_b64': base64.b64encode(jpeg((1200, 1200))).decode(), 'filename': 'x.jpg'})
    assert _only(mod)['bucket'] == 'Review'
    _full_scan(mod)
    assert _only(mod)['bucket'] == 'Review', 'still has a cover waiting for review'

    cid = mod.web_list_candidates(key)[0]['id']
    mod.web_approve_candidate(key, cid)
    assert mod.web_get_album(key)['notes'].get('last_approval')
    mod.start_web_scan({'resume': True})  # files changed, so this album is re-read
    _wait(mod)
    assert mod.web_get_album(key)['notes'].get('last_approval'), 'Undo Last Embed still available'


def test_batch_actions_skip_albums_they_dont_apply_to(nas, make_album):
    mod, music = nas
    make_album(music, 'A/Good', {'': jpeg((1000, 1000))})
    make_album(music, 'A/Low', {'': jpeg((500, 500))})
    _full_scan(mod)
    albums = {a['album']: a for a in mod.web_query_albums({})['albums']}
    good, low = albums['Good']['album_key'], albums['Low']['album_key']
    out = mod.web_batch_album_simple_action({'album_keys': [good, low]}, 'reviewed_skipped', 'Skipped.', 'web_batch_skip')
    assert out['updated'] == 1
    assert mod.web_get_album(good)['status'] == 'already_good', 'a finished album is not turned into Skipped'
    import pytest
    with pytest.raises(ValueError):
        mod.start_web_batch_convert_current({'album_keys': [good]})
