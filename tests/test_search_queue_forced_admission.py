# coding=utf-8
"""SEARCH-04 regression tests: forced search admission identity.

Admission must be keyed by indexer, series, action, mode and the normalized
segment, so a pending episode search may not suppress a season-pack search and
failed/backlog/manual actions may not suppress one another.
"""
from __future__ import unicode_literals

import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import Mock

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


@pytest.mark.parametrize('queue_class', [SearchQueue, ForcedSearchQueue])
@pytest.mark.parametrize('item_class', [BacklogQueueItem, FailedQueueItem])
def test_overlapping_pending_automatic_items_merge(queue_class, item_class, series, episode_factory):
    """Same-action pending automatic searches coalesce without duplicate episodes."""
    queue = queue_class()
    first = item_class(series, episode_factory(series, 1, [2, 1]))
    second = item_class(series, episode_factory(series, 1, [1, 3]))

    queue.add_item(first)
    outcome = queue.add_item(second)

    assert queue.queue == [first]
    assert [episode.episode for episode in first.segment] == [2, 1, 3]
    assert [row['episode'] for row in first.to_json['segment']] == [2, 1, 3]
    if queue_class is ForcedSearchQueue:
        assert outcome == 'already_queued'


@pytest.mark.parametrize('queue_class', [SearchQueue, ForcedSearchQueue])
def test_transitive_pending_overlaps_collapse(queue_class, series, episode_factory):
    """A bridging request absorbs all compatible pending overlaps."""
    queue = queue_class()
    first = BacklogQueueItem(series, episode_factory(series, 1, [1]))
    second = BacklogQueueItem(series, episode_factory(series, 1, [2]))
    bridge = BacklogQueueItem(series, episode_factory(series, 1, [1, 2]))

    queue.add_item(first)
    queue.add_item(second)
    queue.add_item(bridge)

    assert queue.queue == [first]
    assert [episode.episode for episode in first.segment] == [1, 2]


@pytest.mark.parametrize('queue_class', [SearchQueue, ForcedSearchQueue])
@pytest.mark.parametrize('item_class', [BacklogQueueItem, FailedQueueItem])
def test_exact_duplicate_automatic_item_delegates_completion(
        queue_class, item_class, series, episode_factory):
    """An exact duplicate joins the surviving job and its waiter."""
    queue = queue_class()
    target = item_class(series, episode_factory(series, 1, [1, 2]))
    duplicate = item_class(series, episode_factory(series, 1, [2, 1]))

    queue.add_item(target)
    outcome = queue.add_item(duplicate)

    assert queue.queue == [target]
    assert duplicate._completion_item is target
    if queue_class is ForcedSearchQueue:
        assert outcome == 'already_queued'
    target.success = True
    assert duplicate.success is True


@pytest.mark.parametrize('queue_class', [SearchQueue, ForcedSearchQueue])
def test_absorbed_item_resubmission_does_not_duplicate(queue_class, series, episode_factory):
    """A discarded request cannot be queued again as an independent job."""
    queue = queue_class()
    target = BacklogQueueItem(series, episode_factory(series, 1, [1, 2]))
    absorbed = BacklogQueueItem(series, episode_factory(series, 1, [2, 3]))

    queue.add_item(target)
    queue.add_item(absorbed)
    outcome = queue.add_item(absorbed)

    assert queue.queue == [target]
    assert [episode.episode for episode in target.segment] == [1, 2, 3]
    assert absorbed._completion_item is target
    if queue_class is ForcedSearchQueue:
        assert outcome == 'already_queued'


@pytest.mark.parametrize('queue_class', [SearchQueue, ForcedSearchQueue])
@pytest.mark.parametrize('item_class', [BacklogQueueItem, FailedQueueItem])
def test_running_automatic_items_are_not_modified(queue_class, item_class, series, episode_factory):
    """A partial overlap with active work queues new work without rewriting it."""
    queue = queue_class()
    running = item_class(series, episode_factory(series, 1, [1]))
    queue.add_item(running)
    queue.current_item = queue.queue.pop(0)
    running.inProgress = True
    incoming = item_class(series, episode_factory(series, 1, [1, 2]))

    queue.add_item(incoming)

    assert queue.current_item is running
    assert [episode.episode for episode in running.segment] == [1]
    assert queue.queue == [incoming]


