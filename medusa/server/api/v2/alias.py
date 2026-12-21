# coding=utf-8
"""Request handler for alias (scene exceptions)."""
from __future__ import unicode_literals

import re
from types import SimpleNamespace

from medusa import app, db, name_cache
from medusa.scene_exceptions import series_identity
from medusa.server.api.v2.base import BaseRequestHandler
from medusa.tv.series import SeriesIdentifier

from tornado.escape import json_decode

MAX_SEASON = 999
_SEASON_PATTERN = re.compile(r'^[+-]?\d+$')


def _parse_season(value):
    """Validate and normalize missing/null/all-season seasons to -1, preserving season 0."""
    if value is None:
        return -1
    if isinstance(value, bool):
        raise ValueError('Invalid season')
    if isinstance(value, int):
        season = value
    elif isinstance(value, str):
        text = value.strip()
        if not _SEASON_PATTERN.match(text):
            raise ValueError('Invalid season')
        season = int(text)
    else:
        raise ValueError('Invalid season')
    if season < -1 or season > MAX_SEASON:
        raise ValueError('Invalid season')
    return season if season >= 0 else -1


def _read_season(value):
    """Read a stored season safely, mapping legacy NULL/negative seasons to all-season None."""
    if value is None:
        return None
    try:
        season = int(value)
    except (TypeError, ValueError):
        return None
    return season if season >= 0 else None


def _safe_int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _row_value(row, key):
    return row.get(key) if hasattr(row, 'get') else row[key]


def _resolve_series(indexer, series_id):
    """Return the loaded series object when available, otherwise a minimal identity."""
    for series in app.showList or []:
        try:
            if series_identity(series) == (indexer, series_id):
                return series
        except (TypeError, ValueError, AttributeError):
            continue

    return SimpleNamespace(indexer=indexer, series_id=series_id, name=None)


def _invalidate_series_cache(series_obj):
    """Invalidate loaded alias snapshots and regenerate initialized search templates."""
    if hasattr(series_obj, '_aliases'):
        series_obj._aliases = set()
    search_templates = getattr(series_obj, '_search_templates', None)
    if search_templates is not None:
        search_templates.templates = search_templates.generate()


def _refresh_series(indexer, series_id, changed_titles=()):
    """Refresh the matcher and name cache for one affected series identity."""
    indexer = _safe_int(indexer)
    series_id = _safe_int(series_id)
    if indexer is None or series_id is None:
        return

    series_obj = _resolve_series(indexer, series_id)
    name_cache.refresh_name_cache_for_series(series_obj, changed_titles=changed_titles)
    _invalidate_series_cache(series_obj)


