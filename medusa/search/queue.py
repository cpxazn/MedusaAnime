# coding=utf-8

"""Module with different types of Queue Items for searching and snatching."""

from __future__ import unicode_literals

import datetime
import logging
import operator
import posixpath
import re
import threading
import time
import traceback
from builtins import map
from builtins import str

from medusa import app, common, db, failed_history, helpers, history, ui, ws
from medusa.common import DOWNLOADED, SNATCHED, SNATCHED_BEST, SNATCHED_PROPER, SUBTITLED
from medusa.helper.common import enabled_providers
from medusa.helper.exceptions import (
    AuthException,
    DownloadClientSubmissionConnectionError,
    DownloadClientSubmissionTimeout,
    ex,
)
from medusa.helpers import pretty_file_size
from medusa.logger.adapters.style import BraceAdapter
from medusa.name_parser.parser import InvalidNameException, InvalidShowException, NameParser
from medusa.queues import generic_queue
from medusa.search import BACKLOG_SEARCH, DAILY_SEARCH, FAILED_SEARCH, MANUAL_SEARCH, PROPER_SEARCH, SNATCH_RESULT, SearchType
from medusa.search.core import (
    filter_results,
    pick_result,
    search_for_needed_episodes,
    search_providers,
    snatch_result,
)
from medusa.show.history import History

from six import itervalues, text_type


log = BraceAdapter(logging.getLogger(__name__))
log.logger.addHandler(logging.NullHandler())

SEARCH_HISTORY = []
SEARCH_HISTORY_SIZE = 100

# Maximum time a search queue item waits for a queued snatch to complete.
# A snatch item signals completion when it finishes, is aborted, or is stopped.
SNATCH_COMPLETION_TIMEOUT = 300.0

SNATCH_OUTCOME_SUCCESS = 'success'
SNATCH_OUTCOME_FAILED = 'failed'
SNATCH_OUTCOME_REJECTED = 'rejected'
SNATCH_OUTCOME_TIMEOUT = 'timeout'
SNATCH_OUTCOME_ABORTED = 'aborted'
SNATCH_OUTCOME_CONFLICT = 'conflict'

#: Admission statuses returned by :meth:`SnatchQueue.reserve_item`.
SNATCH_STATUS_QUEUED = 'queued'
SNATCH_STATUS_ALREADY_QUEUED = 'already_queued'
SNATCH_STATUS_ALREADY_RUNNING = 'already_running'
SNATCH_STATUS_CONFLICT = 'conflict'
SNATCH_STATUS_REJECTED = 'rejected'

#: Release fields compared when two snatches cover the same episodes.
SNATCH_RELEASE_FIELDS = ('provider', 'name', 'url')


def _series_identity(show):
    """Return the (indexer, series id) identity a queue item belongs to."""
    if show is None:
        return (None, None)
    series_id = getattr(show, 'series_id', None)
    if series_id is None:
        series_id = getattr(show, 'indexerid', None)
    return (getattr(show, 'indexer', None), series_id)


def _segment_identity(segment):
    """Normalize an episode segment into an order-independent admission key.

    Returns None when a segment cannot be expressed as episode numbers, which
    makes callers fall back to a plain comparison.
    """
    if segment is None:
        return ()
    episodes = list(segment) if isinstance(segment, (list, tuple)) else [segment]
    numbers = []
    for episode in episodes:
        season = getattr(episode, 'season', None)
        number = getattr(episode, 'episode', None)
        if season is None or number is None:
            return None
        numbers.append((season, number))
    return tuple(sorted(set(numbers)))


def _segments_match(segment, other_segment):
    """Compare two segments per (season, episode) numbers, ignoring order."""
    identity = _segment_identity(segment)
    other_identity = _segment_identity(other_segment)
    if identity is not None and other_identity is not None:
        return identity == other_identity
    return segment == other_segment


def _admission_matches(item, show=None, segment=None, action=None, mode=None, down_cur_quality=None):
    """Check whether a queued item carries the same search admission.

    A None argument acts as a wildcard, keeping the historic (show, segment)
    lookups working while new callers pass the full identity.
    """
    if show is not None and (not hasattr(item, 'show')
                             or _series_identity(item.show) != _series_identity(show)):
        return False
    if action is not None and getattr(item, 'action_id', None) != action:
        return False
    if mode is not None and getattr(item, 'manual_search_type', None) != mode:
        return False
    if down_cur_quality is not None and isinstance(item, FailedQueueItem):
        if bool(getattr(item, 'down_cur_quality', False)) != bool(down_cur_quality):
            return False
    if segment is None:
        return True
    if not hasattr(item, 'segment'):
        return False
    return _segments_match(getattr(item, 'segment', None), segment)


def _segment_list(segment):
    """Return a segment as a list without invoking episode equality."""
    return list(segment) if isinstance(segment, (list, tuple)) else [segment]


def _item_is_running(item):
    """Return whether an item has started or is still alive."""
    if getattr(item, 'inProgress', False) or getattr(item, 'started', None):
        return True
    is_alive = getattr(item, 'is_alive', None)
    return bool(is_alive()) if callable(is_alive) else False


def _can_merge_automatic_items(first, second):
    """Only compatible pending automatic searches may share a queue item."""
    if type(first) is not type(second) or not isinstance(first, (BacklogQueueItem, FailedQueueItem)):
        return False
    if _series_identity(first.show) != _series_identity(second.show):
        return False
    if getattr(first, 'action_id', None) != getattr(second, 'action_id', None):
        return False
    # Failed retries can request different quality-replacement behavior. Do
    # not silently broaden that behavior while combining their segments.
    if hasattr(first, 'down_cur_quality') or hasattr(second, 'down_cur_quality'):
        if getattr(first, 'down_cur_quality', False) != getattr(second, 'down_cur_quality', False):
            return False
    return True


def _combined_segments(segments):
    """Return a stable, deduplicated union without mutating any source item."""
    combined = []
    seen = set()
    for segment in segments:
        for episode in _segment_list(segment):
            identity = _segment_identity([episode])
            if not identity:
                return None
            key = identity[0]
            if key not in seen:
                seen.add(key)
                combined.append(episode)
    return combined


def _merge_pending_automatic(queue, item):
    """Merge compatible pending automatic items without partial publication.

    The caller holds ``queue.lock``. Discarded items retain their original
    segment for request-specific admission responses and delegate completion
    to the surviving pending item. No episode JSON is rendered until the full
    union has been computed, so a rendering failure cannot leave a partial
    queue mutation.
    """
    if not isinstance(item, (BacklogQueueItem, FailedQueueItem)):
        return False
    if item is getattr(queue, 'current_item', None):
        return False
    if _item_is_running(item) or getattr(item, '_completion_item', None) is not None:
        return False
    if any(candidate is item for candidate in queue.queue):
        return True

    incoming_identities = _segment_identity(item.segment)
    if not incoming_identities:
        return False

    # Build an identity index for compatible pending items, then walk the
    # connected component containing this request. This finds transitive
    # overlaps without repeatedly rendering queue items.
    identity_map = {}
    for candidate in queue.queue:
        if candidate is getattr(queue, 'current_item', None) or _item_is_running(candidate):
            continue
        if getattr(candidate, '_completion_item', None) is not None:
            continue
        if not _can_merge_automatic_items(candidate, item):
            continue
        identities = _segment_identity(candidate.segment)
        if identities is None:
            continue
        for identity in identities:
            identity_map.setdefault(identity, []).append(candidate)

    selected_ids = set()
    seen_identities = set(incoming_identities)
    pending_identities = list(incoming_identities)
    position = 0
    while position < len(pending_identities):
        identity = pending_identities[position]
        position += 1
        for candidate in identity_map.get(identity, ()):
            if id(candidate) in selected_ids:
                continue
            selected_ids.add(id(candidate))
            for candidate_identity in _segment_identity(candidate.segment) or ():
                if candidate_identity not in seen_identities:
                    seen_identities.add(candidate_identity)
                    pending_identities.append(candidate_identity)

    selected = [candidate for candidate in queue.queue if id(candidate) in selected_ids]
    if not selected:
        return False

    target = selected[0]
    combined = _combined_segments(
        [target.segment, item.segment] + [candidate.segment for candidate in selected[1:]]
    )
    if combined is None:
        return False
    existing_identities = set()
    for candidate in selected:
        for episode in _segment_list(candidate.segment):
            identity = _segment_identity([episode])
            if identity:
                existing_identities.add(identity[0])
    queued = []
    already_queued = []
    for episode in _segment_list(item.segment):
        identity = _segment_identity([episode])
        if identity and identity[0] in existing_identities:
            already_queued.append(episode)
        else:
            queued.append(episode)
    serialized = [episode.to_json() for episode in combined]
    remaining = [
        candidate for candidate in queue.queue
        if candidate is target or id(candidate) not in selected_ids
    ]

    # Publication happens only after every fallible serialization is complete.
    queue.queue[:] = remaining
    for candidate in selected:
        if candidate is not target:
            candidate._completion_item = target
    item._completion_item = target
    item._admission_details = {'queued': queued, 'already_queued': already_queued}
    target.segment = combined
    json_data = getattr(target, '_to_json', None)
    if isinstance(json_data, dict):
        json_data['segment'] = serialized
    return True


