# coding=utf-8
"""Request handler for series and episodes."""
from __future__ import unicode_literals

import logging
from collections import defaultdict
from operator import attrgetter, methodcaller

from medusa import app, db, scene_exceptions, ws
from medusa.common import IGNORED, SKIPPED, WANTED
from medusa.logger.adapters.style import BraceAdapter
from medusa.queues.show_queue import (
    DuplicateAddShowException,
    ShowAlreadyExistsException,
    ShowQueue,
)
from medusa.search_templates import SearchTemplates
from medusa.server.api.v2.base import (
    BaseRequestHandler,
    BooleanField,
    IntegerField,
    ListField,
    StringField,
    iter_nested_items,
    set_nested_value
)
from medusa.tv.series import SaveSeriesException, Series, SeriesIdentifier

from six import itervalues, viewitems

from tornado.escape import json_decode

log = BraceAdapter(logging.getLogger(__name__))
log.logger.addHandler(logging.NullHandler())


class SeriesHandler(BaseRequestHandler):
    """Series request handler."""

    #: resource name
    name = 'series'
    #: identifier
    identifier = ('series_slug', r'\w+')
    #: path param
    path_param = ('path_param', r'\w+')
    #: allowed HTTP methods
    allowed_methods = ('GET', 'POST', 'PATCH', 'DELETE', )

    def get(self, series_slug, path_param=None):
        """Query series information.

        :param series_slug: series slug. E.g.: tvdb1234
        :param path_param:
        """
        arg_paused = self._parse_boolean(self.get_argument('paused', default=None))

        def filter_series(current):
            return arg_paused is None or current.paused == arg_paused

        if not series_slug:
            detailed = self._parse_boolean(self.get_argument('detailed', default=False))
            episodes = self._parse_boolean(self.get_argument('episodes', default=False))
            shows = Series.find_series(predicate=filter_series)
            return self._paginate(shows, sort='title', sort_keys={'title': attrgetter('title')},
                                  serialize=methodcaller('to_json', detailed=detailed, episodes=episodes))

        identifier = SeriesIdentifier.from_slug(series_slug)
        if not identifier:
            return self._bad_request('Invalid series slug')

        series = Series.find_by_identifier(identifier, predicate=filter_series)
        if not series:
            return self._not_found('Series not found')

        detailed = self._parse_boolean(self.get_argument('detailed', default=False))
        episodes = self._parse_boolean(self.get_argument('episodes', default=False))
        data = series.to_json(detailed=detailed, episodes=episodes)
        if path_param:
            if path_param not in data:
                return self._bad_request("Invalid path parameter '{0}'".format(path_param))
            data = data[path_param]

        return self._ok(data)

    def post(self, series_slug=None, path_param=None):
        """Add a new series."""
        if series_slug is not None:
            return self._bad_request('Series slug should not be specified')

        data = json_decode(self.request.body)
        if not data or 'id' not in data:
            return self._bad_request('Invalid series data')

        ids = {k: v for k, v in viewitems(data['id'])}
        if len(ids) != 1:
            return self._bad_request('Only 1 indexer identifier should be specified')

        identifier = SeriesIdentifier.from_slug('{slug}{id}'.format(slug=list(ids)[0], id=list(itervalues(ids))[0]))
        if not identifier:
            return self._bad_request('Invalid series identifier')

        if Series.find_by_identifier(identifier):
            return self._conflict('Series already exist added')

        data_options = data.get('options', {})

        status_after = data_options.get('statusAfter')
        if status_after is not None and status_after not in (WANTED, SKIPPED, IGNORED):
            return self._bad_request(f'Invalid statusAfter, allowed values are {WANTED} (Wanted), {SKIPPED} (Skipped) or {IGNORED} (Ignored)')

        try:
            options = {
                'default_status': data_options.get('status'),
                'quality': data_options.get('quality', {'preferred': [], 'allowed': []}),
                'season_folders': data_options.get('seasonFolders'),
                'lang': data_options.get('language'),
                'subtitles': data_options.get('subtitles'),
                'anime': data_options.get('anime'),
                'scene': data_options.get('scene'),
                'paused': data_options.get('paused'),
                'blacklist': data_options['release'].get('blacklist', []) if data_options.get('release') else None,
                'whitelist': data_options['release'].get('whitelist', []) if data_options.get('release') else None,
                'anime_release_group_fallback_groups': data_options['release'].get('fallbackGroups')
                if data_options.get('release') else None,
                'anime_release_group_fallback_days': data_options['release'].get('fallbackDays')
                if data_options.get('release') else None,
                'default_status_after': status_after,
                'root_dir': data_options.get('rootDir'),
                'show_lists': data_options.get('showLists')
            }

            queue = app.show_queue_scheduler.action if app.show_queue_scheduler else None
            if queue is None:
                return self._internal_server_error('Show queue is unavailable')

            if isinstance(queue, ShowQueue):
                queue_item_obj, created = queue.reserve_add_show(
                    identifier.indexer.id, identifier.id, data_options.get('showDir'), **options
                )
            else:
                queue_item_obj = queue.addShow(
                    identifier.indexer.id, identifier.id, data_options.get('showDir'), **options
                )
                created = True
        except (DuplicateAddShowException, ShowAlreadyExistsException) as error:
            return self._conflict(str(error))
        except SaveSeriesException as error:
            return self._not_found(error)

        if not created:
            return self._accepted(data=queue_item_obj.to_json)
        return self._created(data=queue_item_obj.to_json, identifier=identifier.slug)

    def patch(self, series_slug, path_param=None):
        """Patch series."""
        if not series_slug:
            return self._method_not_allowed('Patching multiple series is not allowed')

        identifier = SeriesIdentifier.from_slug(series_slug)
        if not identifier:
            return self._bad_request('Invalid series identifier')

        series = Series.find_by_identifier(identifier)
        if not series:
            return self._not_found('Series not found')

        data = json_decode(self.request.body)
        indexer_id = data.get('id', {}).get(identifier.indexer.slug)
        if indexer_id is not None and indexer_id != identifier.id:
            return self._bad_request('Conflicting series identifier')

        accepted = {}
        ignored = {}
        release_policy_fields = {
            'config.release.blacklist': 'blacklist',
            'config.release.whitelist': 'whitelist',
            'config.release.fallbackGroups': 'fallback_groups',
            'config.release.fallbackDays': 'fallback_days',
        }
        patch_items = list(iter_nested_items(data))
        patch_keys = {key for key, _ in patch_items}
        # Aliases may generate default templates. Apply the explicit template
        # replacement afterwards so its payload always wins, independent of
        # the order of keys in the JSON object.
        ordered_patch_items = [
            item for item in patch_items if item[0] != 'config.searchTemplates'
        ] + [
            item for item in patch_items if item[0] == 'config.searchTemplates'
        ]

        release_policy = {}
        for key, value in patch_items:
            if key in release_policy_fields:
                release_policy[release_policy_fields[key]] = value

        # Validate the release policy up front, before anything is mutated or written.
        try:
            series.validate_release_policy(**release_policy)
        except ValueError as error:
            return self._bad_request(f'Invalid release policy: {error}')

        # Validate complete alias/template replacements before any field can
        # mutate memory or write a DELETE. The setters validate again as a
        # defense for non-API callers.
        try:
            for key, value in patch_items:
                if key == 'config.aliases':
                    scene_exceptions.validate_scene_exceptions(series, value)
                elif key == 'config.searchTemplates':
                    SearchTemplates.validate_templates(value)
        except ValueError as error:
            return self._bad_request(f'Invalid series configuration: {error}')

        field_types = {
            'config.aliases': (ListField, 'aliases'),
            'config.defaultEpisodeStatus': (StringField, 'default_ep_status_name'),
            'config.dvdOrder': (BooleanField, 'dvd_order'),
            'config.seasonFolders': (BooleanField, 'season_folders'),
            'config.anime': (BooleanField, 'anime'),
            'config.scene': (BooleanField, 'scene'),
            'config.sports': (BooleanField, 'sports'),
            'config.paused': (BooleanField, 'paused'),
            'config.location': (StringField, 'location'),
            'config.airByDate': (BooleanField, 'air_by_date'),
            'config.subtitlesEnabled': (BooleanField, 'subtitles'),
            'config.release.requiredWords': (ListField, 'release_required_words'),
            'config.release.ignoredWords': (ListField, 'release_ignored_words'),
            'config.release.requiredWordsExclude': (BooleanField, 'release_required_exclude'),
            'config.release.ignoredWordsExclude': (BooleanField, 'release_ignored_exclude'),
            'language': (StringField, 'lang'),
            'config.qualities.allowed': (ListField, 'qualities_allowed'),
            'config.qualities.preferred': (ListField, 'qualities_preferred'),
            'config.qualities.combined': (IntegerField, 'quality'),
            'config.airdateOffset': (IntegerField, 'airdate_offset'),
            'config.showLists': (ListField, 'show_lists'),
            'config.templates': (BooleanField, 'templates'),
            'config.searchTemplates': (ListField, 'search_templates'),
        }

        rollback_attrs = (
            'lang', 'paused', 'quality', 'dvd_order', 'season_folders',
            'anime', 'scene', 'sports', '_location', 'air_by_date',
            'subtitles', '_release_required_words', '_release_ignored_words',
            'release_required_exclude', 'release_ignored_exclude',
            'default_ep_status', 'airdate_offset', '_show_lists', '_templates',
        )
        missing = object()
        saved_state = {attr: series.__dict__.get(attr, missing) for attr in rollback_attrs}
        saved_dirty = series.__dict__.get('_TV__dirty', False)
        saved_aliases = series.__dict__.get('_aliases', missing)
        saved_search_templates = series.__dict__.get('_search_templates', missing)
        saved_template_list = missing
        saved_template_list_copy = None
        if saved_search_templates is not missing and saved_search_templates is not None:
            saved_template_list = getattr(saved_search_templates, 'templates', missing)
            if isinstance(saved_template_list, list):
                saved_template_list_copy = list(saved_template_list)

        saved_release_groups = series.__dict__.get('_release_groups', missing)
        saved_policy = None
        saved_fallback_groups = missing
        saved_fallback_days = missing
        if release_policy:
            if saved_release_groups is not missing and saved_release_groups is not None:
                saved_policy = {
                    'blacklist': list(saved_release_groups.blacklist),
                    'whitelist': list(saved_release_groups.whitelist),
                }
            saved_fallback_groups = series.__dict__.get('anime_release_group_fallback_groups', missing)
            saved_fallback_days = series.__dict__.get('anime_release_group_fallback_days', missing)

        exception_snapshot = None
        if 'config.aliases' in patch_keys:
            try:
                identity = scene_exceptions.series_identity(series)
            except (TypeError, ValueError):
                identity = None
            if identity is not None:
                with scene_exceptions.exceptions_cache_lock:
                    exception_snapshot = (
                        identity,
                        identity in scene_exceptions.exceptions_cache,
                        {
                            season: set(items)
                            for season, items in scene_exceptions.exceptions_cache.get(identity, {}).items()
                        },
                        scene_exceptions.exceptions_cache_revision,
                    )

        try:
            # PatchField.__init__ can invoke lazy properties.  Construct fields
            # inside the transaction so their cleanup writes join this operation.
            with db.DBConnection().transaction():
                if 'config.searchTemplates' in patch_keys:
                    series.ensure_search_templates()

                patches = {}
                for key in patch_keys:
                    if key not in field_types:
                        continue
                    field_type, attr = field_types[key]
                    target = Series if key == 'config.showLists' else series
                    options = {}
                    if key in ('config.aliases', 'config.searchTemplates'):
                        # Do not invoke lazy properties (notably the alias
                        # cache getter) while holding the main DB lock. A
                        # custom setter error must abort the whole PATCH rather
                        # than being mistaken for a read-only attribute.
                        options['check_target'] = False
                        options['suppress_setter_errors'] = False
                    patches[key] = field_type(target, attr, **options)

                if release_policy:
                    validated_release_policy = series.update_release_policy(**release_policy)
                    for key, value in patch_items:
                        if key in release_policy_fields:
                            set_nested_value(accepted, key, value)

                for key, value in ordered_patch_items:
                    if key in release_policy_fields:
                        continue
                    patch_field = patches.get(key)
                    if patch_field and patch_field.patch(series, value):
                        set_nested_value(accepted, key, value)
                    else:
                        set_nested_value(ignored, key, value)

                # Policy is applied first for compatibility with its callers,
                # but public fallback memory is still deferred until commit.
                # Let a subsequent ordinary save write those staged DB values
                # without exposing them as live policy before the commit.
                fallback_override = {}
                if 'fallback_groups' in release_policy:
                    fallback_override['fallback_groups'] = validated_release_policy['fallback_groups']
                if 'fallback_days' in release_policy:
                    fallback_override['fallback_days'] = validated_release_policy['fallback_days']
                previous_override = series.__dict__.get('_db_fallback_override', missing)
                if fallback_override:
                    series.__dict__['_db_fallback_override'] = fallback_override
                try:
                    series.save_to_db()
                finally:
                    if previous_override is missing:
                        series.__dict__.pop('_db_fallback_override', None)
                    else:
                        series.__dict__['_db_fallback_override'] = previous_override
        except Exception:
            for attr, old_value in saved_state.items():
                if old_value is missing:
                    series.__dict__.pop(attr, None)
                else:
                    series.__dict__[attr] = old_value
            series.__dict__['_TV__dirty'] = saved_dirty

            if saved_aliases is missing:
                series.__dict__.pop('_aliases', None)
            else:
                series.__dict__['_aliases'] = saved_aliases

            if saved_search_templates is missing:
                series.__dict__.pop('_search_templates', None)
            else:
                series.__dict__['_search_templates'] = saved_search_templates
                if saved_template_list is not missing:
                    if saved_template_list_copy is not None:
                        saved_template_list[:] = saved_template_list_copy
                        saved_search_templates.templates = saved_template_list
                    else:
                        saved_search_templates.templates = saved_template_list

            if saved_release_groups is missing:
                series.__dict__.pop('_release_groups', None)
            else:
                series.__dict__['_release_groups'] = saved_release_groups
                if saved_policy is not None:
                    saved_release_groups.blacklist = saved_policy['blacklist']
                    saved_release_groups.whitelist = saved_policy['whitelist']
            if release_policy:
                if saved_fallback_groups is missing:
                    series.__dict__.pop('anime_release_group_fallback_groups', None)
                else:
                    series.__dict__['anime_release_group_fallback_groups'] = saved_fallback_groups
                if saved_fallback_days is missing:
                    series.__dict__.pop('anime_release_group_fallback_days', None)
                else:
                    series.__dict__['anime_release_group_fallback_days'] = saved_fallback_days

            if exception_snapshot is not None:
                identity, present, cached, revision = exception_snapshot
                with scene_exceptions.exceptions_cache_lock:
                    if present:
                        restored = defaultdict(set)
                        for season, items in cached.items():
                            restored[season] = set(items)
                        scene_exceptions.exceptions_cache[identity] = restored
                    else:
                        scene_exceptions.exceptions_cache.pop(identity, None)
                    scene_exceptions.exceptions_cache_revision = revision
            raise

        if ignored:
            log.warning('Series patch ignored {items!r}', {'items': ignored})

        # Push an update to any open Web UIs through the WebSocket
        msg = ws.Message('showUpdated', series.to_json(detailed=False))
        msg.push()

        return self._ok(data=accepted)

    def delete(self, series_slug, path_param=None):
        """Delete the series."""
        if not series_slug:
            return self._method_not_allowed('Deleting multiple series are not allowed')

        identifier = SeriesIdentifier.from_slug(series_slug)
        if not identifier:
            return self._bad_request('Invalid series identifier')

        series = Series.find_by_identifier(identifier)
        if not series:
            return self._not_found('Series not found')

        remove_files = self._parse_boolean(self.get_argument('remove-files', default=None))
        if not series.delete(remove_files):
            return self._conflict('Unable to delete series')

        return self._no_content()