@pytest.mark.parametrize('queue_class', [SearchQueue, ForcedSearchQueue])
def test_overlapping_manual_items_remain_independent(queue_class, series, episode_factory):
    """Manual overlap policy does not inherit automatic pending merging."""
    queue = queue_class()
    first = ManualSearchQueueItem(series, episode_factory(series, 1, [1, 2]))
    second = ManualSearchQueueItem(series, episode_factory(series, 1, [2, 3]))

    queue.add_item(first)
    queue.add_item(second)

    assert queue.queue == [first, second]
    assert [episode.episode for episode in first.segment] == [1, 2]
    assert [episode.episode for episode in second.segment] == [2, 3]


def test_failed_retries_with_different_quality_policy_do_not_merge(queue, series, episode_factory):
    """Merging must not broaden a retry's quality-replacement request."""
    first = FailedQueueItem(series, episode_factory(series, 1, [1]), down_cur_quality=False)
    second = FailedQueueItem(series, episode_factory(series, 1, [1, 2]), down_cur_quality=True)

    queue.add_item(first)
    queue.add_item(second)

    assert queue.queue == [first, second]


@pytest.mark.parametrize('queue_class', [SearchQueue, ForcedSearchQueue])
@pytest.mark.parametrize('item_class', [BacklogQueueItem, FailedQueueItem])
def test_exact_active_segment_is_not_expanded_by_pending_overlap(
        queue_class, item_class, series, episode_factory):
    """An exact running admission wins over a partial pending overlap."""
    queue = queue_class()
    running = item_class(series, episode_factory(series, 1, [1, 2]))
    pending = item_class(series, episode_factory(series, 1, [2, 3]))
    queue.add_item(running)
    queue.current_item = queue.queue.pop(0)
    running.inProgress = True
    queue.add_item(pending)

    repeated = item_class(series, episode_factory(series, 1, [1, 2]))
    queue.add_item(repeated)

    assert queue.current_item is running
    assert [episode.episode for episode in running.segment] == [1, 2]
    assert [episode.episode for episode in pending.segment] == [2, 3]
    assert queue.queue == [pending]

    queue.current_item = None
    queue.add_item(running)
    assert queue.queue == [pending]


def test_absorbed_automatic_items_delegate_completion(queue, series, episode_factory):
    """Waiters on absorbed jobs observe the surviving job's final result."""
    first = BacklogQueueItem(series, episode_factory(series, 1, [1]))
    second = BacklogQueueItem(series, episode_factory(series, 1, [2]))
    bridge = BacklogQueueItem(series, episode_factory(series, 1, [1, 2]))
    queue.add_item(first)
    queue.add_item(second)
    queue.add_item(bridge)

    assert queue.queue == [first]
    assert second.success is None
    assert bridge.success is None
    first.success = True
    assert second.success is True
    assert bridge.success is True
    first.success = False
    assert second.success is False
    assert bridge.success is False


@pytest.mark.parametrize('target_numbers', [[1], [1, 2]])
def test_legacy_episode_search_waits_for_merged_completion(
        monkeypatch, series, episode_factory, target_numbers):
    """CMD_EpisodeSearch must not wait forever on an absorbed request."""
    from medusa.server.api.v1 import core as legacy_core

    queue = ForcedSearchQueue()
    target = BacklogQueueItem(series, episode_factory(series, 1, target_numbers))
    queue.add_item(target)
    episode = episode_factory(series, 1, [1])[0]
    monkeypatch.setattr(series, 'get_episode', lambda season, number: episode)
    monkeypatch.setattr(
        legacy_core, 'Show',
        SimpleNamespace(find_by_id=lambda show_list, indexer, indexer_id: series),
    )
    monkeypatch.setattr(
        legacy_core.app, 'forced_search_queue_scheduler', SimpleNamespace(action=queue))
    monkeypatch.setattr(
        legacy_core, '_responds',
        lambda result, data=None, msg=None: {'result': result, 'data': data, 'msg': msg},
    )
    monkeypatch.setattr(legacy_core, 'get_quality_string', lambda quality: '720p')

    created = []

    def make_item(show, segment):
        item = BacklogQueueItem(show, segment)
        created.append(item)
        return item

    monkeypatch.setattr(legacy_core, 'BacklogQueueItem', make_item)
    sleeps = []

    def bounded_sleep(_seconds):
        sleeps.append(1)
        if len(sleeps) > 1:
            raise AssertionError('legacy waiter did not observe merged completion')
        target.success = True

    monkeypatch.setattr(legacy_core.time, 'sleep', bounded_sleep)
    command = legacy_core.CMD_EpisodeSearch.__new__(legacy_core.CMD_EpisodeSearch)
    command.indexerid = series.indexerid
    command.s = 1
    command.e = 1

    result = command.run()

    assert result['result'] == legacy_core.RESULT_SUCCESS
    assert len(sleeps) == 1
    assert created[0].success is True
    assert target.success is True


