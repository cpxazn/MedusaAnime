# coding=utf-8
"""Request handler for series operations."""
from __future__ import unicode_literals

import logging
import os
import stat
from copy import copy
from functools import partial

from medusa import app, db, helpers, notifiers, subtitles, ui, ws
from medusa.helper.exceptions import ShowDirectoryNotFoundException
from medusa.logger.adapters.style import BraceAdapter
from medusa.rename_transaction import defer_rename_cleanup, publication_supported, publish_group
from medusa.season_discovery import AssociationIndex, _stamp
from medusa.season_organizer import (
    OrganizeConflictError,
    OrganizeExecutionError,
    _norm_path,
    _validate_inside_show_dir,
    organize_season_folders,
)
from medusa.server.api.v2.base import BaseRequestHandler
from medusa.server.api.v2.series import SeriesHandler
from medusa.tv.episode import AbsoluteNumber, AirByDateNumber, Episode, EpisodeNumber, RelativeNumber, episode_write_lock
from medusa.tv.series import Series, SeriesIdentifier

from requests.compat import quote_plus

from tornado.escape import json_decode

log = BraceAdapter(logging.getLogger(__name__))
log.logger.addHandler(logging.NullHandler())


_PAGE_SIZE = 900  # Also below the traditional SQLite 999-bind limit for ID rechecks.
_OWNER_COLUMNS = 'episode_id, indexer, showid, season, episode, location, absolute_number, airdate, name'


def _file_stamp(path):
    """Capture stable lstat identity (including ns mtime/ctime, excluding atime) for regular files."""
    stamp = _stamp(path)
    if not stat.S_ISREG(stamp.mode):
        raise OSError('Not a regular file: {0}'.format(path))
    return stamp


def _rename_targets(source, destination, companions):
    """Mirror Episode.rename's suffix offsets, including rename_ep_file's subtitle language rule."""
    yield destination
    base = os.path.splitext(source)[0]
    target = os.path.splitext(destination)[0]
    parent = os.path.dirname(destination)
    for path in companions:
        subfolder = os.path.dirname(path).replace(os.path.dirname(source), '')
        length = len(base) + len(subfolder)
        if length == 0 or length > len(path):
            prefix, suffix = os.path.splitext(path)
        else:
            prefix, suffix = path[:length], path[length:]
        if not suffix or os.sep in suffix:
            raise ValueError('Ambiguous companion suffix')
        language = os.path.splitext(prefix)[1][1:]
        if suffix[1:] in helpers.subtitle_extensions and language in subtitles.subtitle_code_filter():
            suffix = '.' + language + suffix
        yield target.replace(parent, parent + subfolder) + suffix