def _submit_snatch(snatch_queue_item):
    """Add a snatch item to the snatch queue and verify that it was accepted."""
    scheduler = app.manual_snatch_scheduler
    queue_action = scheduler.action if scheduler else None
    if queue_action is None:
        return False
    accepted = queue_action.add_item(snatch_queue_item)
    if accepted is False:
        return False
    if snatch_queue_item.added is not None or snatch_queue_item.started:
        return True
    if accepted is not None:
        return bool(accepted)
    if getattr(queue_action, 'current_item', None) is snatch_queue_item:
        return True
    action_queue = getattr(queue_action, 'queue', None)
    return action_queue is not None and snatch_queue_item in action_queue


def _wait_for_snatch(snatch_queue_item, timeout=None):
    """Wait for a snatch item to complete and return its explicit outcome."""
    if timeout is None:
        timeout = SNATCH_COMPLETION_TIMEOUT

    deadline = time.monotonic() + max(0.0, timeout)
    while True:
        if snatch_queue_item.completion_event.is_set():
            return SNATCH_OUTCOME_SUCCESS if snatch_queue_item.success is True else SNATCH_OUTCOME_FAILED
        if snatch_queue_item.stop.is_set():
            snatch_queue_item.abort()
            return SNATCH_OUTCOME_ABORTED

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return SNATCH_OUTCOME_TIMEOUT

        snatch_queue_item.completion_event.wait(min(remaining, 0.1))


def _queue_and_wait_for_snatch(snatch_queue_item, timeout=None):
    """Submit a snatch and wait until it completes, is aborted, or times out."""
    result_name = snatch_queue_item.search_result.name if snatch_queue_item.search_result else None
    if not _submit_snatch(snatch_queue_item):
        log.warning('Snatch queue rejected release: {name}', {'name': result_name})
        return SNATCH_OUTCOME_REJECTED

    outcome = _wait_for_snatch(snatch_queue_item, timeout=timeout)
    if outcome == SNATCH_OUTCOME_TIMEOUT:
        log.warning('Timed out waiting for snatch to complete: {name}', {'name': result_name})
    elif outcome == SNATCH_OUTCOME_ABORTED:
        log.warning('Snatch was aborted before completion: {name}', {'name': result_name})
    elif outcome == SNATCH_OUTCOME_FAILED:
        log.warning('Snatch did not succeed: {name}', {'name': result_name})
    return outcome


def _batch_snatch_succeeded(outcomes):
    """Return True when at least one snatch in the batch was confirmed successful."""
    return any(outcome == SNATCH_OUTCOME_SUCCESS for outcome in outcomes)


def _queue_item_is_active(item):
    """Return True while an item is a live thread or has not reported a result."""
    if item is None:
        return False
    is_alive = getattr(item, 'is_alive', None)
    alive = bool(is_alive()) if callable(is_alive) else False
    return bool(alive
                or getattr(item, 'inProgress', False)
                or getattr(item, 'success', None) is None)


def _exact_current_match(queue, item):
    """Match an exact active admission before considering pending merges."""
    current = getattr(queue, 'current_item', None)
    if current is item:
        return True
    if current is None or not _queue_item_is_active(current):
        return False
    return _admission_matches(
        current, item.show, item.segment, item.action_id,
        getattr(item, 'manual_search_type', None),
        getattr(item, 'down_cur_quality', None),
    )


def _exact_admission_item(queue, item):
    """Return the active or pending item with the same admission, if any."""
    current = getattr(queue, 'current_item', None)
    if current is not None and _queue_item_is_active(current) and _admission_matches(
            current, item.show, item.segment, item.action_id,
            getattr(item, 'manual_search_type', None),
            getattr(item, 'down_cur_quality', None)):
        return current
    for candidate in queue.queue:
        if _item_is_running(candidate):
            continue
        if _admission_matches(
                candidate, item.show, item.segment, item.action_id,
                getattr(item, 'manual_search_type', None),
                getattr(item, 'down_cur_quality', None)):
            return candidate
    return None


def _delegate_automatic_completion(item, target):
    """Make an absorbed automatic request observe the surviving job's result."""
    if not isinstance(item, _AutomaticSearchQueueItem) or item is target:
        return
    item._completion_item = target
    item._admission_details = {
        'queued': [],
        'already_queued': _segment_list(item.segment),
    }


def _snatch_release_identity(item):
    """Return the release identity a snatch item submits, for conflict checks."""
    admitted = getattr(item, '_admitted_release', None)
    if admitted is not None:
        return admitted
    result = getattr(item, 'search_result', None)
    if result is None:
        return (None, None, None)
    provider = getattr(result, 'provider', None)
    get_provider_id = getattr(provider, 'get_id', None)
    provider_id = get_provider_id() if callable(get_provider_id) else getattr(provider, 'name', None)
    return (provider_id, getattr(result, 'name', None), getattr(result, 'url', None))


def _reserve_manual_snatch(queue_action, snatch_queue_item):
    """Admit a snatch through reserve_item, falling back to plain add_item."""
    reserve_item = getattr(type(queue_action), 'reserve_item', None)
    if callable(reserve_item):
        return queue_action.reserve_item(snatch_queue_item)

    accepted = queue_action.add_item(snatch_queue_item)
    if accepted is False:
        return SNATCH_STATUS_REJECTED, None, []
    if accepted is not None and accepted is not snatch_queue_item:
        return SNATCH_STATUS_ALREADY_QUEUED, accepted, []
    if snatch_queue_item.added is None and not snatch_queue_item.started:
        return SNATCH_STATUS_REJECTED, None, []
    return SNATCH_STATUS_QUEUED, snatch_queue_item, []


def queue_manual_snatch(snatch_queue_item, timeout=None):
    """Admit or join a manual snatch and wait for its explicit outcome.

    Identical work that is already pending or running is joined instead of
    being submitted a second time, and a conflicting release returns at once.
    Duplicate checking is atomic and the (bounded) wait never holds the lock.

    :param snatch_queue_item: the SnatchQueueItem the caller wants executed.
    :param timeout: maximum seconds to wait for the snatch to complete.

    :return: tuple ``(outcome, queue_item)``; queue_item is the item whose
        completion represents the work, or None when the queue rejected it.
    """
    scheduler = app.manual_snatch_scheduler
    queue_action = scheduler.action if scheduler else None
    result_name = snatch_queue_item.search_result.name if snatch_queue_item.search_result else None

    if queue_action is None:
        log.warning('Snatch queue is unavailable, not submitting: {name}', {'name': result_name})
        return SNATCH_OUTCOME_REJECTED, None

    status, active_item, conflicts = _reserve_manual_snatch(queue_action, snatch_queue_item)

    if status == SNATCH_STATUS_CONFLICT:
        active_result = getattr(active_item, 'search_result', None)
        log.warning(
            'Release {name} conflicts with the snatch already active for these episodes: {active}',
            {'name': result_name, 'active': getattr(active_result, 'name', None)}
        )
        return SNATCH_OUTCOME_CONFLICT, active_item
    if status == SNATCH_STATUS_REJECTED:
        log.warning('Snatch queue rejected release: {name}', {'name': result_name})
        return SNATCH_OUTCOME_REJECTED, None

    waiting_for = snatch_queue_item if status == SNATCH_STATUS_QUEUED else active_item
    if waiting_for is not snatch_queue_item:
        log.info('Joining the snatch already in the queue for release: {name}', {'name': result_name})

    outcome = _wait_for_snatch(waiting_for, timeout=timeout)
    if outcome == SNATCH_OUTCOME_TIMEOUT:
        log.warning('Timed out waiting for snatch to complete: {name}', {'name': result_name})
    elif outcome == SNATCH_OUTCOME_ABORTED:
        log.warning('Snatch was aborted before completion: {name}', {'name': result_name})
    elif outcome == SNATCH_OUTCOME_FAILED:
        log.warning('Snatch did not succeed: {name}', {'name': result_name})
    return outcome, waiting_for


