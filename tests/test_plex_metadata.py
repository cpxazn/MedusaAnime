# coding=utf-8
"""Tests for Plex .plexmatch metadata generation."""

from __future__ import unicode_literals

import errno
import os
import stat
import threading
import time
from types import SimpleNamespace

from medusa import app
from medusa.metadata import plex as plex_metadata

import pytest


@pytest.fixture(autouse=True)
def set_sys_encoding(monkeypatch):
    monkeypatch.setattr(app, 'SYS_ENCODING', 'utf-8')


def make_series(root, title='Show', start_year=2020, tvdb_id=12345, externals=None):
    root_str = str(root)
    return SimpleNamespace(
        name=title,
        title=title,
        start_year=start_year,
        validate_location=root_str,
        location=root_str,
        identifier=SimpleNamespace(
            indexer=SimpleNamespace(slug='tvdb'),
            id=tvdb_id,
        ),
        externals=dict(externals or {}),
    )


_UNSET = object()


def make_episode(series, season, episode, relative, location=_UNSET):
    ep_location = os.path.join(series.location, *relative.split('/')) if location is _UNSET else location
    slug = 's{season:02d}e{episode:02d}'.format(season=season, episode=episode)
    return SimpleNamespace(
        series=series,
        season=season,
        episode=episode,
        slug=slug,
        location=ep_location,
        pretty_name=lambda: '{0} - {1}'.format(series.name, slug),
    )


def seed_plexmatch(series, lines, mode=None):
    os.makedirs(series.validate_location, exist_ok=True)
    path = os.path.join(series.validate_location, '.plexmatch')
    with open(path, 'w', encoding='utf-8') as plexmatch_file:
        plexmatch_file.write('\n'.join(lines) + '\n')
    if mode is not None and os.name not in ('nt', 'ce'):
        os.chmod(path, mode)
    return path


def read_plexmatch(path):
    with open(path, 'r', encoding='utf-8') as plexmatch_file:
        return plexmatch_file.read().splitlines()


def test_episode_ten_write_preserves_episode_one_hundred(tmp_path):
    series = make_series(tmp_path)
    path = seed_plexmatch(series, ['Title: Show', 'Year: 2020'])
    provider = plex_metadata.PlexMetadata(show_metadata=True, episode_metadata=True)

    ep100 = make_episode(series, 1, 100, 'Season 01/E100.mkv')
    ep10 = make_episode(series, 1, 10, 'Season 01/E10.mkv')

    assert provider.write_ep_file(ep100)
    assert provider.write_ep_file(ep10)
    assert provider.write_ep_file(ep10)

    lines = read_plexmatch(path)
    assert 'ep: s01e100: Season 01/E100.mkv' in lines
    assert [line for line in lines if line.startswith('ep: s01e10:')] == [
        'ep: s01e10: Season 01/E10.mkv'
    ]


def test_repeated_special_writes_keep_one_canonical_entry(tmp_path):
    series = make_series(tmp_path)
    path = seed_plexmatch(series, ['Title: Show', 'Year: 2020'])
    provider = plex_metadata.PlexMetadata(show_metadata=True, episode_metadata=True)

    special = make_episode(series, 0, 1, 'Specials/Special 01.mkv')
    assert provider.write_ep_file(special)
    assert provider.write_ep_file(special)

    lines = [line for line in read_plexmatch(path) if line.startswith('sp:')]
    assert lines == ['sp: 01: Specials/Special 01.mkv']


def test_legacy_special_key_is_replaced_not_duplicated(tmp_path):
    series = make_series(tmp_path)
    path = seed_plexmatch(series, [
        'Title: Show',
        'Year: 2020',
        'sp: s00e01: Specials/Old.mkv',
        'sp: 02: Specials/Special 02.mkv',
    ])
    provider = plex_metadata.PlexMetadata(show_metadata=True, episode_metadata=True)

    special = make_episode(series, 0, 1, 'Specials/Special 01.mkv')
    assert provider.write_ep_file(special)

    lines = [line for line in read_plexmatch(path) if line.startswith('sp:')]
    assert lines == [
        'sp: 02: Specials/Special 02.mkv',
        'sp: 01: Specials/Special 01.mkv',
    ]