class _RenameBatch(object):
    """Request-local ownership and companion index with live validation across moves."""

    def __init__(self, series):
        self.series = series
        self.identity = series.indexer, series.series_id
        self.root = series.location
        self.con = db.DBConnection()
        self.reserved = set()
        self.batch_paths = set()
        self.index = AssociationIndex()
        self._pending_targets = []
        self._discover_series()

    def _version(self):
        # Other connections change data_version; Medusa threads share one connection.
        row = self.con.selectOne('SELECT data_version, total_changes() AS changes FROM pragma_data_version')
        return row['data_version'], row['changes']

    def _series_rows(self):
        # Read only this series' rows (O(series_size)), including unlocated rows for duplicate checks.
        after = None
        while True:
            clause = '' if after is None else 'episode_id > ? AND '
            args = () if after is None else (after,)
            rows = self.con.select(
                # Episode.get_sql writes the full row. Snapshot all fields so
                # rediscovery vetoes stale groups without per-episode reloads.
                'SELECT * FROM tv_episodes WHERE ' + clause +
                'indexer = ? AND showid = ? ORDER BY episode_id LIMIT ?',
                args + self.identity + (_PAGE_SIZE,))
            yield from rows
            if len(rows) < _PAGE_SIZE:
                break
            after = rows[-1]['episode_id']

    def _check_foreign_paths(self, paths):
        # Stream one snapshot without installing a callback on the shared
        # connection. Decode TEXT and BLOB aliases identically, once per row.
        with db.db_locks[self.con.filename]:
            cursor = self.con.connection.cursor()
            try:
                cursor.row_factory = None
                cursor.execute(
                    'SELECT CAST(location AS BLOB) FROM tv_episodes WHERE indexer IS NOT ? OR showid IS NOT ?',
                    self.identity)
                while True:
                    rows = cursor.fetchmany(_PAGE_SIZE)
                    if not rows:
                        break
                    for raw, in rows:
                        if raw:
                            key = _norm_path(db.DBConnection._unicode_text_factory(raw))
                            if key in paths:
                                self.owners[key] = None
            finally:
                cursor.close()

    def _discover_series(self):
        self.version = self._version()
        self.expected = {}
        self.owners = {}
        self.selectors = {}
        for row in self._series_rows():
            if row['location']:
                owners = self.owners.setdefault(_norm_path(row['location']), [])
                if owners is not None:
                    owners.append(row)
            keys = [(row['season'], row['episode'])]
            if self.series.is_anime and row['absolute_number']:
                keys.append(('absolute', row['absolute_number']))
            if isinstance(row['airdate'], int) and row['airdate'] > 1:
                keys.append(('date', row['airdate']))
            for key in keys:
                self.selectors[key] = None if key in self.selectors else row

    def _discover(self):
        self._discover_series()
        self._check_foreign_paths(self.batch_paths)

    def _current(self):
        # Never infer which rows changed from a counter alone. Every expected row
        # must have changed from the old source to the previously unowned target.
        # Prove that by primary key, then check the entire change budget. Any
        # extra write (including rollback) or independent commit requires rediscovery.
        if not self.expected:
            return self._version() == self.version
        external, local = self.version
        expected_version = external, local + len(self.expected)
        ids = list(self.expected)
        for start in range(0, len(ids), _PAGE_SIZE):
            chunk = ids[start:start + _PAGE_SIZE]
            rows = self.con.select(
                'SELECT ' + _OWNER_COLUMNS + ', total_changes() AS changes, '
                '(SELECT data_version FROM pragma_data_version) AS version '
                'FROM tv_episodes WHERE episode_id IN (' + ','.join('?' for _ in chunk) + ')', chunk)
            if len(rows) != len(chunk):
                return False
            for row in rows:
                if (row.pop('version'), row.pop('changes')) != expected_version:
                    return False
                expected = self.expected[row['episode_id']]
                if any(expected[column] != value for column, value in row.items()):
                    return False
        self.version = expected_version
        self.expected = {}
        return True

    def _group(self, key):
        row = self.selectors.get(key)
        if not row or not row['location']:
            return []
        owners = self.owners.get(_norm_path(row['location']))
        if not owners or any(self.selectors.get((item['season'], item['episode'])) != item for item in owners):
            return []
        return [row] + sorted((item for item in owners if item != row),
                              key=lambda item: (item['season'], item['episode']))

    def _resolve_episode(self, row):
        season, ep_num = row['season'], row['episode']
        cached = self.series.episodes.get(season, {}).get(ep_num)
        if cached is not None:
            if not cached.dirty and cached.location == row['location'] and cached.name == row['name']:
                return cached
        # Previewing a later group must not populate the shared episode cache.
        return Episode(self.series, season, ep_num)

    def _guard(self, key, group, before, episode, destination, companions):
        source = group[0]['location']
        try:
            if (self.root != self.series.location or self.identity != (self.series.indexer, self.series.series_id)
                    or _file_stamp(source) != before or not os.path.isabs(source)):
                return False
            stamps = [before] + [_file_stamp(path) for path in companions]
            if not self.index.validate_for(source, companions):
                self.index.invalidate()
                return False
            objects = [episode] + episode.related_episodes
            actual = {(ep.season, ep.episode, ep.location) for ep in objects if ep.series is self.series}
            if len(objects) != len(group) or episode.location != source or actual != {
                    (row['season'], row['episode'], row['location']) for row in group}:
                return False
            for path in {row['location'] for row in group}.union(companions):
                _validate_inside_show_dir(path, self.root)
            if not helpers.has_media_extension(source):
                return False
            if companions and source != os.path.abspath(source):
                return False  # Raw suffix offsets would disagree with absolute companion paths.
            targets = list(_rename_targets(source, destination, companions))
            for path in targets:
                _validate_inside_show_dir(path, self.root, allow_missing_leaf=True)
                if os.path.lexists(path):
                    return False
        except (OSError, ValueError, OrganizeConflictError):
            self.index.invalidate()
            return False
        paths = {_norm_path(path) for path in targets + companions}
        if len(paths) != len(targets) + len(companions) or paths & self.reserved:
            return False
        # Discovery is only a hint: new companions or naming changes must
        # also be checked, and a changed DB invalidates the entire batch.
        uncovered = (paths | {_norm_path(source)}) - self.batch_paths
        self.batch_paths.update(uncovered)
        if not self._current():
            self._discover()
            if self._version() != self.version:
                return False
        elif uncovered:
            self._check_foreign_paths(uncovered)
            if self._version() != self.version:
                self._discover()
                if self._version() != self.version:
                    return False
        if self._group(key) != group or any(path in self.owners for path in paths):
            return False
        self.reserved.update(paths)
        self._pending_targets = list(zip([source] + companions, targets, stamps))
        return True

    def _publish_cache(self, group, previews, destination):
        # Re-read the live cache, not the detached previews. A waiting save
        # may already own cached.lock, so do not take it under episode_write_lock.
        for row, preview in zip(group, previews):
            cached = self.series.episodes.get(row['season'], {}).get(row['episode'])
            if cached is not None:
                if cached.dirty and cached._location != row['location']:
                    # Keep the old guard on a competing local replacement.
                    continue
                values = {'location': destination, 'file_size': preview.file_size,
                          'hasnfo': preview.hasnfo, 'hastbn': preview.hastbn}
                baseline = cached.__dict__.get('_write_baseline', {})
                for field, value in list(values.items()):
                    if field != 'location' and cached.dirty and getattr(cached, field) != baseline.get(field):
                        del values[field]
                        continue
                    object.__setattr__(cached, '_location' if field == 'location' else field, value)
                cached._accept_fields(values)

    def _publish(self, key, group, objects, cleanup):
        moves = self._pending_targets
        source, destination, _ = moves[0]
        expected = {row['episode_id']: dict(row, location=destination) for row in group}
        try:
            with publish_group(self.root, moves, cleanup) as (verify, created_dirs, state):
                # No SQLite write lock during copies. Revalidate a changed snapshot before BEGIN.
                if self._version() != self.version:
                    self._discover()
                    paths = [target for _, target, _ in moves] + [src for src, _, _ in moves[1:]]
                    if (self.root != self.series.location or self.identity != (self.series.indexer, self.series.series_id)
                            or self._group(key) != group or any(_norm_path(path) in self.owners for path in paths)):
                        raise db.StaleRecordError('Rename ownership changed')
                previews = []
                updates = []
                for row, obj in zip(group, objects):
                    preview = copy(obj)
                    preview.location = destination
                    preview.check_for_meta_files(save=False)
                    previews.append(preview)
                    identity = (row['episode_id'],) + self.identity + (row['season'], row['episode'])
                    updates.append((
                        'UPDATE tv_episodes SET location = ?, file_size = ?, hasnfo = ?, hastbn = ? '
                        'WHERE episode_id = ? AND indexer = ? AND showid = ? AND season = ? AND episode = ? '
                        'AND location = ?',
                        (destination, preview.file_size, preview.hasnfo, preview.hastbn) + identity + (row['location'],)))

                # SQLite counts even rolled-back writes. Only credit a full, verified
                # attempt when COMMIT is busy; never adopt the live counter on retry.
                verified = 0

                def check(connection, written):
                    nonlocal verified
                    # DBConnection.select would commit the transaction. Use this raw snapshot throughout.
                    version = connection.execute('SELECT data_version FROM pragma_data_version').fetchone()
                    external, local = self.version
                    if version['data_version'] != external or connection.total_changes != local + verified + written * len(group):
                        raise db.StaleRecordError('Concurrent write during rename')
                    if written:
                        for row, preview in zip(group, previews):
                            saved = connection.execute(
                                'SELECT location, file_size, hasnfo, hastbn FROM tv_episodes '
                                'WHERE episode_id = ? AND indexer = ? AND showid = ? AND season = ? AND episode = ?',
                                (row['episode_id'],) + self.identity + (row['season'], row['episode'])).fetchone()
                            if (not saved or saved['location'] != destination or
                                    saved['file_size'] != preview.file_size or
                                    bool(saved['hasnfo']) != bool(preview.hasnfo) or
                                    bool(saved['hastbn']) != bool(preview.hastbn)):
                                raise db.StaleRecordError('Rename not persisted')
                    verify()
                    if written:
                        verified += len(group)

                with episode_write_lock(*self.identity):
                    self.con.mass_action(updates, expected_rowcount=1, transaction_check=check)
                    state['committed'] = True
                    self.series._rename_generation = getattr(self.series, '_rename_generation', 0) + 1
                    self._publish_cache(group, previews, destination)
                external, local = self.version
                self.version = external, local + verified - len(group)
        except (OSError, OrganizeConflictError, ValueError, db.StaleRecordError) as error:
            self.index.invalidate()
            log.warning('Rename of {source} failed: {error!r}', {'source': source, 'error': error})
            return

        self.expected = expected
        self.series.invalidate_prev_airdate()
        if state['retired']:
            self.index.apply_moves([(src, target) for src, target, _ in moves], captures=state['captures'])
        else:
            self.index.invalidate()
        for directory in created_dirs:
            notifiers.synoindex_notifier.addFolder(directory)
        notifiers.synoindex_notifier.move_file(source, destination)

    def run(self, slugs):
        """Freeze requested groups before writes; fresh reads may veto but never retarget them."""
        plans = {}
        for slug in slugs:
            number = EpisodeNumber.from_slug(slug, strict=True)
            if isinstance(number, RelativeNumber):
                key = number.season, number.episode
            elif isinstance(number, AbsoluteNumber):
                key = 'absolute', number.episode
            elif isinstance(number, AirByDateNumber):
                key = 'date', number.air_date.toordinal()
            else:
                continue
            row = self.selectors.get(key)
            if row and row['location']:
                path = _norm_path(row['location'])
                if path not in plans:
                    plans[path] = key, self._group(key)

        ready = []
        upfront_paths = []
        for key, group in plans.values():
            if not group:
                continue
            try:
                before = _file_stamp(group[0]['location'])
            except (OSError, ValueError):
                continue
            objects = [self._resolve_episode(row) for row in group]
            episode = objects[0]
            previous = episode.related_episodes
            episode.related_episodes = objects[1:]
            upfront_paths.append(group[0]['location'])
            try:
                ext = os.path.splitext(group[0]['location'])[1]
                source = group[0]['location']
                destination = os.path.normpath(os.path.join(self.root, episode.proper_path())) + ext
                upfront_paths.append(destination)
                # Include possible sidecars before the scan. Episode.rename
                # still decides which candidates actually move at guard time.
                _validate_inside_show_dir(source, self.root)
                stem = os.path.splitext(os.path.basename(source))[0].lower()
                candidates, _, _ = self.index.lookup(source, stem, True)
                upfront_paths.extend(candidates)
                upfront_paths.extend(_rename_targets(source, destination, candidates))
            except Exception:
                pass
            finally:
                episode.related_episodes = previous
            ready.append((key, group, before, objects))

        if ready:
            self.batch_paths = {_norm_path(path) for path in upfront_paths}
            self._check_foreign_paths(self.batch_paths)
            if self._version() != self.version:
                self._discover()

        with defer_rename_cleanup(self.root) as cleanup:
            for key, group, before, objects in ready:
                self.index.refresh_if_stale()
                episode = objects[0]
                previous = episode.related_episodes
                episode.related_episodes = objects[1:]
                try:
                    episode.rename(
                        guard=partial(self._guard, key, group, before),
                        association_index=self.index,
                        publish=partial(self._publish, key, group, objects, cleanup),
                    )
                finally:
                    episode.related_episodes = previous


