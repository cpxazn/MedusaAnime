# coding=utf-8
"""Offline single-resource priority API and worker checks."""
import json
import os
import sqlite3
import threading
from types import SimpleNamespace
from unittest.mock import Mock

from medusa import app, db, episode_replacement, post_processor, process_tv
from medusa.common import DOWNLOADED, Quality
from medusa.db import DBConnection
from medusa.search.queue import PostProcessQueue

import pytest

from tests import test_episode_update_events as upgrade
from tests.apiv2.test_postprocess_flags import _request


postprocessor_factory = upgrade.postprocessor_factory
recorded_events = upgrade.recorded_events
replacement = upgrade.replacement


ENDPOINT = '/postprocess/priority-v1'


@pytest.fixture
def staging(monkeypatch, tmp_path, http_client, create_url, auth_headers):
    queue = PostProcessQueue()
    monkeypatch.setattr(app, 'post_processor_queue_scheduler', SimpleNamespace(action=queue))
    monkeypatch.setattr(process_tv, 'PRIORITY_ROOT', str(tmp_path), raising=False)
    monkeypatch.setattr(process_tv.ws, 'Message', Mock())
    directory = tmp_path / 'job'
    directory.mkdir()
    source = directory / 'Show.S01E01.mkv'
    source.write_bytes(b'new')

    async def submit(endpoint=ENDPOINT, **changes):
        payload = dict(proc_dir=str(directory), resource=source.name, is_priority=True,
                       proc_type='manual', process_method='copy', force=True)
        payload.update(changes)
        return await _request(http_client, create_url, auth_headers, 'POST', endpoint, payload)

    return queue, source, submit


@pytest.mark.gen_test
async def test_unversioned_priority_cannot_scan(staging, monkeypatch):
    queue, source, submit = staging
    disguised = source.with_name('folder.mkv')
    disguised.mkdir()
    source.rename(disguised / source.name)
    response = await submit('/postprocess', resource=disguised.name)
    processed = []
    monkeypatch.setattr(post_processor.PostProcessor, 'process', lambda self: processed.append(self.file_path) or True)
    if queue.queue:
        queue.queue.pop().run()
    assert not processed
    assert response.code == 400 and not queue.queue


@pytest.mark.gen_test
async def test_priority_contract(staging, http_client, create_url, auth_headers):
    queue, source, submit = staging
    capability = await _request(http_client, create_url, auth_headers, 'GET', ENDPOINT)
    assert capability.code == 200
    assert json.loads(capability.body) == {'singleResourcePriorityVersion': 1}
    root = str(source.parent.parent)
    for changes in [dict(is_priority=v) for v in (1, False, None, 'true')] + [
        dict(proc_type='auto'), dict(process_method='move'), dict(delete_on=True), dict(failed=True),
        dict(proc_dir=root), dict(proc_dir=root + '/job/../job'), dict(proc_dir=root + '//job'),
        dict(proc_dir=root + '2/job'), dict(proc_dir=''), dict(resource='missing.mkv'),
        dict(resource=''), dict(resource=str(source)), dict(resource='../job/' + source.name),
        dict(resource='C:video.mkv'), dict(resource='a\\b.mkv'), dict(resource='sub.srt'),
    ]:
        response = await submit(**changes)
        assert response.code == 400 and not queue.queue, changes
    assert (await submit()).code == 201
    assert (await submit()).code == 202
    source.write_bytes(b'changed')
    assert (await submit()).code == 409
    assert len(queue.queue) == 1


@pytest.mark.gen_test
@pytest.mark.parametrize('name', ['video.txt', 'archive.rar', 'sample.mkv', '.hidden.mkv', 'C:video.mkv', 'bad?.mkv'])
async def test_reject_existing_non_video_or_unsafe_name(staging, name):
    queue, source, submit = staging
    source.rename(source.with_name(name))
    assert (await submit(resource=name)).code == 400
    assert not queue.queue


@pytest.mark.gen_test
async def test_identity_rechecked_after_history_lookup(staging, monkeypatch):
    queue, source, submit = staging
    assert (await submit(force=False)).code == 201
    calls = []

    def check_history(self, name):
        calls.append(name)
        source.write_bytes(b'changed during lookup')
        return False

    process = Mock(return_value=True)
    monkeypatch.setattr(process_tv.ProcessResult, 'already_postprocessed', check_history)
    monkeypatch.setattr(post_processor.PostProcessor, 'process', process)
    job = queue.queue.pop()
    job.run()
    assert calls == [source.name] and job.success is False
    process.assert_not_called()
    assert not queue.queue


