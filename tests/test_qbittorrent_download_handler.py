# coding=utf-8
"""qBittorrent status failures and scoped post-processing resource resolution."""
from __future__ import unicode_literals

import os
from types import SimpleNamespace

from medusa import providers
from medusa.clients.torrent.qbittorrent import QBittorrentAPI
from medusa.helper.exceptions import DownloadClientConnectionException
from medusa.process_tv import PostProcessQueueItem, ProcessResult
from medusa.schedulers import download_handler as module

from mock import Mock

import pytest

HOST = 'http://localhost/'
LOGIN_URL = HOST + 'api/v2/auth/login'
VERSION_URL = HOST + 'api/v2/app/webapiVersion'
INFO_URL = HOST + 'api/v2/torrents/info'
HASH = 'a' * 40
V2_HASH = '0123456789abcdef' * 4
OTHER_HASH = 'b' * 40
RESOURCE = 'Show.S01E01'


@pytest.fixture
def qbit(requests_mock):
    requests_mock.post(LOGIN_URL, text='Ok.', status_code=200)
    requests_mock.get(VERSION_URL, text='2.15.1')
    return QBittorrentAPI(host=HOST)


@pytest.fixture
def handler(monkeypatch):
    database = Mock()
    database.select.return_value = []
    monkeypatch.setattr(module.db, 'DBConnection', Mock(return_value=database))
    monkeypatch.setattr(module.ws, 'Message', Mock())
    for key, value in {
        'USE_TORRENTS': True, 'TORRENT_METHOD': 'qbittorrent', 'USE_NZBS': False,
        'TORRENT_SEED_ACTION': 'pause', 'TORRENT_SEED_RATIO': 2,
        'PROCESS_METHOD': 'copy', 'USE_SPECIFIC_PROCESS_METHOD': False,
        'USE_FAILED_DOWNLOADS': True, 'DELETE_FAILED': False,
        'POSTPONE_IF_SYNC_FILES': False, 'POSTPONE_IF_NO_SUBS': False,
        'TV_DOWNLOAD_DIR': '', 'showList': [],
    }.items():
        monkeypatch.setattr(module.app, key, value)
    queue = Mock()
    monkeypatch.setattr(module.app, 'post_processor_queue_scheduler', SimpleNamespace(action=queue))
    return SimpleNamespace(worker=module.DownloadHandler(), db=database, queue=queue)


def torrent(**overrides):
    record = {
        'hash': HASH,
        'state': 'uploading',
        'ratio': 1.0,
        'progress': 1.0,
        'downloaded': 100,
        'size': 100,
        'save_path': '/downloads',
        'content_path': '/downloads/' + RESOURCE,
    }
    record.update(overrides)
    return record


def without(record, key):
    record = dict(record)
    record.pop(key)
    return record


def history_row(**overrides):
    row = {
        'info_hash': HASH, 'resource': RESOURCE, 'client_status': 128,
        'provider': 'Test Provider', 'part_of_batch': False,
        'indexer_id': 1, 'showid': 42, 'season': 1, 'episode': 2,
    }
    row.update(overrides)
    return row


def selected_file_processor(monkeypatch):
    processor_class = Mock(return_value=Mock(_output=[], **{'process.return_value': True}))
    failed_handler = Mock()
    history_update = Mock()
    monkeypatch.setattr('medusa.process_tv.post_processor.PostProcessor', processor_class)
    monkeypatch.setattr(ProcessResult, 'already_postprocessed', Mock(return_value=False))
    monkeypatch.setattr(ProcessResult, 'process_failed', failed_handler)
    monkeypatch.setattr(PostProcessQueueItem, 'update_resource', history_update)
    return processor_class, failed_handler, history_update


@pytest.mark.parametrize('response', [
    {'status_code': 500},
    {'status_code': 403},
    {'status_code': 206, 'json': []},
    {'status_code': 206, 'json': [torrent(hash=OTHER_HASH)]},
    {'status_code': 204, 'text': ''},
    {'text': '<html>login</html>'},
    {'json': {'error': 'unexpected'}},
    {'json': [{'state': 'uploading'}]},
    {'json': [None]},
    {'json': ['torrent']},
])
def test_incomplete_snapshot_is_unknown_not_absence(requests_mock, qbit, response):
    """HTTP errors, partial 206 responses and malformed snapshots must not look like a removed torrent."""
    requests_mock.get(INFO_URL, **response)
    with pytest.raises(DownloadClientConnectionException):
        qbit.get_status(HASH)


@pytest.mark.parametrize('bad_hash', [
    '',
    None,
    12345,
    'aabbcc',
    'a' * 39,
    'a' * 41,
    'a' * 63,
    'a' * 65,
    ' ' + HASH,
    HASH + ' ',
    HASH + '\n',
    'a' * 20 + ' ' + 'a' * 19,
    'g' * 40,
    'z' * 64,
    '0x' + 'a' * 38,
])
def test_malformed_or_partial_hash_is_unknown_and_does_not_retire_history(
        requests_mock, qbit, handler, bad_hash):
    """Truncated, whitespace-padded or non-hex hashes must never retire history."""
    requests_mock.get(INFO_URL, json=[torrent(hash=bad_hash)])
    handler.db.select.return_value = [history_row()]

    with pytest.raises(DownloadClientConnectionException):
        qbit.get_status(HASH)

    handler.worker._clean(qbit)
    handler.db.action.assert_not_called()


