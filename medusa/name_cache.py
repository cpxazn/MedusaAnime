# coding=utf-8

"""Name cache module."""
from __future__ import unicode_literals

import logging
import threading
from collections import defaultdict

from medusa import app, db, scene_exceptions
from medusa.logger.adapters.style import BraceAdapter
from medusa.name_parser.series_name import normalize_series_name_for_comparison
from medusa.scene_exceptions import retrieve_exceptions

log = BraceAdapter(logging.getLogger(__name__))
log.logger.addHandler(logging.NullHandler())

name_cache = {}
name_cache_lock = threading.RLock()
_retired_names = defaultdict(set)


def _normalize_name(name):
    """Normalize a series name for lookup and persistence."""
    if not name:
        return ''
    return normalize_series_name_for_comparison(name)


def _series_identity(series_obj):
    """Return the integer identity tuple for a series-like object."""
    try:
        return scene_exceptions.series_identity(series_obj)
    except (TypeError, ValueError):
        return None


def _same_identity(value, identity):
    """Return whether a cached owner tuple matches an identity."""
    try:
        return int(value[0]) == identity[0] and int(value[1]) == identity[1]
    except (TypeError, ValueError, IndexError):
        return False


def _alias_names(alias_snapshot):
    """Map series identities to normalized alias names from a stable snapshot."""
    names_by_identity = defaultdict(set)
    for identity, seasons in alias_snapshot.items():
        for season_exceptions in seasons.values():
            for exception in season_exceptions:
                normalized = _normalize_name(getattr(exception, 'title', None))
                if normalized:
                    names_by_identity[identity].add(normalized)
    return names_by_identity


def _current_name_owners(alias_names):
    """Map normalized names to current loaded owners using show names and aliases."""
    owners = defaultdict(list)
    seen = set()
    for show in app.showList or []:
        try:
            identity = _series_identity(show)
        except (TypeError, ValueError):
            continue
        if identity is None or identity in seen:
            continue
        seen.add(identity)
        show_name = _normalize_name(getattr(show, 'name', None))
        if show_name and identity not in owners[show_name]:
            owners[show_name].append(identity)
        for name in alias_names.get(identity, ()):
            if identity not in owners[name]:
                owners[name].append(identity)
    return owners


def _fallback_owner(name, exclude_identity, owners):
    """Return another current owner for a shared normalized name."""
    for owner in owners.get(name, ()):
        if owner != exclude_identity:
            return owner
    return None


def _owner_has_current_name(identity, name):
    """Return whether an owner still has the name as its title or current alias."""
    alias_snapshot = scene_exceptions.snapshot_scene_exceptions()
    if name in _alias_names(alias_snapshot).get(identity, ()):
        return True
    for show in app.showList or []:
        try:
            if _series_identity(show) != identity:
                continue
        except (TypeError, ValueError):
            continue
        return _normalize_name(getattr(show, 'name', None)) == name
    return False


def addNameToCache(name, indexer_id=1, series_id=0):
    """
    Add the show & tvdb id to the scene_names table in cache.db.

    :param name: The show name to cache
    :param indexer_id: the indexer's id.
    :param series_id: the TVDB id that this show should be cached with (can be None/0 for unknown)
    """
    name = _normalize_name(name)
    if not name:
        return
    try:
        identity = int(indexer_id), int(series_id)
    except (TypeError, ValueError):
        return

    with name_cache_lock:
        if name in name_cache:
            return
        if name in _retired_names.get(identity, ()) and not _owner_has_current_name(identity, name):
            return
        name_cache[name] = identity
        try:
            cache_db_con = db.DBConnection('cache.db')
            cache_db_con.mass_action([
                ['DELETE FROM scene_names WHERE indexer = ? AND indexer_id = ? AND name = ?',
                 [identity[0], identity[1], name]],
                ['INSERT INTO scene_names (indexer_id, name, indexer) VALUES (?, ?, ?)',
                 [identity[1], name, identity[0]]]
            ], logTransaction=True)
        except Exception as error:
            log.warning('Unable to persist scene name {name} for {identity}: {error}', {
                'name': name, 'identity': identity, 'error': error
            })


def retrieveNameFromCache(name):
    """
    Look up the given name in the scene_names table in cache.db.

    :param name: The show name to look up.
    :return: Return a tuple with two items. First: indexer_id, Second: series_id.
    """
    name = _normalize_name(name)
    with name_cache_lock:
        return name_cache.get(name, (None, None))


