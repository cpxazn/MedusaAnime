# coding=utf-8
"""Focused safety tests for API RENAME_EPISODES transactions and rollback."""
import errno
import logging
import os
import sqlite3
import stat
import threading
import time
from pathlib import Path
from types import SimpleNamespace

from medusa import app, db, notifiers, rename_transaction
from medusa.metadata.kodi import KODIMetadata
from medusa.server.api.v2.series_operation import SeriesOperationHandler
from medusa.tv.episode import Episode

import pytest

from tests.apiv2.test_series_organize_season_folders import _insert_episode, organize_env  # noqa: F401
from tests.test_perf_rename_discovery import _db_rows, library, rename  # noqa: F401


def _unbuffered_bytes(path):
    with open(path, 'rb', buffering=0) as handle:
        return handle.read()


def _supports_dir_noreplace(parent):
    probe = parent / '.noreplace-probe-src'
    dst = parent / '.noreplace-probe-dst'
    probe.mkdir()
    try:
        pfd = os.open(parent, os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            return rename_transaction._renameat2_noreplace(pfd, probe.name, pfd, dst.name) == 0
        finally:
            os.close(pfd)
    finally:
        if dst.exists():
            dst.rmdir()
        if probe.exists():
            probe.rmdir()


@pytest.mark.parametrize('outcome', ['success', 'abort_second', 'ignore_second', 'sidecar_race'])
def test_multirow_rollback_and_success(library, organize_env, monkeypatch, outcome):  # noqa: F811
    root = organize_env['show_root']
    source = library(1, 'source.mkv')
    sidecar = source.with_suffix('.en.srt')
    nfo = source.with_suffix('.nfo')
    sidecar.write_bytes(b'sub-bytes')
    nfo.write_bytes(b'<episodedetails/>')

    con = db.DBConnection()
    _insert_episode(organize_env['series'], 1, 2, source)
    series = organize_env['series']
    ep1 = series.get_episode(1, 1)
    ep2 = series.get_episode(1, 2)
    ep1.reset_dirty()
    ep2.reset_dirty()
    monkeypatch.setattr(Episode, 'proper_path', lambda self: os.path.join('Season 01', 'Show - S01E01E02'))
    provider = KODIMetadata()
    provider.episode_metadata = True
    monkeypatch.setattr(app, 'metadata_provider_dict', {'kodi': provider})
    monkeypatch.setattr(app, 'USE_SYNOINDEX', True)

    events = []

    def record_folder(path):
        events.append(('addFolder', path, [r['location'] for r in _db_rows()]))

    def record_move(old_path, new_path):
        events.append(('move_file', old_path, new_path, [r['location'] for r in _db_rows()]))

    monkeypatch.setattr(notifiers.synoindex_notifier, 'addFolder', record_folder)
    monkeypatch.setattr(notifiers.synoindex_notifier, 'move_file', record_move)

    season_dir = root / 'Season 01'
    target = season_dir / 'Show - S01E01E02.mkv'
    target_srt = season_dir / 'Show - S01E01E02.en.srt'
    target_nfo = season_dir / 'Show - S01E01E02.nfo'

    if outcome == 'abort_second':
        con.action(
            'CREATE TEMP TRIGGER block_ep2 BEFORE UPDATE ON tv_episodes '
            "WHEN NEW.episode = 2 BEGIN SELECT RAISE(ABORT, 'row2'); END"
        )
    elif outcome == 'ignore_second':
        con.action(
            'CREATE TEMP TRIGGER ignore_ep2 BEFORE UPDATE ON tv_episodes '
            'WHEN NEW.episode = 2 BEGIN SELECT RAISE(IGNORE); END'
        )
    elif outcome == 'sidecar_race':
        orig_publish = rename_transaction._publish

        def race(src, dst, *args, **kwargs):
            if Path(src) == sidecar:
                with open(dst, 'xb') as handle:
                    handle.write(b'competitor')
            return orig_publish(src, dst, *args, **kwargs)

        monkeypatch.setattr(rename_transaction, '_publish', race)

    if outcome == 'abort_second':
        with pytest.raises(sqlite3.IntegrityError, match='row2'):
            rename('s1e1')
    else:
        rename('s1e1')

    rows = _db_rows()
    assert len(rows) == 2
    if outcome == 'success':
        assert not source.exists() and not sidecar.exists() and not nfo.exists()
        assert _unbuffered_bytes(target) == b'source.mkv'
        assert _unbuffered_bytes(target_srt) == b'sub-bytes'
        assert _unbuffered_bytes(target_nfo) == b'<episodedetails/>'
        assert [r['location'] for r in rows] == [str(target), str(target)]
        assert [r['file_size'] for r in rows] == [len(b'source.mkv'), len(b'source.mkv')]
        meta_rows = con.select('SELECT hasnfo FROM tv_episodes ORDER BY episode')
        assert [bool(r['hasnfo']) for r in meta_rows] == [True, True]
        assert ep1.location == str(target) and ep2.location == str(target)
        assert ep1.hasnfo and ep2.hasnfo
        assert not ep1.dirty and not ep2.dirty
        assert events == [
            ('addFolder', str(season_dir), [str(target), str(target)]),
            ('move_file', str(source), str(target), [str(target), str(target)]),
        ]
    else:
        assert _unbuffered_bytes(source) == b'source.mkv'
        assert _unbuffered_bytes(sidecar) == b'sub-bytes'
        assert _unbuffered_bytes(nfo) == b'<episodedetails/>'
        assert not target.exists() and not target_nfo.exists()
        if outcome == 'sidecar_race':
            assert _unbuffered_bytes(target_srt) == b'competitor'
        else:
            assert not target_srt.exists()
            if _supports_dir_noreplace(root):
                assert not season_dir.exists()
            else:
                assert season_dir.is_dir() and not list(season_dir.iterdir())
        assert [r['location'] for r in rows] == [str(source), str(source)]
        assert ep1.location == str(source) and ep2.location == str(source)
        assert not ep1.dirty and not ep2.dirty
        assert events == []


@pytest.mark.parametrize('fallback_errno', [errno.EXDEV, errno.EPERM])
@pytest.mark.parametrize('fail_db', [False, True])
def test_exdev_and_no_link_fallback(library, organize_env, monkeypatch, fallback_errno, fail_db):  # noqa: F811
    source = library(1, 'source.mkv')
    sidecar = source.with_suffix('.srt')
    sidecar.write_bytes(b'sub')
    target = organize_env['show_root'] / 'Season 01' / 'target.mkv'
    monkeypatch.setattr(Episode, 'proper_path', lambda self: os.path.join('Season 01', 'target'))

    orig_publish = rename_transaction._publish

    def emulate_cross_device(src, dst, *args, **kwargs):
        if Path(src) in (source, sidecar):
            raise OSError(fallback_errno, os.strerror(fallback_errno), dst)
        if fallback_errno == errno.EPERM and Path(dst).parent == target.parent:
            raise OSError(errno.EPERM, os.strerror(errno.EPERM), dst)
        return orig_publish(src, dst, *args, **kwargs)

    monkeypatch.setattr(rename_transaction, '_publish', emulate_cross_device)
    if fail_db:
        db.DBConnection().action('CREATE TEMP TRIGGER reject BEFORE UPDATE ON tv_episodes BEGIN SELECT RAISE(IGNORE); END')

    rename('s1e1')

    if fail_db:
        assert _unbuffered_bytes(source) == b'source.mkv'
        assert _unbuffered_bytes(sidecar) == b'sub'
        assert not target.exists()
        if _supports_dir_noreplace(organize_env['show_root']):
            assert not target.parent.exists()
        else:
            assert target.parent.is_dir() and not list(target.parent.iterdir())
        assert _db_rows()[0]['location'] == str(source)
    else:
        assert not source.exists() and not sidecar.exists()
        assert _unbuffered_bytes(target) == b'source.mkv'
        assert _unbuffered_bytes(target.with_suffix('.srt')) == b'sub'
        assert not list((organize_env['show_root'] / '.medusa-recovery').iterdir())
        assert _db_rows()[0]['location'] == str(target)


@pytest.mark.parametrize('mode', ['retry_ok', 'retry_external_commit', 'retry_tamper_preserving_mtime'])
def test_sqlite_lock_retry_and_tamper_checks(library, organize_env, monkeypatch, mode):  # noqa: F811
    source = library(1, 'source.mkv')
    orig_bytes = b'source.mkv'
    target = organize_env['show_root'] / 'target.mkv'
    monkeypatch.setattr(Episode, 'proper_path', lambda self: 'target')
    con = db.DBConnection()
    orig_execute = db.DBConnection._execute
    attempts = [0]

    def on_sleep(_sec):
        if mode == 'retry_external_commit':
            with sqlite3.connect(con.path) as writer:
                writer.execute('UPDATE tv_episodes SET watched = 1 WHERE episode = 1')
            writer.close()
        elif mode == 'retry_tamper_preserving_mtime':
            before_stat = os.lstat(target)
            tampered = b'X' * len(orig_bytes)
            assert len(tampered) == len(orig_bytes)
            target.write_bytes(tampered)
            os.utime(target, ns=(before_stat.st_atime_ns, before_stat.st_mtime_ns))

    def locked_once(self, query, args=None, **kwargs):
        if query.startswith('UPDATE tv_episodes') and attempts[0] == 0:
            attempts[0] += 1
            raise sqlite3.OperationalError('database is locked')
        return orig_execute(self, query, args, **kwargs)

    monkeypatch.setattr(time, 'sleep', on_sleep)
    monkeypatch.setattr(db.DBConnection, '_execute', locked_once)

    rename('s1e1')

    assert attempts[0] == 1
    if mode == 'retry_ok':
        assert not source.exists()
        assert _unbuffered_bytes(target) == orig_bytes
        assert _db_rows()[0]['location'] == str(target)
    elif mode == 'retry_external_commit':
        assert _unbuffered_bytes(source) == orig_bytes
        assert not target.exists()
        assert _db_rows()[0]['location'] == str(source)
        assert con.selectOne('SELECT watched FROM tv_episodes')['watched'] == 1
    else:
        # In-place tamper changed ctime -> verify() rejected commit -> DB stays source,
        # and ambiguous recovery preserves both names instead of deleting either.
        assert _db_rows()[0]['location'] == str(source)
        assert _unbuffered_bytes(source) == b'X' * len(orig_bytes)
        assert _unbuffered_bytes(target) == b'X' * len(orig_bytes)


@pytest.mark.parametrize('when', ['at_link', 'before_rollback', 'post_commit_retire'])
def test_foreign_race_and_ambiguous_recovery(library, organize_env, monkeypatch, caplog, when):  # noqa: F811
    source = library(1, 'source.mkv')
    sidecar = source.with_suffix('.srt')
    sidecar.write_bytes(b'sub')
    target = organize_env['show_root'] / 'target.mkv'
    target_srt = target.with_suffix('.srt')
    monkeypatch.setattr(Episode, 'proper_path', lambda self: 'target')

    orig_publish = rename_transaction._publish

    def race_publish(src, dst, *args, **kwargs):
        if when == 'before_rollback' and Path(src) == sidecar:
            os.unlink(target)
            with open(target, 'wb') as handle:
                handle.write(b'foreign-video')
            raise OSError(errno.EACCES, 'sidecar failed')
        orig_publish(src, dst, *args, **kwargs)
        if when == 'at_link' and Path(src) == sidecar:
            os.unlink(dst)
            with open(dst, 'wb') as handle:
                handle.write(b'foreign-sub')

    if when in ('at_link', 'before_rollback'):
        monkeypatch.setattr(rename_transaction, '_publish', race_publish)
    else:
        retire_attempts = []
        orig_move = rename_transaction._move_noreplace

        def fail_retire(path, *args, **kwargs):
            if Path(path).resolve() == source:
                retire_attempts.append(path)
                raise PermissionError('cannot unlink source')
            return orig_move(path, *args, **kwargs)

        monkeypatch.setattr(rename_transaction, '_move_noreplace', fail_retire)

    with caplog.at_level(logging.WARNING):
        rename('s1e1')

    if when == 'at_link':
        assert _unbuffered_bytes(source) == b'source.mkv'
        assert _unbuffered_bytes(sidecar) == b'sub'
        assert not target.exists()
        assert _unbuffered_bytes(target_srt) == b'foreign-sub'
        assert _db_rows()[0]['location'] == str(source)
        assert 'recovery paths' in caplog.text
    elif when == 'before_rollback':
        assert _unbuffered_bytes(source) == b'source.mkv'
        assert _unbuffered_bytes(sidecar) == b'sub'
        assert _unbuffered_bytes(target) == b'foreign-video'
        assert not target_srt.exists()
        assert _db_rows()[0]['location'] == str(source)
        assert 'Manual recovery required' in caplog.text
    else:
        assert len(retire_attempts) == 1
        assert _unbuffered_bytes(source) == b'source.mkv'
        assert _unbuffered_bytes(target) == b'source.mkv'
        assert not sidecar.exists()
        assert _unbuffered_bytes(target_srt) == b'sub'
        assert _db_rows()[0]['location'] == str(target)
        assert 'Manual recovery required' in caplog.text


@pytest.mark.parametrize('dirty_late', [False, True])
@pytest.mark.parametrize('fail', [False, True])
def test_late_cached_metadata_protection(library, organize_env, monkeypatch, dirty_late, fail):  # noqa: F811
    source = library(1, 'source.mkv')
    target = organize_env['show_root'] / 'target.mkv'
    monkeypatch.setattr(Episode, 'proper_path', lambda self: 'target')
    series = organize_env['series']
    del series.episodes[1][1]

    orig_publish = rename_transaction._publish
    late_loaded = []

    def load_during_publish(src, dst, *args, **kwargs):
        if not late_loaded:
            cached = series.get_episode(1, 1)
            cached.reset_dirty()
            if dirty_late:
                cached.name = 'Late edit'
                cached.file_size = 99999
            late_loaded.append(cached)
        return orig_publish(src, dst, *args, **kwargs)

    monkeypatch.setattr(rename_transaction, '_publish', load_during_publish)
    if fail:
        db.DBConnection().action('CREATE TEMP TRIGGER reject BEFORE UPDATE ON tv_episodes BEGIN SELECT RAISE(IGNORE); END')

    rename('s1e1')

    assert len(late_loaded) == 1
    cached = late_loaded[0]
    persisted = _db_rows()[0]
    if fail:
        assert _unbuffered_bytes(source) == b'source.mkv'
        assert not target.exists()
        assert persisted['location'] == str(source)
        assert cached.location == str(source)
        if dirty_late:
            assert (cached.name, cached.file_size, cached.dirty) == ('Late edit', 99999, True)
        else:
            assert (cached.name, cached.dirty) == ('Episode 1', False)
    else:
        assert not source.exists()
        assert _unbuffered_bytes(target) == b'source.mkv'
        assert persisted['location'] == str(target)
        assert persisted['file_size'] == len(b'source.mkv')
        assert cached.location == str(target)
        if dirty_late:
            assert (cached.name, cached.file_size, cached.dirty) == ('Late edit', 99999, True)
            assert db.DBConnection().selectOne('SELECT name FROM tv_episodes')['name'] == 'Episode 1'
        else:
            assert (cached.name, cached.file_size, cached.dirty) == ('Episode 1', len(b'source.mkv'), False)


def test_non_api_episode_rename_preserved(library, organize_env, monkeypatch):  # noqa: F811
    source = library(1, 'source.mkv')
    sidecar = source.with_suffix('.srt')
    sidecar.write_bytes(b'sub')
    target = organize_env['show_root'] / 'Season 01' / 'target.mkv'
    monkeypatch.setattr(Episode, 'proper_path', lambda self: os.path.join('Season 01', 'target'))

    episode = organize_env['series'].get_episode(1, 1)
    episode.rename()

    assert not source.exists() and not sidecar.exists()
    assert _unbuffered_bytes(target) == b'source.mkv'
    assert _unbuffered_bytes(target.with_suffix('.srt')) == b'sub'
    assert _db_rows()[0]['location'] == str(target)


@pytest.mark.parametrize('fault', ['link', 'stage', 'metadata', 'symlink', 'swap_source'])
@pytest.mark.parametrize('dirty', [False, True])
def test_publication_boundary(library, organize_env, monkeypatch, fault, dirty):  # noqa: F811
    source = library(1, 'source.mkv')
    sibling = library(2, 'sibling.mkv')
    cached = organize_env['series'].get_episode(1, 1)
    cached.reset_dirty()
    if dirty:
        cached.name = 'Unsaved'
    monkeypatch.setattr(Episode, 'proper_path', lambda self: 'target{0}'.format(self.episode))
    target = source.with_name('target1.mkv')
    outside = source.parent.parent / 'outside'
    outside.write_bytes(b'outside')
    outside.chmod(0o600)
    source.chmod(0o644)
    publish, link = rename_transaction._publish, os.link
    copystat, chmod = rename_transaction.shutil.copystat, os.fchmod
    hit = []

    def edit():
        hit.append(True)
        stamp = target.stat()
        target.write_bytes(b'X' * stamp.st_size)
        os.utime(target, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))

    def inject(src, dst, *args, **kwargs):
        if Path(dst) == target:
            if fault in ('metadata', 'symlink'):
                raise OSError(errno.EPERM, 'no links')
            if fault == 'stage' and Path(src) == source:
                raise OSError(errno.EXDEV, 'cross device')
        return publish(src, dst, *args, **kwargs)

    def at_link(src, dst, **kwargs):
        if 'dst_dir_fd' in kwargs:
            destination = Path('/proc/self/fd/{0}'.format(kwargs['dst_dir_fd'])).resolve() / dst
        else:
            destination = Path(dst)
        if destination == target and fault == 'swap_source':
            hit.append(True)
            source.rename(source.with_suffix('.saved'))
            source.write_bytes(b'foreign')
        link(src, dst, **kwargs)
        if destination == target and fault in ('link', 'stage'):
            edit()

    def metadata(func, *args, **kwargs):
        final = target.exists() and not hit
        if final and fault == 'symlink':
            hit.append(True)
            target.unlink()
            target.symlink_to(outside)
        func(*args, **kwargs)
        if final and fault == 'metadata':
            edit()

    monkeypatch.setattr(rename_transaction, '_publish', inject)
    monkeypatch.setattr(os, 'link', at_link)
    monkeypatch.setattr(os, 'fchmod', lambda *a: metadata(chmod, *a))
    monkeypatch.setattr(rename_transaction.shutil, 'copystat', lambda *a, **kw: metadata(copystat, *a, **kw))
    rename('s1e1', 's1e2')
    assert hit == [True]
    if fault == 'swap_source':
        assert source.read_bytes() == b'foreign'
        assert not target.exists() or target.read_bytes() == b'source.mkv'
    elif fault == 'symlink':
        assert target.is_symlink() and outside.stat().st_mode & 0o777 == 0o600
        assert source.read_bytes() == b'source.mkv'
    else:
        assert target.read_bytes() == b'X' * len(b'source.mkv')
        assert source.read_bytes() == (target.read_bytes() if fault == 'link' else b'source.mkv')
    assert cached.location == _db_rows()[0]['location'] == str(source)
    assert cached.dirty == dirty and cached.name == ('Unsaved' if dirty else 'Episode 1')
    assert not sibling.exists() and Path(_db_rows()[1]['location']).read_bytes() == b'sibling.mkv'


