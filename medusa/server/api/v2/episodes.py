# coding=utf-8
"""Request handler for series and episodes."""
from __future__ import unicode_literals

import logging
import re
import sqlite3
from datetime import date, datetime
from operator import methodcaller

from medusa import app, db, ws
from medusa.common import (
    ARCHIVED,
    DOWNLOADED,
    FAILED,
    IGNORED,
    INVALID,
    Quality,
    SKIPPED,
    SNATCHED,
    SNATCHED_BEST,
    SNATCHED_PROPER,
    SUBTITLED,
    UNAIRED,
    WANTED,
)
from medusa.helper.exceptions import EpisodeDeletedException
from medusa.logger.adapters.style import BraceAdapter
from medusa.server.api.v2.base import (
    BaseRequestHandler,
    BooleanField,
    IntegerField,
)
from medusa.server.api.v2.series import SeriesHandler
from medusa.tv.episode import (
    AbsoluteNumber,
    AirByDateNumber,
    EpisodeNumber,
    RelativeNumber,
    _get_episode_with_optional_db_only,
)
from medusa.tv.series import Series, SeriesIdentifier

from six import integer_types, iteritems, string_types, text_type
from six.moves import collections_abc

from tornado.escape import json_decode

log = BraceAdapter(logging.getLogger(__name__))
log.logger.addHandler(logging.NullHandler())


def _air_date_sort_key(episode):
    """Return the serialized airDate sort key without serializing the episode."""
    return episode.air_date or text_type(datetime.min)


# Targets exposed by the Web UI episode-status dialog.
_ALLOWED_STATUS_TARGETS = frozenset((WANTED, DOWNLOADED, SKIPPED, ARCHIVED, IGNORED, FAILED))
# Source statuses offered by the Web UI dialog (all positive statuses except Unaired).
_UI_SOURCE_STATUSES = frozenset((
    SNATCHED, WANTED, DOWNLOADED, SKIPPED, ARCHIVED, IGNORED,
    SNATCHED_PROPER, SUBTITLED, FAILED, SNATCHED_BEST,
))
# The Web UI only offers Failed for these source statuses.
_FAILED_STATUS_SOURCES = frozenset((
    SNATCHED, SNATCHED_PROPER, SNATCHED_BEST, DOWNLOADED, ARCHIVED,
))


_SERIES_SLUG_PATTERN = re.compile(r'([a-z]+)([0-9]+)\Z')
_MAX_SERIES_SLUG_LENGTH = 32
_MAX_EPISODE_SLUG_LENGTH = 32
_MAX_SQLITE_INTEGER = 2 ** 63 - 1


def _series_identifier_from_slug(slug):
    """Parse a complete, representable series slug without trailing junk."""
    if not isinstance(slug, string_types) or not slug or len(slug) > _MAX_SERIES_SLUG_LENGTH:
        return None
    match = _SERIES_SLUG_PATTERN.match(slug)
    if not match or len(match.group(2)) > 19:
        return None
    try:
        series_id = int(match.group(2))
        identifier = SeriesIdentifier.from_slug(slug)
    except (TypeError, ValueError, OverflowError):
        return None
    if series_id < 0 or series_id > _MAX_SQLITE_INTEGER:
        return None
    if not identifier or identifier.slug != slug:
        return None
    return identifier


def _episode_number_from_slug(slug):
    """Parse a complete episode slug without accepting trailing junk or huge ids."""
    if not isinstance(slug, string_types) or not slug or len(slug) > _MAX_EPISODE_SLUG_LENGTH:
        return None
    try:
        episode_number = EpisodeNumber.from_slug(slug, strict=True)
    except (TypeError, ValueError, OverflowError):
        return None
    if not episode_number:
        return None
    if isinstance(episode_number, RelativeNumber):
        if not (0 <= episode_number.season <= _MAX_SQLITE_INTEGER and
                0 <= episode_number.episode <= _MAX_SQLITE_INTEGER):
            return None
    elif isinstance(episode_number, AbsoluteNumber):
        if not 0 <= episode_number.episode <= _MAX_SQLITE_INTEGER:
            return None
    return episode_number