@pytest.mark.gen_test
@pytest.mark.parametrize('change', ['missing', 'directory', 'link', 'parent', 'other', 'overwrite', 'swap'])
async def test_changed_target_fails_closed(staging, monkeypatch, change):
    queue, source, submit = staging
    processor = Mock()
    monkeypatch.setattr(post_processor, 'PostProcessor', processor)
    scan = Mock(side_effect=AssertionError)
    monkeypatch.setattr(process_tv.ProcessResult, 'process', scan)
    assert (await submit()).code == 201
    job = queue.queue.pop()
    other = source.parent.parent / 'other.mkv'
    other.write_bytes(b'not authorized')
    if change == 'parent':
        moved = source.parent.rename(source.parent.with_name('moved'))
        source.parent.symlink_to(moved, target_is_directory=True)
    elif change == 'other':
        source.with_name('extra.mkv').write_bytes(b'other')
    elif change == 'overwrite':
        source.write_bytes(b'changed')
    elif change == 'swap':
        other.replace(source)
    else:
        source.unlink()
        if change == 'directory':
            source.mkdir()
            (source / 'unrelated.mkv').write_bytes(b'other')
        elif change == 'link':
            source.symlink_to(other)
    job.run()
    assert job.success is False and not queue.queue
    processor.assert_not_called()
    scan.assert_not_called()
    if change not in ('overwrite', 'swap'):
        assert (await submit()).code == 400 and not queue.queue


@pytest.mark.gen_test
async def test_priority_then_automatic_freeze(
        staging, replacement, recorded_events, monkeypatch, http_client, create_url, auth_headers):
    queue, _, submit = staging
    processor, episodes, old, source = replacement
    source.with_suffix('.en.srt').unlink()
    monkeypatch.setattr(process_tv, 'PRIORITY_ROOT', str(source.parent.parent))
    monkeypatch.setattr(app, 'FREEZE_DOWNLOADED', True, raising=False)
    for row in recorded_events[1].select.return_value:
        row['location'] = str(old)
    commit = recorded_events[1].mass_action.side_effect
    recorded_events[1].mass_action.side_effect = lambda queries, **kwargs: commit(list(queries))
    processor._find_info.return_value = (episodes[0].series, 1, [1, 2], Quality.FULLHDWEBDL, -1)
    for ep in episodes:
        ep.status = DOWNLOADED
        ep.quality = Quality.HDWEBDL
    for name in ('_find_info', '_get_ep_obj', '_priority_from_history', '_run_extra_scripts'):
        monkeypatch.setattr(post_processor.PostProcessor, name, getattr(processor, name))
    target = dict(proc_dir=str(source.parent), resource=source.name)
    response = await submit(**target)
    assert response.code == 201 and old.read_bytes() == b'original'
    assert json.loads(response.body)['queueItem']['success'] is None
    queue.run()
    job = queue.current_item
    job.join(timeout=5)
    assert not job.is_alive()
    queue.run()
    status = await _request(http_client, create_url, auth_headers, 'GET', '/postprocess/' + job.identifier)
    assert json.loads(status.body)['state'] == 'finished'
    assert job.success is True and old.read_bytes() == source.read_bytes()
    installed = old.read_bytes()
    source.write_bytes(b'automatic')
    response = await _request(http_client, create_url, auth_headers, 'POST', '/postprocess',
                              dict(target, force=True, proc_type='auto', process_method='copy'))
    assert response.code == 201
    queue.run()
    automatic = queue.current_item
    automatic.join(timeout=5)
    assert not automatic.is_alive()
    assert 'frozen' in str(automatic.to_json['output'])
    assert old.read_bytes() == installed and source.read_bytes() == b'automatic'
    recorded_events[1].mass_action.assert_called_once()


@pytest.mark.gen_test
@pytest.mark.parametrize('extra', ['"episodes":[99]', '"unknown":true', '"is_priority":false', '"resource":"wrong.mkv"'])
async def test_priority_rejects_ambiguous_json(staging, http_client, create_url, auth_headers, extra):
    queue, source, _ = staging
    body = dict(proc_dir=str(source.parent), resource=source.name, proc_type='manual',
                process_method='copy', is_priority=True)
    response = await http_client.fetch(create_url(ENDPOINT), method='POST', raise_error=False,
                                       body='{' + extra + ',' + json.dumps(body)[1:],
                                       headers={'Content-Type': 'application/json'}, **auth_headers)
    assert response.code == 400 and not queue.queue


