# coding=utf-8
"""SEARCH-04 regression tests: forced search admission identity.

Admission must be keyed by indexer, series, action, mode and the normalized
segment, so a pending episode search may not suppress a season-pack search and
failed/backlog/manual actions may not suppress one another.
"""
from __future__ import unicode_literals

import threading
from concurrent.futures import ThreadPoolExecutor

from medusa.search.queue import (
    BacklogQueueItem,
    FailedQueueItem,
    ForcedSearchQueue,
    ManualSearchQueueItem,
    SearchQueue,
)

import pytest


@pytest.fixture
def queue():
    """A forced search queue without a scheduler attached."""
    return ForcedSearchQueue()


def _series_json(series_obj):
    return {'indexer': series_obj.indexer, 'id': series_obj.series_id}


def _episode_json(series_obj, season, number):
    return {'show': _series_json(series_obj), 'season': season, 'episode': number}


@pytest.fixture
def build_series(create_tvshow):
    """Build a real Series with the DB-dependent JSON rendering stubbed out."""
    def build(indexer, indexerid, name):
        series_obj = create_tvshow(indexer=indexer, indexerid=indexerid, name=name)
        series_obj.to_json = lambda: _series_json(series_obj)
        return series_obj
    return build


@pytest.fixture
def series(build_series):
    """A real Series object with the DB load stubbed out."""
    return build_series(1, 123, 'Example Show')


@pytest.fixture
def episode_factory(create_tvepisode):
    """Build separate Episode instances that compare equal per number."""
    def build(series_obj, season, numbers):
        return [
            create_tvepisode(
                series_obj, season, number,
                to_json=lambda season=season, number=number: _episode_json(series_obj, season, number),
                pretty_name=lambda season=season, number=number: 'S{0:0>2}E{1:0>2}'.format(season, number),
            )
            for number in numbers
        ]
    return build


def test_episode_and_season_pack_of_same_episode_are_both_admitted(
        queue, series, episode_factory):
    """A pack search represented by s01e01 must not be suppressed by s01e01."""
    pack = ManualSearchQueueItem(series, episode_factory(series, 1, [1]), manual_search_type='season')
    episode = ManualSearchQueueItem(series, episode_factory(series, 1, [1]), manual_search_type='episode')

    queue.add_item(pack)
    queue.add_item(episode)

    assert queue.queue == [pack, episode]
    assert queue.queue_length() == {'backlog_search': 0, 'manual_search': 2, 'failed': 0}


def test_identical_manual_searches_are_joined(queue, series, episode_factory):
    """Repeated admissions of the same mode and segment join one queue item."""
    first = ManualSearchQueueItem(series, episode_factory(series, 1, [1, 2]), manual_search_type='episode')
    reversed_repeat = ManualSearchQueueItem(
        series, episode_factory(series, 1, [2, 1]), manual_search_type='episode')

    assert queue.add_item(first) == 'queued'
    assert queue.add_item(reversed_repeat) == 'already_queued'

    assert queue.queue == [first]
    assert reversed_repeat.added is None


@pytest.mark.parametrize('second_builder', ['failed', 'backlog', 'pack'])
def test_other_actions_are_not_suppressed_by_a_pending_manual_search(
        queue, series, episode_factory, second_builder):
    """Failed, backlog and pack admissions have their own admission key."""
    episode = ManualSearchQueueItem(series, episode_factory(series, 1, [1]), manual_search_type='episode')
    if second_builder == 'failed':
        second = FailedQueueItem(series, episode_factory(series, 1, [1]))
        expected = {'backlog_search': 0, 'manual_search': 1, 'failed': 1}
    elif second_builder == 'backlog':
        second = BacklogQueueItem(series, episode_factory(series, 1, [1]))
        expected = {'backlog_search': 1, 'manual_search': 1, 'failed': 0}
    else:
        second = ManualSearchQueueItem(series, episode_factory(series, 1, [1]), manual_search_type='season')
        expected = {'backlog_search': 0, 'manual_search': 2, 'failed': 0}

    queue.add_item(episode)
    queue.add_item(second)

    assert queue.queue == [episode, second]
    assert queue.queue_length() == expected