@pytest.mark.parametrize('phase', ['success', 'rollback', 'partial', 'occupied', 'partial_clean'])
def test_swap_at_removal(library, monkeypatch, caplog, phase):  # noqa: F811
    source = library(1, 'source.mkv')
    target = source.with_name('target.mkv')
    monkeypatch.setattr(Episode, 'proper_path', lambda self: 'target')
    victim = source if phase == 'success' else target
    hit = []

    def intercept(func, path, *args, **kwargs):
        public = Path(path).parent.resolve() / Path(path).name
        if phase != 'partial_clean' and public == victim and not hit:
            hit.append(True)
            victim.rename(victim.with_suffix('.saved'))
            victim.write_bytes(b'foreign')
        result = func(path, *args, **kwargs)
        if phase == 'occupied' and public == victim:
            victim.write_bytes(b'new claimant')
        return result

    unlink, move = os.unlink, rename_transaction._move_noreplace
    monkeypatch.setattr(os, 'unlink', lambda *a, **kw: intercept(unlink, *a, **kw))
    monkeypatch.setattr(rename_transaction, '_move_noreplace', lambda *a, **kw: intercept(move, *a, **kw))
    if phase in ('rollback', 'occupied'):
        db.DBConnection().action('CREATE TEMP TRIGGER reject BEFORE UPDATE ON tv_episodes BEGIN SELECT RAISE(IGNORE); END')
    if phase.startswith('partial'):
        def unsupported(*args, **kwargs):
            raise OSError(errno.EPERM, 'no links')

        copy = rename_transaction.shutil.copyfileobj

        def fail_copy(src, dst):
            if not target.exists():
                return copy(src, dst)
            dst.write(src.read(1))
            raise OSError('partial')

        monkeypatch.setattr(rename_transaction, '_publish', unsupported)
        monkeypatch.setattr(rename_transaction.shutil, 'copyfileobj', fail_copy)
    rename('s1e1')
    if phase == 'partial_clean':
        assert not target.exists() and not list((source.parent / '.medusa-recovery').iterdir())
        assert source.read_bytes() == b'source.mkv' and _db_rows()[0]['location'] == str(source)
        return
    assert hit
    if phase == 'occupied':
        assert victim.read_bytes() == b'new claimant'
    if phase == 'occupied' or not victim.exists():
        # Some FUSE volumes reject RENAME_NOREPLACE. Never retry with replace.
        captured, = (source.parent / '.medusa-recovery').glob('capture-*')
        assert captured.read_bytes() == b'foreign' and str(captured) in caplog.text
    else:
        assert victim.read_bytes() == b'foreign'
    persisted = target if phase == 'success' else source
    assert persisted.read_bytes() == b'source.mkv' and _db_rows()[0]['location'] == str(persisted)


