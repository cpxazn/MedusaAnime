# coding=utf-8
"""rTorrent multi-file normalization and scoped post-processing tests."""
from __future__ import unicode_literals

import os
from types import SimpleNamespace

from medusa.clients.torrent.rtorrent import RTorrentAPI
from medusa.helper.exceptions import DownloadClientConnectionException
from medusa.process_tv import PostProcessQueueItem, ProcessResult
from medusa.schedulers import download_handler as module

from mock import Mock

import pytest

from rtorrent.torrent import Torrent

HASH = 'A' * 40
RESOURCE = 'Show.S01E01'


def _make_rtorrent_client():
    client = RTorrentAPI.__new__(RTorrentAPI)
    client.name = 'rTorrent'
    client.host = 'http://localhost/RPC2'
    client.username = None
    client.password = None
    client.auth = Mock()
    return client


def _make_torrent(**fields):
    defaults = {
        'state': 1,
        'hashing': 0,
        'is_hash_checking': False,
        'complete': True,
        'ratio': 1.0,
        'bytes_done': 1000,
        'completed_bytes': 1000,
    }
    defaults.update(fields)
    return Torrent(None, HASH, **defaults)


@pytest.fixture
def handler(monkeypatch):
    database = Mock()
    database.select.return_value = []
    monkeypatch.setattr(module.db, 'DBConnection', Mock(return_value=database))
    monkeypatch.setattr(module.ws, 'Message', Mock())
    for key, value in {
        'USE_TORRENTS': True, 'TORRENT_METHOD': 'rtorrent', 'USE_NZBS': False,
        'TORRENT_SEED_ACTION': '', 'TORRENT_SEED_RATIO': -1,
        'PROCESS_METHOD': 'copy', 'USE_SPECIFIC_PROCESS_METHOD': False,
        'USE_FAILED_DOWNLOADS': True, 'DELETE_FAILED': False,
        'POSTPONE_IF_SYNC_FILES': False, 'POSTPONE_IF_NO_SUBS': False,
        'TV_DOWNLOAD_DIR': '', 'showList': [],
    }.items():
        monkeypatch.setattr(module.app, key, value)
    queue = Mock()
    monkeypatch.setattr(module.app, 'post_processor_queue_scheduler', SimpleNamespace(action=queue))
    return SimpleNamespace(worker=module.DownloadHandler(), db=database, queue=queue)


def _selected_file_processor(monkeypatch):
    processor_class = Mock(return_value=Mock(_output=[], **{'process.return_value': True}))
    failed_handler = Mock()
    history_update = Mock()
    monkeypatch.setattr('medusa.process_tv.post_processor.PostProcessor', processor_class)
    monkeypatch.setattr(ProcessResult, 'already_postprocessed', Mock(return_value=False))
    monkeypatch.setattr(ProcessResult, 'process_failed', failed_handler)
    monkeypatch.setattr(PostProcessQueueItem, 'update_resource', history_update)
    return processor_class, failed_handler, history_update