def _is_valid_status(value, current_status):
    """Return whether value is an allowed status transition for this episode."""
    if not (isinstance(value, integer_types) and not isinstance(value, bool)):
        return False
    if value not in _ALLOWED_STATUS_TARGETS:
        return False
    # MCP set_episode_status may move an Unaired episode to Wanted.
    if value == WANTED and current_status == UNAIRED:
        return True
    if current_status not in _UI_SOURCE_STATUSES:
        return False
    if value == ARCHIVED:
        return current_status == DOWNLOADED
    if value == FAILED:
        return app.USE_FAILED_DOWNLOADS and current_status in _FAILED_STATUS_SOURCES
    return True


def _is_valid_quality(value):
    """Return whether value is a renderable single episode quality value."""
    return (
        isinstance(value, integer_types) and not isinstance(value, bool)
        and value in Quality.qualityStrings
    )


def _find_existing_episode(series, episode_number):
    """Return an existing DB-backed episode without constructing unsaved rows."""
    if isinstance(episode_number, RelativeNumber):
        query = (
            'SELECT season, episode FROM tv_episodes '
            'WHERE indexer = ? AND showid = ? AND season = ? AND episode = ?'
        )
        args = [series.indexer, series.series_id, episode_number.season, episode_number.episode]
    elif isinstance(episode_number, AbsoluteNumber):
        # Match Series.get_episode eligibility: only anime with a positive absolute number.
        if not series.is_anime or episode_number.episode <= 0:
            return None
        query = (
            'SELECT season, episode FROM tv_episodes '
            'WHERE indexer = ? AND showid = ? AND absolute_number = ?'
        )
        args = [series.indexer, series.series_id, episode_number.episode]
    elif isinstance(episode_number, AirByDateNumber):
        if episode_number.air_date.toordinal() == 1:  # Unknown airdate in the model.
            return None
        query = (
            'SELECT season, episode FROM tv_episodes '
            'WHERE indexer = ? AND showid = ? AND airdate = ?'
        )
        args = [series.indexer, series.series_id, episode_number.air_date.toordinal()]
    else:
        return None

    rows = db.DBConnection().select(query, args)
    if len(rows) != 1:
        return None

    season = int(rows[0]['season'])
    episode = int(rows[0]['episode'])
    cached = series.episodes.get(season, {}).get(episode)
    if cached is not None:
        return cached
    return series.get_episode(season=season, episode=episode)


def _persisted_state_from_row(row):
    """Build the authoritative patch state from one SQLite episode row."""
    return {
        'status': INVALID if row['status'] is None else int(row['status']),
        'quality': Quality.NA if row['quality'] is None else int(row['quality']),
        'watched': bool(row['watched']),
        'absolute_number': row['absolute_number'],
        'airdate': date.fromordinal(int(row['airdate'] or 1)),
        # Use the original SQLite values for compare-and-swap, not model defaults.
        '_raw': [row[field] for field in ('status', 'quality', 'watched', 'absolute_number', 'airdate')],
    }


def _load_persisted_episode_state(series, episode):
    """Return persisted write fields and alternate selectors for one episode row."""
    rows = db.DBConnection().select(
        'SELECT status, quality, watched, absolute_number, airdate FROM tv_episodes '
        'WHERE indexer = ? AND showid = ? AND season = ? AND episode = ?',
        [series.indexer, series.series_id, episode.season, episode.episode]
    )
    if len(rows) != 1:
        return None
    return _persisted_state_from_row(rows[0])


