# coding=utf-8
"""POLICY-03: anime release-group rotation only for overdue missing episodes."""
from __future__ import unicode_literals

import datetime
from types import SimpleNamespace
from unittest.mock import Mock

from medusa import app
from medusa.common import (
    ARCHIVED,
    DOWNLOADED,
    Quality,
    SNATCHED,
    SNATCHED_BEST,
    SNATCHED_PROPER,
    WANTED,
)
from medusa.search import core

import pytest

FALLBACK_DAYS = 2
GROUPS = ['SubsPlease', 'Erai-raws']


def make_series(fallback_days=FALLBACK_DAYS, last_switch=None):
    return SimpleNamespace(
        name='Test Anime',
        indexer=1,
        series_id=2,
        is_anime=True,
        whitelist=[GROUPS[0]],
        anime_release_group_fallback_groups=list(GROUPS),
        anime_release_group_fallback_days=fallback_days,
        anime_release_group_last_switch=last_switch,
        current_qualities=Quality.split_quality(4784127),
        save_to_db=Mock(),
        get_episode=Mock(),
        to_json=Mock(return_value={}),
    )


def make_episode(status=WANTED, days_ago=10, location=''):
    return SimpleNamespace(
        status=status,
        location=location,
        episode=1,
        season=1,
        airdate=datetime.date.today() - datetime.timedelta(days=days_ago),
    )


@pytest.fixture(autouse=True)
def ws_message(monkeypatch):
    message = Mock()
    monkeypatch.setattr(core.ws, 'Message', message)
    return message


@pytest.fixture(params=[False, True], ids=['freeze-off', 'freeze-on'])
def freeze(request, monkeypatch):
    monkeypatch.setattr(app, 'FREEZE_DOWNLOADED', request.param, raising=False)
    return request.param


@pytest.mark.parametrize('status', [DOWNLOADED, ARCHIVED])
def test_downloaded_or_archived_episodes_never_rotate(freeze, status):
    series = make_series()
    assert not core.maybe_rotate_anime_release_group(series, [make_episode(status=status)])
    assert series.whitelist == [GROUPS[0]]
    assert series.anime_release_group_last_switch is None
    series.save_to_db.assert_not_called()


@pytest.mark.parametrize('status', [SNATCHED, SNATCHED_PROPER, SNATCHED_BEST])
def test_snatched_episodes_never_rotate(freeze, status):
    series = make_series()
    assert not core.maybe_rotate_anime_release_group(series, [make_episode(status=status)])
    assert series.whitelist == [GROUPS[0]]
    assert series.anime_release_group_last_switch is None
    series.save_to_db.assert_not_called()


def test_wanted_episode_with_existing_file_does_not_rotate(freeze, tmp_path):
    path = tmp_path / 'episode.mkv'
    path.touch()
    series = make_series()
    ep = make_episode(status=WANTED, location=str(path))
    assert not core.maybe_rotate_anime_release_group(series, [ep])
    assert series.whitelist == [GROUPS[0]]
    assert series.anime_release_group_last_switch is None
    series.save_to_db.assert_not_called()


def test_wanted_episode_with_missing_file_rotates(freeze, tmp_path):
    series = make_series()
    ep = make_episode(status=WANTED, location=str(tmp_path / 'gone.mkv'))
    assert core.maybe_rotate_anime_release_group(series, [ep])
    assert series.whitelist == [GROUPS[1]]
    series.save_to_db.assert_called_once_with()


def test_mixed_list_without_overdue_missing_does_not_rotate(freeze):
    series = make_series()
    episodes = [
        make_episode(status=DOWNLOADED, days_ago=10),
        make_episode(status=WANTED, days_ago=FALLBACK_DAYS - 1),
    ]
    assert not core.maybe_rotate_anime_release_group(series, episodes)
    assert series.whitelist == [GROUPS[0]]
    series.save_to_db.assert_not_called()


def test_mixed_list_with_overdue_missing_rotates(freeze):
    series = make_series()
    episodes = [
        make_episode(status=DOWNLOADED, days_ago=10, location=''),
        make_episode(status=WANTED, days_ago=10),
    ]
    assert core.maybe_rotate_anime_release_group(series, episodes)
    assert series.whitelist == [GROUPS[1]]
    series.save_to_db.assert_called_once_with()


