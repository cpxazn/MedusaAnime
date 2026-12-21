# coding=utf-8
"""Measure offline RENAME_EPISODES fallback work, not elapsed time.

From the checkout with test dependencies and a disposable TMPDIR:
    env -u PYTHONPATH python -B -m pytest -p no:cacheprovider -qs tests/benchmarks/rename_fs.py

Explicit selection only. Cross means incoming/ to show root on one filesystem.
Counts include cleanup, not setup or verification. CPython stat counts are
explicit API calls (including aliases), not kernel syscalls or implicit d_type
fallbacks. Boundary probes report observations, not expected unsafe behavior.
"""
import os
import sqlite3
import sys
from collections import Counter
from pathlib import Path

from medusa import db, rename_events, rename_transaction

import pytest

from tests.apiv2.test_series_organize_season_folders import _db_rows, organize_env  # noqa: F401
from tests.test_perf_rename_discovery import library, rename  # noqa: F401


@pytest.fixture(autouse=True)
def fallback(monkeypatch):
    """Never grant event trust, even on a local test filesystem."""
    monkeypatch.setattr(rename_events, '_local_devices', set)


def _measure(slugs, patch):
    counts = Counter()
    scan, listing, walk = os.scandir, os.listdir, os.walk

    class Scan:
        def __init__(self, *args, **kwargs):
            counts['scandir'] += 1
            self.iterator = scan(*args, **kwargs)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.close()

        def close(self):
            self.iterator.close()

        def __iter__(self):
            return self

        def __next__(self):
            entry = next(self.iterator)
            counts['scanned'] += 1
            return entry

    def listdir(*args, **kwargs):
        counts['listdir'] += 1
        names = listing(*args, **kwargs)
        counts['listed'] += len(names)
        return names

    def counted_walk(*args, **kwargs):
        counts['walk'] += 1
        return walk(*args, **kwargs)

    def profile(frame, event, func):
        if event == 'c_call':
            if func is os.stat or func is os.lstat or func is os.fstat:
                counts[func.__name__] += 1
            elif func.__name__ == 'stat' and isinstance(func.__self__, os.DirEntry):
                counts['entry_stat'] += 1

    patch.setattr(os, 'scandir', Scan)
    patch.setattr(os, 'listdir', listdir)
    patch.setattr(os, 'walk', counted_walk)
    previous = sys.getprofile()
    sys.setprofile(profile)
    try:
        rename(*slugs)
    finally:
        sys.setprofile(previous)
    return counts


@pytest.mark.parametrize('layout', ['same', 'cross'])
@pytest.mark.parametrize('count,noise', [(2, 0), (2, 120), (12, 0), (12, 120)])
@pytest.mark.parametrize('subs', [False, True])
def test_work(organize_env, library, monkeypatch, layout, count, noise, subs):  # noqa: F811
    """Vary selection, unrelated entries and subtitle discovery independently."""
    root = organize_env['show_root']
    folder = root if layout == 'same' else root / 'incoming'
    folder.mkdir(exist_ok=True)
    if subs:
        (folder / 'Subs').mkdir()
    unrelated = [folder / 'noise-{0}.nfo'.format(i) for i in range(noise)]
    for path in unrelated:
        path.write_bytes(b'noise')
    sources = []
    for number in range(1, count + 1):
        path = folder / 'ep-{0}.mkv'.format(number)
        sources.append(library(number, str(path.relative_to(root))))
        if subs:
            (folder / 'Subs' / (path.stem + '.en.srt')).write_bytes(path.stem.encode())

    with monkeypatch.context() as patch:
        costs = _measure(['s1e{0}'.format(i) for i in range(1, count + 1)], patch)
    rows = _db_rows()
    assert len(rows) == count
    for source, row in zip(sources, rows):
        target = Path(row['location'])
        assert not source.exists() and target.parent == root
        assert target.read_bytes() == str(source.relative_to(root)).encode()
        if subs:
            assert not (folder / 'Subs' / (source.stem + '.en.srt')).exists()
            assert (root / 'Subs' / (target.stem + '.en.srt')).read_bytes() == source.stem.encode()
    assert all(path.read_bytes() == b'noise' for path in unrelated)
    print(layout, count, noise, 'subs', subs, dict(costs))


@pytest.mark.parametrize('fault', ['media', 'subtitle', 'abort-clean', 'abort-dirty', 'ignore-clean', 'ignore-dirty'])
def test_boundary(organize_env, library, monkeypatch, fault):  # noqa: F811
    """Observe late destination creation or a real rejected SQLite save."""
    root = organize_env['show_root']
    source = library(1, 'source.mkv')
    sidecar = source.with_suffix('.srt')
    sidecar.write_bytes(b'sub')
    cached = organize_env['series'].get_episode(1, 1)
    target = root / (cached.proper_path() + '.mkv')
    subtitle = target.with_suffix('.srt')
    injected = []
    move = rename_transaction._publish

    def race(src, dst, *args, **kwargs):
        if Path(src) == (source if fault == 'media' else sidecar):
            with open(dst, 'xb') as handle:
                handle.write(b'other')
            injected.append(Path(dst))
        return move(src, dst, *args, **kwargs)

    con = db.DBConnection()
    if '-' in fault:
        cached.reset_dirty()
        if fault.endswith('dirty'):
            cached.name = 'unsaved'
        action = "ABORT, 'probe'" if fault.startswith('abort') else 'IGNORE'
        con.action('CREATE TRIGGER reject BEFORE UPDATE ON tv_episodes BEGIN SELECT RAISE(' + action + '); END')
    else:
        monkeypatch.setattr(rename_transaction, '_publish', race)
    before = cached.location, cached.name, cached.dirty
    try:
        rename('s1e1')
    except sqlite3.IntegrityError as exc:
        assert fault.startswith('abort') and 'probe' in str(exc)
    if '-' not in fault:
        assert injected == [target if fault == 'media' else subtitle]
    with sqlite3.connect(con.path) as reader:
        persisted, = reader.execute('SELECT location FROM tv_episodes').fetchone()
    reader.close()
    disk = {p.name: p.read_bytes() for p in (source, sidecar, target, subtitle) if p.exists()}
    print(fault, disk, 'db', Path(persisted).name, 'cache', Path(cached.location).name, cached.name, 'dirty', cached.dirty)
    expected = {source.name: b'source.mkv', sidecar.name: b'sub'}
    if injected:
        expected[injected[0].name] = b'other'
    assert (disk, persisted, (cached.location, cached.name, cached.dirty)) == (expected, str(source), before)