@pytest.mark.parametrize('writer', [None, 'external', 'shared'])
def test_busy_commit_retry(library, organize_env, monkeypatch, writer):  # noqa: F811
    source = library(1, 'source.mkv')
    _insert_episode(organize_env['series'], 1, 2, source)
    target = source.with_name('target.mkv')
    monkeypatch.setattr(Episode, 'proper_path', lambda self: 'target')
    con = db.DBConnection()
    raw = con.connection
    mode = raw.execute('PRAGMA journal_mode').fetchone()['journal_mode']
    timeout = raw.execute('PRAGMA busy_timeout').fetchone()['timeout']
    reader = sqlite3.connect(con.path)
    sleeps = []

    def release(seconds):
        sleeps.append(raw.total_changes - start)
        assert not raw.in_transaction
        reader.rollback()
        if writer:
            connection = reader if writer == 'external' else raw
            connection.execute('UPDATE tv_episodes SET watched = 1 WHERE episode = 1')
            connection.commit()

    try:
        assert raw.execute('PRAGMA journal_mode=DELETE').fetchone()['journal_mode'] == 'delete'
        raw.execute('PRAGMA busy_timeout=1')
        reader.execute('BEGIN')
        reader.execute('SELECT * FROM tv_episodes').fetchall()
        start = raw.total_changes
        monkeypatch.setattr(time, 'sleep', release)
        rename('s1e1')
        assert sleeps == [2]
        persisted = source if writer else target
        assert persisted.read_bytes() == b'source.mkv'
        assert not (target if writer else source).exists()
        assert [row['location'] for row in _db_rows()] == [str(persisted)] * 2
        if writer:
            assert reader.execute('SELECT watched FROM tv_episodes WHERE episode=1').fetchone() == (1,)
    finally:
        reader.close()
        raw.execute('PRAGMA busy_timeout={0}'.format(timeout))
        raw.execute('PRAGMA journal_mode={0}'.format(mode)).fetchone()


