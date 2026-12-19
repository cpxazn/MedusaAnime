# coding=utf-8
"""Regression tests for scoping failed-download cleanup to owned resources."""
from __future__ import unicode_literals

import os
from types import SimpleNamespace

from medusa import app
from medusa.helper.exceptions import FailedPostProcessingFailedException
from medusa.process_tv import PostProcessQueueItem, ProcessResult

from mock.mock import Mock

import pytest


@pytest.fixture
def failed_cleanup(tmp_path, monkeypatch):
    """Configure failed handling with a successful stubbed retry processor."""
    downloads = tmp_path / 'downloads'
    downloads.mkdir()
    category = downloads / 'category'
    category.mkdir()
    for setting, value in {
        'USE_FAILED_DOWNLOADS': True,
        'DELETE_FAILED': True,
        'TV_DOWNLOAD_DIR': str(downloads),
        'DEFAULT_CLIENT_PATH': '',
        'TORRENT_PATH': '',
        'NO_DELETE': False,
    }.items():
        monkeypatch.setattr(app, setting, value)
    processor = Mock(output='', **{'process.return_value': True})
    factory = Mock(return_value=processor)
    monkeypatch.setattr('medusa.process_tv.failed_processor.FailedProcessor', factory)
    return SimpleNamespace(downloads=downloads, category=category, factory=factory, processor=processor)


def test_single_file_torrent_removes_only_owned_file(failed_cleanup):
    """A failed single-file torrent must not recursively remove its category."""
    resource = failed_cleanup.category / 'show.name.s01e01.mkv'
    resource.write_bytes(b'owned video')
    sibling = failed_cleanup.category / 'unrelated.mkv'
    sibling.write_bytes(b'unrelated video')
    result = ProcessResult(str(failed_cleanup.category), process_single_resource=True)

    result.process_failed(str(failed_cleanup.category), resource_name=resource.name)

    assert not resource.exists()
    assert sibling.read_bytes() == b'unrelated video'
    assert failed_cleanup.category.is_dir()
    failed_cleanup.factory.assert_called_once_with(
        os.path.realpath(str(failed_cleanup.category)), resource.name, []
    )
    assert 'Failed Download Processing succeeded:' in result.output


def test_folder_torrent_preserved_without_manifest(failed_cleanup):
    """A matching directory name does not prove ownership of all its contents."""
    release = failed_cleanup.category / 'Show.S01E01.Release'
    nested = release / 'subs'
    nested.mkdir(parents=True)
    video = release / 'show.s01e01.mkv'
    video.write_bytes(b'owned video')
    subtitle = nested / 'show.s01e01.en.srt'
    subtitle.write_bytes(b'owned subtitle')
    sibling = failed_cleanup.category / 'unrelated.mkv'
    sibling.write_bytes(b'unrelated video')
    result = ProcessResult(str(failed_cleanup.category), process_single_resource=True)

    result.process_failed(str(failed_cleanup.category), resource_name=release.name)

    assert video.read_bytes() == b'owned video'
    assert sibling.read_bytes() == b'unrelated video'
    assert failed_cleanup.category.is_dir()
    failed_cleanup.factory.assert_called_once_with(
        os.path.realpath(str(failed_cleanup.category)), release.name, []
    )


def test_matching_directory_name_does_not_authorize_deletion(failed_cleanup):
    """A save path with the same name as the resource may contain siblings."""
    sibling = failed_cleanup.category / 'unrelated.mkv'
    sibling.write_bytes(b'unrelated video')
    release = failed_cleanup.category / 'Show.S01E01.Release'
    release.mkdir()
    video = release / 'show.s01e01.mkv'
    video.write_bytes(b'owned video')
    result = ProcessResult(str(release), process_single_resource=True)

    result.process_failed(str(release), resource_name=release.name)

    assert video.read_bytes() == b'owned video'
    assert sibling.read_bytes() == b'unrelated video'
    assert failed_cleanup.category.is_dir()