@pytest.mark.parametrize('trailing_sep', [False, True])
def test_rtorrent_multifile_directory_already_release_folder_normalizes_to_parent_and_basename(
        handler, monkeypatch, tmp_path, trailing_sep):
    """Multi-file torrents whose directory == base_path normalize to parent + release basename."""
    parent = tmp_path / 'downloads'
    parent.mkdir()
    sibling = parent / 'Unrelated.Show.S02E03.mkv'
    sibling.write_bytes(b'unrelated')
    release = parent / RESOURCE
    release.mkdir()
    episode = release / 'show.s01e01.mkv'
    episode.write_bytes(b'episode')

    directory = str(release) + (os.sep if trailing_sep else '')
    torrent = _make_torrent(
        directory=directory,
        base_path=str(release),
        base_filename=RESOURCE,
        is_multi_file=True,
    )
    client = _make_rtorrent_client()
    client.auth.find_torrent.return_value = torrent
    handler.db.select.return_value = [{
        'info_hash': HASH, 'resource': RESOURCE, 'client_status': 128,
        'provider': 'Test Provider', 'part_of_batch': False,
        'indexer_id': 1, 'showid': 42, 'season': 1, 'episode': 1,
    }]
    processor_class, failed_handler, history_update = _selected_file_processor(monkeypatch)

    status = client.get_status(HASH)
    assert status.destination == str(parent)
    assert status.resource == RESOURCE

    handler.worker._check_postprocess(client)
    handler.queue.add_item.assert_called_once()
    job = handler.queue.add_item.call_args[0][0]
    result = job.process_path()

    assert result.result is True
    assert [os.path.realpath(call.args[0]) for call in processor_class.call_args_list] == [
        os.path.realpath(str(episode))
    ]
    failed_handler.assert_not_called()
    history_update.assert_called_once()
    assert sibling.read_bytes() == b'unrelated'


@pytest.mark.parametrize('parent_name', ['downloads', RESOURCE])
def test_rtorrent_multifile_ordinary_parent_layout_preserves_parent_and_excludes_siblings(
        handler, monkeypatch, tmp_path, parent_name):
    """Ordinary parent layout keeps parent as destination even when parent shares the release name."""
    parent = tmp_path / parent_name
    parent.mkdir()
    sibling = parent / 'Unrelated.Show.S02E03.mkv'
    sibling.write_bytes(b'unrelated')
    release = parent / RESOURCE
    release.mkdir()
    episode = release / 'show.s01e01.mkv'
    episode.write_bytes(b'episode')

    torrent = _make_torrent(
        directory=str(parent),
        base_path=str(release),
        base_filename=RESOURCE,
        is_multi_file=True,
    )
    client = _make_rtorrent_client()
    client.auth.find_torrent.return_value = torrent
    handler.db.select.return_value = [{
        'info_hash': HASH, 'resource': RESOURCE, 'client_status': 128,
        'provider': 'Test Provider', 'part_of_batch': False,
        'indexer_id': 1, 'showid': 42, 'season': 1, 'episode': 1,
    }]
    processor_class, failed_handler, history_update = _selected_file_processor(monkeypatch)

    status = client.get_status(HASH)
    assert status.destination == str(parent)
    assert status.resource == RESOURCE

    handler.worker._check_postprocess(client)
    job = handler.queue.add_item.call_args[0][0]
    result = job.process_path()

    assert result.result is True
    assert [os.path.realpath(call.args[0]) for call in processor_class.call_args_list] == [
        os.path.realpath(str(episode))
    ]
    failed_handler.assert_not_called()
    history_update.assert_called_once()
    assert sibling.read_bytes() == b'unrelated'


@pytest.mark.parametrize('include_base_path', [True, False])
def test_rtorrent_single_file_torrent_scopes_to_file_and_excludes_siblings(
        handler, monkeypatch, tmp_path, include_base_path):
    """Single-file torrents keep parent directory + file resource without touching siblings."""
    parent = tmp_path / 'downloads'
    parent.mkdir()
    filename = RESOURCE + '.mkv'
    episode = parent / filename
    episode.write_bytes(b'episode')
    sibling = parent / 'Unrelated.Show.S02E03.mkv'
    sibling.write_bytes(b'unrelated')

    fields = {
        'directory': str(parent),
        'base_filename': filename,
        'is_multi_file': False,
    }
    if include_base_path:
        fields['base_path'] = str(episode)

    torrent = _make_torrent(**fields)
    client = _make_rtorrent_client()
    client.auth.find_torrent.return_value = torrent
    handler.db.select.return_value = [{
        'info_hash': HASH, 'resource': filename, 'client_status': 128,
        'provider': 'Test Provider', 'part_of_batch': False,
        'indexer_id': 1, 'showid': 42, 'season': 1, 'episode': 1,
    }]
    processor_class, failed_handler, history_update = _selected_file_processor(monkeypatch)

    status = client.get_status(HASH)
    assert status.destination == str(parent)
    assert status.resource == filename

    handler.worker._check_postprocess(client)
    job = handler.queue.add_item.call_args[0][0]
    result = job.process_path()

    assert result.result is True
    assert [os.path.realpath(call.args[0]) for call in processor_class.call_args_list] == [
        os.path.realpath(str(episode))
    ]
    failed_handler.assert_not_called()
    history_update.assert_called_once()
    assert sibling.read_bytes() == b'unrelated'