@pytest.mark.parametrize('cache', ['clean', 'dirty', 'late', 'commit'])
def test_concurrent_name_save(library, organize_env, monkeypatch, cache):  # noqa: F811
    source = library(1, 'source.mkv')
    target = source.with_name('target.mkv')
    monkeypatch.setattr(Episode, 'proper_path', lambda self: 'target')
    series = organize_env['series']
    cached = series.get_episode(1, 1)
    cached.reset_dirty()
    if cache == 'dirty':
        cached.name = 'Pending'
    if cache == 'late':
        del series.episodes[1][1]
    publish, retire = rename_transaction._publish, rename_transaction._retire
    mass_action, init = db.DBConnection.mass_action, db.DBConnection.__init__
    snapshot = threading.Event()
    saves = []

    def load(*args, **kwargs):
        nonlocal cached
        cached = series.get_episode(1, 1)
        return publish(*args, **kwargs)

    def save():
        cached.name = 'Updated'
        cached.save_to_db()
        saves.append(cached.location)

    writer = threading.Thread(target=save, daemon=True)

    def connect(self, *args, **kwargs):
        # save_to_db has already copied location into its values before opening the DB.
        if threading.current_thread() is writer:
            snapshot.set()
        init(self, *args, **kwargs)

    def transaction(self, *args, **kwargs):
        if not kwargs.get('transaction_check'):
            return mass_action(self, *args, **kwargs)
        check = kwargs['transaction_check']

        def after_update(connection, written):
            check(connection, written)
            if written:
                writer.start()
                snapshot.wait(1)  # A coordinated writer may wait for cache publication.

        kwargs['transaction_check'] = after_update
        return mass_action(self, *args, **kwargs)

    def before_retirement(*args, **kwargs):
        if not kwargs['rollback']:
            writer.start()
            writer.join(3)
        return retire(*args, **kwargs)

    if cache == 'late':
        monkeypatch.setattr(rename_transaction, '_publish', load)
    if cache == 'commit':
        monkeypatch.setattr(db.DBConnection, '__init__', connect)
        monkeypatch.setattr(db.DBConnection, 'mass_action', transaction)
    else:
        monkeypatch.setattr(rename_transaction, '_retire', before_retirement)
    rename('s1e1')
    writer.join(3)
    assert not writer.is_alive() and saves
    row = db.DBConnection().selectOne('SELECT location, name FROM tv_episodes')
    assert row['name'] == 'Updated'
    assert target.read_bytes() == b'source.mkv' and not source.exists()
    assert row['location'] == cached.location == str(target)