@pytest.mark.gen_test
@pytest.mark.parametrize('existing', [True, False])
@pytest.mark.parametrize('change', ['none', 'overwrite', 'ancestor', 'during_copy', 'before_publish', 'after_publish', 'sql'])
async def test_priority_install_binds_approved_file(
        staging, replacement, recorded_events, monkeypatch, tmp_path, existing, change):
    queue, _, submit = staging
    processor, episodes, old, original = replacement
    stage = tmp_path / 'outer' / 'job'
    stage.mkdir(parents=True)
    source = original.rename(stage / original.name)
    source.write_bytes(b'approved')
    if not existing:
        old.unlink()
        old.with_suffix('.en.srt').unlink()
    for ep in episodes:
        ep.location = str(old) if existing else ''
        ep.quality = Quality.HDWEBDL
    database = recorded_events[1]
    if not existing:
        database.select.return_value = []
    for row in database.select.return_value:
        row['location'] = str(old)
    commit = database.mass_action.side_effect
    database.mass_action.side_effect = lambda queries, **kwargs: commit(list(queries))
    checkpoints = []
    if change == 'sql':
        database.mass_action.side_effect = OSError('SQL failed')
    if change == 'during_copy':
        def copy(stream, output):
            source.rename(tmp_path / 'pinned')
            source.write_bytes(b'replaced')
            data = stream.read()
            checkpoints.append(data)
            output.write(data)

        monkeypatch.setattr(process_tv.shutil, 'copyfileobj', copy)

    def lookup():
        checkpoints.append('lookup')
        if change == 'overwrite':
            source.write_bytes(b'replaced')
        elif change == 'ancestor':
            stage.parent.rename(tmp_path / 'saved')
            alternate = tmp_path / 'alt' / stage.name
            alternate.mkdir(parents=True)
            (alternate / source.name).write_bytes(b'replaced')
            stage.parent.symlink_to(alternate.parent, target_is_directory=True)
        return episodes[0].series, 1, [1, 2], Quality.FULLHDWEBDL, -1

    processor._find_info.side_effect = lookup
    for name in ('_find_info', '_get_ep_obj', '_priority_from_history', '_run_extra_scripts'):
        monkeypatch.setattr(post_processor.PostProcessor, name, getattr(processor, name))
    publish = post_processor.Replacement.publish

    def intercept(transaction):
        checkpoints.append('publish')
        if change == 'before_publish':
            source.write_bytes(b'replaced')
        publish(transaction)
        if change == 'after_publish':
            source.write_bytes(b'replaced')

    monkeypatch.setattr(post_processor.Replacement, 'publish', intercept)
    assert (await submit(proc_dir=str(stage), resource=source.name)).code == 201
    job = queue.queue.pop()
    job.run()
    assert 'lookup' in checkpoints
    if change == 'none':
        assert job.success and old.read_bytes() == b'approved'
        database.mass_action.assert_called_once()
    else:
        if change.endswith('publish'):
            assert 'publish' in checkpoints
        if change == 'during_copy':
            assert b'approved' in checkpoints and 'publish' not in checkpoints
        assert job.success is False
        if change == 'sql':
            database.mass_action.assert_called_once()
        else:
            database.mass_action.assert_not_called()
        assert all(ep.location == (str(old) if existing else '') for ep in episodes)
        if existing:
            assert old.read_bytes() == b'original'
            assert old.with_suffix('.en.srt').read_bytes() == b'old subs'
        else:
            assert not old.exists()
    assert not list(old.parent.glob('.medusa-upgrade-*'))


@pytest.fixture
def priority_db(tmp_path, monkeypatch):
    """Use the production transaction and a separate writer, not the event fixture's fake commit."""
    writer = object.__new__(DBConnection)
    writer.filename = str(tmp_path / 'owners.db')
    writer.row_type = 'row'
    writer.connection = sqlite3.connect(writer.filename, timeout=0)
    monkeypatch.setitem(db.db_locks, writer.filename, threading.Lock())
    other = sqlite3.connect(writer.filename, timeout=0)
    other.execute('CREATE TABLE tv_episodes(indexer, showid, season, episode, location, status)')
    try:
        yield writer, other
    finally:
        writer.connection.close()
        other.close()