class SearchQueue(generic_queue.GenericQueue):
    """Search queue class."""

    def __init__(self):
        """Initialize the class."""
        generic_queue.GenericQueue.__init__(self)
        self.queue_name = 'SEARCHQUEUE'
        self.force = False

    def is_in_queue(self, show, segment, action=None, mode=None, down_cur_quality=None):
        """Check if a search for this show and segment is already queued.

        :param show: Series the admission belongs to.
        :param segment: Episode or list of episodes to search for.
        :param action: Only match items with this action (e.g. BACKLOG_SEARCH).
        :param mode: Only match manual searches with this mode ('episode'/'season').
        :param down_cur_quality: Only match failed retries with this quality policy.
        """
        with self.lock:
            return any(
                isinstance(cur_item, (BacklogQueueItem, FailedQueueItem,
                                      SnatchQueueItem, ManualSearchQueueItem))
                and _admission_matches(cur_item, show, segment, action, mode, down_cur_quality)
                for cur_item in self.queue
            )

    def pause_backlog(self):
        """Pause the backlog."""
        self.min_priority = generic_queue.QueuePriorities.HIGH

    def unpause_backlog(self):
        """Unpause the backlog."""
        self.min_priority = 0

    def is_backlog_paused(self):
        """Check if backlog is paused."""
        # backlog priorities are NORMAL, this should be done properly somewhere
        return self.min_priority >= generic_queue.QueuePriorities.NORMAL

    def is_backlog_in_progress(self):
        """Check is backlog is in progress."""
        with self.lock:
            for cur_item in self.queue + [self.current_item]:
                if isinstance(cur_item, BacklogQueueItem):
                    return True
            return False

    def is_dailysearch_in_progress(self):
        """Check if daily search is in progress."""
        with self.lock:
            for cur_item in self.queue + [self.current_item]:
                if isinstance(cur_item, DailySearchQueueItem):
                    return True
            return False

    def is_proper_search_in_progress(self):
        """Check if proper search is in progress."""
        with self.lock:
            for cur_item in self.queue + [self.current_item]:
                if isinstance(cur_item, ProperSearchQueueItem):
                    return True
            return False

    def queue_length(self):
        """Get queue lenght."""
        with self.lock:
            length = {'backlog': 0, 'daily': 0, 'proper': 0}
            for cur_item in self.queue:
                if isinstance(cur_item, DailySearchQueueItem):
                    length['daily'] += 1
                elif isinstance(cur_item, BacklogQueueItem):
                    length['backlog'] += 1
                elif isinstance(cur_item, ProperSearchQueueItem):
                    length['proper'] += 1
            return length

    def add_item(self, item):
        """Add item to queue."""
        with self.lock:
            if item is self.current_item:
                log.debug('Item is already the current queue item, skipping')
                return
            if _item_is_running(item):
                log.debug('Item is already running, skipping')
                return
            if isinstance(item, DailySearchQueueItem):
                if not self.is_dailysearch_in_progress():
                    generic_queue.GenericQueue.add_item(self, item)
                else:
                    log.debug('Daily search already in the queue or in progress, skipping')
            elif isinstance(item, ProperSearchQueueItem):
                if not self.is_proper_search_in_progress():
                    generic_queue.GenericQueue.add_item(self, item)
                else:
                    log.debug('Proper search already in the queue or in progress, skipping')
            elif isinstance(item, (BacklogQueueItem, FailedQueueItem)):
                if getattr(item, '_completion_item', None) is not None:
                    log.debug('Automatic search was already absorbed into a queued item')
                else:
                    admission_item = _exact_admission_item(self, item)
                    if admission_item is not None:
                        _delegate_automatic_completion(item, admission_item)
                        log.debug('Automatic search already queued or running, skipping')
                    elif not _merge_pending_automatic(self, item):
                        generic_queue.GenericQueue.add_item(self, item)
                    else:
                        log.debug('Pending automatic search merged, skipping')
            elif isinstance(item, (SnatchQueueItem, ManualSearchQueueItem)) \
                    and not _exact_current_match(self, item) \
                    and not self.is_in_queue(item.show, item.segment, item.action_id,
                                             getattr(item, 'manual_search_type', None)):
                generic_queue.GenericQueue.add_item(self, item)
            else:
                log.debug('Item already in the queue, skipping')

    def force_daily(self):
        """Force daily searched."""
        if not self.is_dailysearch_in_progress and not self.current_item.amActive:
            self.force = True
            return True
        return False


class ForcedSearchQueue(generic_queue.GenericQueue):
    """Search Queue used for Manual, (forced) Backlog and Failed Search."""

    def __init__(self):
        """Initialize ForcedSearch Queue."""
        generic_queue.GenericQueue.__init__(self)
        self.queue_name = 'FORCEDSEARCHQUEUE'

    def _active_searches_locked(self):
        """Include work that has left pending but has not finished execution."""
        yield from self.queue
        if _queue_item_is_active(self.current_item):
            yield self.current_item

    def is_in_queue(self, show, segment, action=None, mode=None, down_cur_quality=None):
        """Verify if the show and segment (episode or number of episodes) are scheduled.

        :param show: Series the admission belongs to.
        :param segment: Episode or list of episodes to search for.
        :param action: Only match items with this action (e.g. FAILED_SEARCH).
        :param mode: Only match manual searches with this mode ('episode'/'season').
        :param down_cur_quality: Only match failed retries with this quality policy.
        """
        with self.lock:
            return any(_admission_matches(cur_item, show, segment, action, mode, down_cur_quality)
                       for cur_item in self._active_searches_locked())

    def is_ep_in_queue(self, segment, show=None, action=None, mode=None, down_cur_quality=None):
        """Verify if the show and segment (episode or number of episodes) are scheduled.

        Without a show this matches the segment on any series, as before.
        """
        with self.lock:
            return any(_admission_matches(cur_item, show, segment, action, mode, down_cur_quality)
                       for cur_item in self._active_searches_locked())

    def is_show_in_queue(self, show):
        """Verify if the show is queued in this queue as a BacklogQueueItem, ManualSearchQueueItem or FailedQueueItem."""
        with self.lock:
            for cur_item in self.queue:
                if isinstance(cur_item, (BacklogQueueItem, FailedQueueItem, ManualSearchQueueItem)) and cur_item.show.indexerid == show:
                    return True
            return False

    def get_all_ep_from_queue(self, series_obj):
        """
        Get QueueItems from the queue if the queue item is scheduled to search for the passed Show.

        @param series_obj: Series object.

        @return: A list of BacklogQueueItem, FailedQueueItem or FailedQueueItem items
        """
        ep_obj_list = []
        with self.lock:
            for cur_item in self.queue:
                if isinstance(cur_item, (BacklogQueueItem, FailedQueueItem, ManualSearchQueueItem)):
                    if series_obj and cur_item.show.identifier != series_obj.identifier:
                        continue
                    ep_obj_list.append(cur_item)
        return ep_obj_list

    def is_backlog_paused(self):
        """
        Verify if the ForcedSearchQueue's min_priority has been changed.

        This indicates that the queue has been paused.
        # backlog priorities are NORMAL, this should be done properly somewhere
        """
        return self.min_priority >= generic_queue.QueuePriorities.NORMAL

    def is_forced_search_in_progress(self):
        """Test of a forced search is currently running (can be backlog, manual or failed search).

        It doesn't check what's in queue.
        """
        with self.lock:
            if isinstance(self.current_item, (BacklogQueueItem, ManualSearchQueueItem, FailedQueueItem)):
                return True
            return False

    def queue_length(self):
        """Get queue length."""
        with self.lock:
            length = {'backlog_search': 0, 'manual_search': 0, 'failed': 0}
            for cur_item in self.queue:
                if isinstance(cur_item, FailedQueueItem):
                    length['failed'] += 1
                elif isinstance(cur_item, ManualSearchQueueItem):
                    length['manual_search'] += 1
                elif isinstance(cur_item, BacklogQueueItem):
                    length['backlog_search'] += 1
            return length

    def add_item(self, item):
        """Add a search item and return its atomic admission outcome.

        Pending automatic backlog/failed items with overlapping episodes are
        merged without touching active work. Manual searches with overlapping
        but non-identical segments remain independent; identical admissions
        retain the existing deduplication contract.
        """
        with self.lock:
            if item is self.current_item:
                log.debug('Item is already the current queue item, skipping')
                return 'already_queued'
            if _item_is_running(item):
                log.debug('Item is already running, skipping')
                return 'already_queued'
            if not isinstance(item, (ManualSearchQueueItem, FailedQueueItem, BacklogQueueItem)):
                log.debug('Unsupported item in forced search queue, skipping')
                return 'rejected'
            if getattr(item, '_completion_item', None) is not None:
                log.debug('Item was already absorbed into another queue item')
                return 'already_queued'
            admission_item = _exact_admission_item(self, item)
            if admission_item is not None:
                _delegate_automatic_completion(item, admission_item)
                log.debug('Item already in the queue or running, skipping')
                return 'already_queued'
            if _merge_pending_automatic(self, item):
                log.debug('Pending automatic search merged into an existing item')
                return 'already_queued'
            generic_queue.GenericQueue.add_item(self, item)
            return 'queued'