@pytest.mark.parametrize('fields', [
    # Dynamic method Torrent.is_multi_file not populated on real Torrent (remains bound method)
    {'directory': '/downloads/Show.S01E01', 'base_path': '/downloads/Show.S01E01', 'base_filename': 'Show.S01E01'},
    {'directory': '/downloads/Show.S01E01', 'base_filename': 'Show.S01E01'},
    # Proven multi-file but missing base_path -> cannot distinguish release folder from same-named parent
    {'directory': '/downloads/Show.S01E01', 'base_filename': 'Show.S01E01', 'is_multi_file': True},
    # Single-file claiming directory == base_path
    {'directory': '/downloads/Show.S01E01.mkv', 'base_path': '/downloads/Show.S01E01.mkv',
     'base_filename': 'Show.S01E01.mkv', 'is_multi_file': False},
    # Mismatched / uncontained base_path or nested base_path
    {'directory': '/downloads', 'base_path': '/other/Show.S01E01',
     'base_filename': 'Show.S01E01', 'is_multi_file': True},
    {'directory': '/downloads', 'base_path': '/downloads/nested/Show.S01E01',
     'base_filename': 'Show.S01E01', 'is_multi_file': True},
    {'directory': '/downloads/Show.S01E01', 'base_path': '/downloads/Other.Release',
     'base_filename': 'Show.S01E01', 'is_multi_file': True},
    # Traversal or root-only
    {'directory': '/downloads/../escape', 'base_path': '/downloads/../escape',
     'base_filename': 'escape', 'is_multi_file': True},
    {'directory': '/', 'base_path': '/', 'base_filename': 'Show.S01E01', 'is_multi_file': True},
])
def test_rtorrent_ambiguous_or_contradictory_layouts_are_rejected(handler, monkeypatch, tmp_path, fields):
    """Unproven or contradictory rTorrent layouts raise unknown status instead of guessing or scanning siblings."""
    parent = tmp_path / 'downloads'
    parent.mkdir()
    sibling = parent / 'Unrelated.Show.S02E03.mkv'
    sibling.write_bytes(b'unrelated')

    resolved_fields = {}
    for key, value in fields.items():
        if isinstance(value, str) and value.startswith('/downloads/Show.S01E01') and '..' not in value:
            resolved_fields[key] = str(parent / value[len('/downloads/'):])
        elif isinstance(value, str) and value == '/downloads':
            resolved_fields[key] = str(parent)
        else:
            resolved_fields[key] = value

    torrent = _make_torrent(**resolved_fields)
    client = _make_rtorrent_client()
    client.auth.find_torrent.return_value = torrent
    handler.db.select.return_value = [{
        'info_hash': HASH, 'resource': RESOURCE, 'client_status': 128,
        'provider': 'Test Provider', 'part_of_batch': False,
        'indexer_id': 1, 'showid': 42, 'season': 1, 'episode': 1,
    }]

    with pytest.raises(DownloadClientConnectionException):
        client.get_status(HASH)

    handler.worker._update_status(client)
    handler.worker._check_postprocess(client)
    handler.worker._clean(client)

    handler.queue.add_item.assert_not_called()
    handler.db.action.assert_not_called()
    assert sibling.read_bytes() == b'unrelated'