def test_file_torrent_without_siblings_does_not_remove_category(failed_cleanup):
    """A file resource is owned, but the save-path category that holds it is not."""
    resource = failed_cleanup.category / 'show.name.s01e01.mkv'
    resource.write_bytes(b'owned video')
    result = ProcessResult(str(failed_cleanup.category), process_single_resource=True)

    result.process_failed(str(failed_cleanup.category), resource_name=resource.name)

    assert not resource.exists()
    assert failed_cleanup.category.is_dir()


@pytest.mark.parametrize('setting', ['TV_DOWNLOAD_DIR', 'DEFAULT_CLIENT_PATH', 'TORRENT_PATH'])
def test_protected_roots_are_never_removed(failed_cleanup, monkeypatch, setting):
    """Configured root directories remain even after successful failure handling."""
    protected = failed_cleanup.downloads / setting.lower()
    protected.mkdir()
    owned = protected / 'owned.mkv'
    owned.write_bytes(b'owned video')
    sibling = protected / 'unrelated.mkv'
    sibling.write_bytes(b'unrelated video')
    for name in ('TV_DOWNLOAD_DIR', 'DEFAULT_CLIENT_PATH', 'TORRENT_PATH'):
        monkeypatch.setattr(app, name, '')
    monkeypatch.setattr(app, setting, str(protected))
    result = ProcessResult(str(failed_cleanup.category), process_single_resource=True)

    result.process_failed(str(protected), resource_name=None)

    assert protected.is_dir()
    assert owned.read_bytes() == b'owned video'
    assert sibling.read_bytes() == b'unrelated video'


@pytest.mark.parametrize('resource_name', [
    None, '', 'missing.mkv', '../escape.mkv', os.path.join('..', 'escape.mkv'),
    'nested/show.mkv', 'Show.S01E01.nzb',
])
def test_missing_or_ambiguous_metadata_fails_closed(failed_cleanup, resource_name):
    """Missing names, traversal and directory-only NZB names never widen cleanup."""
    sibling = failed_cleanup.category / 'unrelated.mkv'
    sibling.write_bytes(b'unrelated video')
    outside = failed_cleanup.downloads / 'escape.mkv'
    outside.write_bytes(b'outside video')
    nested = failed_cleanup.category / 'nested'
    nested.mkdir()
    nested_file = nested / 'show.mkv'
    nested_file.write_bytes(b'nested video')
    result = ProcessResult(str(failed_cleanup.category), process_single_resource=True)

    result.process_failed(str(failed_cleanup.category), resource_name=resource_name)

    assert failed_cleanup.category.is_dir()
    assert sibling.read_bytes() == b'unrelated video'
    assert outside.read_bytes() == b'outside video'
    assert nested_file.read_bytes() == b'nested video'


@pytest.mark.parametrize('kind', ['file', 'folder'])
@pytest.mark.parametrize('manual_delete', [False, True])
def test_queued_single_resource_torrent_cleanup_is_scoped(failed_cleanup, monkeypatch, kind, manual_delete):
    """The download-handler queue path must scope cleanup to the named resource."""
    if kind == 'file':
        resource = failed_cleanup.category / 'show.name.s01e01.mkv'
        resource.write_bytes(b'owned video')
    else:
        resource = failed_cleanup.category / 'Show.S01E01.Release'
        resource.mkdir()
        (resource / 'show.s01e01.mkv').write_bytes(b'owned video')
    sibling = failed_cleanup.category / 'unrelated.mkv'
    sibling.write_bytes(b'unrelated video')
    processor = Mock(_output=[], **{'process.return_value': False})
    monkeypatch.setattr('medusa.process_tv.post_processor.PostProcessor', Mock(return_value=processor))
    monkeypatch.setattr(ProcessResult, 'already_postprocessed', Mock(return_value=False))
    for setting, value in {
        'POSTPONE_IF_SYNC_FILES': False,
        'POSTPONE_IF_NO_SUBS': False,
        'UNPACK': False,
        'USE_TORRENTS': False,
        'KODI_LIBRARY_CLEAN_PENDING': False,
    }.items():
        monkeypatch.setattr(app, setting, value)
    item = PostProcessQueueItem(
        path=str(failed_cleanup.category), resource_name=resource.name,
        process_method='copy', process_single_resource=True,
        proc_type='manual' if manual_delete else 'auto', delete_on=manual_delete
    )

    result = item.process_path()

    assert resource.exists() == (kind == 'folder')
    assert sibling.read_bytes() == b'unrelated video'
    assert failed_cleanup.category.is_dir()
    assert result.succeeded is False
    assert 'Failed Download Processing succeeded:' in result.output


