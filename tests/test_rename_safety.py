# coding=utf-8
"""Focused safety tests for API RENAME_EPISODES transactions and rollback."""
import errno
import logging
import os
import sqlite3
import time
from pathlib import Path

from medusa import app, db, notifiers, rename_transaction
from medusa.metadata.kodi import KODIMetadata
from medusa.tv.episode import Episode

import pytest

from tests.apiv2.test_series_organize_season_folders import _insert_episode, organize_env  # noqa: F401
from tests.test_perf_rename_discovery import _db_rows, library, rename  # noqa: F401


def _unbuffered_bytes(path):
    with open(path, 'rb', buffering=0) as handle:
        return handle.read()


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
            assert not season_dir.exists()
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
        assert not target.exists() and not target.parent.exists()
        assert _db_rows()[0]['location'] == str(source)
    else:
        assert not source.exists() and not sidecar.exists()
        assert _unbuffered_bytes(target) == b'source.mkv'
        assert _unbuffered_bytes(target.with_suffix('.srt')) == b'sub'
        assert not any(p.name.startswith('.medusa-rename-') for p in target.parent.iterdir())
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
        orig_unlink = os.unlink

        def fail_retire(path, *args, **kwargs):
            if Path(path) == source:
                raise PermissionError('cannot unlink source')
            return orig_unlink(path, *args, **kwargs)

        monkeypatch.setattr(os, 'unlink', fail_retire)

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
