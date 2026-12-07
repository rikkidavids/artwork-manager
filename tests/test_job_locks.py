"""Album job locks: approve may overlap that album's search, nothing else may."""
import pytest


def test_approve_can_run_during_same_album_search(nas):
    mod, music = nas
    folder = music / 'A' / 'B'
    folder.mkdir(parents=True)
    payload = {'album_folder': str(folder), 'album_key': 'k'}

    search_id, t0, _ = mod.begin_job('artwork-search', payload)
    approve_id, t1, _ = mod.begin_job('approve-embed', payload)

    with pytest.raises(mod.WorkerBusyError):
        mod.begin_job('artwork-search', payload)      # no second search
    with pytest.raises(mod.WorkerBusyError):
        mod.begin_job('approve-embed', payload)       # no second approve
    with pytest.raises(mod.WorkerBusyError):
        mod.begin_job('convert-current', payload)     # no file rewrites

    mod.finish_job(approve_id, t1, True)
    with pytest.raises(mod.WorkerBusyError):
        mod.begin_job('convert-current', payload)     # search still holds the album
    mod.finish_job(search_id, t0, True)
    other_id, t2, _ = mod.begin_job('convert-current', payload)
    mod.finish_job(other_id, t2, True)
    assert str(folder) not in mod.ACTIVE_ALBUMS


def test_search_cannot_start_while_approving(nas):
    mod, music = nas
    folder = music / 'A' / 'C'
    folder.mkdir(parents=True)
    payload = {'album_folder': str(folder), 'album_key': 'k2'}
    approve_id, t0, _ = mod.begin_job('approve-embed', payload)
    with pytest.raises(mod.WorkerBusyError):
        mod.begin_job('artwork-search', payload)
    mod.finish_job(approve_id, t0, True)


def test_batch_locks_every_album_and_nested_folders_clash(nas):
    mod, music = nas
    a, b, c = (str(music / n) for n in ('A/One', 'A/Two', 'A/Three'))
    for f in (a, b, c):
        __import__('os').makedirs(f, exist_ok=True)
    job, mono, _ = mod.begin_job('batch-convert-current', {'album_folder': a, 'lock_folders': [a, b, c]})
    try:
        import pytest
        with pytest.raises(mod.WorkerBusyError):
            mod.begin_job('approve-embed', {'album_folder': c})
        with pytest.raises(mod.WorkerBusyError):
            mod.begin_job('restore-backup', {'album_folder': str(music / 'A')})  # contains the batch's albums
        ok, mono2, _ = mod.begin_job('scan-library', {'album_folder': str(music)})  # scans only read
        mod.finish_job(ok, mono2, True)
    finally:
        mod.finish_job(job, mono, True)
    again, mono3, _ = mod.begin_job('approve-embed', {'album_folder': c})
    mod.finish_job(again, mono3, True)
    assert not mod.ACTIVE_ALBUMS and not mod.JOB_LOCKED_FOLDERS