@pytest.mark.parametrize('outcome', ['false', 'exception'])
def test_unsuccessful_retry_handling_preserves_resources(failed_cleanup, outcome):
    """Delete-failed must require a successfully scheduled retry."""
    resource = failed_cleanup.category / 'show.name.s01e01.mkv'
    resource.write_bytes(b'owned video')
    sibling = failed_cleanup.category / 'unrelated.mkv'
    sibling.write_bytes(b'unrelated video')
    failed_cleanup.processor.process.return_value = outcome == 'success'
    if outcome == 'exception':
        failed_cleanup.processor.process.side_effect = FailedPostProcessingFailedException('retry failed')
    result = ProcessResult(str(failed_cleanup.category), process_single_resource=True)

    result.process_failed(str(failed_cleanup.category), resource_name=resource.name)

    assert resource.read_bytes() == b'owned video'
    assert sibling.read_bytes() == b'unrelated video'
    assert failed_cleanup.category.is_dir()
    assert 'Failed Download Processing failed:' in result.output


@pytest.mark.parametrize('kind', ['file', 'folder'])
def test_symlink_resources_fail_closed(failed_cleanup, tmp_path, kind):
    """Symlinked failed resources are never followed or recursively removed."""
    outside = tmp_path / 'outside'
    outside.mkdir()
    target = outside / 'important.mkv'
    target.write_bytes(b'important data')
    sibling = failed_cleanup.category / 'unrelated.mkv'
    sibling.write_bytes(b'unrelated video')
    link = failed_cleanup.category / ('linked-release' if kind == 'folder' else 'linked.mkv')
    os.symlink(str(outside if kind == 'folder' else target), str(link))
    result = ProcessResult(str(failed_cleanup.category), process_single_resource=True)

    result.process_failed(str(failed_cleanup.category), resource_name=link.name)

    assert os.path.islink(str(link))
    assert target.read_bytes() == b'important data'
    assert sibling.read_bytes() == b'unrelated video'
    assert failed_cleanup.category.is_dir()


def test_retry_directory_containing_symlink_fails_closed(failed_cleanup, tmp_path):
    """Recursive cleanup refuses a resource tree containing an unexpected symlink."""
    outside = tmp_path / 'outside'
    outside.mkdir()
    target = outside / 'important.mkv'
    target.write_bytes(b'important data')
    release = failed_cleanup.category / 'Show.S01E01.Release'
    release.mkdir()
    video = release / 'show.s01e01.mkv'
    video.write_bytes(b'owned video')
    os.symlink(str(target), str(release / 'linked.mkv'))
    sibling = failed_cleanup.category / 'unrelated.mkv'
    sibling.write_bytes(b'unrelated video')
    result = ProcessResult(str(failed_cleanup.category), process_single_resource=True)

    result.process_failed(str(failed_cleanup.category), resource_name=release.name)

    assert video.read_bytes() == b'owned video'
    assert target.read_bytes() == b'important data'
    assert sibling.read_bytes() == b'unrelated video'
    assert failed_cleanup.category.is_dir()


def test_retry_does_not_remove_a_new_file(failed_cleanup):
    resource = failed_cleanup.category / 'episode.mkv'
    resource.write_bytes(b'original')

    def retry():
        resource.write_bytes(b'new download')
        return True

    failed_cleanup.processor.process.side_effect = retry
    result = ProcessResult(str(failed_cleanup.category), process_single_resource=True)
    result.process_failed(str(failed_cleanup.category), resource.name)
    assert resource.read_bytes() == b'new download'
