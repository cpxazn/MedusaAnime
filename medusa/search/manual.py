# coding=utf-8

"""Manual search module."""
from __future__ import unicode_literals

import json
import logging
import threading
import time
from datetime import datetime

from dateutil import parser

from medusa import app, db
from medusa.common import (
    Overview,
    Quality,
    cpu_presets,
    statusStrings,
)
from medusa.helper.common import enabled_providers, pretty_file_size
from medusa.logger.adapters.style import BraceAdapter
from medusa.network_timezones import app_timezone
from medusa.search.queue import ManualSearchQueueItem, SEARCH_HISTORY
from medusa.show.naming import contains_at_least_one_word, filter_bad_releases
from medusa.show.show import Show

from six.moves import zip

log = BraceAdapter(logging.getLogger(__name__))
log.logger.addHandler(logging.NullHandler())

SEARCH_STATUS_FINISHED = 'finished'
SEARCH_STATUS_QUEUED = 'queued'
SEARCH_STATUS_SEARCHING = 'searching'

#: How long a completed empty manual search suppresses duplicate admissions.
COMPLETED_EMPTY_TTL = 60

#: Per show/episode recent manual-search state (admission/completed-empty tracking).
_search_state = {}
_search_state_lock = threading.RLock()
_MAX_SEARCH_STATE_ENTRIES = 512


def _prune_search_state(now=None):
    """Evict expired completed entries when _search_state grows beyond the bound."""
    if len(_search_state) <= _MAX_SEARCH_STATE_ENTRIES:
        return
    if now is None:
        now = time.time()
    expired = [
        key for key, record in _search_state.items()
        if record.get('completed_at') is not None and (now - record['completed_at']) > COMPLETED_EMPTY_TTL
    ]
    for key in expired:
        _search_state.pop(key, None)


def _is_manual_search_item(item):
    return isinstance(item, ManualSearchQueueItem)


def _snapshot_forced_search_queue(action):
    """Snapshot current_item and pending queue without calling locked queue getters under action.lock."""
    action_lock = getattr(action, 'lock', None)
    if action_lock is not None:
        with action_lock:
            current = getattr(action, 'current_item', None)
            queued_items = list(getattr(action, 'queue', None) or [])
        return current, queued_items

    current = getattr(action, 'current_item', None)
    queued_items = list(getattr(action, 'queue', None) or [])
    return current, queued_items


def _search_key(series_obj, season, episode):
    series_id = getattr(series_obj, 'series_id', getattr(series_obj, 'indexerid', None))
    return (
        getattr(series_obj, 'indexer', None),
        series_id,
        int(season),
        int(episode),
    )


def _series_matches(item_show, series_obj):
    if item_show is series_obj:
        return True
    if item_show is None or series_obj is None:
        return False
    item_series_id = getattr(item_show, 'series_id', getattr(item_show, 'indexerid', None))
    series_id = getattr(series_obj, 'series_id', getattr(series_obj, 'indexerid', None))
    if series_id is None:
        return False
    return (
        getattr(item_show, 'indexer', None) == getattr(series_obj, 'indexer', None)
        and item_series_id == series_id
    )


def _item_matches_episode(item, series_obj, season, episode):
    if item is None or not _series_matches(getattr(item, 'show', None), series_obj):
        return False

    segment = getattr(item, 'segment', None)
    if not isinstance(segment, (list, tuple)):
        segment = [segment] if segment is not None else []

    for ep_obj in segment:
        try:
            ep_season = int(getattr(ep_obj, 'season'))
            ep_episode = int(getattr(ep_obj, 'episode'))
        except (AttributeError, TypeError, ValueError):
            continue
        if ep_season == int(season) and ep_episode == int(episode):
            return True
    return False


def _item_is_finished(item):
    if item is None or getattr(item, 'success', None) is None:
        return False
    is_alive = getattr(item, 'is_alive', None)
    if callable(is_alive):
        try:
            if is_alive():
                return False
        except Exception:
            return False
    return True


def _forced_search_action():
    scheduler = getattr(app, 'forced_search_queue_scheduler', None)
    return getattr(scheduler, 'action', None)