@pytest.mark.parametrize('valid_hash', [HASH, HASH.upper(), V2_HASH, V2_HASH.upper()])
def test_valid_v1_and_v2_hex_hashes_accepted(requests_mock, qbit, valid_hash):
    """Full 40-char v1 and 64-char v2 hex hashes are accepted."""
    requests_mock.get(INFO_URL, json=[torrent(hash=valid_hash)])
    status = qbit.get_status(valid_hash.lower())
    assert status is not None
    assert status.resource == RESOURCE


def test_get_status_validates_snapshot_once(requests_mock, qbit, monkeypatch):
    """Avoid validating the full torrent snapshot twice per status lookup."""
    info = requests_mock.get(INFO_URL, json=[torrent()])
    validate = Mock(wraps=qbit._validate_torrents)
    monkeypatch.setattr(qbit, '_validate_torrents', validate)

    snapshot = qbit.build_status_snapshot()
    assert qbit.get_status(HASH, snapshot=snapshot) is not None
    assert qbit.get_status(HASH, snapshot=snapshot) is not None
    assert validate.call_count == info.call_count == 1

    # Direct reads must not reuse a previous caller's snapshot.
    assert qbit.get_status(HASH) is not None
    assert qbit.get_status(HASH) is not None
    assert validate.call_count == info.call_count == 3


@pytest.mark.parametrize('record', [
    without(torrent(), 'state'),
    without(torrent(), 'ratio'),
    without(torrent(), 'save_path'),
    torrent(state=None),
    torrent(ratio='not-a-number'),
    torrent(ratio='nan'),
    torrent(ratio='NaN'),
    torrent(ratio='inf'),
    torrent(ratio='-inf'),
    torrent(ratio='1e500'),
    torrent(ratio=-0.1),
    torrent(ratio=True),
    torrent(ratio=None),
    torrent(progress='not-a-number'),
    torrent(progress='nan'),
    torrent(progress='inf'),
    torrent(progress='-inf'),
    torrent(progress='1e500'),
    torrent(progress=-0.01),
    torrent(progress=1.01),
    torrent(progress=100),
    torrent(progress=True),
    torrent(progress=None, downloaded='not-a-number'),
    torrent(progress=None, downloaded='nan', size=100),
    torrent(progress=None, downloaded='inf', size=100),
    torrent(progress=None, downloaded=-1, size=100),
    torrent(progress=None, downloaded=101, size=100),
    torrent(progress=None, downloaded=1, size=0),
    torrent(progress=None, downloaded=10, size=-1),
    torrent(progress=None, downloaded=10, size='nan'),
    torrent(progress=None, downloaded=10, size='1e500'),
    torrent(progress=None, downloaded=10, size=None),
    torrent(progress=None, downloaded=None, size=100),
    torrent(progress=None, downloaded=True, size=100),
    torrent(save_path=''),
    torrent(save_path='/downloads/../tv'),
    torrent(content_path='/downloads/../secret'),
    torrent(content_path='/downloads/./secret'),
    torrent(content_path='/downloads/'),
    torrent(content_path='/downloads'),
    torrent(content_path='/other/Show.S01E01.mkv'),
    torrent(content_path='/downloads_other/Show.S01E01.mkv'),
    torrent(content_path='/downloads/nested/Show.S01E01.mkv'),
    torrent(content_path='Show.S01E01.mkv'),
    torrent(content_path='..'),
    torrent(content_path='C:\\downloads\\..\\secret'),
    torrent(content_path=None, name='../secret'),
    torrent(content_path=None, name='nested/resource'),
])
def test_malformed_or_traversing_torrent_data_is_unknown(requests_mock, qbit, record):
    """Malformed fields, nonfinite/out-of-range numerics and uncontained paths are unknown."""
    requests_mock.get(INFO_URL, json=[record])
    with pytest.raises(DownloadClientConnectionException):
        qbit.get_status(HASH)


@pytest.mark.parametrize('bad_record', [
    torrent(ratio='nan'),
    torrent(ratio='inf'),
    torrent(ratio='1e500'),
    torrent(ratio=-1.0),
    torrent(progress='nan'),
    torrent(progress=1.5),
    torrent(progress=None, downloaded=200, size=100),
])
@pytest.mark.parametrize('seed_action', ['remove_with_data', 'remove', 'pause'])
def test_nonfinite_or_invalid_numerics_prevent_clean_and_seed_actions(
        requests_mock, qbit, handler, monkeypatch, bad_record, seed_action):
    """Invalid or non-finite numeric fields never retire history or trigger seed actions."""
    requests_mock.get(INFO_URL, json=[bad_record])
    handler.db.select.return_value = [history_row()]
    monkeypatch.setattr(module.app, 'TORRENT_SEED_ACTION', seed_action)
    monkeypatch.setattr(providers, 'get_provider_class', Mock(return_value=SimpleNamespace(ratio=0)))
    qbit.remove_torrent_data = Mock()
    qbit.remove_torrent = Mock()
    qbit.pause_torrent = Mock()

    handler.worker._clean(qbit)
    handler.worker._check_torrent_ratio(qbit)

    qbit.remove_torrent_data.assert_not_called()
    qbit.remove_torrent.assert_not_called()
    qbit.pause_torrent.assert_not_called()
    handler.db.action.assert_not_called()