class SnatchQueue(generic_queue.GenericQueue):
    """Queue for queuing SnatchQueueItem objects (snatch jobs)."""

    def __init__(self):
        """Initialize the SnatchQueue object."""
        generic_queue.GenericQueue.__init__(self)
        self.queue_name = 'SNATCHQUEUE'

    def is_in_queue(self, show, segment):
        """
        Check if the passed show and segment (episode of list of episodes) is in queue.

        @param show: show object
        @param segment: list of episode objects

        @return: True or False
        """
        with self.lock:
            for cur_item in self.queue:
                if _series_identity(cur_item.show) == _series_identity(show) and \
                        _segments_match(cur_item.segment, segment):
                    return True
            return False

    def is_ep_in_queue(self, segment):
        """
        Check if the passed segment (episode of list of episodes) is in the queue.

        @param segment: list of episode objects

        @return: True or False
        """
        with self.lock:
            for cur_item in self.queue:
                if _segments_match(cur_item.segment, segment):
                    return True
            return False

    def queue_length(self):
        """
        Get the length of the current queue.

        @return: length of queue
        """
        with self.lock:
            return {'manual_snatch': len(self.queue)}

    def _active_items_locked(self):
        """Return pending and still-running snatch items while the lock is held."""
        active = [(queue_item, 'pending') for queue_item in self.queue]
        seen = set(id(queue_item) for queue_item, _state in active)
        current = self.current_item
        if current is not None and id(current) not in seen and _queue_item_is_active(current):
            active.append((current, 'running'))
        return active

    def reserve_item(self, item):
        """Atomically admit a snatch, join identical work, or report a conflict.

        Work that already covers the same episodes counts whether it is still
        pending or already moved to the running item, so an in-flight snatch
        cannot be submitted twice. Finished work releases its episodes.

        @param item: SnatchQueueItem to admit
        @return: tuple ``(status, item, conflicts)`` where status is one of
            ``queued``, ``already_queued``, ``already_running`` or ``conflict``.
        """
        requested_release = _snatch_release_identity(item)
        requested_segment = _segment_identity(item.segment)
        with self.lock:
            for active_item, state in self._active_items_locked():
                if _series_identity(item.show) != _series_identity(active_item.show):
                    continue
                active_segment = _segment_identity(active_item.segment)
                if requested_segment is None or active_segment is None:
                    if item.segment != active_item.segment:
                        continue
                elif requested_segment != active_segment:
                    if set(requested_segment).isdisjoint(active_segment):
                        continue
                    return SNATCH_STATUS_CONFLICT, active_item, ['segment']
                active_release = _snatch_release_identity(active_item)
                if active_release == requested_release:
                    return (
                        SNATCH_STATUS_ALREADY_RUNNING if state == 'running' else SNATCH_STATUS_ALREADY_QUEUED,
                        active_item,
                        [],
                    )
                conflicts = [
                    field
                    for field, active_value, requested_value in zip(
                        SNATCH_RELEASE_FIELDS, active_release, requested_release)
                    if active_value != requested_value
                ]
                return SNATCH_STATUS_CONFLICT, active_item, conflicts

            # Providers may rewrite the URL during submission. Join by the original pick.
            item._admitted_release = requested_release
            generic_queue.GenericQueue.add_item(self, item)
            return SNATCH_STATUS_QUEUED, item, []

    def add_item(self, item):
        """
        Add a SnatchQueueItem queue item.

        @param item: SnatchQueueItem gueue object
        @return: True when admitted, False when an active job already covers it
        """
        status, active_item, conflicts = self.reserve_item(item)
        if status == SNATCH_STATUS_QUEUED:
            return True
        if conflicts:
            log.debug(
                'Not adding item, release {release} conflicts with the active snatch {active}',
                {
                    'release': _snatch_release_identity(item)[1],
                    'active': _snatch_release_identity(active_item)[1],
                }
            )
        else:
            log.debug("Not adding item, it's already in the queue")
        return False


class DailySearchQueueItem(generic_queue.QueueItem):
    """Daily search queue item class."""

    def __init__(self, scheduler_start_time, force):
        """Initialize the class."""
        generic_queue.QueueItem.__init__(self, u'Daily Search', DAILY_SEARCH)

        self.success = None
        self.started = None
        self.scheduler_start_time = scheduler_start_time
        self.force = force

        self.to_json.update({
            'success': self.success,
            'force': self.force
        })

    def run(self):
        """Run daily search thread."""
        generic_queue.QueueItem.run(self)
        self.started = True

        try:
            log.info('Beginning daily search for new episodes')

            # Push an update to any open Web UIs through the WebSocket
            ws.Message('QueueItemUpdate', self.to_json).push()

            found_results = search_for_needed_episodes(self.scheduler_start_time, force=self.force)

            if not found_results:
                log.info('No needed episodes found')
            else:
                snatch_outcomes = []
                for result in found_results:
                    # just use the first result for now
                    if result.seeders not in (-1, None) and result.leechers not in (-1, None):
                        log.info(
                            'Downloading {name} with {seeders} seeders and {leechers} leechers'
                            ' and size {size} from {provider}', {
                                'name': result.name,
                                'seeders': result.seeders,
                                'leechers': result.leechers,
                                'size': pretty_file_size(result.size),
                                'provider': result.provider.name,
                            }
                        )
                    else:
                        log.info(
                            'Downloading {name} with size: {size} from {provider}', {
                                'name': result.name,
                                'size': pretty_file_size(result.size),
                                'provider': result.provider.name,
                            }
                        )

                    # Set the search_type for the result.
                    result.search_type = SearchType.DAILY_SEARCH

                    # Create the queue item
                    snatch_queue_item = SnatchQueueItem(result.series, result.episodes, result)

                    # Add the queue item to the queue and wait for its completion.
                    # A batch succeeds when at least one snatch is confirmed successful.
                    snatch_outcomes.append(_queue_and_wait_for_snatch(snatch_queue_item))

                    # give the CPU a break
                    time.sleep(common.cpu_presets[app.CPU_PRESET])

                self.success = _batch_snatch_succeeded(snatch_outcomes)

        except Exception as error:
            self.success = False
            log.exception('DailySearchQueueItem Exception, error: {error!r}', {'error': error})

        if self.success is None:
            self.success = False

        # Push an update to any open Web UIs through the WebSocket
        ws.Message('QueueItemUpdate', self.to_json).push()

        self.finish()