def _find_existing_episode_with_state(series, episode_number):
    """Resolve one batch selector and its persisted state with one SQL read."""
    identity_count = (
        'SELECT COUNT(*) FROM tv_episodes AS duplicate '
        'WHERE duplicate.indexer = tv_episodes.indexer '
        'AND duplicate.showid = tv_episodes.showid '
        'AND duplicate.season = tv_episodes.season '
        'AND duplicate.episode = tv_episodes.episode'
    )
    fields = 'season, episode, status, quality, watched, absolute_number, airdate, ({0}) AS identity_count'.format(
        identity_count
    )
    if isinstance(episode_number, RelativeNumber):
        query = (
            'SELECT {fields} FROM tv_episodes '
            'WHERE indexer = ? AND showid = ? AND season = ? AND episode = ?'
        ).format(fields=fields)
        args = [series.indexer, series.series_id, episode_number.season, episode_number.episode]
    elif isinstance(episode_number, AbsoluteNumber):
        if not series.is_anime or episode_number.episode <= 0:
            return None, None
        query = (
            'SELECT {fields} FROM tv_episodes '
            'WHERE indexer = ? AND showid = ? AND absolute_number = ?'
        ).format(fields=fields)
        args = [series.indexer, series.series_id, episode_number.episode]
    elif isinstance(episode_number, AirByDateNumber):
        if episode_number.air_date.toordinal() == 1:
            return None, None
        query = (
            'SELECT {fields} FROM tv_episodes '
            'WHERE indexer = ? AND showid = ? AND airdate = ?'
        ).format(fields=fields)
        args = [series.indexer, series.series_id, episode_number.air_date.toordinal()]
    else:
        return None, None

    rows = db.DBConnection().select(query, args)
    if len(rows) != 1 or int(rows[0]['identity_count']) != 1:
        return None, None
    row = rows[0]
    season, episode = int(row['season']), int(row['episode'])
    persisted_state = _persisted_state_from_row(row)
    cached = series.episodes.get(season, {}).get(episode)
    if cached is not None:
        return cached, persisted_state
    resolved = _get_episode_with_optional_db_only(
        series, True, season=season, episode=episode
    )
    if not resolved:
        return None, None
    return resolved, persisted_state


def _persist_episode_patch(series, episode, persisted_state, accepted, selector):
    """Apply one narrow conditional UPDATE; return outcome and committed state."""
    updates = {}
    if 'status' in accepted:
        updates['status'] = int(accepted['status'])
    if 'quality' in accepted:
        updates['quality'] = int(accepted['quality'])
    if 'watched' in accepted:
        updates['watched'] = int(bool(accepted['watched']))

    assignments = ', '.join('{0} = ?'.format(column) for column in updates)
    query = (
        'UPDATE tv_episodes SET ' + assignments +
        ' WHERE indexer = ? AND showid = ? AND season = ? AND episode = ?'
        ' AND status IS ? AND quality IS ? AND watched IS ? AND absolute_number IS ? AND airdate IS ?'
    )
    args = list(updates.values()) + [
        series.indexer, series.series_id, episode.season, episode.episode,
    ] + persisted_state['_raw']
    # A selector can be reassigned or become ambiguous after lookup. Verify
    # both the binding and its uniqueness within the same SQLite statement.
    if isinstance(selector, (AbsoluteNumber, AirByDateNumber)):
        if isinstance(selector, AbsoluteNumber):
            column, value = 'absolute_number', selector.episode
        else:
            column, value = 'airdate', selector.air_date.toordinal()
        query += (
            ' AND {0} = ? AND (SELECT COUNT(*) FROM tv_episodes '
            'WHERE indexer = ? AND showid = ? AND {0} = ?) = 1'
        ).format(column)
        args.extend([value, series.indexer, series.series_id, value])
    connection = db.DBConnection()
    try:
        connection.mass_action([[query, args]], expected_rowcount=1)
    except db.StaleRecordError:
        if _load_persisted_episode_state(series, episode) is None:
            return 'missing', None
        return 'conflict', None

    new_state = dict(persisted_state)
    new_state.update(updates)
    new_state['watched'] = bool(new_state['watched'])
    return 'ok', new_state


def _sync_cached_episode(episode, state, accepted):
    """Refresh committed patch fields on the cached episode without losing dirty edits."""
    was_dirty = episode.__dict__.get('_TV__dirty', False)
    fields = episode.PATCH_STATE_FIELDS
    baseline = episode.__dict__.get('_patch_baseline')
    for index, field in enumerate(fields):
        # A pending title edit does not make stale quality or watched values local edits.
        if (not was_dirty or field in accepted
                or (baseline is not None and getattr(episode, field) == baseline[index])):
            setattr(episode, field, state[field])
    episode._patch_baseline = tuple(state[field] for field in fields)
    if '_write_baseline' in episode.__dict__:
        values = {field: state[field] for field in fields}
        values['airdate'] = values['airdate'].toordinal()
        raw = dict(zip(fields, state['_raw']))
        raw.update({field: values[field] for field in accepted})
        episode._accept_fields(values, raw)
    episode.__dict__['_TV__dirty'] = was_dirty


