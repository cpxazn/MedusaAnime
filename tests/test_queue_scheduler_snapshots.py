# coding=utf-8
"""Regression coverage for locked queue snapshots and scheduler status counts."""
from __future__ import unicode_literals

import asyncio
import datetime
import importlib.util
import sys
import threading
from types import SimpleNamespace

from medusa import app
from medusa.process_tv import PostProcessQueueItem
from medusa.queues import generic_queue
from medusa.queues.show_queue import ShowQueue
from medusa.schedulers import utils
from medusa.search.queue import PostProcessQueue

import pytest


class BlockingQueueItem(generic_queue.QueueItem):
    """Queue item that stays alive until the test releases it."""

    def __init__(self, name='Blocking Job'):
        generic_queue.QueueItem.__init__(self, name, action_id=7)
        self.started_event = threading.Event()
        self.release_event = threading.Event()

    def run(self):
        generic_queue.QueueItem.run(self)
        self.started_event.set()
        assert self.release_event.wait(5), 'Blocking item was not released'
        self.success = True
        self.finish()


def _make_scheduler(action):
    return SimpleNamespace(
        action=action,
        enable=True,
        silent=True,
        start_time=datetime.time(12),
        cycleTime=datetime.timedelta(minutes=10),
        lastRun=datetime.datetime(2026, 12, 3, 11, 0, 0),
        is_alive=lambda: True,
        timeLeft=lambda: datetime.timedelta(seconds=45),
    )


@pytest.fixture
def scheduler_clock(monkeypatch):
    monkeypatch.setattr(utils.sbdatetime, 'convert_to_setting', lambda value: value)


def test_generic_queue_run_keeps_am_active_while_child_item_alive():
    queue = generic_queue.GenericQueue(max_history=5)
    item = BlockingQueueItem()
    queue.add_item(item)

    queue.run()
    try:
        assert item.started_event.wait(5), 'Queue item did not start'
        assert queue.current_item is item
        assert queue.amActive is True

        snapshot = queue.queue_snapshot()
        assert snapshot['pending'] == 0
        assert snapshot['running'] is True
        assert snapshot['currentJob']['identifier'] == item.identifier
        assert snapshot['currentJob']['name'] == item.name
        assert snapshot['currentJob']['actionId'] == 7
        assert snapshot['currentJob']['inProgress'] is True
        assert snapshot['currentJob']['startTime'] is not None
        assert snapshot['oldestWaitSeconds'] is None
    finally:
        item.release_event.set()
        item.join(5)

    queue.run()
    assert queue.current_item is None
    assert queue.amActive is False
    assert queue.queue_snapshot() == {
        'pending': 0,
        'running': False,
        'currentJob': None,
        'oldestWaitSeconds': None,
    }


def test_generic_queue_snapshot_reports_oldest_pending_wait():
    queue = generic_queue.GenericQueue()
    older = generic_queue.QueueItem('Older')
    newer = generic_queue.QueueItem('Newer')
    older.added = datetime.datetime.utcnow() - datetime.timedelta(seconds=8)
    newer.added = datetime.datetime.utcnow() - datetime.timedelta(seconds=2)
    queue.queue = [newer, older]

    snapshot = queue.queue_snapshot()
    assert snapshot['pending'] == 2
    assert snapshot['running'] is False
    assert snapshot['currentJob'] is None
    assert isinstance(snapshot['oldestWaitSeconds'], float)
    assert 7.0 <= snapshot['oldestWaitSeconds'] < 30.0

    queue.queue = [SimpleNamespace(added=None)]
    assert queue.queue_snapshot()['oldestWaitSeconds'] is None


def test_show_queue_inherits_numeric_queue_length_and_snapshot():
    queue = ShowQueue()
    empty_length = queue.queue_length()
    assert empty_length == 0 and isinstance(empty_length, int)

    queue.add_item(generic_queue.QueueItem('Show Refresh'))
    assert queue.queue_length() == 1
    snapshot = queue.queue_snapshot()
    assert snapshot['pending'] == 1
    assert snapshot['running'] is False
    assert isinstance(snapshot['oldestWaitSeconds'], float)


def test_scheduler_status_waiting_running_and_empty_snapshots(scheduler_clock, monkeypatch):
    show_queue = ShowQueue()
    monkeypatch.setattr(app, 'show_queue_scheduler', _make_scheduler(show_queue))

    empty = utils.scheduler_by_key('showQueue')
    assert empty['queueLength'] == 0
    assert empty['isActive'] is False
    assert empty['queueSnapshot'] == {
        'pending': 0,
        'running': False,
        'currentJob': None,
        'oldestWaitSeconds': None,
    }

    show_queue.add_item(generic_queue.QueueItem('Show Refresh'))
    waiting = utils.scheduler_by_key('showQueue')
    assert waiting['queueLength'] == 1
    assert waiting['isActive'] is False
    assert waiting['queueSnapshot']['pending'] == 1
    assert waiting['queueSnapshot']['running'] is False
    assert waiting['queueSnapshot']['oldestWaitSeconds'] is not None

    running_item = SimpleNamespace(
        identifier='running-id', name='SHOWQUEUE-REFRESH', action_id=1,
        inProgress=True, start_time=datetime.datetime(2026, 12, 3, 12, 0, 0),
        added=None, success=None, is_alive=lambda: True,
    )
    show_queue.queue.clear()
    show_queue.current_item = running_item
    running = utils.scheduler_by_key('showQueue')
    assert running['queueLength'] == 0
    assert running['isActive'] is True
    assert running['queueSnapshot']['running'] is True
    assert running['queueSnapshot']['currentJob']['identifier'] == 'running-id'