class ManualSearchQueueItem(generic_queue.QueueItem):
    """Manual search queue item class."""

    def __init__(self, show, segment, manual_search_type='episode'):
        """
        Initialize class of a QueueItem used to queue forced and manual searches.

        :param show: A show object
        :param segment: A list of episode objects.
        :param manual_search_type: Used to switch between episode and season search. Options are 'episode' or 'season'.
        :return: The run() method searches and snatches the episode(s) if possible or it only searches and saves results to cache tables.
        """
        generic_queue.QueueItem.__init__(self, u'Manual Search', MANUAL_SEARCH)
        self.priority = generic_queue.QueuePriorities.HIGH
        self.name = '{search_type}-{indexerid}'.format(
            search_type='MANUAL',
            indexerid=show.indexerid
        )

        self.success = None
        self.started = None
        self.results = None

        self.show = show
        self.segment = segment
        self.manual_search_type = manual_search_type

        self.to_json.update({
            'show': self.show.to_json(),
            'segment': [ep.to_json() for ep in self.segment],
            'success': self.success,
            'manualSearchType': self.manual_search_type
        })

    def run(self):
        """Run manual search thread."""
        generic_queue.QueueItem.run(self)
        self.started = True

        try:
            log.info(
                'Beginning {search_type} {season_pack}search for: {ep}', {
                    'search_type': 'manual',
                    'season_pack': ('', 'season pack ')[bool(self.manual_search_type == 'season')],
                    'ep': self.segment[0].pretty_name()
                }
            )

            # Push an update to any open Web UIs through the WebSocket
            ws.Message('QueueItemUpdate', self.to_json).push()

            search_result = search_providers(self.show, self.segment, forced_search=True, down_cur_quality=True,
                                             manual_search=True, manual_search_type=self.manual_search_type)

            if search_result:
                self.results = search_result
                self.success = True

                if self.manual_search_type == 'season':
                    ui.notifications.message('We have found season packs for {show_name}'
                                             .format(show_name=self.show.name),
                                             'These should become visible in the manual select page.')
                else:
                    ui.notifications.message('We have found results for {ep}'
                                             .format(ep=self.segment[0].pretty_name()),
                                             'These should become visible in the manual select page.')

            else:
                ui.notifications.message('No results were found')
                log.info(
                    'Unable to find {search_type} {season_pack}results for: {ep}', {
                        'search_type': 'manual',
                        'season_pack': ('', 'season pack ')[bool(self.manual_search_type == 'season')],
                        'ep': self.segment[0].pretty_name()
                    }
                )

        # TODO: Remove catch all exception.
        except Exception:
            self.success = False
            log.debug(traceback.format_exc())

        if self.success is None:
            self.success = False

        self.completed_at = time.time()

        # Keep a list with the 100 last executed searches
        fifo(SEARCH_HISTORY, self, SEARCH_HISTORY_SIZE)

        # Push an update to any open Web UIs through the WebSocket
        msg = ws.Message('QueueItemUpdate', self.to_json)
        msg.push()

        self.finish()


class SnatchQueueItem(generic_queue.QueueItem):
    """
    A queue item that can be used to queue the snatch of a search result.

    @param show: A show object
    @param segment: A list of episode objects
    @param provider: The provider id. For example nyaatorrent and not NyaaTorrent. Or usernet_crawler and not Usenet-Crawler
    @param cached_result: An sql result of the searched result retrieved from the provider cache table.

    @return: The run() methods snatches the episode(s) if possible.
    """

    def __init__(self, show, segment, search_result):
        """Initialize the class."""
        generic_queue.QueueItem.__init__(self, u'Snatch Result', SNATCH_RESULT)
        self.priority = generic_queue.QueuePriorities.HIGH
        self.name = 'SNATCH-{indexer_id}'.format(indexer_id=search_result.series.indexerid)
        self.success = None
        self.started = None
        self.segment = segment
        self.show = show
        self.results = None
        self.search_result = search_result
        self.completion_event = threading.Event()

        self.to_json.update({
            'show': self.show.to_json(),
            'segment': [ep.to_json() for ep in self.segment],
            'success': self.success,
            'searchResult': self.search_result.to_json()
        })

    def abort(self):
        """Signal completion for a snatch that was aborted before finishing."""
        if self.success is None:
            self.success = False
        self.completion_event.set()

    def finish(self):
        """Mark the snatch job finished and wake any waiting search item."""
        self.completion_event.set()
        generic_queue.QueueItem.finish(self)

    def run(self):
        """Run manual snatch job."""
        generic_queue.QueueItem.run(self)
        self.started = True

        result = self.search_result

        try:
            log.info('Beginning to snatch release: {name}',
                     {'name': result.name})

            # Push an update to any open Web UIs through the WebSocket
            msg = ws.Message('QueueItemUpdate', self.to_json)
            msg.push()

            if result:
                if result.seeders not in (-1, None) and result.leechers not in (-1, None):
                    log.info(
                        'Downloading {name} with {seeders} seeders and {leechers} leechers'
                        ' and size {size} from {provider}, through a {search_type} search', {
                            'name': result.name,
                            'seeders': result.seeders,
                            'leechers': result.leechers,
                            'size': pretty_file_size(result.size),
                            'provider': result.provider.name,
                            'search_type': result.search_type
                        }
                    )
                else:
                    log.info(
                        'Downloading {name} with size: {size} from {provider}, through a {search_type} search', {
                            'name': result.name,
                            'size': pretty_file_size(result.size),
                            'provider': result.provider.name,
                            'search_type': result.search_type
                        }
                    )
                self.success = snatch_result(result)
            else:
                log.info('Unable to snatch release: {name}',
                         {'name': result.name})

            # give the CPU a break
            time.sleep(common.cpu_presets[app.CPU_PRESET])

        except DownloadClientSubmissionTimeout as error:
            self.success = False
            log.warning('Unable to confirm snatch for {name}: {error}', {'name': result.name, 'error': error})
            ui.notifications.message('Download submission timed out', str(error))

        except DownloadClientSubmissionConnectionError as error:
            self.success = False
            log.warning('Unable to confirm snatch for {name}: {error}',
                        {'name': result.name, 'error': error}, exc_info=False)
            ui.notifications.message('Download client connection failed', str(error))

        except Exception:
            self.success = False
            log.exception('Snatch failed! For result: {name}', {'name': result.name})
            ui.notifications.message('Error while snatching selected result',
                                     'Unable to snatch the result for <i>{name}</i>'.format(name=result.name))

        finally:
            if self.success is None:
                self.success = False

            try:
                # Push an update to any open Web UIs through the WebSocket
                msg = ws.Message('QueueItemUpdate', self.to_json)
                msg.push()
            finally:
                # Always wake waiters, including on early abort or unexpected exceptions.
                self.completion_event.set()
                self.finish()


class _AutomaticSearchQueueItem(generic_queue.QueueItem):
    """Automatic search item with completion delegation for merged waiters."""

    def __init__(self, *args, **kwargs):
        self._completion_item = None
        generic_queue.QueueItem.__init__(self, *args, **kwargs)

    @property
    def success(self):
        """Observe the surviving job when this request was absorbed."""
        target = getattr(self, '_completion_item', None)
        if target is not None and target is not self:
            return target.success
        return self._success

    @success.setter
    def success(self, value):
        self._success = value


class BacklogQueueItem(_AutomaticSearchQueueItem):
    """Backlog queue item class."""

    def __init__(self, show, segment):
        """Initialize the class."""
        _AutomaticSearchQueueItem.__init__(self, u'Backlog', BACKLOG_SEARCH)
        self.priority = generic_queue.QueuePriorities.LOW
        self.name = 'BACKLOG-{indexer_id}'.format(indexer_id=show.indexerid)

        self.started = None

        self.show = show
        self.segment = segment

        self.to_json.update({
            'show': self.show.to_json(),
            'segment': [ep.to_json() for ep in self.segment],
        })

    def run(self):
        """Run backlog search thread."""
        generic_queue.QueueItem.run(self)
        self.started = True

        if not self.show.paused:
            try:
                log.info('Beginning backlog search for: {name}',
                         {'name': self.show.name})

                # Push an update to any open Web UIs through the WebSocket
                ws.Message('QueueItemUpdate', self.to_json).push()

                search_result = search_providers(self.show, self.segment)

                if search_result:
                    snatch_outcomes = []
                    for result in search_result:
                        # just use the first result for now
                        if result.seeders not in (-1, None) and result.leechers not in (-1, None):
                            log.info(
                                'Downloading {name} with {seeders} seeders and {leechers} leechers '
                                'and size {size} from {provider}', {
                                    'name': result.name,
                                    'seeders': result.seeders,
                                    'leechers': result.leechers,
                                    'size': pretty_file_size(result.size),
                                    'provider': result.provider.name,
                                }
                            )
                        else:
                            log.info(
                                'Downloading {name} with size: {size} from {provider}', {
                                    'name': result.name,
                                    'size': pretty_file_size(result.size),
                                    'provider': result.provider.name,
                                }
                            )

                        # Set the search_type for the result.
                        result.search_type = SearchType.BACKLOG_SEARCH

                        # Create the queue item
                        snatch_queue_item = SnatchQueueItem(result.series, result.episodes, result)

                        # Add the queue item to the queue and wait for its completion.
                        # A batch succeeds when at least one snatch is confirmed successful.
                        snatch_outcomes.append(_queue_and_wait_for_snatch(snatch_queue_item))

                        # give the CPU a break
                        time.sleep(common.cpu_presets[app.CPU_PRESET])

                    self.success = _batch_snatch_succeeded(snatch_outcomes)
                else:
                    log.info('No needed episodes found during backlog search for: {name}',
                             {'name': self.show.name})

            # TODO: Remove the catch all exception.
            except Exception:
                self.success = False
                log.debug(traceback.format_exc())

        # Keep a list with the 100 last executed searches
        fifo(SEARCH_HISTORY, self, SEARCH_HISTORY_SIZE)

        if self.success is None:
            self.success = False

        # Push an update to any open Web UIs through the WebSocket
        ws.Message('QueueItemUpdate', self.to_json).push()

        self.finish()