class AliasHandler(BaseRequestHandler):
    """Alias request handler."""

    #: resource name
    name = 'alias'
    #: identifier
    identifier = ('identifier', r'\d+')
    #: path param
    path_param = ('path_param', r'\w+')
    #: allowed HTTP methods
    allowed_methods = ('GET', 'POST', 'PUT', 'DELETE')

    def get(self, identifier, path_param):
        """Query scene_exception information."""
        main_db_con = db.DBConnection()
        sql_base = ('SELECT '
                    '  exception_id, '
                    '  indexer, '
                    '  series_id, '
                    '  title, '
                    '  season, '
                    '  custom '
                    'FROM scene_exceptions ')
        sql_where = []
        params = []

        if identifier is not None:
            sql_where.append('exception_id = ?')
            params += [identifier]
        else:
            series_slug = self.get_query_argument('series', None)
            series_identifier = SeriesIdentifier.from_slug(series_slug)

            if series_slug and not series_identifier:
                return self._bad_request('Invalid series')

            raw_season = self.get_query_argument('season', None)
            if raw_season is not None:
                try:
                    season = _parse_season(raw_season)
                except ValueError:
                    return self._bad_request('Invalid season')
            else:
                season = None
            exception_type = self.get_query_argument('type', None)
            episode_search_template = self.get_query_argument('episodetemplate', None)
            season_search_template = self.get_query_argument('seasontemplate', None)

            if exception_type and exception_type not in ('local', ):
                return self._bad_request('Invalid type')

            if series_identifier:
                sql_where.append('indexer = ?')
                sql_where.append('series_id = ?')
                params += [series_identifier.indexer.id, series_identifier.id]

            if season is not None:
                if season < 0:
                    # Treat legacy negative/NULL seasons as all-season rows.
                    sql_where.append('(season < 0 OR season IS NULL)')
                else:
                    sql_where.append('season = ?')
                    params += [season]

            if exception_type == 'local':
                sql_where.append('custom = ?')
                params += [1]

            if episode_search_template is not None:
                sql_where.append('episode_search_template = ?')
                params += [episode_search_template]

            if season_search_template is not None:
                sql_where.append('season_search_template = ?')
                params += [season_search_template]

        if sql_where:
            sql_base += ' WHERE ' + ' AND '.join(sql_where)

        sql_results = main_db_con.select(sql_base, params)

        data = []
        for item in sql_results:
            d = {}
            d['id'] = item['exception_id']
            d['series'] = SeriesIdentifier.from_id(item['indexer'], item['series_id']).slug
            d['name'] = item['title']
            d['season'] = _read_season(item['season'])
            d['type'] = 'local' if item['custom'] else None
            data.append(d)

        if not identifier:
            return self._paginate(data, sort='id')

        if not data:
            return self._not_found('Alias not found')

        data = data[0]
        if path_param:
            if path_param not in data:
                return self._bad_request('Invalid path parameter')
            data = data[path_param]

        return self._ok(data=data)

    def put(self, identifier, **kwargs):
        """Update alias information."""
        identifier = self._parse(identifier)
        if not identifier:
            return self._not_found('Invalid alias id')

        try:
            data = json_decode(self.request.body)
        except ValueError:
            return self._bad_request('Invalid JSON body')

        if (not isinstance(data, dict) or not all([data.get('id'), data.get('series'),
                                                   data.get('name'), data.get('type')])
                or data['id'] != identifier or data['type'] != 'local'):
            return self._bad_request('Invalid request body')

        series_identifier = SeriesIdentifier.from_slug(data.get('series'))
        if not series_identifier:
            return self._bad_request('Invalid series')

        try:
            season = _parse_season(data.get('season'))
        except ValueError:
            return self._bad_request('Invalid season')

        main_db_con = db.DBConnection()
        old_rows = main_db_con.select(
            'SELECT indexer, series_id, title, season FROM scene_exceptions WHERE exception_id = ?',
            [identifier]
        )
        if not old_rows:
            return self._not_found('Alias not found')
        old = old_rows[0]
        old_indexer = _row_value(old, 'indexer')
        old_series_id = _row_value(old, 'series_id')
        old_title = _row_value(old, 'title')
        old_season = _row_value(old, 'season')
        new_indexer = series_identifier.indexer.id
        new_series_id = series_identifier.id

        cursor = main_db_con.action(
            'UPDATE scene_exceptions'
            ' SET indexer = ?, series_id = ?, title = ?, season = ?, custom = 1'
            ' WHERE exception_id = ?'
            ' AND indexer IS ? AND series_id IS ? AND title IS ? AND season IS ?',
            [new_indexer, new_series_id, data['name'], season, identifier,
             old_indexer, old_series_id, old_title, old_season]
        )
        if cursor is None or cursor.rowcount != 1:
            return self._conflict('Alias was modified concurrently')

        old_indexer = _safe_int(old_indexer)
        old_series_id = _safe_int(old_series_id)
        if (old_indexer, old_series_id) == (new_indexer, new_series_id):
            _refresh_series(new_indexer, new_series_id, (old_title, data['name']))
        else:
            _refresh_series(old_indexer, old_series_id, (old_title,))
            _refresh_series(new_indexer, new_series_id, (data['name'],))

        return self._no_content()

    def post(self, identifier, **kwargs):
        """Add an alias."""
        if identifier is not None:
            return self._bad_request('Alias id should not be specified')

        try:
            data = json_decode(self.request.body)
        except ValueError:
            return self._bad_request('Invalid JSON body')

        if (not isinstance(data, dict) or not all([data.get('series'), data.get('name'),
                                                   data.get('type')])
                or 'id' in data or data['type'] != 'local'):
            return self._bad_request('Invalid request body')

        series_identifier = SeriesIdentifier.from_slug(data.get('series'))
        if not series_identifier:
            return self._bad_request('Invalid series')

        try:
            season = _parse_season(data.get('season'))
        except ValueError:
            return self._bad_request('Invalid season')

        main_db_con = db.DBConnection()
        cursor = main_db_con.action(
            'INSERT INTO scene_exceptions'
            ' (indexer, series_id, title, season, custom) '
            ' values (?,?,?,?,1)',
            [series_identifier.indexer.id,
             series_identifier.id,
             data['name'],
             season]
        )
        if cursor is None or cursor.rowcount != 1:
            return self._conflict('Unable to create alias')

        alias_id = cursor.lastrowid
        payload = {
            'id': alias_id,
            'series': series_identifier.slug,
            'name': data['name'],
            'season': _read_season(season),
            'type': 'local',
        }
        _refresh_series(series_identifier.indexer.id, series_identifier.id, (data['name'],))
        return self._created(data=payload, identifier=alias_id)

    def delete(self, identifier, **kwargs):
        """Delete an alias."""
        identifier = self._parse(identifier)
        if not identifier:
            return self._bad_request('Invalid alias id')

        main_db_con = db.DBConnection()
        old_rows = main_db_con.select(
            'SELECT indexer, series_id, title, season FROM scene_exceptions WHERE exception_id = ?',
            [identifier]
        )
        if not old_rows:
            return self._not_found('Alias not found')
        old = old_rows[0]
        old_indexer = _row_value(old, 'indexer')
        old_series_id = _row_value(old, 'series_id')
        old_title = _row_value(old, 'title')
        old_season = _row_value(old, 'season')

        cursor = main_db_con.action(
            'DELETE FROM scene_exceptions'
            ' WHERE exception_id = ?'
            ' AND indexer IS ? AND series_id IS ? AND title IS ? AND season IS ?',
            [identifier, old_indexer, old_series_id, old_title, old_season]
        )
        if cursor is None or cursor.rowcount != 1:
            return self._conflict('Alias was modified concurrently')

        _refresh_series(old_indexer, old_series_id, (old_title,))
        return self._no_content()