def test_scheduler_status_postprocess_queue_snapshots(scheduler_clock, monkeypatch):
    post_queue = PostProcessQueue()
    monkeypatch.setattr(app, 'post_processor_queue_scheduler', _make_scheduler(post_queue))

    empty = utils.scheduler_by_key('postProcessQueue')
    assert empty['queueLength'] == {'postprocess': 0}
    assert empty['queueSnapshot']['pending'] == 0
    assert empty['isActive'] is False

    post_queue.add_item(PostProcessQueueItem(
        path='/stage', resource_name='episode.mkv', process_method='copy', proc_type=''
    ))
    waiting = utils.scheduler_by_key('postProcessQueue')
    assert waiting['queueLength'] == {'postprocess': 1}
    assert waiting['queueSnapshot']['pending'] == 1
    assert waiting['queueSnapshot']['running'] is False
    assert waiting['queueSnapshot']['oldestWaitSeconds'] is not None

    running_item = SimpleNamespace(
        identifier='post-id', name='POSTPROCESSQUEUE-POST-PROCESS', action_id=0,
        inProgress=True, start_time=datetime.datetime(2026, 12, 3, 12, 0, 0),
        added=None, success=None, is_alive=lambda: True,
    )
    post_queue.queue.clear()
    post_queue.current_item = running_item
    running = utils.scheduler_by_key('postProcessQueue')
    assert running['queueLength'] == {'postprocess': 0}
    assert running['isActive'] is True
    assert running['queueSnapshot']['running'] is True
    assert running['queueSnapshot']['currentJob']['identifier'] == 'post-id'


def test_non_queue_scheduler_length_is_unsupported_none(scheduler_clock, monkeypatch):
    action = SimpleNamespace(amActive=False)
    monkeypatch.setattr(app, 'version_check_scheduler', _make_scheduler(action))

    status = utils.scheduler_by_key('versionCheck')
    assert status['queueLength'] is None
    assert 'queueSnapshot' not in status


def _load_mcp_medusa_server(monkeypatch):
    class FakeFastMCP(object):
        def __init__(self, *args, **kwargs):
            pass

        def tool(self, *args, **kwargs):
            def decorator(func):
                return func
            return decorator

    monkeypatch.setitem(sys.modules, 'fastmcp', SimpleNamespace(FastMCP=FakeFastMCP))
    monkeypatch.setitem(
        sys.modules, 'httpx',
        SimpleNamespace(AsyncClient=object, RequestError=Exception)
    )
    spec = importlib.util.spec_from_file_location(
        'mcp_medusa_server_under_test', '/data/code/mcp-medusa/src/mcp_medusa/server.py'
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _scheduler_status_for(monkeypatch, server, show_status, post_status):
    config = {'system': {'schedulers': [show_status, post_status]}}

    async def fake_request(method, path):
        assert (method, path) == ('GET', 'config')
        return config

    monkeypatch.setattr(server, '_request', fake_request)
    return asyncio.run(server.scheduler_status())


def test_mcp_medusa_issue_summary_uses_real_queue_lengths(scheduler_clock, monkeypatch):
    server = _load_mcp_medusa_server(monkeypatch)
    show_queue = ShowQueue()
    post_queue = PostProcessQueue()
    monkeypatch.setattr(app, 'show_queue_scheduler', _make_scheduler(show_queue))
    monkeypatch.setattr(app, 'post_processor_queue_scheduler', _make_scheduler(post_queue))

    # Waiting show queue: numeric pending count triggers the pending-add warning.
    show_queue.add_item(generic_queue.QueueItem('Show Refresh'))
    post_queue.add_item(PostProcessQueueItem(
        path='/stage', resource_name='episode.mkv', process_method='copy', proc_type=''
    ))
    result = _scheduler_status_for(
        monkeypatch, server,
        utils.scheduler_by_key('showQueue'),
        utils.scheduler_by_key('postProcessQueue'),
    )
    assert result['schedulers']['showQueue']['queueLength'] == 1
    assert result['schedulers']['postProcessQueue']['queueLength'] == {'postprocess': 1}
    assert result['issueSummary'] == 'ShowQueue has 1 pending items (may be processing or stuck)'

    # Running show queue with no pending items: active but no pending warning.
    show_queue.queue.clear()
    show_queue.current_item = SimpleNamespace(
        identifier='running-id', name='SHOWQUEUE-REFRESH', action_id=1,
        inProgress=True, start_time=datetime.datetime(2026, 12, 3, 12, 0, 0),
        added=None, success=None, is_alive=lambda: True,
    )
    post_queue.queue.clear()
    post_queue.current_item = SimpleNamespace(
        identifier='post-id', name='POSTPROCESSQUEUE-POST-PROCESS', action_id=0,
        inProgress=True, start_time=datetime.datetime(2026, 12, 3, 12, 0, 0),
        added=None, success=None, is_alive=lambda: True,
    )
    running = _scheduler_status_for(
        monkeypatch, server,
        utils.scheduler_by_key('showQueue'),
        utils.scheduler_by_key('postProcessQueue'),
    )
    assert running['schedulers']['showQueue']['queueLength'] == 0
    assert running['schedulers']['showQueue']['isActive'] is True
    assert running['schedulers']['postProcessQueue']['isActive'] is True
    assert running['issueSummary'] is None

    # Empty queues: zero counts, no issue summary.
    show_queue.current_item = None
    post_queue.current_item = None
    empty = _scheduler_status_for(
        monkeypatch, server,
        utils.scheduler_by_key('showQueue'),
        utils.scheduler_by_key('postProcessQueue'),
    )
    assert empty['schedulers']['showQueue']['queueLength'] == 0
    assert empty['schedulers']['showQueue']['isActive'] is False
    assert empty['schedulers']['postProcessQueue']['queueLength'] == {'postprocess': 0}
    assert empty['issueSummary'] is None
