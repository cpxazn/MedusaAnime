# coding=utf-8
"""Regression coverage for SearchQueue deduplication of Daily/Proper searches."""
from __future__ import unicode_literals

from types import SimpleNamespace

from medusa.search import daily as daily_module
from medusa.search.queue import (
    BacklogQueueItem,
    DailySearchQueueItem,
    ProperSearchQueueItem,
    SearchQueue,
)

from mock.mock import Mock


def _make_daily(ts=1700000000, force=False):
    return DailySearchQueueItem(ts, force=force)


def _make_proper(force=False):
    return ProperSearchQueueItem(
        force=force,
        processed_propers=[],
        ignore_processed_propers=False,
    )


def test_daily_search_skipped_when_already_queued():
    """Do not stack duplicate DailySearchQueueItem entries in SearchQueue."""
    queue = SearchQueue()
    first = _make_daily(1000)
    second = _make_daily(1600)

    queue.add_item(first)
    queue.add_item(second)

    assert queue.queue == [first]
    assert queue.queue_length()['daily'] == 1


def test_daily_search_skipped_when_already_running():
    """Do not enqueue another DailySearchQueueItem while one is current_item."""
    queue = SearchQueue()
    running = _make_daily(1000)
    queue.current_item = running

    queue.add_item(_make_daily(1600))

    assert queue.queue == []
    assert queue.queue_length()['daily'] == 0


def test_daily_search_allowed_after_previous_completes():
    """Allow enqueueing a DailySearchQueueItem once the prior run clears."""
    queue = SearchQueue()
    running = _make_daily(1000)
    queue.current_item = running
    queue.add_item(_make_daily(1600))
    assert queue.queue == []

    queue.current_item = None
    next_item = _make_daily(2200)
    queue.add_item(next_item)

    assert queue.queue == [next_item]
    assert queue.queue_length()['daily'] == 1


def test_proper_search_deduplicated_when_queued_or_running():
    """Do not stack duplicate ProperSearchQueueItem entries in SearchQueue."""
    queue = SearchQueue()
    first = _make_proper()
    queue.add_item(first)
    queue.add_item(_make_proper())
    assert queue.queue == [first]

    queue.queue.clear()
    queue.current_item = first
    queue.add_item(_make_proper())
    assert queue.queue == []

    queue.current_item = None
    second = _make_proper()
    queue.add_item(second)
    assert queue.queue == [second]


def test_daily_proper_and_backlog_do_not_block_each_other():
    """Deduplicating daily/proper searches must not block distinct item types."""
    queue = SearchQueue()
    daily_item = _make_daily(1000)
    proper_item = _make_proper()
    show = Mock(indexerid=12345, name='Test Show')
    segment = [Mock(season=1, episode=1)]
    backlog_item = BacklogQueueItem(show, segment)

    queue.add_item(daily_item)
    queue.add_item(proper_item)
    queue.add_item(backlog_item)

    assert queue.queue == [daily_item, proper_item, backlog_item]
    assert queue.queue_length() == {'backlog': 1, 'daily': 1, 'proper': 1}


def test_daily_searcher_repeated_ticks_never_stack(monkeypatch):
    """Repeated DailySearcher.run() ticks while a daily search is active must not pile up."""
    queue = SearchQueue()
    forced_action = Mock()
    forced_action.is_forced_search_in_progress.return_value = False

    monkeypatch.setattr(
        daily_module.app,
        'search_queue_scheduler',
        SimpleNamespace(action=queue),
    )
    monkeypatch.setattr(
        daily_module.app,
        'forced_search_queue_scheduler',
        SimpleNamespace(action=forced_action),
    )

    searcher = daily_module.DailySearcher()
    searcher.run()
    searcher.run()
    searcher.run()

    assert queue.queue_length()['daily'] == 1

    # Simulate the queued item moving to current_item (actively running)
    queue.current_item = queue.queue.pop(0)
    searcher.run()
    searcher.run()

    assert queue.queue_length()['daily'] == 0