@pytest.mark.parametrize('save_path,content_path,expected_dest,expected_resource', [
    ('/downloads', '/downloads/Show.S01E01', '/downloads', 'Show.S01E01'),
    ('/downloads/', '/downloads/Show.S01E01.mkv', '/downloads/', 'Show.S01E01.mkv'),
    ('C:\\downloads', 'C:\\downloads\\Show.S01E01.mkv', 'C:\\downloads', 'Show.S01E01.mkv'),
    ('C:\\downloads\\', 'c:\\downloads\\Show.S01E01', 'C:\\downloads\\', 'Show.S01E01'),
    ('/downloads', None, '/downloads', 'Show.S01E01'),
])
def test_valid_folder_or_file_resource(
        requests_mock, qbit, save_path, content_path, expected_dest, expected_resource):
    """Folder and file content paths matching save_path, and name fallback, stay scoped."""
    record = torrent(save_path=save_path, content_path=content_path, name='Show.S01E01')
    requests_mock.get(INFO_URL, json=[record])
    status = qbit.get_status(HASH)
    assert status.resource == expected_resource
    assert status.destination == expected_dest


def test_request_failure_preserves_history_then_recovers(requests_mock, qbit, handler):
    """A transient client failure leaves history untouched and later status updates apply."""
    requests_mock.get(INFO_URL, [
        {'status_code': 500},
        {'json': [torrent(state='downloading')]},
    ])
    row = history_row(client_status=0)
    handler.db.select.return_value = [row]

    handler.worker._clean(qbit)
    handler.db.action.assert_not_called()

    handler.worker._update_status(qbit)
    handler.db.action.assert_called_once_with(
        'UPDATE history set client_status = ? WHERE info_hash = ? AND resource = ?',
        [module.ClientStatusEnum.DOWNLOADING.value, HASH, RESOURCE])


@pytest.mark.parametrize('snapshot', [[], [torrent(hash=OTHER_HASH)]])
def test_confirmed_absence_retires_history(requests_mock, qbit, handler, snapshot):
    """Only a complete snapshot without the torrent confirms it was removed."""
    requests_mock.get(INFO_URL, json=snapshot)
    row = history_row()
    handler.db.select.return_value = [row]

    assert qbit.get_status(HASH) is None
    handler.worker._clean(qbit)
    handler.db.action.assert_called_once_with(
        'UPDATE history set client_status = ? WHERE info_hash = ? AND resource = ?',
        [row['client_status'] | module.ClientStatusEnum.REMOVED.value, HASH, RESOURCE])


@pytest.mark.parametrize('response', [
    {'status_code': 500},
    {'status_code': 206, 'json': [torrent(hash=OTHER_HASH)]},
    {'json': [{'hash': HASH, 'state': 'uploading'}]},
    {'text': '<html>login</html>'},
])
def test_incomplete_snapshot_does_not_retire_or_update_history(requests_mock, qbit, handler, response):
    """Errors and partial responses leave every handler pass without history changes."""
    requests_mock.get(INFO_URL, **response)
    handler.db.select.return_value = [history_row()]

    handler.worker._update_status(qbit)
    handler.worker._check_postprocess(qbit)
    handler.worker._clean(qbit)

    handler.db.action.assert_not_called()
    handler.queue.add_item.assert_not_called()


@pytest.mark.parametrize('state', ['downloading', 'pausedDL', 'stalledDL', 'metaDL', 'queuedDL', 'stoppedDL'])
def test_stale_completed_history_does_not_process_or_seed_active_torrent(
        requests_mock, qbit, handler, monkeypatch, state):
    """A completed history row never authorizes work while the task is still active."""
    requests_mock.get(INFO_URL, json=[torrent(state=state)])
    handler.db.select.return_value = [history_row()]
    postprocess = Mock()
    monkeypatch.setattr(handler.worker, '_postprocess', postprocess)
    monkeypatch.setattr(providers, 'get_provider_class', Mock(return_value=SimpleNamespace(ratio=0)))
    qbit.remove_torrent = Mock()
    qbit.pause_torrent = Mock()

    handler.worker._check_postprocess(qbit)
    handler.worker._check_torrent_ratio(qbit)

    postprocess.assert_not_called()
    qbit.remove_torrent.assert_not_called()
    qbit.pause_torrent.assert_not_called()
    handler.db.action.assert_not_called()


def test_completed_torrent_without_content_path_or_name_postpones_despite_staged_history(
        requests_mock, qbit, handler, monkeypatch, tmp_path):
    """Stale history plus file existence alone is not current-task proof when path and name are missing."""
    staged = tmp_path / RESOURCE
    staged.mkdir()
    (staged / 'show.s01e01.mkv').write_bytes(b'episode')
    unrelated = tmp_path / 'Unrelated.Show.S02E03.mkv'
    unrelated.write_bytes(b'unrelated')
    requests_mock.get(INFO_URL, json=[
        torrent(state='uploading', save_path=str(tmp_path), content_path=None)
    ])
    handler.db.select.return_value = [history_row()]
    postprocess = Mock()
    monkeypatch.setattr(handler.worker, '_postprocess', postprocess)

    handler.worker._check_postprocess(qbit)

    postprocess.assert_not_called()
    handler.queue.add_item.assert_not_called()
    handler.db.action.assert_not_called()
    assert unrelated.read_bytes() == b'unrelated'


def test_completed_torrent_without_content_path_and_mismatched_name_postpones(
        requests_mock, qbit, handler, monkeypatch, tmp_path):
    """Missing content_path with a client name that disagrees with history is ambiguous and postponed."""
    staged = tmp_path / 'Other.Release'
    staged.mkdir()
    (staged / 'other.mkv').write_bytes(b'other')
    requests_mock.get(INFO_URL, json=[
        torrent(state='uploading', save_path=str(tmp_path), content_path=None, name='Other.Release')
    ])
    handler.db.select.return_value = [history_row(resource=RESOURCE)]
    postprocess = Mock()
    monkeypatch.setattr(handler.worker, '_postprocess', postprocess)

    handler.worker._check_postprocess(qbit)

    postprocess.assert_not_called()
    handler.queue.add_item.assert_not_called()