class SeriesOperationHandler(BaseRequestHandler):
    """Operation request handler for series."""

    #: parent resource handler
    parent_handler = SeriesHandler
    #: resource name
    name = 'operation'
    #: identifier
    identifier = None
    #: path param
    path_param = None
    #: allowed HTTP methods
    allowed_methods = ('POST', )

    def post(self, series_slug):
        """Query series information.

        :param series_slug: series slug. E.g.: tvdb1234
        """
        series_identifier = SeriesIdentifier.from_slug(series_slug)
        if not series_identifier:
            return self._bad_request('Invalid series slug')

        series = Series.find_by_identifier(series_identifier)
        if not series:
            return self._not_found('Series not found')

        data = json_decode(self.request.body)
        if not data or not all([data.get('type')]):
            return self._bad_request('Invalid request body')

        if data['type'] == 'ARCHIVE_EPISODES':
            if series.set_all_episodes_archived(final_status_only=True):
                return self._created()
            return self._no_content()

        if data['type'] == 'TEST_RENAME':
            try:
                series.validate_location  # @UnusedVariable
            except ShowDirectoryNotFoundException:
                return self._bad_request("Can't rename episodes when the show dir is missing.")

            filter_season = data.get('season')

            ep_obj_list = series.get_all_episodes(has_location=True, season=filter_season, for_rename=True)
            ep_obj_list = [x for x in ep_obj_list if x.location]
            ep_obj_rename_list = []
            for ep_obj in ep_obj_list:
                has_already = False
                for check in ep_obj.related_episodes + [ep_obj]:
                    if check in ep_obj_rename_list:
                        has_already = True
                        break
                if not has_already:
                    ep_obj_rename_list.append(ep_obj)

            if ep_obj_rename_list:
                ep_obj_rename_list.reverse()
            return self._ok(data=[
                {**ep_obj.to_json(detailed=True), **{'selected': False}} for ep_obj in ep_obj_rename_list
            ])

        if data['type'] == 'RENAME_EPISODES':
            episodes = data.get('episodes', [])
            if not episodes:
                return self._bad_request('You must provide at least one episode')

            try:
                series.validate_location  # @UnusedVariable
            except ShowDirectoryNotFoundException:
                return self._bad_request("Can't rename episodes when the show dir is missing.")

            if not publication_supported():
                return self._bad_request('Safe episode rename requires Linux with /proc/self/fd.')
            batch = _RenameBatch(series)
            with batch.index.rename_session():
                batch.run(episodes)
            return self._created()

        if data['type'] == 'ORGANIZE_SEASON_FOLDERS':
            """Move episodes into season subdirectories without renaming files.

            Enables seasonFolders on the series (if not already enabled) and
            moves all downloaded episode files into Season XX/ subdirectories,
            preserving the original filenames. Also moves associated files
            (subtitles, etc.).

            Plex struggles with multi-season anime in flat directories.
            Organizing into season subdirs fixes Plex detection issues.
            """
            try:
                series.validate_location  # @UnusedVariable
            except ShowDirectoryNotFoundException:
                return self._bad_request("Can't organize season folders when the show dir is missing.")

            if not os.path.isdir(series.location):
                return self._bad_request("Can't organize season folders when the show dir is missing.")

            try:
                result = organize_season_folders(series)
            except OrganizeConflictError as error:
                return self.api_response(409, data={
                    'error': error.message,
                    'seasonFoldersEnabled': bool(series.season_folders),
                    'moved': [],
                    'errors': error.errors,
                    'unmappedLeftovers': error.unmapped_leftovers,
                    'metadataErrors': [],
                })
            except OrganizeExecutionError as error:
                return self.api_response(500, data={
                    'error': error.message,
                    'seasonFoldersEnabled': bool(series.season_folders),
                    'moved': [],
                    'errors': error.errors,
                    'unmappedLeftovers': error.unmapped_leftovers,
                    'metadataErrors': [],
                })

            # Push WebSocket update only after disk and DB changes are committed
            msg = ws.Message('showUpdated', series.to_json(detailed=False))
            msg.push()

            return self._ok(data=result)

        # This might also be moved to /notifications/kodi/update?showslug=..
        if data['type'] == 'UPDATE_KODI':
            series_name = quote_plus(series.name.encode('utf-8'))

            if app.KODI_UPDATE_ONLYFIRST:
                host = app.KODI_HOST[0].strip()
            else:
                host = ', '.join(app.KODI_HOST)

            if notifiers.kodi_notifier.update_library(series_name=series_name):
                ui.notifications.message(f'Library update command sent to KODI host(s): {host}')
            else:
                ui.notifications.error(f'Unable to contact one or more KODI host(s): {host}')

            return self._created()

        return self._bad_request('Invalid operation')