def test_rewrite_after_move_updates_location_and_preserves_others(tmp_path):
    series = make_series(tmp_path)
    path = seed_plexmatch(series, ['Title: Show', 'Year: 2020'])
    provider = plex_metadata.PlexMetadata(show_metadata=True, episode_metadata=True)

    ep100 = make_episode(series, 1, 100, 'Season 01/E100.mkv')
    ep10 = make_episode(series, 1, 10, 'Season 01/Old.mkv')
    assert provider.write_ep_file(ep100)
    assert provider.write_ep_file(ep10)

    ep10.location = os.path.join(series.location, 'Season 01', 'New.mkv')
    assert provider.write_ep_file(ep10)

    lines = read_plexmatch(path)
    assert 'ep: s01e100: Season 01/E100.mkv' in lines
    assert [line for line in lines if line.startswith('ep: s01e10:')] == [
        'ep: s01e10: Season 01/New.mkv'
    ]


def test_failed_replace_preserves_file_and_removes_temp(tmp_path, monkeypatch):
    series = make_series(tmp_path)
    original = ['Title: Show', 'Year: 2020', 'ep: s01e01: Season 01/E01.mkv']
    path = seed_plexmatch(series, original)
    provider = plex_metadata.PlexMetadata(show_metadata=True, episode_metadata=True)

    def fail_replace(*args, **kwargs):
        raise OSError('replace failed')

    monkeypatch.setattr(plex_metadata.os, 'replace', fail_replace)
    ep2 = make_episode(series, 1, 2, 'Season 01/E02.mkv')
    assert provider.write_ep_file(ep2) is False

    assert read_plexmatch(path) == original
    assert os.listdir(str(tmp_path)) == ['.plexmatch']


def test_failed_write_preserves_file_and_removes_temp(tmp_path, monkeypatch):
    if os.name in ('nt', 'ce'):
        pytest.skip('POSIX file mode check not applicable on Windows')

    series = make_series(tmp_path)
    original = ['Title: Show', 'Year: 2020', 'ep: s01e01: Season 01/E01.mkv']
    path = seed_plexmatch(series, original, mode=0o640)
    with open(path, 'rb') as f:
        original_bytes = f.read()
    provider = plex_metadata.PlexMetadata(show_metadata=True, episode_metadata=True)

    real_chmod = os.chmod

    def fail_chmod(target, mode):
        if os.path.basename(target).startswith('.plexmatch.'):
            raise OSError(errno.EPERM, 'chmod failed')
        return real_chmod(target, mode)

    monkeypatch.setattr(plex_metadata.os, 'chmod', fail_chmod)
    ep2 = make_episode(series, 1, 2, 'Season 01/E02.mkv')
    assert provider.write_ep_file(ep2) is False

    with open(path, 'rb') as f:
        assert f.read() == original_bytes
    assert stat.S_IMODE(os.lstat(path).st_mode) == 0o640
    assert os.listdir(str(tmp_path)) == ['.plexmatch']


def test_write_episode_creates_missing_plexmatch(tmp_path):
    series = make_series(tmp_path / 'Show')
    provider = plex_metadata.PlexMetadata(show_metadata=True, episode_metadata=True)
    episode = make_episode(series, 1, 1, 'Season 01/E01.mkv')

    assert provider.write_ep_file(episode)
    assert read_plexmatch(os.path.join(series.validate_location, '.plexmatch')) == [
        'ep: s01e01: Season 01/E01.mkv'
    ]