def test_completed_torrent_without_content_path_with_matching_name_scopes_to_folder(
        requests_mock, qbit, handler, monkeypatch, tmp_path):
    """Missing content_path with matching current-task name stays scoped to that folder."""
    staged = tmp_path / RESOURCE
    staged.mkdir()
    episode = staged / 'show.s01e01.mkv'
    episode.write_bytes(b'episode')
    unrelated = tmp_path / 'Unrelated.Show.S02E03.mkv'
    unrelated.write_bytes(b'unrelated')
    requests_mock.get(INFO_URL, json=[
        torrent(state='uploading', save_path=str(tmp_path), content_path=None, name=RESOURCE)
    ])
    handler.db.select.return_value = [history_row()]
    processor_class, failed_handler, history_update = selected_file_processor(monkeypatch)

    handler.worker._check_postprocess(qbit)

    handler.queue.add_item.assert_called_once()
    job = handler.queue.add_item.call_args[0][0]
    result = job.process_path()
    assert result.result is True
    assert unrelated.read_bytes() == b'unrelated'
    assert [os.path.realpath(call.args[0]) for call in processor_class.call_args_list] == [
        os.path.realpath(str(episode))
    ]
    failed_handler.assert_not_called()
    history_update.assert_called_once()


def test_completed_torrent_without_content_path_with_matching_name_uses_staged_file(
        requests_mock, qbit, handler, monkeypatch, tmp_path):
    """Missing content_path with matching current-task file name stays scoped to that file."""
    staged = tmp_path / (RESOURCE + '.mkv')
    staged.write_bytes(b'episode')
    unrelated = tmp_path / 'unrelated.mkv'
    unrelated.write_bytes(b'unrelated')
    requests_mock.get(INFO_URL, json=[
        torrent(state='uploading', save_path=str(tmp_path), content_path=None, name=staged.name)
    ])
    handler.db.select.return_value = [history_row(resource=staged.name)]
    processor_class, failed_handler, history_update = selected_file_processor(monkeypatch)

    handler.worker._check_postprocess(qbit)

    handler.queue.add_item.assert_called_once()
    job = handler.queue.add_item.call_args[0][0]
    result = job.process_path()
    assert result.result is True
    assert [os.path.realpath(call.args[0]) for call in processor_class.call_args_list] == [
        os.path.realpath(str(staged))
    ]
    failed_handler.assert_not_called()
    history_update.assert_called_once()


@pytest.mark.parametrize('history_resource', ['Missing.Release', '', None])
def test_completed_torrent_without_staged_resource_postpones_processing(
        requests_mock, qbit, handler, monkeypatch, tmp_path, history_resource):
    """Unvalidated or missing resources are postponed instead of scanning the destination."""
    (tmp_path / 'Unrelated.Show.S02E03.mkv').write_bytes(b'staged')
    requests_mock.get(INFO_URL, json=[
        torrent(state='uploading', save_path=str(tmp_path), content_path=None)
    ])
    handler.db.select.return_value = [history_row(resource=history_resource)]
    postprocess = Mock()
    monkeypatch.setattr(handler.worker, '_postprocess', postprocess)

    handler.worker._check_postprocess(qbit)

    postprocess.assert_not_called()


@pytest.mark.parametrize('resource', ['../escape', '/abs/escape', '..', '.', 'nested/escape', 'nested\\escape', 'bad\0name'])
@pytest.mark.parametrize('source', ['history', 'status'])
def test_traversal_resource_postpones_processing(
        handler, monkeypatch, tmp_path, resource, source):
    """Client or history traversal names never scope processing outside the destination."""
    (tmp_path / 'unrelated.mkv').write_bytes(b'staged')
    (tmp_path.parent / 'escape').write_bytes(b'outside')
    status = module.ClientStatus(status_string='Completed')
    status.destination = str(tmp_path)
    status.resource = resource if source == 'status' else ''
    client = Mock(spec=module.GenericClient, get_status=Mock(return_value=status))
    client.name = 'Test client'
    handler.db.select.return_value = [
        history_row(resource=resource if source == 'history' else RESOURCE)
    ]
    postprocess = Mock()
    monkeypatch.setattr(handler.worker, '_postprocess', postprocess)

    handler.worker._check_postprocess(client)

    postprocess.assert_not_called()


@pytest.mark.parametrize('case', ['same_as_basename', 'missing_nzb', 'existing_nzb', 'symlink_parent', 'symlink_outside'])
def test_torrent_get_files_rejects_parent_fallback_nzb_and_symlinks(tmp_path, case):
    """ProcessResult._get_files never broadens a torrent to unrelated.mkv via fallback, .nzb or symlink."""
    dest = tmp_path / 'tv'
    dest.mkdir()
    sentinel = dest / 'unrelated.mkv'
    sentinel.write_bytes(b'unrelated')
    outside = tmp_path / 'outside'
    outside.mkdir()
    (outside / 'secret.mkv').write_bytes(b'secret')

    if case == 'same_as_basename':
        resource = 'tv'
    elif case == 'missing_nzb':
        resource = 'missing.nzb'
    elif case == 'existing_nzb':
        resource = 'missing.nzb'
        (dest / resource).write_bytes(b'nzb')
    elif case == 'symlink_parent':
        resource = 'alias'
        (dest / resource).symlink_to(dest)
    else:
        resource = 'alias'
        (dest / resource).symlink_to(outside)

    sut = ProcessResult(str(dest), client_type='torrent', process_single_resource=True)
    sut.resource_name = resource

    assert list(sut._get_files(str(dest))) == []