class FailedQueueItem(_AutomaticSearchQueueItem):
    """Failed queue item class."""

    def __init__(self, show, segment, down_cur_quality=False):
        """Initialize the class."""
        _AutomaticSearchQueueItem.__init__(self, u'Retry', FAILED_SEARCH)
        self.priority = generic_queue.QueuePriorities.HIGH
        self.name = 'RETRY-{indexer_id}'.format(indexer_id=show.indexerid)

        self.success = None
        self.started = None

        self.show = show
        self.segment = segment
        self.down_cur_quality = down_cur_quality

        self.to_json.update({
            'show': self.show.to_json(),
            'segment': [ep.to_json() for ep in self.segment],
            'success': self.success,
            'downloadCurrentQuality': self.down_cur_quality
        })

    def run(self):
        """Run failed thread."""
        generic_queue.QueueItem.run(self)
        self.started = True

        # Push an update to any open Web UIs through the WebSocket
        ws.Message('QueueItemUpdate', self.to_json).push()

        try:
            for ep_obj in self.segment:

                log.info('Marking episode as failed: {ep}', {'ep': ep_obj.pretty_name()})

                failed_history.mark_failed(ep_obj)

                (release, provider) = failed_history.find_release(ep_obj)
                if release:
                    failed_history.log_failed(release)
                    history.log_failed(ep_obj, release, provider)

                failed_history.revert_episode(ep_obj)
                log.info('Beginning failed download search for: {ep}',
                         {'ep': ep_obj.pretty_name()})

            # If it is wanted, self.down_cur_quality doesnt matter
            # if it isn't wanted, we need to make sure to not overwrite the existing ep that we reverted to!
            search_result = search_providers(
                self.show, self.segment, forced_search=True,
                down_cur_quality=self.down_cur_quality,
            )

            if search_result:
                snatch_outcomes = []
                for result in search_result:
                    # just use the first result for now
                    if result.seeders not in (-1, None) and result.leechers not in (-1, None):
                        log.info(
                            'Downloading {name} with {seeders} seeders and {leechers} leechers '
                            'and size {size} from {provider}', {
                                'name': result.name,
                                'seeders': result.seeders,
                                'leechers': result.leechers,
                                'size': pretty_file_size(result.size),
                                'provider': result.provider.name,
                            }
                        )
                    else:
                        log.info(
                            'Downloading {name} with size: {size} from {provider}', {
                                'name': result.name,
                                'size': pretty_file_size(result.size),
                                'provider': result.provider.name,
                            }
                        )

                    # Set the search_type for the result.
                    result.search_type = SearchType.FAILED_SEARCH

                    # Create the queue item
                    snatch_queue_item = SnatchQueueItem(result.series, result.episodes, result)

                    # Add the queue item to the queue and wait for its completion.
                    # A batch succeeds when at least one snatch is confirmed successful.
                    snatch_outcomes.append(_queue_and_wait_for_snatch(snatch_queue_item))

                    # give the CPU a break
                    time.sleep(common.cpu_presets[app.CPU_PRESET])

                self.success = _batch_snatch_succeeded(snatch_outcomes)
            else:
                log.info('No needed episodes found during failed search for: {name}',
                         {'name': self.show.name})

        # TODO: Replace the catch all exception with a more specific one.
        except Exception:
            self.success = False
            log.info(traceback.format_exc())

        # Keep a list with the 100 last executed searches
        fifo(SEARCH_HISTORY, self, SEARCH_HISTORY_SIZE)

        if self.success is None:
            self.success = False

        # Push an update to any open Web UIs through the WebSocket
        ws.Message('QueueItemUpdate', self.to_json).push()

        self.finish()