@pytest.mark.parametrize('rotates', [True, False])
def test_overdue_cutoff_boundary(freeze, rotates):
    series = make_series()
    days_ago = FALLBACK_DAYS if rotates else FALLBACK_DAYS - 1
    ep = make_episode(status=WANTED, days_ago=days_ago)
    assert bool(core.maybe_rotate_anime_release_group(series, [ep])) is rotates
    assert series.whitelist == ([GROUPS[1]] if rotates else [GROUPS[0]])
    if rotates:
        series.save_to_db.assert_called_once_with()
    else:
        series.save_to_db.assert_not_called()


@pytest.mark.parametrize('rotates', [True, False])
def test_cooldown_boundary(freeze, rotates):
    last_switch = datetime.date.today() - datetime.timedelta(
        days=FALLBACK_DAYS if rotates else FALLBACK_DAYS - 1)
    series = make_series(last_switch=last_switch.isoformat())
    ep = make_episode(status=WANTED, days_ago=10)
    assert bool(core.maybe_rotate_anime_release_group(series, [ep])) is rotates
    assert series.whitelist == ([GROUPS[1]] if rotates else [GROUPS[0]])
    if rotates:
        series.save_to_db.assert_called_once_with()
    else:
        series.save_to_db.assert_not_called()


def _mock_db(monkeypatch, rows):
    db = Mock()
    monkeypatch.setattr(core.db, 'DBConnection', lambda: db)
    db.select.return_value = rows
    return db


def _mock_provider_search(monkeypatch):
    provider = Mock(anime_only=False, search_mode='eponly', search_fallback=False, torznab=False)
    provider.name = 'example'
    provider.search_results_in_cache.return_value = {}
    provider.find_search_results.return_value = {}
    monkeypatch.setattr(core.name_cache, 'build_name_cache', Mock())
    monkeypatch.setattr(core, 'enabled_providers', lambda kind: [provider])
    return provider


@pytest.mark.parametrize('with_file', [True, False])
def test_wanted_episodes_integration(freeze, with_file, tmp_path, monkeypatch):
    series = make_series()
    path = tmp_path / 'episode.mkv'
    if with_file:
        path.touch()
    ep = make_episode(status=WANTED, days_ago=10, location=str(path) if with_file else '')
    series.get_episode.return_value = ep
    _mock_db(monkeypatch, [dict(status=WANTED, quality=128, manually_searched=False, season=1, episode=1)])

    core.wanted_episodes(series, datetime.date.fromordinal(1))

    assert series.whitelist == ([GROUPS[0]] if with_file else [GROUPS[1]])
    if with_file:
        series.save_to_db.assert_not_called()
    else:
        series.save_to_db.assert_called_once_with()


def test_wanted_episodes_upgradeable_downloaded_does_not_rotate(freeze, monkeypatch):
    series = make_series()
    ep = make_episode(status=DOWNLOADED, days_ago=10)
    series.get_episode.return_value = ep
    _mock_db(monkeypatch, [dict(status=DOWNLOADED, quality=Quality.HDTV, manually_searched=False,
                                season=1, episode=1)])

    core.wanted_episodes(series, datetime.date.fromordinal(1))

    assert series.whitelist == [GROUPS[0]]
    assert series.anime_release_group_last_switch is None
    series.save_to_db.assert_not_called()


@pytest.mark.parametrize('with_file', [True, False])
def test_search_providers_integration(freeze, with_file, tmp_path, monkeypatch):
    series = make_series()
    path = tmp_path / 'episode.mkv'
    if with_file:
        path.touch()
    ep = make_episode(status=WANTED, days_ago=10, location=str(path) if with_file else '')
    _mock_provider_search(monkeypatch)

    core.search_providers(series, [ep], manual_search=False)

    assert series.whitelist == ([GROUPS[0]] if with_file else [GROUPS[1]])
    if with_file:
        series.save_to_db.assert_not_called()
    else:
        series.save_to_db.assert_called_once_with()