@pytest.mark.parametrize('case', ['name_only_category', 'missing_nzb', 'symlink_to_parent'])
def test_end_to_end_torrent_rejections_never_select_sentinel_or_mutate_history(
        requests_mock, qbit, handler, monkeypatch, tmp_path, case):
    """Category names, .nzb resources and parent symlinks never run PostProcessor, cleanup or history updates."""
    dest = tmp_path / 'tv'
    dest.mkdir()
    sentinel = dest / 'unrelated.mkv'
    sentinel.write_bytes(b'unrelated')

    if case == 'name_only_category':
        record = torrent(state='uploading', save_path=str(dest), content_path=None, name='tv')
        row = history_row(resource='tv')
    elif case == 'missing_nzb':
        record = torrent(state='uploading', save_path=str(dest), content_path=None, name='missing.nzb')
        row = history_row(resource='missing.nzb')
    else:
        alias = dest / RESOURCE
        alias.symlink_to(dest)
        record = torrent(state='uploading', save_path=str(dest), content_path=str(alias), name=RESOURCE)
        row = history_row()

    requests_mock.get(INFO_URL, json=[record])
    handler.db.select.return_value = [row]
    processor_class, failed_handler, history_update = selected_file_processor(monkeypatch)
    monkeypatch.setattr(module.app, 'DELETE_FAILED', True)

    handler.worker._check_postprocess(qbit)
    if handler.queue.add_item.called:
        job = handler.queue.add_item.call_args[0][0]
        result = job.process_path()
        assert result.result is False
        assert result.skipped is True

    processor_class.assert_not_called()
    failed_handler.assert_not_called()
    history_update.assert_not_called()
    handler.db.action.assert_not_called()
    assert sentinel.read_bytes() == b'unrelated'


@pytest.mark.parametrize('mutation', ['deleted', 'symlink_to_parent', 'symlink_to_sentinel', 'symlink_dest'])
@pytest.mark.parametrize('failed', [False, True])
def test_queued_torrent_rechecks_target_under_lock_after_mapping(
        requests_mock, qbit, handler, monkeypatch, tmp_path, mutation, failed):
    """Mapped targets deleted or swapped to symlinks before execution cannot scan, clean up or finalize."""
    local_root = tmp_path / 'local'
    local_root.mkdir()
    mapped_dest = local_root / 'tv'
    mapped_dest.mkdir()
    sentinel = mapped_dest / 'unrelated.mkv'
    sentinel.write_bytes(b'unrelated')
    target_dir = mapped_dest / RESOURCE
    target_dir.mkdir()
    episode = target_dir / 'show.s01e01.mkv'
    episode.write_bytes(b'episode')

    remote_dest = '/remote/tv'
    requests_mock.get(INFO_URL, json=[
        torrent(
            state='error' if failed else 'uploading',
            save_path=remote_dest,
            content_path=remote_dest + '/' + RESOURCE,
            name=RESOURCE,
        )
    ])
    handler.db.select.return_value = [history_row(client_status=16 if failed else 128)]
    monkeypatch.setattr(module.app, 'TV_DOWNLOAD_DIR', str(local_root))
    monkeypatch.setattr(module.app, 'DELETE_FAILED', True)
    processor_class, failed_handler, history_update = selected_file_processor(monkeypatch)

    handler.worker._check_postprocess(qbit)
    handler.queue.add_item.assert_called_once()
    job = handler.queue.add_item.call_args[0][0]

    # Mutate filesystem after queueing, before execution under lock.
    episode.unlink()
    target_dir.rmdir()
    if mutation == 'symlink_to_parent':
        target_dir.symlink_to(mapped_dest)
    elif mutation == 'symlink_to_sentinel':
        target_dir.symlink_to(sentinel)
    elif mutation == 'symlink_dest':
        real_elsewhere = tmp_path / 'elsewhere'
        real_elsewhere.mkdir()
        sentinel.unlink()
        sentinel = real_elsewhere / 'unrelated.mkv'
        sentinel.write_bytes(b'unrelated')
        mapped_dest.rmdir()
        mapped_dest.symlink_to(real_elsewhere)

    result = job.process_path()

    processor_class.assert_not_called()
    assert sentinel.read_bytes() == b'unrelated'
    if mutation == 'deleted' and failed:
        # Genuine explicit failed torrent with missing target still records failure safely without scanning sentinel.
        failed_handler.assert_called_once_with(remote_dest)
        history_update.assert_called_once()
    else:
        assert result.result is False
        assert result.skipped is True
        failed_handler.assert_not_called()
        history_update.assert_not_called()