class EpisodeHandler(BaseRequestHandler):
    """Episodes request handler."""

    #: parent resource handler
    parent_handler = SeriesHandler
    #: resource name
    name = 'episodes'
    #: identifier
    identifier = ('episode_slug', r'[\w-]+')
    #: path param
    path_param = ('path_param', r'\w+')
    #: allowed HTTP methods
    allowed_methods = ('GET', 'PATCH', 'DELETE',)

    def get(self, series_slug, episode_slug, path_param):
        """Query episode information.

        :param series_slug: series slug. E.g.: tvdb1234
        :param episode_number:
        :param path_param:
        """
        series_identifier = _series_identifier_from_slug(series_slug)
        if not series_identifier:
            return self._bad_request('Invalid series slug')

        series = Series.find_by_identifier(series_identifier)
        if not series:
            return self._not_found('Series not found')

        if not episode_slug:
            detailed = self._parse_boolean(self.get_argument('detailed', default=False))
            season = self._parse(self.get_argument('season', None), int)
            episodes = series.get_all_episodes(season=season)
            return self._paginate(
                episodes,
                sort='airDate',
                sort_keys={'airDate': _air_date_sort_key},
                serialize=methodcaller('to_json', detailed=detailed),
            )

        episode_number = _episode_number_from_slug(episode_slug)
        if not episode_number:
            return self._bad_request('Invalid episode number')

        episode = _find_existing_episode(series, episode_number)
        if not episode:
            return self._not_found('Episode not found')

        detailed = self._parse_boolean(self.get_argument('detailed', default=True))
        data = episode.to_json(detailed=detailed)
        if path_param:
            if path_param == 'metadata':
                data = episode.metadata() if episode.is_location_valid() else {}
            elif path_param in data:
                data = data[path_param]
            else:
                return self._bad_request("Invalid path parameter '{0}'".format(path_param))

        return self._ok(data=data)

    def patch(self, series_slug, episode_slug=None, path_param=None):
        """Patch episode."""
        series_identifier = _series_identifier_from_slug(series_slug)
        if not series_identifier:
            return self._bad_request('Invalid series slug')

        series = Series.find_by_identifier(series_identifier)
        if not series:
            return self._not_found('Series not found')

        try:
            data = json_decode(self.request.body)
        except (TypeError, ValueError):
            return self._bad_request('Invalid episode patch data')

        # Multi-patch request
        if not episode_slug:
            return self._patch_multi(series, data)

        episode_number = _episode_number_from_slug(episode_slug)
        if not episode_number:
            return self._bad_request('Invalid episode number')

        episode = _find_existing_episode(series, episode_number)
        if not episode:
            return self._not_found('Episode not found')

        persisted_state = _load_persisted_episode_state(series, episode)
        if persisted_state is None:
            return self._not_found('Episode not found')

        accepted, rejected = self._patch_episode(episode, data, persisted_state['status'])
        if rejected or not accepted:
            rejected_data = rejected if rejected else data
            log.warning(
                'Episode patch for {episode} rejected {items!r}',
                {'episode': episode.identifier, 'items': rejected_data},
            )
            return self._bad_request('Invalid episode patch: {0}'.format(rejected_data))

        outcome, new_state = _persist_episode_patch(series, episode, persisted_state, accepted, episode_number)
        if outcome == 'missing':
            return self._not_found('Episode not found')
        if outcome == 'conflict':
            return self._conflict('Episode changed while applying patch')

        series.invalidate_prev_airdate()
        _sync_cached_episode(episode, new_state, accepted)
        ws.Message('episodeUpdated', episode.to_json()).push()

        return self._ok(data=accepted)

    def _patch_multi(self, series, request_data):
        """Patch multiple episodes."""
        if not isinstance(request_data, collections_abc.Mapping) or not request_data:
            return self._bad_request('Invalid episode patch data')

        statuses = {}

        for slug, data in iteritems(request_data):
            rejected_data = data if isinstance(data, collections_abc.Mapping) else {'value': data}
            episode_number = _episode_number_from_slug(slug)
            if not episode_number:
                statuses[slug] = {'status': 400, 'accepted': {}, 'rejected': rejected_data}
                continue

            episode, persisted_state = _find_existing_episode_with_state(series, episode_number)
            if not episode or persisted_state is None:
                statuses[slug] = {'status': 404, 'accepted': {}, 'rejected': rejected_data}
                continue

            accepted, rejected = self._patch_episode(episode, data, persisted_state['status'])
            if rejected or not accepted:
                rejected_items = rejected if rejected else rejected_data
                log.warning(
                    'Episode patch for {episode} rejected {items!r}',
                    {'episode': episode.identifier, 'items': rejected_items},
                )
                statuses[slug] = {'status': 400, 'accepted': {}, 'rejected': rejected_items}
                continue

            try:
                outcome, new_state = _persist_episode_patch(series, episode, persisted_state, accepted, episode_number)
            except sqlite3.DatabaseError:
                # mass_action rolled back this row; do not publish it or skip later rows.
                log.exception('Episode batch update failed')
                statuses[slug] = {'status': 500, 'accepted': {}, 'rejected': rejected_data}
                continue
            if outcome == 'missing':
                statuses[slug] = {'status': 404, 'accepted': {}, 'rejected': rejected_data}
                continue
            if outcome == 'conflict':
                log.warning(
                    'Episode patch for {episode} conflicted with a concurrent change',
                    {'episode': episode.identifier},
                )
                statuses[slug] = {'status': 409, 'accepted': {}, 'rejected': rejected_data}
                continue

            series.invalidate_prev_airdate()
            _sync_cached_episode(episode, new_state, accepted)
            ws.Message('episodeUpdated', episode.to_json()).push()

            statuses[slug] = {'status': 200, 'accepted': accepted, 'rejected': {}}

        return self._multi_status(data=statuses)

    @staticmethod
    def _episode_patch_fields(episode, current_status=None):
        """Return the supported patch fields for an episode."""
        current_status = episode.status if current_status is None else current_status
        return {
            'status': IntegerField(
                episode, 'status',
                validator=lambda value: _is_valid_status(value, current_status),
            ),
            'quality': IntegerField(episode, 'quality', validator=_is_valid_quality),
            'watched': BooleanField(episode, 'watched'),
        }

    @classmethod
    def _patch_episode(cls, episode, data, current_status=None):
        """Validate one episode patch against authoritative state without mutating it.

        Return the accepted values and any rejected values. A rejected patch
        leaves the episode object and persisted row untouched.
        """
        if not isinstance(data, collections_abc.Mapping):
            return {}, {'value': data}

        if not data:
            return {}, {}

        # Validate raw flat structure before any field validation or flattening.
        for key, value in iteritems(data):
            if not isinstance(key, string_types):
                return {}, dict(data)
            if isinstance(value, (collections_abc.Mapping, list, tuple, set)):
                return {}, dict(data)

        patches = cls._episode_patch_fields(episode, current_status)
        accepted = {}
        rejected = {}
        for key, value in iteritems(data):
            patch_field = patches.get(key)
            if patch_field and patch_field.validator(value):
                accepted[key] = value
            else:
                rejected[key] = value

        if rejected or not accepted:
            return {}, dict(data)

        return accepted, {}

    def delete(self, series_slug, episode_slug, **kwargs):
        """Delete the episode."""
        if not series_slug:
            return self._method_not_allowed('Deleting multiple series are not allowed')

        identifier = _series_identifier_from_slug(series_slug)
        if not identifier:
            return self._bad_request('Invalid series identifier')

        series = Series.find_by_identifier(identifier)
        if not series:
            return self._not_found('Series not found')

        episode_number = _episode_number_from_slug(episode_slug)
        if not episode_number:
            return self._bad_request('Invalid episode number')

        episode = _find_existing_episode(series, episode_number)
        if not episode:
            return self._not_found('Episode not found')

        try:
            episode.delete_episode()
        except EpisodeDeletedException:
            return self._no_content()
        else:
            return self._conflict('Unable to delete episode')