@pytest.mark.parametrize('layout', ['existing', 'nested', 'new'])
@pytest.mark.parametrize('copy', [False, True])
def test_destination_ancestor_swap(library, monkeypatch, layout, copy):  # noqa: F811
    source = library(1, 'source.mkv')
    parent = source.parent / 'season'
    outside = source.parent.parent / 'outside'
    outside.mkdir()
    if layout != 'new':
        parent.mkdir()
    if layout == 'nested':
        (parent / 'sub').mkdir()
        (outside / 'sub').mkdir()
    path = 'season/sub/target' if layout == 'nested' else 'season/target'
    monkeypatch.setattr(Episode, 'proper_path', lambda self: path)
    digest = rename_transaction._digest
    moved = parent.with_name('moved')

    def swap(*args):
        result = digest(*args)
        if not moved.exists():
            parent.rename(moved)
            parent.symlink_to(outside, target_is_directory=True)
        return result

    def no_links(*args, **kwargs):
        raise OSError(errno.EPERM, 'no links')

    if copy:
        monkeypatch.setattr(rename_transaction, '_publish', no_links)
    monkeypatch.setattr(rename_transaction, '_digest', swap)
    rename('s1e1')
    assert parent.is_symlink()
    assert not list(outside.rglob('*.mkv')) and not list(moved.rglob('*.mkv'))
    assert source.read_bytes() == b'source.mkv' and _db_rows()[0]['location'] == str(source)


def test_unsupported_platform(library, monkeypatch):  # noqa: F811
    source = library(1, 'source.mkv')
    monkeypatch.setattr(rename_transaction, 'sys', SimpleNamespace(platform='darwin'))
    handler = SimpleNamespace(request=SimpleNamespace(body='{"type":"RENAME_EPISODES","episodes":["s1e1"]}'),
                              _bad_request=lambda reason: (400, reason), _created=lambda: (201, ''))
    status, detail = SeriesOperationHandler.post(handler, 'tvdb101')
    assert status == 400 and detail
    assert source.read_bytes() == b'source.mkv' and _db_rows()[0]['location'] == str(source)


@pytest.mark.parametrize('fault', ['space', 'metadata', 'collision', 'exclusive', 'foreign'])
def test_owned_copy_cleanup(library, monkeypatch, fault):  # noqa: F811
    source = library(1, 'source.mkv')
    target = source.with_name('target.mkv')
    monkeypatch.setattr(Episode, 'proper_path', lambda self: 'target')
    metadata = rename_transaction._copy_metadata
    hits = []

    def no_links(src, dst, *args, **kwargs):
        if fault == 'collision' and Path(src) != source:
            target.write_bytes(b'foreign')
            hits.append(True)
            raise FileExistsError(errno.EEXIST, 'occupied')
        raise OSError(errno.EPERM, 'no links')

    def copy(src, dst):
        dst.write(src.read(1))
        hits.append(True)
        raise OSError(errno.ENOSPC, 'full')

    def fail_metadata(handle, info):
        if fault == 'metadata' or target.exists():
            if fault == 'foreign':
                target.unlink()
                target.write_bytes(b'foreign')
            hits.append(True)
            raise OSError(errno.EIO, 'metadata')
        metadata(handle, info)

    monkeypatch.setattr(rename_transaction, '_publish', no_links)
    if fault == 'space':
        monkeypatch.setattr(rename_transaction.shutil, 'copyfileobj', copy)
    monkeypatch.setattr(rename_transaction, '_copy_metadata', fail_metadata)
    rename('s1e1')
    assert hits == [True]
    assert source.read_bytes() == b'source.mkv' and _db_rows()[0]['location'] == str(source)
    if fault in ('collision', 'foreign'):
        assert target.read_bytes() == b'foreign'
    else:
        assert not target.exists()
    assert not list((source.parent / '.medusa-recovery').iterdir())


def test_unbuffered_short_write_fails_before_next_block():
    writer = rename_transaction._CheckedWriter(SimpleNamespace(write=lambda data: 3))
    with pytest.raises(OSError, match='Short rename copy'):
        writer.write(b'source.mkv')


@pytest.mark.parametrize('stage', [True, False])
def test_short_copy_is_retryable(library, monkeypatch, stage):  # noqa: F811
    source = library(1, 'source.mkv')
    target = source.with_name('target.mkv')
    monkeypatch.setattr(Episode, 'proper_path', lambda self: 'target')
    copy = rename_transaction.shutil.copyfileobj
    hits = []

    def no_links(*args, **kwargs):
        raise OSError(errno.EPERM, 'no links')

    def truncate(src, dst):
        if stage != target.exists() and not hits:
            hits.append(True)
            dst.write(src.read(3))
            return
        copy(src, dst)

    monkeypatch.setattr(rename_transaction, '_publish', no_links)
    monkeypatch.setattr(rename_transaction.shutil, 'copyfileobj', truncate)
    rename('s1e1')
    assert hits and source.read_bytes() == b'source.mkv'
    assert _db_rows()[0]['location'] == str(source)
    assert not target.exists() and not list((source.parent / '.medusa-recovery').iterdir())
    rename('s1e1')
    assert target.read_bytes() == b'source.mkv' and not source.exists()
    assert _db_rows()[0]['location'] == str(target)


def test_source_parent_swap_at_capture(library, organize_env, monkeypatch):  # noqa: F811
    (organize_env['show_root'] / 'Original').mkdir()
    source = library(1, 'Original/source.mkv')
    root = source.parent.parent
    outside = root.parent / 'outside'
    outside.mkdir()
    alias = outside / source.name
    (outside / 'preserve').mkdir()
    os.link(source, alias)
    monkeypatch.setattr(Episode, 'proper_path', lambda self: 'target')
    move_dir, move_noreplace = os.rename, rename_transaction._move_noreplace
    hits = []

    def swap(path, dst_directory, dest, **kwargs):
        if dest.startswith('capture-') and Path(path).name == source.name and not hits:
            hits.append(True)
            move_dir(source.parent, root / 'saved')
            source.parent.symlink_to(outside, target_is_directory=True)
        return move_noreplace(path, dst_directory, dest, **kwargs)

    monkeypatch.setattr(rename_transaction, '_move_noreplace', swap)
    rename('s1e1')
    assert hits and alias.exists()
    assert (outside / 'preserve').is_dir()
    assert alias.read_bytes() == (root / 'target.mkv').read_bytes()