def test_genuine_explicit_failed_torrent_records_failure_without_touching_sentinel(
        requests_mock, qbit, handler, monkeypatch, tmp_path):
    """Explicit client failure with missing file records failed status and leaves unrelated files intact."""
    dest = tmp_path / 'tv'
    dest.mkdir()
    sentinel = dest / 'unrelated.mkv'
    sentinel.write_bytes(b'unrelated')
    requests_mock.get(INFO_URL, json=[
        torrent(
            state='error',
            save_path=str(dest),
            content_path=str(dest / (RESOURCE + '.mkv')),
            name=RESOURCE + '.mkv',
        )
    ])
    handler.db.select.return_value = [history_row(client_status=16, resource=RESOURCE + '.mkv')]
    processor_class = Mock(return_value=Mock(_output=[], **{'process.return_value': True}))
    failed_processor = Mock(output='', **{'process.return_value': True})
    failed_factory = Mock(return_value=failed_processor)
    history_update = Mock()
    monkeypatch.setattr('medusa.process_tv.post_processor.PostProcessor', processor_class)
    monkeypatch.setattr('medusa.process_tv.failed_processor.FailedProcessor', failed_factory)
    monkeypatch.setattr(PostProcessQueueItem, 'update_resource', history_update)
    monkeypatch.setattr(module.app, 'DELETE_FAILED', True)

    handler.worker._check_postprocess(qbit)
    handler.queue.add_item.assert_called_once()
    job = handler.queue.add_item.call_args[0][0]
    result = job.process_path()

    processor_class.assert_not_called()
    failed_factory.assert_called_once_with(str(dest), RESOURCE + '.mkv', [])
    failed_processor.process.assert_called_once_with()
    assert result.failed is True
    assert result.skipped is False
    history_update.assert_called_once()
    assert history_update.call_args[0][0].status == (
        module.ClientStatusEnum.FAILED.value | module.ClientStatusEnum.POSTPROCESSED.value
    )
    assert sentinel.read_bytes() == b'unrelated'


def test_nzb_and_manual_flows_preserved(monkeypatch, tmp_path):
    """Dedicated NZB (.nzb / basename folder) and manual flows still scan as expected."""
    nzb_dir = tmp_path / 'Show.S01E01'
    nzb_dir.mkdir()
    ep = nzb_dir / 'show.s01e01.mkv'
    ep.write_bytes(b'episode')

    nzb_item = PostProcessQueueItem(
        path=str(nzb_dir), info_hash='nzb-1', resource_name='Show.S01E01.nzb',
        process_method='copy', client_type='nzb', process_single_resource=True,
    )
    manual_item = PostProcessQueueItem(
        path=str(nzb_dir), resource_name='Show.S01E01', process_method='copy',
    )
    processor_class, failed_handler, history_update = selected_file_processor(monkeypatch)
    monkeypatch.setattr(module.app, 'POSTPONE_IF_SYNC_FILES', False)
    monkeypatch.setattr(module.app, 'POSTPONE_IF_NO_SUBS', False)

    nzb_result = nzb_item.process_path()
    manual_result = manual_item.process_path()

    assert nzb_result.result is True
    assert manual_result.result is True
    assert [os.path.realpath(call.args[0]) for call in processor_class.call_args_list] == [
        os.path.realpath(str(ep)),
        os.path.realpath(str(ep)),
    ]
    failed_handler.assert_not_called()
    history_update.assert_called_once()


@pytest.mark.parametrize('case', [
    'ancestor_symlink',
    'ancestor_symlink_trailing_sep',
    'leaf_symlink_trailing_sep',
    'local_dotdot_traversal',
    'local_dot_traversal',
    'remote_dotdot_traversal',
    'remapped_tv_dir_ancestor_symlink',
])
@pytest.mark.parametrize('failed', [False, True])
def test_torrent_rejects_symlink_ancestors_trailing_sep_and_traversal(
        handler, monkeypatch, tmp_path, case, failed):
    """Check original and remapped path components before symlink resolution or normalization."""
    real_root = tmp_path / 'real'
    real_root.mkdir()
    real_tv = real_root / 'tv'
    real_tv.mkdir()
    sentinel = real_tv / 'unrelated.mkv'
    sentinel.write_bytes(b'unrelated')
    release = real_tv / RESOURCE
    release.mkdir()
    episode = release / 'show.s01e01.mkv'
    episode.write_bytes(b'episode')

    linked_root = tmp_path / 'linked'
    linked_root.symlink_to(real_root)
    leaf_alias = tmp_path / 'alias_tv'
    leaf_alias.symlink_to(real_tv)

    if case == 'ancestor_symlink':
        path = str(linked_root / 'tv')
    elif case == 'ancestor_symlink_trailing_sep':
        path = str(linked_root / 'tv') + os.sep
    elif case == 'leaf_symlink_trailing_sep':
        path = str(leaf_alias) + os.sep
    elif case == 'local_dotdot_traversal':
        sub = real_tv / 'sub'
        sub.mkdir()
        path = os.path.join(str(sub), '..')
    elif case == 'local_dot_traversal':
        path = os.path.join(str(real_tv), '.')
    elif case == 'remote_dotdot_traversal':
        local_base = tmp_path / 'local'
        local_base.mkdir()
        mapped_tv = local_base / 'tv'
        mapped_tv.mkdir()
        sentinel = mapped_tv / 'unrelated.mkv'
        sentinel.write_bytes(b'unrelated')
        mapped_release = mapped_tv / RESOURCE
        mapped_release.mkdir()
        episode = mapped_release / 'show.s01e01.mkv'
        episode.write_bytes(b'episode')
        monkeypatch.setattr(module.app, 'TV_DOWNLOAD_DIR', str(local_base))
        path = '/remote/tv/../tv'
    else:
        local_dir = linked_root / 'local'
        local_dir.mkdir()
        mapped_tv = local_dir / 'tv'
        mapped_tv.mkdir()
        sentinel = mapped_tv / 'unrelated.mkv'
        sentinel.write_bytes(b'unrelated')
        mapped_release = mapped_tv / RESOURCE
        mapped_release.mkdir()
        episode = mapped_release / 'show.s01e01.mkv'
        episode.write_bytes(b'episode')
        monkeypatch.setattr(module.app, 'TV_DOWNLOAD_DIR', str(local_dir))
        path = '/remote/tv'

    monkeypatch.setattr(module.app, 'DELETE_FAILED', True)
    monkeypatch.setattr(module.app, 'PROCESS_METHOD', 'move')
    monkeypatch.setattr(module.app, 'NO_DELETE', False)
    processor_class, failed_handler, history_update = selected_file_processor(monkeypatch)

    item = PostProcessQueueItem(
        path=path, info_hash=HASH, resource_name=RESOURCE,
        failed=failed, client_type='torrent', process_single_resource=True,
    )
    item.run()

    processor_class.assert_not_called()
    failed_handler.assert_not_called()
    history_update.assert_not_called()
    handler.db.action.assert_not_called()
    assert sentinel.read_bytes() == b'unrelated'
    assert episode.read_bytes() == b'episode'