def inspect_search_state(series_obj, season, episode, now=None):
    """Read-only inspection of queued/running/recent manual-search state."""
    with _search_state_lock:
        now = time.time() if now is None else now
        action = _forced_search_action()

        if action is not None:
            current, queued_items = _snapshot_forced_search_queue(action)
            if (current is not None
                    and _item_matches_episode(current, series_obj, season, episode)
                    and not _item_is_finished(current)):
                checker = getattr(action, 'is_forced_search_in_progress', None)
                in_progress = True
                if callable(checker) and getattr(action, 'lock', None) is None:
                    try:
                        in_progress = bool(checker())
                    except Exception:
                        in_progress = True
                is_alive = getattr(current, 'is_alive', None)
                alive = True
                if callable(is_alive):
                    try:
                        alive = bool(is_alive())
                    except Exception:
                        alive = True
                if in_progress or alive or getattr(current, 'started', False):
                    return {'state': 'running', 'item': current, 'fresh': False}

            if not queued_items and getattr(action, 'lock', None) is None:
                getter = getattr(action, 'get_all_ep_from_queue', None)
                if callable(getter):
                    try:
                        queued_items = list(getter(series_obj) or [])
                    except Exception:
                        queued_items = []
            for item in queued_items:
                if _item_matches_episode(item, series_obj, season, episode):
                    return {'state': 'queued', 'item': item, 'fresh': False}

        key = _search_key(series_obj, season, episode)
        record = _search_state.get(key)

        history_item = None
        for item in reversed(list(SEARCH_HISTORY or [])):
            if (_is_manual_search_item(item)
                    and _item_matches_episode(item, series_obj, season, episode)
                    and _item_is_finished(item)):
                history_item = item
                break

        if history_item is not None:
            item_identifier = getattr(history_item, 'identifier', None) or id(history_item)
            actual_completed_at = getattr(history_item, 'completed_at', None)
            effective_completed_at = actual_completed_at if actual_completed_at is not None else now
            if record is None:
                record = {
                    'item_identifier': item_identifier,
                    'completed_at': effective_completed_at,
                    'empty': False,
                }
                _search_state[key] = record
            elif record.get('item_identifier') != item_identifier:
                record.update({
                    'item_identifier': item_identifier,
                    'completed_at': effective_completed_at,
                    'empty': False,
                })
            elif actual_completed_at is not None:
                record['completed_at'] = actual_completed_at
            elif record.get('completed_at') is None:
                record['completed_at'] = now

            completed_at = record.get('completed_at')
            fresh = completed_at is not None and (now - completed_at) <= COMPLETED_EMPTY_TTL
            if record.get('empty') and fresh:
                return {
                    'state': 'completed_empty',
                    'item': history_item,
                    'completed_at': completed_at,
                    'fresh': True,
                }
            return {
                'state': 'completed',
                'item': history_item,
                'completed_at': completed_at,
                'fresh': fresh,
            }

        if record and record.get('empty') and record.get('completed_at') is not None:
            if (now - record['completed_at']) <= COMPLETED_EMPTY_TTL:
                return {
                    'state': 'completed_empty',
                    'completed_at': record['completed_at'],
                    'fresh': True,
                }
            record['empty'] = False

        return {'state': 'idle', 'fresh': False}


def record_completed_empty(series_obj, season, episode, completed_at=None):
    """Persist a completed empty diagnosis with its completion timestamp."""
    with _search_state_lock:
        key = _search_key(series_obj, season, episode)
        record = _search_state.setdefault(key, {})
        record['empty'] = True
        if completed_at is not None:
            record['completed_at'] = completed_at
        elif record.get('completed_at') is None:
            record['completed_at'] = time.time()
        _prune_search_state()
        return record


def start_manual_search(series_obj, ep_obj, manual_search_type='episode'):
    """Explicitly admit a manual search unless one is already queued or running."""
    season = getattr(ep_obj, 'season', None)
    episode = getattr(ep_obj, 'episode', None)
    with _search_state_lock:
        state = inspect_search_state(series_obj, season, episode)
        if state.get('state') in ('queued', 'running', 'completed_empty'):
            return None
        if state.get('state') == 'completed' and state.get('fresh'):
            return None

        action = _forced_search_action()
        if action is None:
            return None

        ep_queue_item = ManualSearchQueueItem(series_obj, [ep_obj], manual_search_type)
        added_result = action.add_item(ep_queue_item)

        if added_result is False:
            return None

        current, queued_items = _snapshot_forced_search_queue(action)
        admitted = (
            added_result is ep_queue_item
            or getattr(ep_queue_item, 'added', None) is not None
            or ep_queue_item in queued_items
            or current is ep_queue_item
            or ep_queue_item in (SEARCH_HISTORY or ())
        )
        if not admitted:
            return None

        key = _search_key(series_obj, season, episode)
        record = _search_state.setdefault(key, {})
        record.update({
            'item_identifier': getattr(ep_queue_item, 'identifier', id(ep_queue_item)),
            'completed_at': None,
            'empty': False,
            'admitted_at': time.time(),
        })
        _prune_search_state()
        return ep_queue_item