@pytest.mark.parametrize('replace', [False, True])
def test_deferred_cleanup_checks_parent_identity(library, organize_env, monkeypatch, replace):  # noqa: F811
    root = organize_env['show_root']
    folder = root / 'Original'
    folder.mkdir()
    library(1, 'Original/source.mkv')
    (folder / 'empty').mkdir()
    (folder / 'keep').mkdir()
    (folder / 'keep' / 'data').write_bytes(b'keep')
    monkeypatch.setattr(Episode, 'proper_path', lambda self: 'target')

    def after_move(*args):
        if replace:
            folder.rename(root / 'saved')
            folder.mkdir()
            (folder / 'empty').mkdir()

    monkeypatch.setattr(notifiers.synoindex_notifier, 'move_file', after_move)
    rename('s1e1')
    assert (root / 'target.mkv').exists()
    assert (folder / 'empty').is_dir() == replace
    original = root / 'saved' if replace else folder
    assert (original / 'keep' / 'data').read_bytes() == b'keep'


@pytest.mark.parametrize('exhausted', [False, True])
def test_cleanup_overlap_preserves_replacement(library, organize_env, monkeypatch, exhausted):  # noqa: F811
    root = organize_env['show_root']
    folder = root / 'Original'
    folder.mkdir()
    dup = os.dup
    failures = []

    def limited(fd):
        if exhausted and os.path.samestat(os.fstat(fd), folder.stat()):
            failures.append(fd)
            raise OSError(errno.EMFILE, 'no descriptors')
        return dup(fd)

    first = library(1, 'Original/one.mkv')
    monkeypatch.setattr(os, 'dup', limited)
    library(2, 'two.mkv')
    monkeypatch.setattr(Episode, 'proper_path', lambda self: 'target{}'.format(self.episode))

    def replace(src, dst):
        if Path(src) == first:
            folder.rename(root / 'saved')
            (folder / 'foreign').mkdir(parents=True)

    monkeypatch.setattr(notifiers.synoindex_notifier, 'move_file', replace)
    rename('s1e1', 's1e2')
    assert (root / 'target1.mkv').exists() and (root / 'target2.mkv').exists()
    assert bool(failures) == exhausted
    assert (folder / 'foreign').is_dir()


@pytest.mark.parametrize('rollback', [False, True])
def test_cleanup_swap_before_removal(library, monkeypatch, rollback):  # noqa: F811
    root = library(1, 'source.mkv').parent
    victim = root / 'victim'
    if rollback:
        db.DBConnection().action('CREATE TEMP TRIGGER reject BEFORE UPDATE ON tv_episodes BEGIN SELECT RAISE(IGNORE); END')
        monkeypatch.setattr(Episode, 'proper_path', lambda self: 'victim/target')
    else:
        victim.mkdir()
        monkeypatch.setattr(Episode, 'proper_path', lambda self: 'target')
    move, remove = rename_transaction._move_noreplace, os.rmdir
    replacements = []

    def swap(operation, name, *args, **kwargs):
        if name == 'victim' and not replacements:
            os.rename(victim, root / 'saved')
            victim.mkdir()
            replacements.append(os.open(victim, os.O_DIRECTORY))
        return operation(name, *args, **kwargs)

    monkeypatch.setattr(os, 'rmdir', lambda *a, **kw: swap(remove, *a, **kw))
    monkeypatch.setattr(rename_transaction, '_move_noreplace', lambda *a, **kw: swap(move, *a, **kw))
    try:
        rename('s1e1')
        media = root / ('source.mkv' if rollback else 'target.mkv')
        assert media.read_bytes() == b'source.mkv'
        assert _db_rows()[0]['location'] == str(media)
        if rollback and not _supports_dir_noreplace(root):
            assert not replacements
            assert victim.is_dir() and not list(victim.iterdir())
        else:
            assert (root / 'saved').is_dir()
            assert replacements and os.fstat(replacements[0]).st_nlink > 0
    finally:
        for fd in replacements:
            os.close(fd)


def test_inflight_cache_fill_after_rename(library, organize_env, monkeypatch):  # noqa: F811
    from medusa.tv import series
    source = library(1, 'source.mkv')
    target = source.with_name('target.mkv')
    show = organize_env['series']
    monkeypatch.setattr(Episode, 'proper_path', lambda self: 'target')
    hits = []

    def construct(*args, **kwargs):
        ep = Episode(*args, **kwargs)
        if not hits:
            hits.append(ep.location)
            rename('s1e1')
        return ep

    show.episodes[1].pop(1)
    monkeypatch.setattr(series, 'Episode', construct)
    cached = show.get_episode(1, 1)
    cached.name = 'New title'
    cached.save_to_db()
    assert hits == [str(source)] and target.exists() and not source.exists()
    assert cached.location == _db_rows()[0]['location'] == str(target)


def test_concurrent_locked_save_no_deadlock(library, organize_env, monkeypatch):  # noqa: F811
    source = library(1, 'source.mkv')
    target = source.with_name('target.mkv')
    monkeypatch.setattr(Episode, 'proper_path', lambda self: 'target')
    cached = organize_env['series'].get_episode(1, 1)
    cached.reset_dirty()
    mass_action = db.DBConnection.mass_action
    held = threading.Event()
    errors = []

    def locked_save():
        try:
            with cached.lock:
                held.set()
                cached.name = 'Locked'
                cached.save_to_db()
        except BaseException as exc:  # pragma: no cover - assertion target
            errors.append(exc)

    writer = threading.Thread(target=locked_save, daemon=True)

    def transaction(self, *args, **kwargs):
        if not kwargs.get('transaction_check'):
            return mass_action(self, *args, **kwargs)
        check = kwargs['transaction_check']

        def after_update(connection, written):
            check(connection, written)
            if written and not held.is_set():
                writer.start()
                assert held.wait(2)

        kwargs['transaction_check'] = after_update
        return mass_action(self, *args, **kwargs)

    monkeypatch.setattr(db.DBConnection, 'mass_action', transaction)
    rename('s1e1')
    writer.join(3)
    assert not writer.is_alive() and not errors
    row = db.DBConnection().selectOne('SELECT location, name FROM tv_episodes')
    assert row['name'] == 'Locked'
    assert target.read_bytes() == b'source.mkv' and not source.exists()
    assert row['location'] == cached.location == str(target)


@pytest.mark.parametrize('phase', ['cache', 'callback'])
def test_post_commit_failure_preserves_media(library, organize_env, monkeypatch, phase):  # noqa: F811
    from medusa.server.api.v2.series_operation import _RenameBatch

    source = library(1, 'source.mkv')
    target = source.with_name('target.mkv')
    monkeypatch.setattr(Episode, 'proper_path', lambda self: 'target')

    def boom(*args, **kwargs):
        raise RuntimeError('post-commit failure')

    if phase == 'cache':
        monkeypatch.setattr(_RenameBatch, '_publish_cache', boom)
    else:
        monkeypatch.setattr(organize_env['series'], 'invalidate_prev_airdate', boom)

    with pytest.raises(RuntimeError, match='post-commit failure'):
        rename('s1e1')

    assert target.read_bytes() == b'source.mkv'
    assert _db_rows()[0]['location'] == str(target)
    if phase == 'callback':
        assert not source.exists()
    else:
        assert source.read_bytes() == b'source.mkv'