@pytest.mark.parametrize('remote_path', ['/remote/tv', '/remote/tv/'])
def test_legitimate_mapped_torrent_path_still_processes_scoped_release(
        requests_mock, qbit, handler, monkeypatch, tmp_path, remote_path):
    """Legitimate remote-to-local mappings (including trailing slash) remain supported."""
    local_root = tmp_path / 'local'
    local_root.mkdir()
    mapped_tv = local_root / 'tv'
    mapped_tv.mkdir()
    sentinel = mapped_tv / 'unrelated.mkv'
    sentinel.write_bytes(b'unrelated')
    release = mapped_tv / RESOURCE
    release.mkdir()
    episode = release / 'show.s01e01.mkv'
    episode.write_bytes(b'episode')

    requests_mock.get(INFO_URL, json=[
        torrent(state='uploading', save_path=remote_path, content_path='/remote/tv/' + RESOURCE, name=RESOURCE)
    ])
    handler.db.select.return_value = [history_row()]
    monkeypatch.setattr(module.app, 'TV_DOWNLOAD_DIR', str(local_root))
    processor_class, failed_handler, history_update = selected_file_processor(monkeypatch)

    handler.worker._check_postprocess(qbit)
    handler.queue.add_item.assert_called_once()
    job = handler.queue.add_item.call_args[0][0]
    job.run()

    assert job.success is True
    assert [os.path.realpath(call.args[0]) for call in processor_class.call_args_list] == [
        os.path.realpath(str(episode))
    ]
    failed_handler.assert_not_called()
    history_update.assert_called_once()
    assert sentinel.read_bytes() == b'unrelated'


def test_queued_torrent_revalidates_ancestor_symlink_under_lock(
        requests_mock, qbit, handler, monkeypatch, tmp_path):
    """An ancestor swapped to a symlink after queueing is rejected under the processing lock."""
    local_root = tmp_path / 'local'
    local_root.mkdir()
    mapped_tv = local_root / 'tv'
    mapped_tv.mkdir()
    sentinel = mapped_tv / 'unrelated.mkv'
    sentinel.write_bytes(b'unrelated')
    release = mapped_tv / RESOURCE
    release.mkdir()
    episode = release / 'show.s01e01.mkv'
    episode.write_bytes(b'episode')

    elsewhere = tmp_path / 'elsewhere'
    elsewhere.mkdir()
    elsewhere_tv = elsewhere / 'tv'
    elsewhere_tv.mkdir()
    elsewhere_sentinel = elsewhere_tv / 'unrelated.mkv'
    elsewhere_sentinel.write_bytes(b'unrelated')
    elsewhere_release = elsewhere_tv / RESOURCE
    elsewhere_release.mkdir()
    (elsewhere_release / 'show.s01e01.mkv').write_bytes(b'episode')

    requests_mock.get(INFO_URL, json=[
        torrent(state='uploading', save_path='/remote/tv', content_path='/remote/tv/' + RESOURCE, name=RESOURCE)
    ])
    handler.db.select.return_value = [history_row()]
    monkeypatch.setattr(module.app, 'TV_DOWNLOAD_DIR', str(local_root))
    processor_class, failed_handler, history_update = selected_file_processor(monkeypatch)

    handler.worker._check_postprocess(qbit)
    job = handler.queue.add_item.call_args[0][0]

    # Swap an ancestor of mapped_tv into a symlink before execution under lock.
    episode.unlink()
    release.rmdir()
    sentinel.unlink()
    mapped_tv.rmdir()
    local_root.rmdir()
    local_root.symlink_to(elsewhere)

    job.run()

    processor_class.assert_not_called()
    failed_handler.assert_not_called()
    history_update.assert_not_called()
    assert elsewhere_sentinel.read_bytes() == b'unrelated'


@pytest.mark.parametrize('missing_path', ['', None])
def test_destinationless_torrent_success_does_not_substitute_tv_download_dir(
        handler, monkeypatch, tmp_path, missing_path):
    """PostProcessQueueItem.run must never infer TV_DOWNLOAD_DIR for a torrent without destination."""
    resource_file = 'Show.S01E01.mkv'
    sentinel = tmp_path / resource_file
    sentinel.write_bytes(b'unrelated')

    monkeypatch.setattr(module.app, 'TV_DOWNLOAD_DIR', str(tmp_path))
    monkeypatch.setattr(module.app, 'PROCESS_METHOD', 'move')
    monkeypatch.setattr(module.app, 'NO_DELETE', False)
    processor_class, failed_handler, history_update = selected_file_processor(monkeypatch)

    item = PostProcessQueueItem(
        path=missing_path, info_hash=HASH, resource_name=resource_file,
        failed=False, client_type='torrent', process_single_resource=True,
    )
    item.run()

    processor_class.assert_not_called()
    failed_handler.assert_not_called()
    history_update.assert_not_called()
    assert item.path == missing_path
    assert sentinel.read_bytes() == b'unrelated'