def get_episode(series_id, season=None, episode=None, absolute=None, indexer=None):
    """
    Get a specific episode object based on show, season and episode number.

    :param show: Series id
    :param season: Season number
    :param episode: Episode number
    :param absolute: Optional if the episode number is a scene absolute number
    :param indexer: Optional indexer id.
    :return: episode object
    """
    if series_id is None:
        return 'Invalid show parameters'

    series_obj = Show.find_by_id(app.showList, indexer, series_id)

    if series_obj is None:
        return 'Invalid show parameters'

    if absolute:
        ep_obj = series_obj.get_episode(absolute_number=absolute)
    elif season is not None and episode is not None:
        ep_obj = series_obj.get_episode(season, episode)
    else:
        return 'Invalid parameters'

    if ep_obj is None:
        return 'Unable to retrieve episode'

    return ep_obj


def get_episodes(search_thread, searchstatus):
    """Get all episodes located in a search thread with a specific status."""
    results = []

    # Search again for the show in the library. Might have been deleted very recently.
    series_obj = Show.find_by_id(app.showList, search_thread.show.indexer, search_thread.show.series_id)

    if not series_obj:
        if not search_thread.show.is_recently_deleted:
            log.error(u'No Show Object found for show with indexerID: {0}',
                      search_thread.show.indexerid)
        return results

    if not isinstance(search_thread.segment, list):
        search_thread.segment = [search_thread.segment]

    for ep_obj in search_thread.segment:
        ep = series_obj.get_episode(ep_obj.season, ep_obj.episode)
        results.append({
            'show': {
                'indexer': series_obj.indexer,
                'series_id': series_obj.series_id,
                'slug': series_obj.slug
            },
            'episode': {
                'episode': ep.episode,
                'season': ep.season,
                'slug': ep.slug,
                'indexerid': ep.indexerid,
                'status': statusStrings[ep.status],
                # TODO: `quality_name` and `quality_style` should both be removed
                # when converting forced/manual episode search to Vue (use QualityPill component directly)
                'quality_name': Quality.qualityStrings[ep.quality],
                'quality_style': Quality.quality_keys.get(ep.quality) or Quality.quality_keys[Quality.UNKNOWN],
                'overview': Overview.overviewStrings[series_obj.get_overview(
                    ep.status, ep.quality,
                    manually_searched=ep.manually_searched
                )]
            },
            'search': {
                'status': searchstatus,
                'queuetime': search_thread.queue_time.isoformat(),
                'starttime': search_thread.start_time.isoformat() if search_thread.start_time else None
            }
        })

    return results


def update_finished_search_queue_item(snatch_queue_item):
    """Update the previous manual searched queue item with the correct status.

    @param snatch_queue_item: A successful snatch queue item, send from pickManualSearch().
    @return: True if status update was successful, False if not.
    """
    # Finished Searches

    for search_thread in SEARCH_HISTORY:
        if snatch_queue_item.show and not search_thread.show.indexerid == snatch_queue_item.show.indexerid:
            continue

        if isinstance(search_thread, ManualSearchQueueItem):
            if not isinstance(search_thread.segment, list):
                search_thread.segment = [search_thread.segment]

            for ep_obj in snatch_queue_item.segment:
                if all([[search for search in search_thread.segment if search.indexerid == ep_obj.indexerid],
                        [search for search in search_thread.segment if search.season == ep_obj.season],
                        [search for search in search_thread.segment if search.episode == ep_obj.episode]]):
                    search_thread.segment = snatch_queue_item.segment
                    return True
    return False


def collect_episodes_from_search_thread(series_obj):
    """Collect all episodes from the forced_search_queue_scheduler.

    And looks for episodes that are in status queued or searching.
    If episodes are found in FORCED_SEARCH_HISTORY, these are set to status finished.
    """
    episodes = []

    # Queued Searches
    searchstatus = SEARCH_STATUS_QUEUED
    for search_thread in app.forced_search_queue_scheduler.action.get_all_ep_from_queue(series_obj):
        episodes += get_episodes(search_thread, searchstatus)

    # Running Searches
    searchstatus = SEARCH_STATUS_SEARCHING
    if app.forced_search_queue_scheduler.action.is_forced_search_in_progress():
        search_thread = app.forced_search_queue_scheduler.action.current_item

        if search_thread.success:
            searchstatus = SEARCH_STATUS_FINISHED

        episodes += get_episodes(search_thread, searchstatus)

    # Finished Searches
    searchstatus = SEARCH_STATUS_FINISHED
    for search_thread in SEARCH_HISTORY:
        if series_obj and not search_thread.show.identifier == series_obj.identifier:
            continue

        if isinstance(search_thread, ManualSearchQueueItem):
            if not [x for x in episodes if x['episode']['indexerid'] in [search.indexerid for search in search_thread.segment]]:
                episodes += get_episodes(search_thread, searchstatus)
        else:
            # These are only Failed Downloads/Retry search thread items.. lets loop through the segment/episodes
            if not [i for i, j in zip(search_thread.segment, episodes) if i.indexerid == j['episode']['indexerid']]:
                episodes += get_episodes(search_thread, searchstatus)

    return episodes