@pytest.mark.parametrize('stage', ['rollback', 'empty_child'])
def test_recovery_workspace_collision_preserves_foreign_entries(library, organize_env, monkeypatch, caplog, stage):  # noqa: F811
    root = organize_env['show_root']
    if stage == 'empty_child':
        (root / 'Original').mkdir()
        source = library(1, 'Original/source.mkv')
        (root / 'Original' / 'empty').mkdir()
        monkeypatch.setattr(Episode, 'proper_path', lambda self: 'target')
        expected_name = 'empty-'
    else:
        source = library(1, 'source.mkv')
        target = source.with_name('target.mkv')
        monkeypatch.setattr(Episode, 'proper_path', lambda self: 'target')
        db.DBConnection().action('CREATE TEMP TRIGGER reject BEFORE UPDATE ON tv_episodes BEGIN SELECT RAISE(IGNORE); END')
        expected_name = 'capture-'

    recovery = root / '.medusa-recovery'
    recovery.mkdir(mode=0o700)
    move_noreplace = rename_transaction._move_noreplace
    hits = []

    def inject_collision(src_path, dst_directory, dst_name, **kwargs):
        if dst_name.startswith(expected_name) and not hits:
            foreign = recovery / dst_name
            if expected_name == 'empty-':
                foreign.mkdir(mode=0o700)
                (foreign / 'keep').write_bytes(b'foreign')
            else:
                foreign.write_bytes(b'foreign')
            hits.append(foreign)
        return move_noreplace(src_path, dst_directory, dst_name, **kwargs)

    monkeypatch.setattr(rename_transaction, '_move_noreplace', inject_collision)
    rename('s1e1')
    assert len(hits) == 1
    if stage == 'empty_child':
        assert (hits[0] / 'keep').read_bytes() == b'foreign'
        assert (root / 'target.mkv').read_bytes() == b'Original/source.mkv'
        assert (root / 'Original' / 'empty').is_dir()
    else:
        assert hits[0].read_bytes() == b'foreign'
        assert source.read_bytes() == b'source.mkv'
        assert target.read_bytes() == b'source.mkv'
        assert _db_rows()[0]['location'] == str(source)
        assert 'Manual recovery required' in caplog.text


def test_cleanup_nonempty_recovery_entry_preserves_contents(library, organize_env, monkeypatch, caplog):  # noqa: F811
    root = organize_env['show_root']
    (root / 'Original').mkdir()
    library(1, 'Original/source.mkv')
    (root / 'Original' / 'victim').mkdir()
    monkeypatch.setattr(Episode, 'proper_path', lambda self: 'target')

    rmdir = os.rmdir
    replacements = []
    injected = []

    def inject_nonempty(name, *args, **kwargs):
        if isinstance(name, str) and name.startswith('empty-') and 'dir_fd' in kwargs and not injected:
            entry = Path('/proc/self/fd/{0}'.format(kwargs['dir_fd'])).resolve() / name
            (entry / 'keep').write_bytes(b'foreign')
            injected.append(entry)
            replacements.append(os.open(entry, os.O_DIRECTORY))
        return rmdir(name, *args, **kwargs)

    monkeypatch.setattr(os, 'rmdir', inject_nonempty)
    try:
        with caplog.at_level(logging.ERROR):
            rename('s1e1')
        assert injected and replacements and os.fstat(replacements[0]).st_nlink > 0
        assert (root / 'target.mkv').read_bytes() == b'Original/source.mkv'
        assert _db_rows()[0]['location'] == str(root / 'target.mkv')
        if (root / 'Original' / 'victim').exists():
            assert ((root / 'Original' / 'victim') / 'keep').read_bytes() == b'foreign'
        else:
            assert (injected[0] / 'keep').read_bytes() == b'foreign'
            assert 'Manual recovery required' in caplog.text and str(injected[0]) in caplog.text
    finally:
        for fd in replacements:
            os.close(fd)