def test_concurrent_writers_do_not_lose_entries(tmp_path, monkeypatch):
    series = make_series(tmp_path)
    path = seed_plexmatch(series, ['Title: Show', 'Year: 2020'])
    episodes = [make_episode(series, 1, episode, 'Season 01/E{0:03d}.mkv'.format(episode))
                for episode in (1, 2, 3, 4, 5, 6, 7, 8, 100)]

    original_ep_data = plex_metadata.PlexMetadata._ep_data

    def slow_ep_data(self, current_content, ep_obj):
        time.sleep(0.03)
        return original_ep_data(self, current_content, ep_obj)

    monkeypatch.setattr(plex_metadata.PlexMetadata, '_ep_data', slow_ep_data)

    barrier = threading.Barrier(len(episodes))
    errors = []

    def worker(ep_obj):
        provider = plex_metadata.PlexMetadata(show_metadata=True, episode_metadata=True)
        barrier.wait()
        try:
            if not provider.write_ep_file(ep_obj):
                errors.append(ep_obj.slug)
        except Exception as error:  # pragma: no cover - assertion reports details
            errors.append((ep_obj.slug, error))

    threads = [threading.Thread(target=worker, args=(ep_obj,)) for ep_obj in episodes]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert not errors
    lines = set(read_plexmatch(path))
    for ep_obj in episodes:
        assert 'ep: {0}: Season 01/E{1:03d}.mkv'.format(ep_obj.slug, ep_obj.episode) in lines


def test_create_show_metadata_under_lock_preserves_mixed_show_episode_race(tmp_path, monkeypatch):
    series = make_series(tmp_path / 'Show', title='Race Show', start_year=2024, tvdb_id=555)
    episode = make_episode(series, 1, 1, 'Season 01/E01.mkv')
    path = os.path.join(series.validate_location, '.plexmatch')

    original_show_data = plex_metadata.PlexMetadata._show_data
    show_entered = threading.Event()
    ep_finished = threading.Event()

    def slow_show_data(self, show_obj):
        show_entered.set()
        ep_finished.wait(timeout=0.3)
        return original_show_data(self, show_obj)

    monkeypatch.setattr(plex_metadata.PlexMetadata, '_show_data', slow_show_data)

    results = {}

    def run_show():
        provider = plex_metadata.PlexMetadata(show_metadata=True, episode_metadata=True)
        results['show'] = provider.create_show_metadata(series)

    def run_episode():
        provider = plex_metadata.PlexMetadata(show_metadata=True, episode_metadata=True)
        show_entered.wait(timeout=1.0)
        results['episode'] = provider.write_ep_file(episode)
        ep_finished.set()

    t_show = threading.Thread(target=run_show)
    t_ep = threading.Thread(target=run_episode)
    t_show.start()
    t_ep.start()
    t_show.join()
    t_ep.join()

    assert results['episode'] is True
    lines = read_plexmatch(path)
    assert 'Title: Race Show' in lines
    assert 'Year: 2024' in lines
    assert 'tvdbid: 555' in lines
    assert 'ep: s01e01: Season 01/E01.mkv' in lines