def clear_cache(indexer_id=0, series_id=0):
    """Delete all "unknown" entries from the cache (names with indexer_id (series_id) of 0)."""
    with name_cache_lock:
        cache_db_con = db.DBConnection('cache.db')
        cache_db_con.action(
            'DELETE FROM scene_names '
            'WHERE (indexer_id = 0 AND indexer = ?) OR'
            '      (indexer_id = ? AND indexer = ?) ',
            [series_id, indexer_id, series_id]
        )

        keys = []
        for key, value in name_cache.items():
            try:
                owner_indexer, owner_series = int(value[0]), int(value[1])
            except (TypeError, ValueError, IndexError):
                continue
            if owner_indexer in (0, indexer_id) and owner_series in (0, series_id):
                keys.append(key)
        for key in keys:
            del name_cache[key]


def saveNameCacheToDb():
    """Commit cache to database file atomically without duplicate rows."""
    with name_cache_lock:
        rows = []
        for name, identity in name_cache.items():
            if not name:
                continue
            try:
                indexer, series_id = int(identity[0]), int(identity[1])
            except (TypeError, ValueError, IndexError):
                continue
            rows.append((indexer, series_id, name))
    if not rows:
        return

    queries = [['DELETE FROM scene_names', []]]
    for indexer, series_id, name in sorted(rows):
        queries.append([
            'INSERT INTO scene_names (indexer_id, name, indexer) VALUES (?, ?, ?)',
            [series_id, name, indexer]
        ])
    try:
        cache_db_con = db.DBConnection('cache.db')
        cache_db_con.mass_action(queries, logTransaction=True)
    except Exception as error:
        log.warning('Unable to save derived scene_names cache: {error}', {'error': error})


def _persisted_names_for_identity(identity):
    """Return persisted normalized names for one series identity."""
    try:
        cache_db_con = db.DBConnection('cache.db')
        rows = cache_db_con.select(
            'SELECT name FROM scene_names WHERE indexer = ? AND indexer_id = ?',
            [identity[0], identity[1]]
        )
    except Exception as error:
        log.warning('Unable to read derived scene_names for {identity}: {error}', {
            'identity': identity, 'error': error
        })
        return set()

    names = set()
    for row in rows or []:
        name = row.get('name') if hasattr(row, 'get') else row['name']
        normalized = _normalize_name(name)
        if normalized:
            names.add(normalized)
    return names


def _persisted_names_by_identity():
    """Read all persisted scene_names grouped by owner identity."""
    try:
        cache_db_con = db.DBConnection('cache.db')
        rows = cache_db_con.select('SELECT indexer, indexer_id, name FROM scene_names')
    except Exception as error:
        log.warning('Unable to read derived scene_names cache: {error}', {'error': error})
        return defaultdict(set)

    names_by_identity = defaultdict(set)
    for row in rows or []:
        try:
            identity = int(row['indexer']), int(row['indexer_id'])
        except (TypeError, ValueError, KeyError):
            continue
        name = row.get('name') if hasattr(row, 'get') else row['name']
        normalized = _normalize_name(name)
        if normalized:
            names_by_identity[identity].add(normalized)
    return names_by_identity


def _persist_name_changes(desired_by_identity):
    """Persist only changed owners in one transaction, deduplicating each owner."""
    if not desired_by_identity:
        return
    queries = []
    for identity, names in desired_by_identity.items():
        indexer, series_id = identity
        queries.append([
            'DELETE FROM scene_names WHERE indexer = ? AND indexer_id = ?',
            [indexer, series_id]
        ])
        for name in sorted(names):
            queries.append([
                'INSERT INTO scene_names (indexer_id, name, indexer) VALUES (?, ?, ?)',
                [series_id, name, indexer]
            ])
    try:
        cache_db_con = db.DBConnection('cache.db')
        cache_db_con.mass_action(queries, logTransaction=True)
    except Exception as error:
        log.warning('Unable to persist derived scene_names cache for {identities}: {error}', {
            'identities': sorted(desired_by_identity), 'error': error
        })


def _desired_names(series_obj, identity, alias_names, existing_names=None, changed_titles=None):
    """Compute the normalized names one series should own."""
    desired = set(alias_names.get(identity, ()))
    series_name = _normalize_name(getattr(series_obj, 'name', None))
    if series_name:
        desired.add(series_name)
    else:
        changed = {
            _normalize_name(title) for title in (changed_titles or ())
            if _normalize_name(title)
        }
        desired |= set(existing_names or ()) - changed
    desired.discard('')
    return desired