@pytest.mark.parametrize('mode', ['preexisting_file', 'preexisting_dir', 'concurrent_file', 'rollback_collision'])
def test_fallback_collision_reserves_entry_and_preserves_existing(library, organize_env, monkeypatch, caplog, mode):  # noqa: F811
    root = organize_env['show_root']
    monkeypatch.setattr(rename_transaction, '_renameat2_noreplace', lambda *a: errno.EINVAL)
    if mode in ('preexisting_file', 'preexisting_dir', 'concurrent_file'):
        dst_dir = root / 'workspace'
        dst_dir.mkdir(mode=0o700)
        dfd = os.open(dst_dir, os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            if mode == 'preexisting_dir':
                src_dir = root / 'empty_src'
                src_dir.mkdir()
                (dst_dir / 'slot').mkdir(mode=0o700)
                (dst_dir / 'slot' / 'keep').write_bytes(b'foreign')
                rfd = os.open(root, os.O_DIRECTORY | os.O_NOFOLLOW)
                try:
                    with pytest.raises(FileExistsError):
                        rename_transaction._move_noreplace('empty_src', dfd, 'slot', src_dir_fd=rfd, kind='dir')
                finally:
                    os.close(rfd)
                assert src_dir.is_dir() and (dst_dir / 'slot' / 'keep').read_bytes() == b'foreign'
                return

            src_file = root / 'src.mkv'
            src_file.write_bytes(b'source')
            if mode == 'preexisting_file':
                (dst_dir / 'slot').write_bytes(b'foreign')
                with pytest.raises(FileExistsError):
                    rename_transaction._move_noreplace(str(src_file), dfd, 'slot')
                assert src_file.read_bytes() == b'source'
                assert (dst_dir / 'slot').read_bytes() == b'foreign'
                return

            real_rename = os.rename
            race_errors = []

            def concurrent_writer(src, dst, **kwargs):
                if dst == 'slot' and not race_errors:
                    victim = dst_dir / 'slot'
                    try:
                        with victim.open('xb') as handle:
                            handle.write(b'foreign')
                    except FileExistsError as exc:
                        race_errors.append(exc)
                return real_rename(src, dst, **kwargs)

            monkeypatch.setattr(os, 'rename', concurrent_writer)
            rename_transaction._move_noreplace(str(src_file), dfd, 'slot')
            assert len(race_errors) == 1
            assert not src_file.exists() and (dst_dir / 'slot').read_bytes() == b'source'
        finally:
            os.close(dfd)
        return

    source = library(1, 'source.mkv')
    target = source.with_name('target.mkv')
    monkeypatch.setattr(Episode, 'proper_path', lambda self: 'target')
    db.DBConnection().action('CREATE TEMP TRIGGER reject BEFORE UPDATE ON tv_episodes BEGIN SELECT RAISE(IGNORE); END')
    recovery = root / '.medusa-recovery'
    recovery.mkdir(mode=0o700)
    real_move = rename_transaction._move_noreplace
    injected = []

    def collide(src_path, dst_directory, dst_name, **kwargs):
        if dst_name.startswith('capture-') and not injected:
            foreign = recovery / dst_name
            foreign.write_bytes(b'foreign')
            injected.append(foreign)
        return real_move(src_path, dst_directory, dst_name, **kwargs)

    monkeypatch.setattr(rename_transaction, '_move_noreplace', collide)
    with caplog.at_level(logging.ERROR):
        rename('s1e1')
    assert len(injected) == 1 and injected[0].read_bytes() == b'foreign'
    assert source.read_bytes() == b'source.mkv' and target.read_bytes() == b'source.mkv'
    assert _db_rows()[0]['location'] == str(source)
    assert 'Manual recovery required' in caplog.text


def test_persistent_recovery_dir_survives_and_tolerates_leftovers(library, organize_env, monkeypatch):  # noqa: F811
    root = organize_env['show_root']
    (root / 'Original').mkdir()
    library(1, 'Original/one.mkv')
    (root / 'Original' / 'empty').mkdir()
    library(2, 'two.mkv')
    library(3, 'three.mkv')
    monkeypatch.setattr(Episode, 'proper_path', lambda self: 'target{0}'.format(self.episode))

    rmdir_targets = []
    orig_rmdir = os.rmdir

    def track_rmdir(path, *args, **kwargs):
        rmdir_targets.append(path)
        return orig_rmdir(path, *args, **kwargs)

    monkeypatch.setattr(os, 'rmdir', track_rmdir)
    rename('s1e1')
    recovery = root / '.medusa-recovery'
    assert recovery.is_dir() and (recovery.stat().st_mode & 0o777) == 0o700
    assert (root / 'target1.mkv').read_bytes() == b'Original/one.mkv'
    assert not (root / 'Original' / 'empty').exists()
    assert '.medusa-recovery' not in rmdir_targets

    # Empty .medusa-recovery survives parent cleanup on root; leftover empty Original is removed.
    rename('s1e2')
    assert (root / 'target2.mkv').read_bytes() == b'two.mkv'
    assert not (root / 'Original').exists()
    assert recovery.is_dir() and '.medusa-recovery' not in rmdir_targets

    leftover = recovery / 'capture-leftover'
    leftover.write_bytes(b'manual')
    rename('s1e3')
    assert (root / 'target3.mkv').read_bytes() == b'three.mkv'
    assert leftover.read_bytes() == b'manual'
    assert '.medusa-recovery' not in rmdir_targets


@pytest.mark.parametrize('kind', ['symlink', 'mode', 'file'])
def test_recovery_dir_rejects_unsafe_existing(library, organize_env, monkeypatch, kind):  # noqa: F811
    root = organize_env['show_root']
    source = library(1, 'source.mkv')
    target = source.with_name('target.mkv')
    monkeypatch.setattr(Episode, 'proper_path', lambda self: 'target')
    recovery = root / '.medusa-recovery'
    outside = root.parent / 'outside'
    outside.mkdir()
    if kind == 'symlink':
        recovery.symlink_to(outside, target_is_directory=True)
    elif kind == 'mode':
        recovery.mkdir(mode=0o755)
        recovery.chmod(0o755)
    else:
        recovery.write_bytes(b'not-a-dir')

    rename('s1e1')
    assert source.read_bytes() == b'source.mkv'
    assert not target.exists()
    assert _db_rows()[0]['location'] == str(source)
    assert list(outside.iterdir()) == []


@pytest.mark.parametrize('mode', ['fallback_swap', 'post_create_swap', 'preexisting_race'])
def test_rollback_preserves_foreign_dir_swapped_after_mkdir(library, organize_env, monkeypatch, mode):  # noqa: F811
    root = organize_env['show_root']
    root.chmod(0o755)
    source = library(1, 'source.mkv')
    season_dir = root / 'Season 01'
    monkeypatch.setattr(Episode, 'proper_path', lambda self: os.path.join('Season 01', 'target'))
    db.DBConnection().action('CREATE TEMP TRIGGER reject BEFORE UPDATE ON tv_episodes BEGIN SELECT RAISE(IGNORE); END')

    hits = []
    foreign_fds = []
    displaced = root / 'displaced'

    def replace_with_foreign():
        if season_dir.exists():
            os.rename(season_dir, displaced)
        season_dir.mkdir(mode=0o750)
        season_dir.chmod(0o750)
        foreign_fds.append(os.open(season_dir, os.O_DIRECTORY))
        hits.append(True)

    if mode == 'fallback_swap':
        monkeypatch.setattr(rename_transaction, '_renameat2_noreplace', lambda *a, **kw: errno.EINVAL)
        orig_mkdir = os.mkdir

        def swap_after_mkdir(path, *args, **kwargs):
            result = orig_mkdir(path, *args, **kwargs)
            if os.fspath(path) == 'Season 01' and not hits:
                replace_with_foreign()
            return result

        monkeypatch.setattr(os, 'mkdir', swap_after_mkdir)
    elif mode == 'post_create_swap':
        orig_mass_action = db.DBConnection.mass_action

        def swap_before_rollback(self, *args, **kwargs):
            if kwargs.get('transaction_check') and not hits:
                replace_with_foreign()
            return orig_mass_action(self, *args, **kwargs)

        monkeypatch.setattr(db.DBConnection, 'mass_action', swap_before_rollback)
    else:
        orig_noreplace = rename_transaction._renameat2_noreplace

        def race_existing(src_fd, src_path, dst_fd, dst_path):
            if os.fsdecode(dst_path) == 'Season 01' and not hits:
                replace_with_foreign()
                return errno.EEXIST
            return orig_noreplace(src_fd, src_path, dst_fd, dst_path)

        monkeypatch.setattr(rename_transaction, '_renameat2_noreplace', race_existing)

    try:
        rename('s1e1')
        assert hits == [True]
        assert _unbuffered_bytes(source) == b'source.mkv'
        assert _db_rows()[0]['location'] == str(source)
        assert foreign_fds and os.fstat(foreign_fds[0]).st_nlink > 0
        assert os.path.samestat(os.fstat(foreign_fds[0]), os.lstat(season_dir))
        assert stat.S_IMODE(os.fstat(foreign_fds[0]).st_mode) == 0o750
        if mode != 'preexisting_race':
            assert displaced.is_dir()
    finally:
        for fd in foreign_fds:
            os.close(fd)