def test_mixed_show_and_episode_metadata_concurrent_creation(tmp_path):
    series = make_series(tmp_path / 'Show', title='Concurrent Show', start_year=2023, tvdb_id=777)
    episodes = [make_episode(series, 1, ep_num, 'Season 01/E{0:02d}.mkv'.format(ep_num))
                for ep_num in range(1, 6)]
    path = os.path.join(series.validate_location, '.plexmatch')

    barrier = threading.Barrier(1 + len(episodes))
    failures = []

    def show_worker():
        provider = plex_metadata.PlexMetadata(show_metadata=True, episode_metadata=True)
        barrier.wait()
        provider.create_show_metadata(series)

    def ep_worker(ep_obj):
        provider = plex_metadata.PlexMetadata(show_metadata=True, episode_metadata=True)
        barrier.wait()
        if not provider.create_episode_metadata(ep_obj):
            failures.append(ep_obj.slug)

    threads = [threading.Thread(target=show_worker)] + [
        threading.Thread(target=ep_worker, args=(ep_obj,)) for ep_obj in episodes
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert not failures
    lines = read_plexmatch(path)
    assert 'Title: Concurrent Show' in lines
    assert 'Year: 2023' in lines
    assert 'tvdbid: 777' in lines
    for ep_obj in episodes:
        assert 'ep: {0}: Season 01/E{1:02d}.mkv'.format(ep_obj.slug, ep_obj.episode) in lines


def test_write_show_file_and_overwrite_nfo_preserve_mappings_comments_and_directives(tmp_path):
    series = make_series(
        tmp_path / 'Show',
        title='Old Title',
        start_year=2019,
        tvdb_id=100,
        externals={'tmdb_id': 200},
    )
    path = seed_plexmatch(series, [
        '# Top comment',
        'Title: Old Title',
        'Year: 2019',
        'tvdbid: 100',
        'tmdbid: 200',
        '# Middle comment',
        'CustomDirective: keep-value',
        'ep: s01e01: Season 01/E01.mkv',
        'sp: 01: Specials/Special 01.mkv',
        '# Trailing comment',
    ])

    series.title = 'New Title'
    series.name = 'New Title'
    series.start_year = 2025
    series.identifier.id = 999
    series.externals = {'imdb_id': 'tt1234567'}

    provider = plex_metadata.PlexMetadata(show_metadata=True, episode_metadata=True)
    provider.overwrite_nfo = True

    assert provider.create_show_metadata(series) is True

    lines = read_plexmatch(path)
    assert lines == [
        '# Top comment',
        'Title: New Title',
        'Year: 2025',
        'tvdbid: 999',
        'imdbid: tt1234567',
        '# Middle comment',
        'CustomDirective: keep-value',
        'ep: s01e01: Season 01/E01.mkv',
        'sp: 01: Specials/Special 01.mkv',
        '# Trailing comment',
    ]


def test_create_episode_metadata_fails_on_header_failure_then_recovers_on_retry(tmp_path, monkeypatch):
    series = make_series(tmp_path / 'Show', title='Retry Show', start_year=2022, tvdb_id=888)
    episode = make_episode(series, 1, 1, 'Season 01/E01.mkv')
    path = os.path.join(series.validate_location, '.plexmatch')
    provider = plex_metadata.PlexMetadata(show_metadata=False, episode_metadata=True)

    original_show_data = plex_metadata.PlexMetadata._show_data
    monkeypatch.setattr(plex_metadata.PlexMetadata, '_show_data', lambda self, show_obj: '')

    assert provider.create_episode_metadata(episode) is False
    assert not os.path.exists(path)

    monkeypatch.setattr(plex_metadata.PlexMetadata, '_show_data', original_show_data)
    assert provider.create_episode_metadata(episode) is True

    lines = read_plexmatch(path)
    assert lines == [
        'Title: Retry Show',
        'Year: 2022',
        'tvdbid: 888',
        'ep: s01e01: Season 01/E01.mkv',
    ]


def test_mode_preserved_for_existing_and_derived_from_parent_for_new(tmp_path):
    if os.name in ('nt', 'ce'):
        pytest.skip('POSIX file mode check not applicable on Windows')

    show_dir = tmp_path / 'Show'
    os.makedirs(show_dir)
    os.chmod(show_dir, 0o750)
    series = make_series(show_dir, title='Mode Show', start_year=2021, tvdb_id=321)
    provider = plex_metadata.PlexMetadata(show_metadata=True, episode_metadata=True)

    assert provider.create_show_metadata(series) is True
    path = os.path.join(str(show_dir), '.plexmatch')
    assert stat.S_IMODE(os.lstat(path).st_mode) == 0o640

    os.chmod(path, 0o600)
    ep = make_episode(series, 1, 1, 'Season 01/E01.mkv')
    assert provider.write_ep_file(ep) is True
    assert stat.S_IMODE(os.lstat(path).st_mode) == 0o600

    provider.overwrite_nfo = True
    assert provider.create_show_metadata(series) is True
    assert stat.S_IMODE(os.lstat(path).st_mode) == 0o600


def test_windows_platform_skips_posix_chmod(tmp_path, monkeypatch):
    series = make_series(tmp_path / 'WinShow', title='Win Show', start_year=2022, tvdb_id=444)
    ep = make_episode(series, 1, 1, 'Season 01/E01.mkv')
    provider = plex_metadata.PlexMetadata(show_metadata=True, episode_metadata=True)

    chmod_calls = []
    monkeypatch.setattr(plex_metadata.os, 'name', 'nt')
    monkeypatch.setattr(plex_metadata.os, 'chmod', lambda *args, **kwargs: chmod_calls.append(args))

    assert provider.create_episode_metadata(ep) is True
    assert chmod_calls == []
    assert 'ep: s01e01: Season 01/E01.mkv' in read_plexmatch(
        os.path.join(series.validate_location, '.plexmatch')
    )


def test_rejects_symlinked_metadata_targets(tmp_path):
    outside = tmp_path / 'outside.txt'
    outside.write_text('do not touch\n', encoding='utf-8')

    show_dir = tmp_path / 'Show'
    os.makedirs(show_dir)
    symlink_path = show_dir / '.plexmatch'
    os.symlink(outside, symlink_path)

    series = make_series(show_dir)
    ep = make_episode(series, 1, 1, 'Season 01/E01.mkv')
    provider = plex_metadata.PlexMetadata(show_metadata=True, episode_metadata=True)
    provider.overwrite_nfo = True

    assert provider.write_show_file(series) is False
    assert provider.create_show_metadata(series) is False
    assert provider.write_ep_file(ep) is False
    assert provider.create_episode_metadata(ep) is False
    assert os.path.islink(symlink_path)
    assert outside.read_text(encoding='utf-8') == 'do not touch\n'

    dangling_dir = tmp_path / 'DanglingShow'
    os.makedirs(dangling_dir)
    dangling_link = dangling_dir / '.plexmatch'
    os.symlink(tmp_path / 'missing.txt', dangling_link)

    dangling_series = make_series(dangling_dir)
    dangling_ep = make_episode(dangling_series, 1, 1, 'Season 01/E01.mkv')
    assert provider.write_show_file(dangling_series) is False
    assert provider.create_show_metadata(dangling_series) is False
    assert provider.write_ep_file(dangling_ep) is False
    assert provider.create_episode_metadata(dangling_ep) is False
    assert os.path.islink(dangling_link)
    assert not (tmp_path / 'missing.txt').exists()


def test_read_failure_not_treated_as_absent(tmp_path, monkeypatch):
    series = make_series(tmp_path / 'Show')
    original = ['Title: Show', 'Year: 2020', 'ep: s01e01: Season 01/E01.mkv']
    path = seed_plexmatch(series, original)
    ep2 = make_episode(series, 1, 2, 'Season 01/E02.mkv')
    provider = plex_metadata.PlexMetadata(show_metadata=True, episode_metadata=True)
    provider.overwrite_nfo = True

    real_lstat = os.lstat

    def fail_lstat(target):
        if target == path:
            raise OSError(errno.EACCES, 'permission denied')
        return real_lstat(target)

    monkeypatch.setattr(plex_metadata.os, 'lstat', fail_lstat)
    assert provider.create_show_metadata(series) is False
    assert provider.write_show_file(series) is False
    assert provider.create_episode_metadata(ep2) is False
    assert provider.write_ep_file(ep2) is False
    assert read_plexmatch(path) == original

    monkeypatch.undo()
    monkeypatch.setattr(app, 'SYS_ENCODING', 'utf-8')
    real_open = open

    def fail_open(file, *args, **kwargs):
        if file == path and (not args or 'r' in args[0]):
            raise OSError(errno.EACCES, 'unreadable')
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr('builtins.open', fail_open)
    assert provider.write_show_file(series) is False
    assert provider.create_show_metadata(series) is False
    assert provider.write_ep_file(ep2) is False
    assert provider.create_episode_metadata(ep2) is False

    monkeypatch.undo()
    monkeypatch.setattr(app, 'SYS_ENCODING', 'utf-8')
    assert read_plexmatch(path) == original


@pytest.mark.parametrize('bad_ep_location', [
    '{parent}/ShowOther/Season 01/E01.mkv',
    '{parent}/Other/E01.mkv',
    '{series}/Season 01/../../ShowOther/E01.mkv',
    '{series}/Season 01/../Season 02/E01.mkv',
    '{series}',
    '{series}/Season 01/E01.mkv\nep: s01e99: evil.mkv',
    '{series}/Season 01/E01.mkv\rep: s01e99: evil.mkv',
    '{series}/Season 01/E01.mkv\x00evil',
    '',
    '   ',
    None,
])
def test_rejects_invalid_episode_paths_without_mutation(tmp_path, bad_ep_location):
    existing_dir = tmp_path / 'Existing' / 'Show'
    series_existing = make_series(existing_dir)
    original = ['Title: Show', 'Year: 2020', 'ep: s01e01: Season 01/E01.mkv']
    existing_path = seed_plexmatch(series_existing, original)

    formatted_existing = (
        bad_ep_location.format(parent=str(tmp_path / 'Existing'), series=str(existing_dir))
        if isinstance(bad_ep_location, str) else bad_ep_location
    )
    ep_existing = make_episode(series_existing, 1, 2, 'Season 01/E02.mkv', location=formatted_existing)

    provider = plex_metadata.PlexMetadata(show_metadata=True, episode_metadata=True)
    assert provider.write_ep_file(ep_existing) is False
    assert provider.create_episode_metadata(ep_existing) is False
    assert read_plexmatch(existing_path) == original

    missing_dir = tmp_path / 'Missing' / 'Show'
    series_missing = make_series(missing_dir)
    formatted_missing = (
        bad_ep_location.format(parent=str(tmp_path / 'Missing'), series=str(missing_dir))
        if isinstance(bad_ep_location, str) else bad_ep_location
    )
    ep_missing = make_episode(series_missing, 1, 2, 'Season 01/E02.mkv', location=formatted_missing)

    assert provider.write_ep_file(ep_missing) is False
    assert provider.create_episode_metadata(ep_missing) is False
    assert not missing_dir.exists()


@pytest.mark.parametrize('bad_series_path', [
    '',
    '   ',
    None,
    '{tmp}/Show\nEvil: 1',
    '{tmp}/Show\rEvil: 1',
    '{tmp}/Show\x00Evil',
    '{tmp}/Show/../Other',
    '.',
])
def test_rejects_invalid_series_paths_without_mutation(tmp_path, bad_series_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    formatted_path = bad_series_path.format(tmp=str(tmp_path)) if isinstance(bad_series_path, str) else bad_series_path
    series = make_series('')
    series.validate_location = formatted_path
    series.location = formatted_path
    ep = make_episode(series, 1, 1, 'Season 01/E01.mkv', location=str(tmp_path / 'Show' / 'Season 01' / 'E01.mkv'))
    provider = plex_metadata.PlexMetadata(show_metadata=True, episode_metadata=True)

    assert provider.write_show_file(series) is False
    assert provider.create_show_metadata(series) is False
    assert provider.write_ep_file(ep) is False
    assert provider.create_episode_metadata(ep) is False
    assert not (tmp_path / '.plexmatch').exists()
    assert not (tmp_path / 'Other').exists()


def test_keeps_legitimate_media_symlink_within_library_lexical_path(tmp_path):
    external_dir = tmp_path / 'downloads'
    external_dir.mkdir()
    external_media = external_dir / 'actual_release_name.mkv'
    external_media.write_bytes(b'video')

    show_dir = tmp_path / 'library' / 'Show'
    season_dir = show_dir / 'Season 01'
    season_dir.mkdir(parents=True)
    ep_symlink = season_dir / 'E01.mkv'
    os.symlink(external_media, ep_symlink)

    series = make_series(show_dir, title='Symlink Show', start_year=2024, tvdb_id=987)
    ep = make_episode(series, 1, 1, 'Season 01/E01.mkv', location=str(ep_symlink))
    provider = plex_metadata.PlexMetadata(show_metadata=True, episode_metadata=True)

    assert provider.create_episode_metadata(ep) is True
    lines = read_plexmatch(os.path.join(str(show_dir), '.plexmatch'))
    assert 'ep: s01e01: Season 01/E01.mkv' in lines


def test_create_episode_metadata_header_chmod_failure_then_retry(tmp_path, monkeypatch):
    if os.name in ('nt', 'ce'):
        pytest.skip('POSIX file mode check not applicable on Windows')

    show_dir = tmp_path / 'Show'
    os.makedirs(show_dir)
    series = make_series(show_dir, title='Chmod Retry', start_year=2024, tvdb_id=654)
    episode = make_episode(series, 1, 1, 'Season 01/E01.mkv')
    path = os.path.join(series.validate_location, '.plexmatch')
    provider = plex_metadata.PlexMetadata(show_metadata=False, episode_metadata=True)

    real_chmod = os.chmod

    def fail_once(target, mode):
        if os.path.basename(target).startswith('.plexmatch.'):
            raise OSError(errno.EPERM, 'chmod failed')
        return real_chmod(target, mode)

    monkeypatch.setattr(plex_metadata.os, 'chmod', fail_once)
    assert provider.create_episode_metadata(episode) is False
    assert not os.path.exists(path)
    assert os.listdir(str(show_dir)) == []

    monkeypatch.undo()
    monkeypatch.setattr(app, 'SYS_ENCODING', 'utf-8')
    assert provider.create_episode_metadata(episode) is True
    assert read_plexmatch(path) == [
        'Title: Chmod Retry',
        'Year: 2024',
        'tvdbid: 654',
        'ep: s01e01: Season 01/E01.mkv',
    ]


def test_rejects_non_regular_metadata_target_and_header_newline_injection(tmp_path):
    show_dir = tmp_path / 'Show'
    plexmatch_dir = show_dir / '.plexmatch'
    plexmatch_dir.mkdir(parents=True)

    series = make_series(show_dir)
    ep = make_episode(series, 1, 1, 'Season 01/E01.mkv')
    provider = plex_metadata.PlexMetadata(show_metadata=True, episode_metadata=True)
    provider.overwrite_nfo = True

    assert provider.write_show_file(series) is False
    assert provider.write_ep_file(ep) is False
    assert os.path.isdir(plexmatch_dir)

    injected_dir = tmp_path / 'InjectedShow'
    injected_series = make_series(injected_dir, title='Show\nep: s01e99: evil.mkv')
    assert provider.write_show_file(injected_series) is False
    assert not (injected_dir / '.plexmatch').exists()


@pytest.mark.parametrize('separator', list('\v\f\x1c\x1d\x1e\x85\u2028\u2029'))
def test_line_separators_cannot_replace_existing_mappings(tmp_path, separator):
    series = make_series(tmp_path, title='Show' + separator + 'ep: s01e99: bogus.mkv')
    path = tmp_path / '.plexmatch'
    original = b'Title: Show\nep: s01e01: original.mkv\n'
    path.write_bytes(original)
    provider = plex_metadata.PlexMetadata()
    assert not provider.write_show_file(series)
    assert path.read_bytes() == original
    episode = make_episode(series, 1, 1, 'Show' + separator + 'sp: 02: bogus.mkv')
    assert not provider.write_ep_file(episode)
    assert path.read_bytes() == original