def test_merge_serialization_failure_is_atomic(queue, series, episode_factory, monkeypatch):
    """A rendering error cannot leave runtime and queued JSON out of sync."""
    first = BacklogQueueItem(series, episode_factory(series, 1, [1]))
    incoming = BacklogQueueItem(series, episode_factory(series, 1, [1, 2]))
    queue.add_item(first)
    original_segment = list(first.segment)
    original_json = list(first._to_json['segment'])
    monkeypatch.setattr(
        incoming.segment[1], 'to_json', Mock(side_effect=RuntimeError('render failed')))

    with pytest.raises(RuntimeError, match='render failed'):
        queue.add_item(incoming)

    assert queue.queue == [first]
    assert first.segment == original_segment
    assert first._to_json['segment'] == original_json
    assert getattr(incoming, '_completion_item', None) is None


def test_merge_serializes_final_union_once(queue, series, episode_factory, monkeypatch):
    """A large bridge performs one final serialization, not one per merge."""
    episodes = episode_factory(series, 1, list(range(1, 201)))
    singletons = [BacklogQueueItem(series, [episode]) for episode in episodes]
    bridge = BacklogQueueItem(series, episodes)
    for item in singletons:
        queue.add_item(item)

    serializers = []
    for episode in episodes:
        serializer = Mock(wraps=episode.to_json)
        serializers.append(serializer)
        monkeypatch.setattr(episode, 'to_json', serializer)

    queue.add_item(bridge)

    assert len(queue.queue) == 1
    assert sum(serializer.call_count for serializer in serializers) == 200


def test_identical_failed_retries_with_different_quality_policies_stay_independent(
        queue, series, episode_factory):
    """Quality replacement policy is part of failed-search admission identity."""
    first = FailedQueueItem(series, episode_factory(series, 1, [1]), down_cur_quality=False)
    second = FailedQueueItem(series, episode_factory(series, 1, [1]), down_cur_quality=True)

    assert queue.add_item(first) == 'queued'
    assert queue.add_item(second) == 'queued'
    assert queue.queue == [first, second]


def test_running_item_resubmission_does_not_mutate_pending_overlap(
        queue, series, episode_factory):
    """Resubmitting the actual running object cannot rewrite either segment."""
    running = BacklogQueueItem(series, episode_factory(series, 1, [1, 2]))
    pending = BacklogQueueItem(series, episode_factory(series, 1, [2, 3]))
    queue.add_item(running)
    queue.current_item = queue.queue.pop(0)
    running.inProgress = True
    queue.add_item(pending)

    queue.add_item(running)

    assert [episode.episode for episode in running.segment] == [1, 2]
    assert [episode.episode for episode in pending.segment] == [2, 3]
    assert queue.queue == [pending]


def test_failed_retry_forwards_quality_policy(monkeypatch, series, episode_factory):
    """The failed worker passes its quality policy to provider search."""
    from medusa.search import queue as queue_module

    item = FailedQueueItem(series, episode_factory(series, 1, [1]), down_cur_quality=True)
    monkeypatch.setattr(queue_module.failed_history, 'mark_failed', lambda episode: None)
    monkeypatch.setattr(queue_module.failed_history, 'find_release', lambda episode: (None, None))
    monkeypatch.setattr(queue_module.failed_history, 'revert_episode', lambda episode: None)
    search = Mock(return_value=[])
    monkeypatch.setattr(queue_module, 'search_providers', search)
    monkeypatch.setattr(
        queue_module.ws, 'Message',
        lambda *args, **kwargs: SimpleNamespace(push=lambda: None),
    )

    item.run()

    assert search.call_args.kwargs['down_cur_quality'] is True