def get_cached_provider_results(series_obj, show_all_results=None,
                                season=None, episode=None, manual_search_type=None, **search_show):
    """Pure read of all provider cache tables; never schedules or sleeps."""
    preferred_words = series_obj.show_words().preferred_words
    undesired_words = series_obj.show_words().undesired_words
    ignored_words = series_obj.show_words().ignored_words
    required_words = series_obj.show_words().required_words

    main_db_con = db.DBConnection('cache.db')

    provider_results = {'last_prov_updates': {}, 'error': {}, 'found_items': []}
    original_thread_name = threading.currentThread().name

    cached_results_total = []
    combined_sql_q = []
    combined_sql_params = []

    for cur_provider in enabled_providers('manualsearch'):
        threading.currentThread().name = '{thread} :: [{provider}]'.format(thread=original_thread_name, provider=cur_provider.name)

        # Let's check if this provider table already exists
        table_exists = main_db_con.select(
            'SELECT name '
            'FROM sqlite_master '
            "WHERE type='table'"
            ' AND name=?',
            [cur_provider.get_id()]
        )

        columns = []
        if table_exists:
            table_columns = main_db_con.select("PRAGMA table_info('{0}')".format(cur_provider.get_id()))
            columns = [table_column['name'] for table_column in table_columns]

        minseed = int(cur_provider.minseed) if getattr(cur_provider, 'minseed', None) else -1
        minleech = int(cur_provider.minleech) if getattr(cur_provider, 'minleech', None) else -1

        # TODO: the implicit sqlite rowid is used, should be replaced with an explicit PK column
        # If table doesn't exist, start a search to create table and new columns seeders, leechers and size
        required_columns = ['indexer', 'indexerid', 'seeders', 'leechers', 'size', 'proper_tags', 'date_added']
        if table_exists and all(required_column in columns for required_column in required_columns):
            # The default sql, that's executed for each providers cache table
            common_sql = (
                "SELECT rowid, ? AS 'provider_type', ? AS 'provider_image',"
                " ? AS 'provider', ? AS 'provider_id', ? 'provider_minseed',"
                " ? 'provider_minleech', name, season, episodes, indexer, indexerid,"
                ' url, proper_tags, quality, release_group, version,'
                ' seeders, leechers, size, time, pubdate, date_added '
                "FROM '{provider_id}' "
                'WHERE indexer = ? AND indexerid = ? AND quality > 0 '.format(
                    provider_id=cur_provider.get_id()
                )
            )

            # Let's start by adding the default parameters, which are used to substitute the '?'s.
            add_params = [cur_provider.provider_type.title(), cur_provider.image_name(),
                          cur_provider.name, cur_provider.get_id(), minseed, minleech,
                          series_obj.indexer, series_obj.series_id]

            if manual_search_type != 'season':
                # If were not looking for all results, meaning don't do the filter on season + ep, add sql
                if not int(show_all_results):
                    # If it's an episode search, pass season and episode.
                    common_sql += ' AND season = ? AND episodes LIKE ? '
                    add_params += [season, '%|{0}|%'.format(episode)]

            else:
                # If were not looking for all results, meaning don't do the filter on season + ep, add sql
                if not int(show_all_results):
                    list_of_episodes = '{0}{1}'.format(' episodes LIKE ', ' AND episodes LIKE '.join(
                        ['?' for _ in series_obj.get_all_episodes(season)]
                    ))

                    common_sql += ' AND season = ? AND (episodes LIKE ? OR {list_of_episodes})'.format(
                        list_of_episodes=list_of_episodes
                    )
                    add_params += [season, '||']  # When the episodes field is empty.
                    add_params += ['%|{episode}|%'.format(episode=ep.episode) for ep in series_obj.get_all_episodes(season)]

            # Add the created sql, to lists, that are used down below to perform one big UNIONED query
            combined_sql_q.append(common_sql)
            combined_sql_params += add_params

            # Get the last updated cache items timestamp
            last_update = main_db_con.select('SELECT max(time) AS lastupdate '
                                             "FROM '{provider_id}'".format(provider_id=cur_provider.get_id()))
            provider_results['last_prov_updates'][cur_provider.get_id()] = last_update[0]['lastupdate'] if last_update[0]['lastupdate'] else 0

    # Check if we have the combined sql strings
    if combined_sql_q:
        sql_prepend = 'SELECT * FROM ('
        sql_append = ') ORDER BY quality DESC, proper_tags DESC, seeders DESC'

        # Add all results
        cached_results_total += main_db_con.select('{0} {1} {2}'.
                                                   format(sql_prepend, ' UNION ALL '.join(combined_sql_q), sql_append),
                                                   combined_sql_params)

    for i in cached_results_total:
        threading.currentThread().name = '{thread} :: [{provider}]'.format(
            thread=original_thread_name, provider=i['provider'])

        i['quality_name'] = Quality.split_quality(int(i['quality']))
        i['time'] = datetime.fromtimestamp(i['time'])
        i['release_group'] = i['release_group'] or 'None'
        i['provider_img_link'] = 'images/providers/' + i['provider_image'] or 'missing.png'
        i['provider'] = i['provider'] if i['provider_image'] else 'missing provider'
        i['proper_tags'] = i['proper_tags'].replace('|', ', ')
        i['pretty_size'] = pretty_file_size(i['size']) if i['size'] > -1 else 'N/A'
        i['seeders'] = i['seeders'] if i['seeders'] >= 0 else '-'
        i['leechers'] = i['leechers'] if i['leechers'] >= 0 else '-'
        i['pubdate'] = parser.parse(i['pubdate']).astimezone(app_timezone) if i['pubdate'] else ''
        i['date_added'] = datetime.fromtimestamp(float(i['date_added']), tz=app_timezone) if i['date_added'] else ''

        release_group = i['release_group']
        if ignored_words and release_group in ignored_words:
            i['rg_highlight'] = 'ignored'
        elif required_words and release_group in required_words:
            i['rg_highlight'] = 'required'
        elif preferred_words and release_group in preferred_words:
            i['rg_highlight'] = 'preferred'
        elif undesired_words and release_group in undesired_words:
            i['rg_highlight'] = 'undesired'
        else:
            i['rg_highlight'] = ''
        if contains_at_least_one_word(i['name'], required_words):
            i['name_highlight'] = 'required'
        elif contains_at_least_one_word(i['name'], ignored_words) or not filter_bad_releases(i['name'], parse=False):
            i['name_highlight'] = 'ignored'
        elif contains_at_least_one_word(i['name'], undesired_words):
            i['name_highlight'] = 'undesired'
        elif contains_at_least_one_word(i['name'], preferred_words):
            i['name_highlight'] = 'preferred'
        else:
            i['name_highlight'] = ''

        i['seed_highlight'] = 'ignored'
        if i['seeders'] == '-' or i['provider_minseed'] <= i['seeders']:
            i['seed_highlight'] = ''

        i['leech_highlight'] = 'ignored'
        if i['leechers'] == '-' or i['provider_minleech'] <= i['leechers']:
            i['leech_highlight'] = ''

    provider_results['found_items'] = cached_results_total

    # Remove provider from thread name before return results
    threading.currentThread().name = original_thread_name

    # Sanitize the last_prov_updates key
    provider_results['last_prov_updates'] = json.dumps(provider_results['last_prov_updates'])
    return provider_results


def get_provider_cache_results(series_obj, show_all_results=None, perform_search=None,
                               season=None, episode=None, manual_search_type=None, **search_show):
    """Read cached results, and only explicitly schedule a search when requested.

    A populated cache is never bypassed. A falsy ``perform_search`` is always a
    pure read, even when the cache is empty.
    """
    provider_results = get_cached_provider_results(
        series_obj,
        show_all_results=show_all_results,
        season=season,
        episode=episode,
        manual_search_type=manual_search_type,
        **search_show
    )

    if int(perform_search or 0) and not provider_results.get('found_items'):
        ep_obj = series_obj.get_episode(season, episode)
        if isinstance(ep_obj, str) or ep_obj is None:
            provider_results['error'] = 'Something went wrong when starting the manual search for show {0}, \
            and episode: {1}x{2}'.format(series_obj.name, season, episode)
            return provider_results

        ep_queue_item = start_manual_search(series_obj, ep_obj, manual_search_type)
        if ep_queue_item is not None:
            time.sleep(cpu_presets.get(app.CPU_PRESET, 0))

    return provider_results
