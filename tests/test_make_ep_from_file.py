# coding=utf-8
"""Regression coverage for Series.make_ep_from_file() live-location preservation."""
from __future__ import unicode_literals

from types import SimpleNamespace

from medusa.common import ARCHIVED, DOWNLOADED, Quality
from medusa.name_parser.parser import NameParser, ParseResult
from medusa.tv import series as series_module

from mock.mock import Mock

import pytest


@pytest.fixture
def make_ep_env(tmp_path, create_tvshow, create_tvepisode, monkeypatch):
    """Set up a real show directory with mocked NameParser and DB commit."""
    show_dir = tmp_path / 'AnimeShow (2022)'
    show_dir.mkdir()

    show = create_tvshow(indexerid=1001, name='AnimeShow')
    show._location = str(show_dir)
    show.anime = 1

    commits = []
    monkeypatch.setattr(series_module.db, 'DBConnection', Mock(return_value=Mock()))
    monkeypatch.setattr(
        series_module,
        'commit_episode_changes',
        lambda con, sql_l, shows: commits.append((list(sql_l), list(shows))),
    )

    def bind_parse(season, episodes):
        result = ParseResult(
            {},
            season_number=season,
            episode_numbers=list(episodes),
        )
        result.series = show
        monkeypatch.setattr(NameParser, 'parse', lambda self, name, **kwargs: result)

    def attach_episode(season, episode, location, status=DOWNLOADED, quality=Quality.HDTV):
        ep = create_tvepisode(show, season, episode, filepath=str(location))
        ep.location = str(location)
        ep.status = status
        ep.quality = quality
        ep.check_for_meta_files = Mock()
        ep.create_meta_files = Mock()
        ep.get_sql = Mock(return_value=['UPDATE tv_episodes ...', []])
        show.episodes.setdefault(season, {})[episode] = ep
        return ep

    return SimpleNamespace(
        tmp_path=tmp_path,
        show_dir=show_dir,
        show=show,
        commits=commits,
        bind_parse=bind_parse,
        attach_episode=attach_episode,
    )


@pytest.mark.parametrize('status', [ARCHIVED, DOWNLOADED])
def test_make_ep_from_file_preserves_existing_live_file(make_ep_env, status):
    """Do not overwrite an episode row whose existing file still exists inside the show directory."""
    s1_file = make_ep_env.show_dir / '[Group] AnimeShow - 01 (720p).mkv'
    s2_file = make_ep_env.show_dir / '[Group] AnimeShow S2 - 01 (720p).mkv'
    s1_file.write_bytes(b'season1')
    s2_file.write_bytes(b'season2')

    ep = make_ep_env.attach_episode(1, 1, s1_file, status=status)
    make_ep_env.bind_parse(season=1, episodes=[1])

    root_ep = make_ep_env.show.make_ep_from_file(str(s2_file))

    assert root_ep is None
    assert ep.location == str(s1_file)
    assert ep.status == status
    assert make_ep_env.commits == []


def test_make_ep_from_file_updates_when_existing_file_missing(make_ep_env):
    """Allow updating location when the previously recorded file no longer exists on disk."""
    old_file = make_ep_env.show_dir / '[Group] AnimeShow - 01 (720p).mkv'
    season_dir = make_ep_env.show_dir / 'Season 01'
    season_dir.mkdir()
    new_file = season_dir / '[Group] AnimeShow - 01 (720p).mkv'
    new_file.write_bytes(b'moved-season1')

    ep = make_ep_env.attach_episode(1, 1, old_file, status=DOWNLOADED)
    make_ep_env.bind_parse(season=1, episodes=[1])

    root_ep = make_ep_env.show.make_ep_from_file(str(new_file))

    assert root_ep is ep
    assert ep.location == str(new_file)
    assert len(make_ep_env.commits) == 1


