"""First-grab preferences never authorize a subsequent replacement."""
import datetime
from types import SimpleNamespace
from unittest.mock import Mock

from medusa import app
from medusa.common import DOWNLOADED, Quality, SNATCHED, SNATCHED_BEST, SNATCHED_PROPER, WANTED
from medusa.search import core

import pytest


@pytest.fixture
def series(monkeypatch):
    monkeypatch.setattr(app, 'FREEZE_DOWNLOADED', True, raising=False)
    return SimpleNamespace(current_qualities=Quality.split_quality(4784127), name='Show', indexer=1, series_id=2,
                           is_anime=True, anime_release_group_fallback_groups=['A', 'B'], whitelist=['A'],
                           anime_release_group_fallback_days=2, anime_release_group_last_switch=None,
                           save_to_db=Mock(), get_episode=Mock(), to_json=Mock(return_value={}))


def candidate(series, quality, *episodes):
    return SimpleNamespace(series=series, quality=quality, episodes=list(episodes), proper_tags=[], name=str(quality))


def test_first_grab(series, monkeypatch):
    monkeypatch.setattr(app, 'PREFERRED_WORDS', ['512'])
    low = candidate(series, Quality.HDTV, 1)
    high = candidate(series, Quality.FULLHDBLURAY, 1)
    assert core.pick_result([high]) is high
    assert core.pick_result([high, low]) is low
    assert core.combine_results([high], [low]) == [low]
    assert Quality.is_higher_quality(high.quality, low.quality, *series.current_qualities)
    assert not Quality.is_higher_quality(low.quality, high.quality, *series.current_qualities)


@pytest.mark.parametrize('status', [DOWNLOADED, SNATCHED_BEST, SNATCHED, SNATCHED_PROPER])
@pytest.mark.parametrize('old, new', [(32, 8), (128, 64), (8, 128)])
def test_no_automatic_replacement(series, status, old, new):
    assert not Quality.should_search(status, old, series, False)[0]
    assert not Quality.should_replace(status, old, new, [old], [new], force=True)[0]
    ep = SimpleNamespace(status=status, location='', airdate=datetime.date.today() - datetime.timedelta(days=4))
    assert not core.maybe_rotate_anime_release_group(series, [ep])
    assert series.whitelist == ['A']
    assert not core.snatch_result(candidate(series, new, ep))


def test_wanted_only(series, monkeypatch):
    today = datetime.date.today()
    db = Mock()
    monkeypatch.setattr(core.db, 'DBConnection', lambda: db)
    db.select.return_value = [dict(status=status, quality=128, manually_searched=False, season=1, episode=i)
                              for i, status in enumerate([DOWNLOADED, SNATCHED_BEST, WANTED], 1)]
    ep = SimpleNamespace(status=WANTED, location='', airdate=today - datetime.timedelta(days=2))
    series.get_episode.return_value = ep
    assert core.wanted_episodes(series, today) == [ep]
    assert 128 in ep.wanted_quality
    assert series.whitelist == ['B']


def test_daily_ranks_per_series_and_season(series, monkeypatch):
    series.paused = False
    other = SimpleNamespace(**vars(series))
    other.series_id = 3
    high = candidate(series, Quality.FULLHDTV, 'A1')
    low = candidate(series, Quality.HDTV, 'A1')
    second = candidate(series, Quality.FULLHDTV, 'A2')
    fallback = candidate(other, Quality.FULLHDTV, 'B1')
    providers = [Mock(), Mock()]
    for item in [high, low, second, fallback]:
        item.actual_season = 2 if item is second else 1
    providers[0].cache.find_needed_episodes.return_value = {1: [high, fallback, second]}
    providers[1].cache.find_needed_episodes.return_value = {1: [low]}
    monkeypatch.setattr(app, 'showList', [])
    monkeypatch.setattr(core, 'enabled_providers', lambda kind: providers)
    monkeypatch.setattr(core, 'filter_results', lambda results: results)
    results = core.search_for_needed_episodes(None, force=True)
    assert sorted(item.episodes[0] for item in results) == ['A1', 'A2', 'B1']
    assert low in results and high not in results


def test_backlog_checks_live_results_before_accepting_cached_fallback(series, monkeypatch):
    ep = SimpleNamespace(status=WANTED, location='', episode=1)
    high = candidate(series, Quality.FULLHDTV, ep)
    low = candidate(series, Quality.HDTV, ep)
    high.actual_episodes = low.actual_episodes = [1]
    provider = Mock(anime_only=False, search_mode='eponly', search_fallback=False, torznab=False)
    provider.name = 'example'
    provider.search_results_in_cache.return_value = {1: [high]}
    provider.find_search_results.return_value = {1: [low]}
    monkeypatch.setattr(core.name_cache, 'build_name_cache', Mock())
    monkeypatch.setattr(core, 'enabled_providers', lambda kind: [provider])
    monkeypatch.setattr(core, 'filter_results', lambda results: results)
    assert core.search_providers(series, [ep]) == [low]
    ep.status = DOWNLOADED
    assert core.search_providers(series, [ep], forced_search=True) == []
    provider.find_search_results.assert_called_once()


def test_priority_requires_explicit_json_boolean(series, monkeypatch):
    from medusa.server.api.v2 import postprocess

    handler = Mock()
    queue = Mock()
    monkeypatch.setattr(app, 'post_processor_queue_scheduler', queue)
    handler.request.body = b'{"proc_dir":"/stage","is_priority":"false"}'
    postprocess.PostProcessHandler.post(handler)
    handler._bad_request.assert_called_once()
    queue.action.add_item.assert_not_called()
    handler.request.body = b'{"proc_dir":"/stage","is_priority":true,"process_method":"copy"}'
    postprocess.PostProcessHandler.post(handler)
    assert handler._bad_request.call_count == 2
    queue.action.add_item.assert_not_called()


def test_wanted_with_existing_file_is_not_missing(series, monkeypatch, tmp_path):
    from medusa.tv import Series

    path = tmp_path / 'episode.mkv'
    path.touch()
    ep = SimpleNamespace(status=WANTED, location=str(path), season=1, episode=1, airdate=datetime.date(2020, 1, 1))
    series.paused = False
    series.get_episode.return_value = ep
    db = Mock()
    monkeypatch.setattr(core.db, 'DBConnection', lambda: db)
    db.select.return_value = [dict(status=WANTED, quality=128, manually_searched=False, season=1, episode=1)]
    assert Series.get_wanted_segments(series) == {}
    assert core.wanted_episodes(series, datetime.date.min) == []
    assert not core.maybe_rotate_anime_release_group(series, [ep])
    assert not core.snatch_result(candidate(series, Quality.HDTV, ep))
    series.save_to_db.assert_not_called()