def test_repeated_action_and_mode_still_join(queue, series, episode_factory):
    """Identical failed retries and identical packs remain deduplicated."""
    first_failed = FailedQueueItem(series, episode_factory(series, 1, [1]))
    repeat_failed = FailedQueueItem(series, episode_factory(series, 1, [1]))
    first_pack = ManualSearchQueueItem(series, episode_factory(series, 2, [1]), manual_search_type='season')
    repeat_pack = ManualSearchQueueItem(series, episode_factory(series, 2, [1]), manual_search_type='season')

    for item in (first_failed, repeat_failed, first_pack, repeat_pack):
        queue.add_item(item)

    assert queue.queue == [first_failed, first_pack]


def test_equal_series_numbers_on_different_indexers_do_not_collide(
        queue, build_series, episode_factory):
    """The indexer is part of the identity: tvdb123 is not tvmaze123."""
    tvdb = build_series(1, 123, 'TVDB Show')
    other = build_series(2, 123, 'Other Indexer Show')
    tvdb_item = ManualSearchQueueItem(tvdb, episode_factory(tvdb, 1, [1]), manual_search_type='episode')
    other_item = ManualSearchQueueItem(other, episode_factory(other, 1, [1]), manual_search_type='episode')

    queue.add_item(tvdb_item)
    queue.add_item(other_item)

    assert queue.queue == [tvdb_item, other_item]


def test_search_queue_keeps_backlog_and_failed_apart(series, episode_factory):
    """The scheduled SearchQueue uses the same admission identity."""
    search_queue = SearchQueue()
    backlog = BacklogQueueItem(series, episode_factory(series, 1, [1]))
    failed = FailedQueueItem(series, episode_factory(series, 1, [1]))
    repeat_backlog = BacklogQueueItem(series, episode_factory(series, 1, [1]))

    search_queue.add_item(backlog)
    search_queue.add_item(failed)
    search_queue.add_item(repeat_backlog)

    assert search_queue.queue == [backlog, failed]
    assert search_queue.queue_length() == {'backlog': 1, 'daily': 0, 'proper': 0}


def test_legacy_lookups_still_match_by_show_and_segment(queue, series, episode_factory):
    """Keep the historical (show, segment) lookup semantics available."""
    episode = ManualSearchQueueItem(series, episode_factory(series, 1, [1]), manual_search_type='episode')
    queue.add_item(episode)

    assert queue.is_in_queue(series, episode_factory(series, 1, [1])) is True
    assert queue.is_ep_in_queue(episode_factory(series, 1, [1])) is True
    assert queue.is_show_in_queue(series.indexerid) is True
    assert queue.is_in_queue(series, episode_factory(series, 3, [9])) is False


def test_concurrent_identical_admissions_queue_a_single_item(series, episode_factory):
    """Duplicate checking is atomic: racing admissions join one item."""
    racing_queue = ForcedSearchQueue()
    workers = 8
    barrier = threading.Barrier(workers)
    items = [ManualSearchQueueItem(series, episode_factory(series, 1, [1]), manual_search_type='episode')
             for _ in range(workers)]

    def submit(item):
        barrier.wait(timeout=5)
        return racing_queue.add_item(item)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        outcomes = list(pool.map(submit, items))

    assert outcomes.count('queued') == 1
    assert outcomes.count('already_queued') == workers - 1
    assert len(racing_queue.queue) == 1
    assert racing_queue.queue[0] is items[0] or racing_queue.queue[0] in items


@pytest.mark.parametrize('mode', ['episode', 'season'])
def test_running_and_repeated_segments_join(queue, series, episode_factory, mode):
    def item(numbers):
        return ManualSearchQueueItem(series, episode_factory(series, 1, numbers), manual_search_type=mode)

    active = item([1])
    queue.add_item(active)
    queue.add_item(item([1, 1]))
    assert queue.queue == [active]
    queue.current_item = queue.queue.pop()
    active.inProgress = True
    queue.add_item(item([1]))
    assert not queue.queue
    assert queue.current_item.identifier == active.identifier
    active.inProgress = False
    active.success = True
    queue.add_item(item([1]))
    assert len(queue.queue) == 1