@pytest.mark.parametrize('missing_path', ['', None])
def test_destinationless_torrent_failure_books_failure_without_unlinking_sentinel(
        handler, monkeypatch, tmp_path, missing_path):
    """Real run with DELETE_FAILED records explicit torrent failure without touching TV_DOWNLOAD_DIR sentinel."""
    resource_file = 'Show.S01E01.mkv'
    sentinel = tmp_path / resource_file
    sentinel.write_bytes(b'unrelated')

    forced_queue = Mock()
    series = SimpleNamespace(indexer=1, indexerid=42, name='Show', to_json=lambda: {'id': 42})
    ep = SimpleNamespace(series=series, season=1, episode=1, to_json=lambda: {'season': 1, 'episode': 1})
    history_update = Mock()
    processor_class = Mock(return_value=Mock(_output=[], **{'process.return_value': True}))
    unlink_spy = Mock(wraps=os.unlink)

    monkeypatch.setattr(module.app, 'TV_DOWNLOAD_DIR', str(tmp_path))
    monkeypatch.setattr(module.app, 'USE_FAILED_DOWNLOADS', True)
    monkeypatch.setattr(module.app, 'DELETE_FAILED', True)
    monkeypatch.setattr(module.app, 'forced_search_queue_scheduler', SimpleNamespace(action=forced_queue))
    monkeypatch.setattr('medusa.process_tv.post_processor.PostProcessor', processor_class)
    monkeypatch.setattr('medusa.process_tv.os.unlink', unlink_spy)
    monkeypatch.setattr(PostProcessQueueItem, 'update_resource', history_update)

    item = PostProcessQueueItem(
        path=missing_path, info_hash=HASH, resource_name=resource_file,
        failed=True, episodes=[ep], client_type='torrent', process_single_resource=True,
    )
    item.run()

    processor_class.assert_not_called()
    unlink_spy.assert_not_called()
    assert sentinel.read_bytes() == b'unrelated'
    assert item.path == missing_path
    forced_queue.add_item.assert_called_once()
    queued_fail = forced_queue.add_item.call_args[0][0]
    assert queued_fail.segment == [ep]
    history_update.assert_called_once()
    assert history_update.call_args[0][0].status == (
        module.ClientStatusEnum.FAILED.value | module.ClientStatusEnum.POSTPROCESSED.value
    )


@pytest.mark.parametrize('client_type,info_hash', [('nzb', 'nzb-1'), (None, None)])
def test_destinationless_nzb_and_manual_keep_tv_download_dir_fallback(
        monkeypatch, tmp_path, client_type, info_hash):
    """NZB and manual queue items preserve TV_DOWNLOAD_DIR fallback when path is omitted."""
    resource_file = 'Show.S01E01.mkv'
    target = tmp_path / resource_file
    target.write_bytes(b'episode')

    monkeypatch.setattr(module.app, 'TV_DOWNLOAD_DIR', str(tmp_path))
    monkeypatch.setattr(module.app, 'POSTPONE_IF_SYNC_FILES', False)
    monkeypatch.setattr(module.app, 'POSTPONE_IF_NO_SUBS', False)
    processor_class, failed_handler, history_update = selected_file_processor(monkeypatch)

    item = PostProcessQueueItem(
        path='', info_hash=info_hash, resource_name=resource_file,
        process_method='copy', client_type=client_type, process_single_resource=True,
    )
    item.run()

    assert [os.path.realpath(call.args[0]) for call in processor_class.call_args_list] == [
        os.path.realpath(str(target))
    ]
    failed_handler.assert_not_called()
    assert history_update.called is bool(info_hash)


@pytest.mark.parametrize('qbit_state', [
    'uploading', 'queuedUP', 'checkingUP', 'forcedUP', 'stalledUP', 'pausedUP', 'stoppedUP',
])
@pytest.mark.parametrize('progress_fields', [
    {'progress': 0.5, 'downloaded': 1000, 'size': 1000},
    {'progress': 0.99, 'downloaded': 1000, 'size': 1000},
    {'progress': None, 'downloaded': 99, 'size': 100},
    {'progress': None, 'downloaded': 0, 'size': 0},
])
def test_contradictory_qbittorrent_upload_state_blocks_import_and_seed_actions(
        requests_mock, qbit, handler, monkeypatch, tmp_path, qbit_state, progress_fields):
    """Upload states with progress < 100% must never trigger postprocessing, seed actions or history edits."""
    release = tmp_path / RESOURCE
    release.mkdir()
    (release / 'show.s01e01.mkv').write_bytes(b'episode')
    record = torrent(state=qbit_state, save_path=str(tmp_path), content_path=str(release), **progress_fields)
    requests_mock.get(INFO_URL, json=[record])
    handler.db.select.return_value = [history_row()]
    monkeypatch.setattr(providers, 'get_provider_class', Mock(return_value=SimpleNamespace(ratio=0)))
    qbit.pause_torrent = Mock()
    qbit.remove_torrent = Mock()
    qbit.remove_torrent_data = Mock()

    handler.worker._update_status(qbit)
    handler.worker._check_postprocess(qbit)
    handler.worker._check_torrent_ratio(qbit)
    handler.worker._clean(qbit)

    handler.queue.add_item.assert_not_called()
    qbit.pause_torrent.assert_not_called()
    qbit.remove_torrent.assert_not_called()
    qbit.remove_torrent_data.assert_not_called()
    handler.db.action.assert_not_called()