class ProperSearchQueueItem(generic_queue.QueueItem):
    """Proper search queue item class."""

    def __init__(self, force, processed_propers, ignore_processed_propers):
        """Initialize the class."""
        generic_queue.QueueItem.__init__(self, u'Proper Search', PROPER_SEARCH)

        self.success = None
        self.started = None
        self.force = force
        self.processed_propers = processed_propers
        self.ignore_processed_propers = ignore_processed_propers

        self.to_json.update({
            'success': self.success,
            'force': self.force
        })

    def run(self):
        """Run proper search thread."""
        generic_queue.QueueItem.run(self)
        self.started = True

        try:
            log.info('Beginning proper search for new episodes')

            # Push an update to any open Web UIs through the WebSocket
            ws.Message('QueueItemUpdate', self.to_json).push()

            # If force we should ignore existing processed propers
            self.ignore_processed_propers = False
            if self.force:
                self.ignore_processed_propers = True
                log.debug("Ignoring already processed propers as it's a forced search")

            log.info('Using proper search days: {search_days}', {'search_days': app.PROPERS_SEARCH_DAYS})

            propers = self._get_proper_results()

            if propers:
                self._download_propers(propers)

            self._set_last_proper_search(datetime.datetime.today().toordinal())

            run_at = ''
            if app.proper_finder_scheduler.start_time is None:
                run_in = app.proper_finder_scheduler.lastRun + \
                    app.proper_finder_scheduler.cycleTime - datetime.datetime.now()
                hours, remainder = divmod(run_in.seconds, 3600)
                minutes, seconds = divmod(remainder, 60)
                run_at = ', next check in approx. {0}'.format(
                    '{0}h, {1}m'.format(hours, minutes) if 0 < hours else '{0}m, {1}s'.format(minutes, seconds))

            log.info('Completed the search for new propers{run_at}', {'run_at': run_at})

            # Push an update to any open Web UIs through the WebSocket
            ws.Message('QueueItemUpdate', self.to_json).push()

        # TODO: Remove the catch all exception.
        except Exception:
            self.success = False
            log.debug(traceback.format_exc())

    def _get_proper_results(self):  # pylint: disable=too-many-locals, too-many-branches, too-many-statements
        """Retrieve a list of recently aired episodes, and search for these episodes in the different providers."""
        if app.FREEZE_DOWNLOADED:
            return []
        propers = {}

        # For each provider get the list of propers
        original_thread_name = threading.currentThread().name
        providers = enabled_providers('backlog')

        search_date = datetime.datetime.today() - datetime.timedelta(days=app.PROPERS_SEARCH_DAYS)
        main_db_con = db.DBConnection()
        if not app.POSTPONE_IF_NO_SUBS:
            # Get the recently aired (last 2 days) shows from DB
            recently_aired = main_db_con.select(
                'SELECT indexer, showid, season, episode, status, airdate'
                ' FROM tv_episodes'
                ' WHERE airdate >= ?'
                ' AND status = ?',
                [search_date.toordinal(), DOWNLOADED]
            )
        else:
            # Get recently subtitled episodes (last 2 days) from DB
            # Episode status becomes downloaded only after found subtitles
            last_subtitled = search_date.strftime(History.date_format)
            recently_aired = main_db_con.select('SELECT indexer_id AS indexer, showid, season, episode FROM history '
                                                'WHERE date >= ? AND action = ?', [last_subtitled, SUBTITLED])

        if not recently_aired:
            log.info('No recently aired new episodes, nothing to search for')
            return []

        # Loop through the providers, and search for releases
        for cur_provider in providers:
            threading.currentThread().name = '{thread} :: [{provider}]'.format(thread=original_thread_name,
                                                                               provider=cur_provider.name)

            log.info('Searching for any new PROPER releases from {provider}', {'provider': cur_provider.name})

            try:
                cur_propers = cur_provider.find_propers(recently_aired)
            except AuthException as e:
                log.debug('Authentication error: {error}', {'error': ex(e)})
                continue

            # if they haven't been added by a different provider than add the proper to the list
            for proper in cur_propers:
                name = self._sanitize_name(proper.name)
                if name not in propers:
                    log.debug('Found new possible proper result: {name}', {'name': proper.name})
                    propers[name] = proper

        threading.currentThread().name = original_thread_name

        # Take the list of unique propers and get it sorted by
        sorted_propers = sorted(list(itervalues(propers)), key=operator.attrgetter('date'), reverse=True)
        final_propers = []

        # Keep only items from last PROPER_SEARCH_DAYS setting in processed propers:
        latest_proper = datetime.datetime.now() - datetime.timedelta(days=app.PROPERS_SEARCH_DAYS)
        self.processed_propers = [p for p in self.processed_propers if p.get('date') >= latest_proper]

        # Get proper names from processed propers
        processed_propers_names = [proper.get('name') for proper in self.processed_propers if proper.get('name')]

        for cur_proper in sorted_propers:

            if not self.ignore_processed_propers and cur_proper.name in processed_propers_names:
                log.debug(u'Proper already processed. Skipping: {proper_name}', {'proper_name': cur_proper.name})
                continue

            try:
                cur_proper.parse_result = NameParser().parse(cur_proper.name)
            except (InvalidNameException, InvalidShowException) as error:
                log.debug('{error}', {'error': error})
                continue

            if not cur_proper.parse_result.proper_tags:
                log.info('Skipping non-proper: {name}', {'name': cur_proper.name})
                continue

            if not cur_proper.series.episodes.get(cur_proper.parse_result.season_number) or \
                    any([ep for ep in cur_proper.parse_result.episode_numbers
                         if not cur_proper.series.episodes[cur_proper.parse_result.season_number].get(ep)]):
                log.info('Skipping proper for wrong season/episode: {name}', {'name': cur_proper.name})
                continue

            log.debug('Proper tags for {proper}: {tags}', {
                'proper': cur_proper.name,
                'tags': cur_proper.parse_result.proper_tags
            })

            if not cur_proper.parse_result.series_name:
                log.debug('Ignoring invalid show: {name}', {'name': cur_proper.name})
                if cur_proper.name not in processed_propers_names:
                    self.processed_propers.append({'name': cur_proper.name, 'date': cur_proper.date})
                continue

            if not cur_proper.parse_result.episode_numbers:
                log.debug('Ignoring full season instead of episode: {name}', {'name': cur_proper.name})
                if cur_proper.name not in processed_propers_names:
                    self.processed_propers.append({'name': cur_proper.name, 'date': cur_proper.date})
                continue

            log.debug('Successful match! Matched {original_name} to show {new_name}',
                      {'original_name': cur_proper.parse_result.original_name,
                       'new_name': cur_proper.parse_result.series.name
                       })

            # Map the indexerid in the db to the show's indexerid
            cur_proper.indexerid = cur_proper.parse_result.series.indexerid

            # Map the indexer in the db to the show's indexer
            cur_proper.indexer = cur_proper.parse_result.series.indexer

            # Map our Proper instance
            cur_proper.series = cur_proper.parse_result.series
            cur_proper.actual_season = cur_proper.parse_result.season_number
            cur_proper.actual_episodes = cur_proper.parse_result.episode_numbers
            cur_proper.release_group = cur_proper.parse_result.release_group
            cur_proper.version = cur_proper.parse_result.version
            cur_proper.quality = cur_proper.parse_result.quality
            cur_proper.proper_tags = cur_proper.parse_result.proper_tags

            cur_proper.update_search_result()

            # filter release, in this case, it's just a quality gate. As we only send one result.
            wanted_results = filter_results(cur_proper)
            best_result = pick_result(wanted_results)

            if not best_result:
                log.info('Rejected proper: {name}', {'name': cur_proper.name})
                if cur_proper.name not in processed_propers_names:
                    self.processed_propers.append({'name': cur_proper.name, 'date': cur_proper.date})
                continue

            # only get anime proper if it has release group and version
            if best_result.series.is_anime:
                if not best_result.release_group and best_result.version == -1:
                    log.info('Ignoring proper without release group and version: {name}', {'name': best_result.name})
                    if cur_proper.name not in processed_propers_names:
                        self.processed_propers.append({'name': cur_proper.name, 'date': cur_proper.date})
                    continue

            # check if we have the episode as DOWNLOADED
            main_db_con = db.DBConnection()
            sql_results = main_db_con.select('SELECT quality, release_name '
                                             'FROM tv_episodes WHERE indexer = ? '
                                             'AND showid = ? AND season = ? '
                                             'AND episode = ? AND status = ?',
                                             [best_result.indexer,
                                              best_result.series.indexerid,
                                              best_result.actual_season,
                                              best_result.actual_episodes[0],
                                              DOWNLOADED])
            if not sql_results:
                log.info("Ignoring proper because this episode doesn't have 'DOWNLOADED' status: {name}", {
                    'name': best_result.name
                })
                continue

            # only keep the proper if we have already downloaded an episode with the same quality
            old_quality = int(sql_results[0]['quality'])
            if old_quality != best_result.quality:
                log.info('Ignoring proper because quality is different: {name}', {'name': best_result.name})
                if cur_proper.name not in processed_propers_names:
                    self.processed_propers.append({'name': cur_proper.name, 'date': cur_proper.date})
                continue

            # only keep the proper if we have already downloaded an episode with the same codec
            release_name = sql_results[0]['release_name']
            if release_name:
                release_name_guess = NameParser()._parse_string(release_name)
                current_codec = release_name_guess.video_codec

                # Ignore proper if codec differs from downloaded release codec
                if all([current_codec, best_result.parse_result.video_codec,
                        best_result.parse_result.video_codec != current_codec]):
                    log.info('Ignoring proper because codec is different: {name}', {'name': best_result.name})
                    if best_result.name not in processed_propers_names:
                        self.processed_propers.append({'name': best_result.name, 'date': best_result.date})
                    continue

                streaming_service = release_name_guess.guess.get(u'streaming_service')
                # Ignore proper if streaming service differs from downloaded release streaming service
                if best_result.parse_result.guess.get(u'streaming_service') != streaming_service:
                    log.info('Ignoring proper because streaming service is different: {name}',
                             {'name': best_result.name})
                    if best_result.name not in processed_propers_names:
                        self.processed_propers.append({'name': best_result.name, 'date': best_result.date})
                    continue
            else:
                log.debug("Coudn't find a release name in database. Skipping codec comparison for: {name}", {
                    'name': best_result.name
                })

            # check if we actually want this proper (if it's the right release group and a higher version)
            if best_result.series.is_anime:
                main_db_con = db.DBConnection()
                sql_results = main_db_con.select(
                    'SELECT release_group, version '
                    'FROM tv_episodes WHERE indexer = ? AND showid = ? '
                    'AND season = ? AND episode = ?',
                    [best_result.indexer, best_result.series.indexerid, best_result.actual_season,
                     best_result.actual_episodes[0]])

                old_version = int(sql_results[0]['version'])
                old_release_group = (sql_results[0]['release_group'])

                if -1 < old_version < best_result.version:
                    log.info('Found new anime version {new} to replace existing version {old}: {name}',
                             {'old': old_version,
                              'new': best_result.version,
                              'name': best_result.name
                              })
                else:
                    log.info('Ignoring proper with the same or lower version: {name}', {'name': best_result.name})
                    if cur_proper.name not in processed_propers_names:
                        self.processed_propers.append({'name': best_result.name, 'date': best_result.date})
                    continue

                if old_release_group != best_result.release_group:
                    log.info('Ignoring proper from release group {new} instead of current group {old}',
                             {'new': best_result.release_group,
                              'old': old_release_group})
                    if best_result.name not in processed_propers_names:
                        self.processed_propers.append({'name': best_result.name, 'date': best_result.date})
                    continue

            # if the show is in our list and there hasn't been a proper already added for that particular episode
            # then add it to our list of propers. The source indexer is part of the identity: two shows on
            # different indexers can share the same numeric show id.
            if best_result.indexerid != -1 and (
                best_result.indexer, best_result.indexerid, best_result.actual_season, best_result.actual_episodes
            ) not in list(map(
                operator.attrgetter('indexer', 'indexerid', 'actual_season', 'actual_episodes'), final_propers
            )):
                log.info('Found a desired proper: {name}', {'name': best_result.name})
                final_propers.append(best_result)

            if best_result.name not in processed_propers_names:
                self.processed_propers.append({'name': best_result.name, 'date': best_result.date})

        return final_propers

    def _download_propers(self, proper_list):
        """
        Download proper (snatch it).

        :param proper_list:
        """
        for candidate in proper_list:

            history_limit = datetime.datetime.today() - datetime.timedelta(days=30)

            main_db_con = db.DBConnection()
            history_results = main_db_con.select(
                'SELECT resource, proper_tags FROM history '
                'WHERE indexer_id = ? '
                'AND showid = ? '
                'AND season = ? '
                'AND episode IN ({episodes}) '
                'AND quality = ? '
                'AND date >= ? '
                'AND action IN (?, ?, ?, ?)'.format(
                    episodes=','.join(
                        text_type(ep) for ep in candidate.actual_episodes
                    ),
                ),
                [candidate.indexer, candidate.indexerid, candidate.actual_season, candidate.quality,
                 history_limit.strftime(History.date_format),
                 DOWNLOADED, SNATCHED, SNATCHED_PROPER, SNATCHED_BEST])

            proper_tags_len = len(candidate.proper_tags)
            proper_name = self._canonical_name(candidate.name, clear_extension=True)
            proper_name_ext = self._canonical_name(candidate.name)

            for result in history_results:

                proper_tags = result['proper_tags']
                if proper_tags and len(proper_tags.split('|')) >= proper_tags_len:
                    log.debug(
                        'Current release has the same or more proper tags,'
                        ' skipping new proper {result!r}',
                        {'result': candidate.name},
                    )
                    break

                # make sure that none of the existing history downloads are the same proper we're
                # trying to downloadif the result exists in history already we need to skip it
                if proper_name == self._canonical_name(
                    result['resource'], clear_extension=True
                ) or proper_name_ext == self._canonical_name(result['resource']):
                    log.debug(
                        'This proper {result!r} is already in history, skipping it',
                        {'result': candidate.name},
                    )
                    break

            else:
                # snatch it
                snatch_result(candidate)

    @staticmethod
    def _canonical_name(name, clear_extension=False):
        ignore_list = {'website', 'mimetype', 'parsing_time'} | {'container'} if clear_extension else {}
        return helpers.canonical_name(name, ignore_list=ignore_list).lower()

    @staticmethod
    def _sanitize_name(name):
        return re.sub(r'[._\-]', ' ', name).lower()

    @staticmethod
    def _set_last_proper_search(when):
        """Record last propersearch in DB.

        :param when: When was the last proper search
        """
        log.debug('Setting the last Proper search in the DB to {when}', {'when': when})

        main_db_con = db.DBConnection()
        sql_results = main_db_con.select('SELECT last_proper_search FROM info')

        if not sql_results:
            main_db_con.action('INSERT INTO info (last_backlog, last_indexer, last_proper_search) VALUES (?,?,?)',
                               [0, 0, str(when)])
        else:
            main_db_con.action('UPDATE info SET last_proper_search={0}'.format(when))

    @staticmethod
    def _get_last_proper_search():
        """Find last propersearch from DB."""
        main_db_con = db.DBConnection()
        sql_results = main_db_con.select('SELECT last_proper_search FROM info')

        try:
            last_proper_search = datetime.date.fromordinal(int(sql_results[0]['last_proper_search']))
        except Exception:
            return datetime.date.fromordinal(1)

        return last_proper_search