def test_make_ep_from_file_updates_when_existing_file_outside_show_dir(make_ep_env):
    """Allow updating location when the show directory moved and the old path lives outside it."""
    old_dir = make_ep_env.tmp_path / 'OldLocation'
    old_dir.mkdir()
    old_file = old_dir / '[Group] AnimeShow - 01 (720p).mkv'
    old_file.write_bytes(b'old-copy')

    new_file = make_ep_env.show_dir / '[Group] AnimeShow - 01 (720p).mkv'
    new_file.write_bytes(b'new-copy')

    ep = make_ep_env.attach_episode(1, 1, old_file, status=DOWNLOADED)
    make_ep_env.bind_parse(season=1, episodes=[1])

    root_ep = make_ep_env.show.make_ep_from_file(str(new_file))

    assert root_ep is ep
    assert ep.location == str(new_file)
    assert len(make_ep_env.commits) == 1


def test_make_ep_from_file_updates_same_filepath(make_ep_env):
    """Re-scanning the exact same file path still refreshes episode metadata."""
    s1_file = make_ep_env.show_dir / '[Group] AnimeShow - 01 (720p).mkv'
    s1_file.write_bytes(b'season1')

    ep = make_ep_env.attach_episode(1, 1, s1_file, status=DOWNLOADED)
    make_ep_env.bind_parse(season=1, episodes=[1])

    root_ep = make_ep_env.show.make_ep_from_file(str(s1_file))

    assert root_ep is ep
    assert ep.location == str(s1_file)
    assert len(make_ep_env.commits) == 1


def test_make_ep_from_file_skips_ghost_row_when_file_owned_by_other_episode(make_ep_env, monkeypatch):
    """Do not create a ghost episode row when filepath is already owned by another episode."""
    s2_dir = make_ep_env.show_dir / 'Season 02'
    s2_dir.mkdir()
    ep_file = s2_dir / '[SubsPlease] AnimeShow - 13 (720p).mkv'
    ep_file.write_bytes(b's2e01')

    s2e01 = make_ep_env.attach_episode(2, 1, ep_file, status=DOWNLOADED)
    make_ep_env.bind_parse(season=2, episodes=[13])

    created = []
    orig_get_episode = make_ep_env.show.get_episode

    def spy_get_episode(season=None, episode=None, filepath=None, **kwargs):
        if filepath is not None:
            created.append((season, episode, filepath))
        return orig_get_episode(season, episode, filepath=filepath, **kwargs)

    monkeypatch.setattr(make_ep_env.show, 'get_episode', spy_get_episode)

    root_ep = make_ep_env.show.make_ep_from_file(str(ep_file))

    assert root_ep is None
    assert created == []
    assert s2e01.location == str(ep_file)
    assert make_ep_env.commits == []


def test_make_ep_from_file_skips_empty_target_when_file_owned_by_other_episode(make_ep_env):
    """Do not duplicate an already-mapped file onto a different empty episode row (e.g. Solo Leveling S02E13)."""
    s2_dir = make_ep_env.show_dir / 'Season 02'
    s2_dir.mkdir()
    ep_file = s2_dir / '[SubsPlease] Solo Leveling - 13 (1080p).mkv'
    ep_file.write_bytes(b's2e01')

    s2e01 = make_ep_env.attach_episode(2, 1, ep_file, status=DOWNLOADED)
    s2e13 = make_ep_env.attach_episode(2, 13, '', status=DOWNLOADED)
    s2e13.location = ''
    make_ep_env.bind_parse(season=2, episodes=[13])

    root_ep = make_ep_env.show.make_ep_from_file(str(ep_file))

    assert root_ep is None
    assert s2e01.location == str(ep_file)
    assert s2e13.location == ''
    assert make_ep_env.commits == []


def test_make_ep_from_file_allows_multi_episode_rescan(make_ep_env):
    """Re-scanning a multi-episode file already mapped to both episodes still succeeds."""
    ep_file = make_ep_env.show_dir / '[Group] AnimeShow - S01E01E02 (720p).mkv'
    ep_file.write_bytes(b'multi')

    ep1 = make_ep_env.attach_episode(1, 1, ep_file, status=DOWNLOADED)
    ep2 = make_ep_env.attach_episode(1, 2, ep_file, status=DOWNLOADED)
    make_ep_env.bind_parse(season=1, episodes=[1, 2])

    root_ep = make_ep_env.show.make_ep_from_file(str(ep_file))

    assert root_ep is ep1
    assert ep1.location == str(ep_file)
    assert ep2.location == str(ep_file)
    assert len(make_ep_env.commits) == 1