@pytest.mark.gen_test
@pytest.mark.parametrize('existing', [False, True])
@pytest.mark.parametrize('change', [
    'none', 'stage', 'published', 'foreign_inode', 'owner', 'late_owner', 'entry_owner', 'entry_source',
    'trigger_source', 'trigger_target', 'trigger_owner', 'backup', 'presql', 'retry', 'retry_owner',
    'duplicate_owner', 'stale_location', 'copy_swap', 'partial_backup', 'copy_rollback',
    'publication_edit', 'backup_edit',
])
async def test_priority_transaction(staging, replacement, priority_db, tmp_path, monkeypatch, existing, change):
    if change in ('backup', 'partial_backup', 'copy_rollback', 'backup_edit') and not existing:
        pytest.skip('A first import has no backup')
    queue, _, submit = staging
    processor, episodes, old, original = replacement
    stage = tmp_path / 'isolated'
    stage.mkdir()
    source = original.rename(stage / original.name)
    source.write_bytes(b'approved')
    if not existing:
        old.unlink()
        old.with_suffix('.en.srt').unlink()
    writer, other = priority_db
    monkeypatch.setattr(app, 'FREEZE_DOWNLOADED', True)
    monkeypatch.setattr(db, 'DBConnection', lambda: writer)
    location = str(old) if existing else ''
    other.executemany('INSERT INTO tv_episodes VALUES (1,123,1,?,?,0)', [(1, location), (2, location), (3, '')])
    other.commit()
    for ep in episodes:
        ep.location = location
        ep.get_sql.side_effect = lambda ep=ep, *, install: [
            'UPDATE tv_episodes SET status=?,location=? WHERE episode=?', [ep.status, ep.location, ep.episode]]
    processor._find_info.return_value = (episodes[0].series, 1, [1, 2], Quality.FULLHDWEBDL, -1)
    for name in ('_find_info', '_get_ep_obj', '_priority_from_history', '_run_extra_scripts'):
        monkeypatch.setattr(post_processor.PostProcessor, name, getattr(processor, name))
    reached = []

    def inject():
        reached.append(change)
        if change.endswith('owner'):
            conn = writer.connection if change == 'trigger_owner' else other
            alias = str(old.parent) + '/./' + old.name
            conn.execute('UPDATE tv_episodes SET location=? WHERE episode=3', [alias])
            if conn is other:
                other.commit()
        elif change == 'foreign_inode':
            foreign = tmp_path / 'foreign'
            foreign.write_bytes(b'outsider')
            foreign.replace(old)
        elif change in ('published', 'trigger_target', 'publication_edit', 'stage'):
            path = next(old.parent.glob('.medusa-upgrade-*/incoming.part')) if change == 'stage' else old
            stamp = path.stat().st_mtime_ns
            path.write_bytes(b'modified')
            os.utime(path, ns=(stamp, stamp))
        else:
            source.write_bytes(b'modified')

    if change in ('retry', 'retry_owner'):
        other.execute('BEGIN')
        other.execute('SELECT * FROM tv_episodes').fetchall()

        def release(seconds):
            other.rollback()
            if change == 'retry_owner':
                inject()
            else:
                reached.append(change)

        monkeypatch.setattr(db, 'time', SimpleNamespace(sleep=release))
    elif change == 'copy_swap':
        copy = process_tv.shutil.copyfileobj

        def swap(stream, output):
            copy(stream, output)
            output.flush()
            duplicate = tmp_path / 'duplicate'
            duplicate.write_bytes(source.read_bytes())
            duplicate.replace(output.name)
            reached.append(change)

        monkeypatch.setattr(process_tv.shutil, 'copyfileobj', swap)
    elif change == 'publication_edit':
        operation = 'replace' if existing else 'link'
        publish_file = getattr(os, operation)

        def edit_after_publish(src, dst, **kwargs):
            publish_file(src, dst, **kwargs)
            if os.path.basename(src) == 'incoming.part' and dst == str(old):
                inject()

        monkeypatch.setattr(os, operation, edit_after_publish)
    elif change == 'backup_edit':
        copystat = episode_replacement.shutil.copystat

        def edit_backup(src, dst, **kwargs):
            copystat(src, dst, **kwargs)
            if str(dst).endswith('.bak'):
                with open(dst, 'wb') as handle:
                    handle.write(b'corrupt!')
                reached.append(change)

        monkeypatch.setattr(os, 'link', Mock(side_effect=OSError('unsupported')))
        monkeypatch.setattr(episode_replacement.shutil, 'copystat', edit_backup)
        writer.connection.execute("CREATE TRIGGER abort BEFORE UPDATE ON tv_episodes BEGIN SELECT RAISE(ABORT,'x'); END")
    elif change == 'partial_backup':
        copy = episode_replacement.shutil.copyfileobj

        def partial(src, dest):
            if not dest.name.endswith('.bak'):
                return copy(src, dest)
            dest.write(b'partial')
            reached.append(change)
            raise OSError('disk full')

        monkeypatch.setattr(os, 'link', Mock(side_effect=OSError('unsupported')))
        monkeypatch.setattr(episode_replacement.shutil, 'copyfileobj', partial)
    elif change == 'duplicate_owner':
        other.execute('INSERT INTO tv_episodes VALUES (1,123,1,1,?,0)', [str(old.parent) + '/./' + old.name])
        other.commit()
        reached.append(change)
    elif change == 'stale_location':
        other.execute('UPDATE tv_episodes SET location=? WHERE episode=1', [str(tmp_path / 'elsewhere')])
        other.commit()
        reached.append(change)
    elif change == 'owner':
        inject()
    elif change == 'stage':
        publish = episode_replacement.Replacement.publish

        def before_publish(tx):
            inject()
            publish(tx)

        monkeypatch.setattr(episode_replacement.Replacement, 'publish', before_publish)
    elif change == 'backup':
        sync = episode_replacement._sync_dir

        def during_backup(path):
            sync(path)
            if '.medusa-upgrade-' in path:
                inject()

        monkeypatch.setattr(episode_replacement, '_sync_dir', during_backup)
    elif change in ('published', 'foreign_inode', 'late_owner', 'presql'):
        project = episodes[-1].to_json.side_effect

        def serialize():
            inject()
            return project()

        episodes[-1].to_json.side_effect = serialize
    elif change.startswith('entry'):
        write = writer.mass_action

        def at_entry(*args, **kwargs):
            inject()
            return write(*args, **kwargs)

        monkeypatch.setattr(writer, 'mass_action', at_entry)
    elif change.startswith('trigger') or change == 'copy_rollback':
        if change == 'copy_rollback':
            monkeypatch.setattr(os, 'link', Mock(side_effect=OSError('unsupported')))
        writer.connection.create_function('inject', 0, inject)
        writer.connection.execute('CREATE TRIGGER drift AFTER UPDATE ON tv_episodes WHEN NEW.episode=2 '
                                  'BEGIN SELECT inject(); END')
    assert (await submit(proc_dir=str(stage), resource=source.name)).code == 201
    job = queue.queue.pop()
    job.run()
    assert not writer.connection.in_transaction
    rows = list(other.execute('SELECT status,location FROM tv_episodes ORDER BY episode'))
    if change in ('none', 'retry'):
        assert reached == (['retry'] if change == 'retry' else [])
        assert job.success and old.read_bytes() == b'approved'
        assert rows == [(DOWNLOADED, str(old)), (DOWNLOADED, str(old)), (0, '')]
        source.write_bytes(b'automatic')
        assert (await submit('/postprocess', proc_dir=str(stage), resource=source.name,
                             proc_type='auto', is_priority=False)).code == 201
        automatic = queue.queue.pop()
        automatic.run()
        assert 'frozen' in str(automatic.to_json['output'])
        assert old.read_bytes() == b'approved' and source.read_bytes() == b'automatic'
        assert list(other.execute('SELECT status,location FROM tv_episodes ORDER BY episode')) == rows
    else:
        assert reached and job.success is False
        assert all(status == 0 for status, path in rows)
        assert rows[0][1] == (str(tmp_path / 'elsewhere') if change == 'stale_location' else location)
        if change == 'trigger_owner':
            assert rows[2] == (0, '')
        if change in ('published', 'trigger_target', 'publication_edit'):
            assert next(old.parent.glob('.medusa-conflict-*/changed.part')).read_bytes() == b'modified'
        if change == 'foreign_inode':
            assert old.read_bytes() == b'outsider'
            if existing:
                assert next(old.parent.glob('.medusa-upgrade-*/*.bak')).read_bytes() == b'original'
            return
        if existing:
            assert old.read_bytes() == b'original'
            assert old.with_suffix('.en.srt').read_bytes() == b'old subs'
        else:
            assert not old.exists()
    assert not list(old.parent.glob('.medusa-upgrade-*'))