def _apply_name_cache(identity, desired, old_owned_by_identity, owners):
    """Update in-memory ownership for one series and retire removed names."""
    desired = set(desired)
    old_owned = old_owned_by_identity.get(identity, set())
    retired = _retired_names[identity]

    for key in old_owned - desired:
        retired.add(key)
        if not _same_identity(name_cache.get(key), identity):
            continue
        del name_cache[key]
        other_owner = _fallback_owner(key, identity, owners)
        if other_owner:
            name_cache[key] = other_owner

    for key in desired:
        name_cache[key] = identity
        retired.discard(key)


def _owned_names_by_identity():
    """Snapshot current in-memory keys grouped by owner identity."""
    owned = defaultdict(set)
    for key, value in name_cache.items():
        try:
            identity = int(value[0]), int(value[1])
        except (TypeError, ValueError, IndexError):
            continue
        owned[identity].add(key)
    return owned


def _sync_series_name_cache(series_obj, changed_titles=None, persisted_names=None):
    """Synchronize name_cache and scene_names for one series."""
    identity = _series_identity(series_obj)
    if identity is None:
        return set()

    alias_snapshot = scene_exceptions.snapshot_scene_exceptions()
    alias_names = _alias_names(alias_snapshot)
    if persisted_names is None:
        persisted_names = _persisted_names_for_identity(identity)
    old_owned_by_identity = _owned_names_by_identity()
    existing_names = set(persisted_names) | old_owned_by_identity.get(identity, set())
    desired = _desired_names(
        series_obj, identity, alias_names, existing_names=existing_names,
        changed_titles=changed_titles
    )
    owners = _current_name_owners(alias_names)
    _apply_name_cache(identity, desired, old_owned_by_identity, owners)

    if set(desired) != set(persisted_names):
        _persist_name_changes({identity: desired})
    return desired


def _cache_name(cache_series_obj, changed_titles=None):
    """Build the name cache for a single show."""
    with name_cache_lock:
        desired_names = _sync_series_name_cache(cache_series_obj, changed_titles)
        log.debug(u'Internal name cache for {series} set to: {names}', {
            'series': getattr(cache_series_obj, 'name', None),
            'names': u', '.join(sorted(desired_names))
        })


def _rebuild_name_cache(shows):
    """Rebuild the name cache for all shows with one batched persistence write."""
    alias_snapshot = scene_exceptions.snapshot_scene_exceptions()
    alias_names = _alias_names(alias_snapshot)
    owners = _current_name_owners(alias_names)
    persisted_by_identity = _persisted_names_by_identity()
    old_owned_by_identity = _owned_names_by_identity()

    desired_by_identity = {}
    for show in shows:
        identity = _series_identity(show)
        if identity is None:
            continue
        existing_names = (
            set(persisted_by_identity.get(identity, set())) |
            old_owned_by_identity.get(identity, set())
        )
        desired = _desired_names(show, identity, alias_names, existing_names=existing_names)
        desired_by_identity[identity] = desired
        _apply_name_cache(identity, desired, old_owned_by_identity, owners)

    changed = {
        identity: desired for identity, desired in desired_by_identity.items()
        if set(desired) != set(persisted_by_identity.get(identity, set()))
    }
    _persist_name_changes(changed)


def refresh_name_cache_for_series(series_obj, changed_titles=None):
    """
    Refresh one series' scene exceptions and names from the local database.

    Does not fetch upstream exception lists and does not rebuild unrelated series.
    """
    main_db_con = db.DBConnection()
    filename = getattr(main_db_con, 'filename', None)
    if filename is not None and db._transaction_depth(filename):
        after_commit = getattr(main_db_con, 'after_commit', None)
        if callable(after_commit):
            after_commit(
                refresh_name_cache_for_series, series_obj, changed_titles=changed_titles
            )
        return

    with name_cache_lock:
        scene_exceptions.refresh_exceptions_cache(series_obj)
        _cache_name(series_obj, changed_titles=changed_titles)


def build_name_cache(series_obj=None):
    """Build internal name cache.

    :param series_obj: Specify series to build name cache for, if None, just do all series
    """
    main_db_con = db.DBConnection()
    filename = getattr(main_db_con, 'filename', None)
    if filename is not None and db._transaction_depth(filename):
        after_commit = getattr(main_db_con, 'after_commit', None)
        if callable(after_commit):
            after_commit(build_name_cache, series_obj)
        return

    # External retrieval is kept outside the cache lock.
    retrieve_exceptions()

    with name_cache_lock:
        if not series_obj:
            log.info(u'Building internal name cache for all shows')
            scene_exceptions.refresh_exceptions_cache()
            _rebuild_name_cache(list(app.showList or []))
        else:
            log.info(u'Building internal name cache for {series}', {'series': series_obj.name})
            scene_exceptions.refresh_exceptions_cache(series_obj)
            _cache_name(series_obj)