class PostProcessQueue(generic_queue.GenericQueue):
    """Queue for queuing PostProcess queue objects."""

    OPTION_FIELDS = (
        'process_method', 'force', 'is_priority', 'delete_on', 'failed',
        'proc_type', 'ignore_subs', 'process_single_resource', 'info_hash',
        'client_type', 'episodes', 'priority_identity',
    )

    def __init__(self):
        """Initialize the PostProcess queue object."""
        generic_queue.GenericQueue.__init__(self)
        self.queue_name = 'POSTPROCESSQUEUE'

    @staticmethod
    def _normalize_path(path):
        """Normalize path separators and redundancies without breaking relative paths."""
        if path is None:
            return ''
        value = str(path).replace('\\', '/')
        if not value:
            return ''
        try:
            return posixpath.normpath(value)
        except (TypeError, ValueError):
            return value

    @staticmethod
    def _normalize_resource_name(resource_name):
        """Treat None and empty string as the same resource key."""
        if resource_name is None:
            return ''
        return str(resource_name)

    @staticmethod
    def _normalize_episodes(episodes):
        if episodes is None:
            return ()
        try:
            return tuple(episodes)
        except TypeError:
            return (episodes,)

    def _item_key(self, item):
        """Build the normalized (path, resource_name) identity for an item."""
        return (
            self._normalize_path(getattr(item, 'path', None)),
            self._normalize_resource_name(getattr(item, 'resource_name', None)),
        )

    def _item_options(self, item):
        """Return comparable postprocess option values for an item."""
        return (
            getattr(item, 'process_method', None),
            bool(getattr(item, 'force', False)),
            bool(getattr(item, 'is_priority', False)),
            bool(getattr(item, 'delete_on', False)),
            bool(getattr(item, 'failed', False)),
            getattr(item, 'proc_type', None),
            bool(getattr(item, 'ignore_subs', False)),
            bool(getattr(item, 'process_single_resource', False)),
            getattr(item, 'info_hash', None),
            getattr(item, 'client_type', None),
            self._normalize_episodes(getattr(item, 'episodes', None)),
            getattr(item, 'priority_identity', None),
        )

    def _is_current_item_active(self, item):
        """Check whether a current item is still considered alive/active."""
        if item is None:
            return False
        is_alive = getattr(item, 'is_alive', None)
        alive = bool(is_alive()) if callable(is_alive) else False
        return bool(
            alive
            or getattr(item, 'inProgress', False)
            or getattr(item, 'success', None) is None
        )

    def _active_items_locked(self):
        """Return active pending/running items while the queue lock is held."""
        active = []
        seen = set()
        for queue_item in self.queue:
            if queue_item is None or id(queue_item) in seen:
                continue
            seen.add(id(queue_item))
            active.append((queue_item, 'pending'))
        current = self.current_item
        if current is not None and id(current) not in seen and self._is_current_item_active(current):
            active.append((current, 'running'))
        return active

    def is_in_queue(self, item):
        """
        Check if the postprocess job is in queue based on it's path and resource_name.

        :param item: New post-process queue item
        :type item: :class:`PostProcessQueueItem` object.

        :return: True or False
        """
        key = self._item_key(item)
        with self.lock:
            return any(self._item_key(queue_item) == key for queue_item in self.queue)

    def is_running(self, item):
        """Check if the postprocess job is currently running based on its path and resource_name.

        :param item: New post-process queue item
        :type item: :class:`PostProcessQueueItem` object.

        :return: True or False
        """
        key = self._item_key(item)
        with self.lock:
            if not self.current_item:
                return False
            if not self._is_current_item_active(self.current_item):
                return False
            return self._item_key(self.current_item) == key

    def queue_length(self):
        """
        Get the length of the current queue.

        :return: length of queue
        """
        with self.lock:
            return {'postprocess': len(self.queue)}

    def reserve_item(self, item):
        """Atomically admit, deduplicate or reject a postprocess item.

        :return: tuple ``(status, item, conflicts)`` where status is one of
            ``queued``, ``already_queued``, ``already_running`` or ``conflict``.
        """
        key = self._item_key(item)
        options = self._item_options(item)
        with self.lock:
            for active_item, state in self._active_items_locked():
                if self._item_key(active_item) != key:
                    continue
                if self._item_options(active_item) == options:
                    status = 'already_running' if state == 'running' else 'already_queued'
                    return status, active_item, []
                active_options = self._item_options(active_item)
                conflicts = [
                    field for field, left, right in zip(self.OPTION_FIELDS, active_options, options)
                    if left != right
                ]
                return 'conflict', active_item, conflicts

            generic_queue.GenericQueue.add_item(self, item)
            return 'queued', item, []

    def add_item(self, item):
        """
        Add a PostProcess queue item.

        :param item: PostProcess gueue object
        :return: the queued item, or the matching active item when already queued/running
        """
        status, active_item, conflicts = self.reserve_item(item)
        if status == 'queued':
            return active_item
        if status in ('already_queued', 'already_running'):
            log.debug("Not adding item, it's already in the queue")
            return active_item
        raise ValueError(
            'Conflicting postprocess job {identifier} is already active; conflicting options: {conflicts}'.format(
                identifier=getattr(active_item, 'identifier', None),
                conflicts=', '.join(conflicts),
            )
        )


def fifo(my_list, item, max_size=100):
    """Append item to queue and limit it to 100 items."""
    if len(my_list) >= max_size:
        my_list.pop(0)
    my_list.append(item)
