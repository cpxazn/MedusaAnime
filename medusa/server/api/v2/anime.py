# coding=utf-8
"""Request handler for anime lookup from LiveChart.me and MyAnimeList."""
from __future__ import unicode_literals

import logging
import os
import re

from medusa import app
from medusa.clients.anime import AnimeSeries
from medusa.clients.livechart import LiveChartClient
from medusa.clients.myanimelist import MyAnimeListClient
from medusa.common import statusStrings
from medusa.helpers.anime_matcher import (
    AnimeMatcher,
    anime_titles,
    external_id_conflicts,
    find_owned_tvdb_series,
    find_similar_anime,
    mapped_tvdb_id,
    match_anime_to_show,
    title_tokens,
)
from medusa.indexers.api import indexerApi
from medusa.indexers.config import INDEXER_TVDBV2
from medusa.logger.adapters.style import BraceAdapter
from medusa.queues.show_queue import (
    DuplicateAddShowException,
    QueueItemAdd,
    ShowAlreadyExistsException,
    ShowQueue,
)
from medusa.server.api.v2.base import BaseRequestHandler

from tornado.escape import json_decode

log = BraceAdapter(logging.getLogger(__name__))
log.logger.addHandler(logging.NullHandler())


class TvdbCandidateList(list):
    """TVDB fallback candidates carrying their search-completeness evidence.

    The attached 'evidence' dict records whether every title search completed:
    'init_failed' / 'init_error' for the TVDB API, plus 'searched_titles' and
    per-title 'failed_titles'. Candidates gathered alongside a failed search are
    partial evidence and must never auto-resolve or justify title-only identity
    inference. Plain lists (e.g. test doubles) count as complete evidence.
    """

    def __init__(self, candidates=(), evidence=None):
        super().__init__(candidates)
        self.evidence = evidence or {}


def _tvdb_lookup_incomplete(evidence):
    """Return whether TVDB fallback evidence is partial or failed."""
    if not evidence:
        return False
    return bool(evidence.get('init_failed') or evidence.get('failed_titles'))


class AnimeHandler(BaseRequestHandler):
    """Request handler for anime lookup from external sources."""

    SEASONAL_SORT_OPTIONS = ('anime_num_list_users', 'anime_score')

    #: Boolean request flags accepted on the add endpoints (body-only, strict JSON booleans)
    BOOLEAN_FLAGS = ('dry_run', 'verify')

    #: Bound MAL catalog reads while keeping HTTP page size independent.
    MAL_SEARCH_DEFAULT_MAX_RESULTS = 200
    MAL_SEARCH_MAX_RESULTS = 1000

    #: resource name
    name = 'anime'
    #: identifier
    identifier = ('identifier', r'[\w-]+')
    #: path param
    path_param = ('path_param', r'\w+')
    #: allowed HTTP methods
    allowed_methods = ('GET', 'POST')

    #: Source mapping
    SOURCE_MAP = {
        'livechart': LiveChartClient,
        'myanimelist': MyAnimeListClient,
    }

    def get(self, identifier, path_param=None):
        """Query anime information.

        Args:
            identifier: Source identifier ('livechart', 'myanimelist', 'search', 'seasonal', 'upcoming')
            path_param: Optional path parameter
        """
        if identifier == 'search':
            # Search by query string
            query = self.get_argument('q', default=None)
            source = self.get_argument('source', default='myanimelist')
            year = self._parse(self.get_argument('year', default=None))
            season = self.get_argument('season', default=None)
            include_details = self._parse_boolean(self.get_argument('includeDetails', default=False))
            fields = self._parse_fields(self.get_argument('fields', default=None))
            limit = self._get_limit(default=20)
            fetch_limit = None
            if source == 'myanimelist':
                page = self._get_page()
                max_results = self._parse(
                    self.get_argument('maxResults', default=self.MAL_SEARCH_DEFAULT_MAX_RESULTS), int)
                if max_results < 1 or max_results > self.MAL_SEARCH_MAX_RESULTS:
                    return self._bad_request('maxResults must be between 1 and {0}'.format(
                        self.MAL_SEARCH_MAX_RESULTS))
                page_start = (page - 1) * limit
                if page_start >= max_results:
                    return self._bad_request(
                        'Requested page exceeds maxResults; increase maxResults or reduce page/limit')
                fetch_limit = max_results

            if not query:
                return self._bad_request('Search query parameter "q" is required')

            client = self._get_client(source)
            if not client:
                return self._bad_request('Invalid source. Use: livechart, myanimelist')

            try:
                include_details = include_details or bool(fields)
                if source == 'myanimelist':
                    # Sort a bounded catalog before applying independent page slicing.
                    results = client.search(
                        query, include_details=include_details, limit=fetch_limit, prefer_api=True)
                else:
                    results = client.search(query, include_details=include_details, limit=limit)
            except Exception as error:
                log.warning('Search failed: {error}', error=error)
                return self._internal_server_error(str(error))

            matcher = AnimeMatcher()

            def serialize(anime):
                show = matcher.match_anime_to_show(anime)
                anime_data = self._anime_to_json(anime)
                anime_data['matched'] = show is not None
                if show:
                    anime_data['match'] = {
                        'slug': show.identifier.slug,
                        'title': show.title,
                    }
                return self._project_fields(anime_data, fields)

            if source == 'myanimelist':
                # Stable year sort preserves MAL relevance for ties, regardless of projection.
                return self._paginate(results, sort='-year', serialize=serialize, sort_keys={
                    'year': lambda anime: anime.year or 0,
                    'animeId': lambda anime: anime.anime_id,
                })
            return self._paginate(
                results,
                sort='-year' if not fields or 'year' in fields else None,
                serialize=serialize,
                sort_keys={
                    'year': lambda anime: anime.year or 0,
                    'animeId': lambda anime: anime.anime_id,
                },
            )

        elif identifier == 'seasonal':
            # Get seasonal anime
            year = self._parse(self.get_argument('year', default=None))
            season = self.get_argument('season', default=None)
            source = self.get_argument('source', default='myanimelist')
            source_sort = self.get_argument('sourceSort', default='anime_num_list_users')
            anime_types = self._parse_fields(self.get_argument('animeType', default=None))
            min_num_list_users = self._parse(self.get_argument('minNumListUsers', default=None))
            include_genres = self._parse_fields(self.get_argument('includeGenres', default=None))
            exclude_genres = self._parse_fields(self.get_argument('excludeGenres', default=None))
            matched = self.get_argument('matched', default=None)
            matched = None if matched is None else self._parse_boolean(matched)
            fields = self._parse_fields(self.get_argument('fields', default=None))
            first_season_only = self._parse_boolean(self.get_argument('firstSeasonOnly', default=False))
            filtered_response = any([
                anime_types, min_num_list_users is not None, include_genres, exclude_genres,
                matched is not None, fields, first_season_only,
            ])

            if not year:
                return self._bad_request('Year parameter is required for seasonal queries')

            client = self._get_client(source)
            if not client:
                return self._bad_request('Invalid source. Use: livechart, myanimelist')

            if source_sort not in self.SEASONAL_SORT_OPTIONS:
                return self._bad_request(
                    'Invalid sourceSort. Use: {0}'.format(', '.join(self.SEASONAL_SORT_OPTIONS))
                )

            try:
                results = client.get_seasonal(year, season or 'SPRING', source_sort=source_sort)
            except Exception as error:
                log.warning('Seasonal fetch failed: {error}', error=error)
                return self._internal_server_error(str(error))

            if not filtered_response:
                return self._paginate(results, serialize=self._anime_to_json)

            candidates = self._filter_seasonal(
                results, anime_types=anime_types, min_num_list_users=min_num_list_users,
                include_genres=include_genres, exclude_genres=exclude_genres,
                first_season_only=first_season_only,
            )
            include_match = not fields or 'matched' in fields or 'match' in fields
            matcher = AnimeMatcher() if (matched is not None or include_match) else None
            if matched is None:
                rows = [(anime, None) for anime in candidates]
            else:
                # Ownership changes the total, so resolve all surviving candidates once.
                rows = []
                for anime in candidates:
                    show = matcher.match_anime_to_show(anime)
                    if (show is not None) == matched:
                        rows.append((anime, show))

            def serialize(row):
                anime, show = row
                data = self._anime_to_json(anime)
                if include_match:
                    if matched is None:
                        show = matcher.match_anime_to_show(anime)
                    data['matched'] = show is not None
                    if show:
                        data['match'] = {'slug': show.identifier.slug, 'title': show.title}
                return self._project_fields(data, fields)

            return self._paginated_object(rows, serialize)

        elif identifier == 'upcoming':
            # Get upcoming anime
            source = self.get_argument('source', default='myanimelist')
            limit = self._get_limit(default=20)

            client = self._get_client(source)
            if not client:
                return self._bad_request('Invalid source. Use: livechart, myanimelist')

            try:
                results = client.get_upcoming(limit=limit)
            except Exception as error:
                log.warning('Upcoming fetch failed: {error}', error=error)
                return self._internal_server_error(str(error))

            data = [self._anime_to_json(anime) for anime in results]
            return self._paginate(data, sort='-year')

        elif identifier == 'details':
            # Get anime details
            anime_id = self._parse(self.get_argument('id', default=None))
            source = self.get_argument('source', default='myanimelist')

            if not anime_id:
                return self._bad_request('Anime ID parameter is required')

            client = self._get_client(source)
            if not client:
                return self._bad_request('Invalid source. Use: livechart, myanimelist')

            try:
                anime = client.get_details(anime_id)
            except Exception as error:
                log.warning('Details fetch failed: {error}', error=error)
                return self._internal_server_error(str(error))

            if not anime.anime_id:
                return self._not_found('Anime not found')

            # Add match info
            show = match_anime_to_show(anime)
            data = self._anime_to_json(anime)
            data['matched'] = show is not None
            if show:
                data['match'] = {
                    'slug': show.identifier.slug,
                    'title': show.title,
                }

            return self._ok(data)

        elif identifier == 'match':
            # Match anime to existing shows
            anime_id = self._parse(self.get_argument('id', default=None))
            source = self.get_argument('source', default='myanimelist')
            limit = self._parse(self.get_argument('limit', default=10))

            client = self._get_client(source)
            if not client:
                return self._bad_request('Invalid source. Use: livechart, myanimelist')

            try:
                anime = client.get_details(anime_id)
            except Exception as error:
                log.warning('Details fetch failed: {error}', error=error)
                return self._internal_server_error(str(error))

            if not anime.anime_id:
                return self._bad_request('Invalid anime ID')

            # Find similar shows
            similar = find_similar_anime(anime, limit=limit)

            data = {
                'anime': self._anime_to_json(anime),
                'matches': [
                    {
                        'slug': show.identifier.slug,
                        'title': show.title,
                        'score': score,
                    }
                    for show, score in similar
                ]
            }

            return self._ok(data)

        else:
            return self._bad_request('Invalid identifier. Use: search, seasonal, upcoming, details, match')

    def post(self, identifier, path_param=None):
        """Add anime to Medusa library.

        Boolean flags ('dry_run', 'verify') are only accepted as JSON
        booleans in the request body; anything else is rejected before any
        queue admission. Single add always executes: use bulk-add with a
        top-level boolean dry_run to preview without enqueuing.

        Args:
            identifier: Should be 'add' to add an anime
        """
        if identifier not in ('add', 'bulk-add'):
            return self._bad_request('Invalid identifier. Use: add, bulk-add')

        try:
            data = json_decode(self.request.body)
        except ValueError:
            return self._bad_request('Invalid JSON request body')
        if not isinstance(data, dict) or not data:
            return self._bad_request('A non-empty JSON object is required')

        flags = {}
        for key in self.BOOLEAN_FLAGS:
            if key in self.request.query_arguments or not isinstance(data.get(key, False), bool):
                return self._bad_request('"{0}" must be supplied as a boolean in the request body'.format(key))
            flags[key] = data.get(key, False)

        if identifier == 'bulk-add':
            return self._bulk_add(data, **flags)

        if flags['dry_run']:
            return self._bad_request('Preview is not supported on single add. '
                                     'Use bulk-add with a top-level boolean dry_run to validate without queueing.')

        result = self._add_anime_item(data)
        if result['outcome'] == 'already_queued':
            return self._accepted(data=result.get('queueItem') or self._clean_bulk_result(result))
        if result['success']:
            return self._created(data=result.get('queueItem'))
        return self.api_response(result['status'], data=self._clean_bulk_result(result))

    def _bulk_add(self, data, dry_run=False, verify=False):
        """Add or validate multiple anime items, returning per-item results."""
        defaults = data.get('defaults') or {}
        items = data.get('items') or []
        version = data.get('identity_version', 1)

        if type(version) is not int or version != 1:
            return self._bad_request('Unsupported anime identity contract version')
        if not isinstance(defaults, dict):
            return self._bad_request('defaults must be an object')
        if not isinstance(items, list) or not items:
            return self._bad_request('items must be a non-empty list')
        strays = [key for key in self.BOOLEAN_FLAGS if key in defaults]
        if strays:
            return self._bad_request('{0} must be supplied at the top level of the bulk-add request, '
                                     'not in defaults'.format(', '.join(repr(key) for key in strays)))

        results = []
        for item in items:
            if not isinstance(item, dict):
                results.append({
                    'animeId': None,
                    'success': False,
                    'action': 'invalid',
                    'outcome': 'invalid',
                    'matched': False,
                    'error': 'Bulk add item must be an object.',
                })
                continue

            strays = [key for key in self.BOOLEAN_FLAGS if key in item]
            if strays:
                results.append({
                    'animeId': item.get('anime_id'),
                    'success': False,
                    'action': 'invalid',
                    'outcome': 'invalid',
                    'matched': False,
                    'error': '{0} is only supported at the top level of the bulk-add request, '
                             'not per item'.format(', '.join(repr(key) for key in strays)),
                })
                continue

            item_data = defaults.copy()
            item_data.update(item)
            try:
                results.append(self._add_anime_item(item_data, dry_run=dry_run, verify=verify))
            except Exception as error:
                log.warning('Bulk anime add item failed unexpectedly: {error}', error=error)
                results.append({
                    'animeId': item_data.get('anime_id'),
                    'success': False,
                    'action': 'error',
                    'outcome': 'error',
                    'matched': False,
                    'error': str(error),
                })

        successes = len([result for result in results if result.get('success')])
        response = {
            'identityVersion': 1,
            'dryRun': dry_run,
            'requested': len(items),
            'successes': successes,
            'failures': len(items) - successes,
            'results': [self._clean_bulk_result(result) for result in results],
        }
        return self._ok(response)

    def _add_anime_item(self, data, dry_run=False, verify=False):
        """Validate and optionally queue one anime add request."""
        anime_id = data.get('anime_id')
        result = {
            'animeId': anime_id,
            'success': False,
            'action': 'invalid',
            'outcome': 'invalid',
            'matched': False,
            'status': 400,
        }

        source = data.get('source', 'myanimelist')
        root_dir = data.get('root_dir')
        anime_option = data.get('anime', True)
        release_groups = data.get('release_groups', [])
        whitelist = data.get('whitelist', [])
        blacklist = data.get('blacklist', [])
        initial_release_group = data.get('initial_release_group')
        fallback_release_groups = data.get('fallback_release_groups')
        release_group_fallback_days = self._parse_optional_int(data.get('release_group_fallback_days'))

        if release_group_fallback_days is False:
            return self._item_error(result, 'Invalid release_group_fallback_days')

        if not anime_id:
            return self._item_error(result, 'anime_id is required')

        client = self._get_client(source)
        if not client:
            return self._item_error(result, 'Invalid source. Use: livechart, myanimelist')

        try:
            anime_obj = client.get_details(anime_id)
        except Exception as error:
            log.warning('Details fetch failed: {error}', error=error)
            return self._item_error(result, str(error), action='error', status=500)

        if not anime_obj.anime_id:
            return self._item_error(result, 'Anime not found', action='not_found', status=404)

        result['animeId'] = anime_obj.anime_id
        result['displayTitle'] = anime_obj.display_title

        conflicting_ids = external_id_conflicts(anime_obj)
        if conflicting_ids:
            # Conflicting trusted cross-references need review, never auto-add.
            result['conflictingExternalIds'] = list(conflicting_ids)
            return self._item_error(result, 'Source page links conflicting external cross-reference IDs.',
                                    action='needs_review', status=422)

        tvdb_id = mapped_tvdb_id(anime_obj)
        if not tvdb_id:
            tvdb_candidates = self._search_tvdb_candidates(anime_obj)
            lookup_evidence = getattr(tvdb_candidates, 'evidence', {})
            if _tvdb_lookup_incomplete(lookup_evidence):
                # Partial fallback evidence is never conclusive: a lone surviving
                # candidate must not auto-win and silence must not fall through to
                # title-only ownership. Route to review/retry without queue admission.
                result['tvdbLookup'] = {
                    'initFailed': bool(lookup_evidence.get('init_failed')),
                    'initError': lookup_evidence.get('init_error'),
                    'searchedTitles': list(lookup_evidence.get('searched_titles') or ()),
                    'failedTitles': dict(lookup_evidence.get('failed_titles') or {}),
                }
                if tvdb_candidates:
                    result['candidates'] = list(tvdb_candidates)
                if lookup_evidence.get('init_failed'):
                    reason = 'TVDB indexer initialization failed: {0}'.format(lookup_evidence.get('init_error'))
                else:
                    failed = ', '.join(sorted(lookup_evidence.get('failed_titles') or ()))
                    reason = 'TVDB searches failed for titles: {0}'.format(failed)
                return self._item_error(result,
                                        'TVDB fallback lookup incomplete ({0}). '
                                        'Retry the add or supply an authoritative TVDB ID.'.format(reason),
                                        action='needs_review', status=422)
            if len(tvdb_candidates) > 1:
                result['candidates'] = tvdb_candidates
                return self._item_error(result, 'Multiple TVDB series match this anime.', action='needs_review', status=422)
            if tvdb_candidates:
                tvdb_id = tvdb_candidates[0]['tvdbId']

        if tvdb_id:
            tvdb_id = int(tvdb_id)
            result['tvdbId'] = tvdb_id
            existing_show = find_owned_tvdb_series(tvdb_id)
        else:
            exact = AnimeMatcher().exact_title_matches(anime_obj)
            existing_show = exact[0] if len(exact) == 1 else None
            if len(exact) > 1:
                result['candidates'] = [self._library_candidate(show) for show in exact]
                return self._item_error(result, 'Multiple library series match this title.', action='needs_review', status=422)

        if existing_show:
            result.update({'matched': True, 'match': self._library_candidate(existing_show)})
            return self._item_error(result, f'Anime already exists in library: {existing_show.title}',
                                    action='already_exists', status=409)

        if not tvdb_id:
            similar = find_similar_anime(anime_obj, limit=5)
            if similar:
                result['candidates'] = [dict(self._library_candidate(show), score=score) for show, score in similar]
                return self._item_error(result, 'Possible library matches; no TVDB identity confirmed.',
                                        action='needs_review', status=422)
            return self._item_error(result, 'Could not resolve a TVDB indexer ID for this anime.',
                                    action='mapping_failed')

        show_dir = data.get('directory_name') or anime_obj.directory_name
        if show_dir and root_dir and not os.path.isabs(show_dir):
            show_dir = os.path.join(root_dir, show_dir)

        default_status = self._parse_episode_status(data.get('status', 'wanted'))
        if default_status is None:
            return self._item_error(result, 'Invalid status')

        default_status_after = self._parse_episode_status(data.get('status_after'))
        options = {
            'default_status': default_status,
            'quality': data.get('quality', {'preferred': [], 'allowed': []}),
            'season_folders': data.get('season_folders'),
            'lang': data.get('language'),
            'subtitles': data.get('subtitles'),
            'anime': anime_option,
            'scene': data.get('scene', True),
            'paused': data.get('paused'),
            'root_dir': root_dir,
            'blacklist': blacklist or (blacklist if blacklist else None),
            'whitelist': whitelist or (whitelist if whitelist else None),
            'default_status_after': default_status_after,
            'show_lists': data.get('show_lists'),
        }

        if release_group_fallback_days is None:
            release_group_fallback_days = 3

        preferred_groups = fallback_release_groups or release_groups or whitelist or list(app.PREFERRED_ANIME_RELEASE_GROUPS) or ['SubsPlease']
        preferred_groups = [group for group in preferred_groups if group]
        active_group = initial_release_group or (preferred_groups[0] if preferred_groups else None)
        if active_group:
            preferred_groups = [group for group in preferred_groups if group.lower() != active_group.lower()]
            preferred_groups.insert(0, active_group)
            options['whitelist'] = [active_group]

        options['anime_release_group_fallback_groups'] = preferred_groups
        options['anime_release_group_fallback_days'] = release_group_fallback_days
        options['anime_release_group_last_switch'] = None

        queue = app.show_queue_scheduler.action if app.show_queue_scheduler else None
        is_reservable_queue = isinstance(queue, ShowQueue)

        if queue is not None and not is_reservable_queue and self._is_tvdb_add_pending(queue, tvdb_id):
            result.update({'success': True, 'action': 'already_queued', 'outcome': 'already_queued', 'status': 202,
                           'message': 'An add for this TVDB series is already pending.'})
            return result

        if dry_run:
            if is_reservable_queue:
                try:
                    pending = queue.check_add_show(INDEXER_TVDBV2, tvdb_id, show_dir, **options)
                except ShowAlreadyExistsException as error:
                    existing = error.show or find_owned_tvdb_series(tvdb_id)
                    if existing:
                        result.update({'matched': True, 'match': self._library_candidate(existing)})
                        title = getattr(existing, 'title', None) or getattr(existing, 'name', '')
                        return self._item_error(
                            result,
                            f'Anime already exists in library: {title}',
                            action='already_exists', status=409)
                    return self._item_error(
                        result, str(error), action='already_exists', outcome='error', status=409)
                except DuplicateAddShowException as error:
                    if error.queue_item is not None:
                        result['queueItem'] = error.queue_item.to_json
                    return self._item_error(result, str(error), action='conflict', outcome='error', status=409)
                if pending is not None:
                    result.update({
                        'success': True,
                        'action': 'already_queued',
                        'outcome': 'already_queued',
                        'status': 202,
                        'queueItem': pending.to_json,
                        'message': 'An add for this TVDB series is already pending.',
                    })
                    return result

            result.update({
                'success': True,
                'action': 'would_add',
                'outcome': 'ready_to_add',
                'status': 200,
                'matched': False,
                'message': 'Dry-run validation passed.',
            })
            return result

        result.update({
            'success': True,
            'action': 'added',
            'outcome': 'queued',
            'status': 201,
            'matched': False,
            'message': 'Anime queued for add.',
        })

        if queue is None:
            return self._item_error(result, 'Show queue is unavailable', action='error', status=500)

        try:
            if is_reservable_queue:
                queue_item_obj, created = queue.reserve_add_show(
                    INDEXER_TVDBV2, tvdb_id, show_dir, **options
                )
            else:
                queue_item_obj = queue.addShow(INDEXER_TVDBV2, tvdb_id, show_dir, **options)
                created = True
        except ShowAlreadyExistsException as error:
            existing = error.show or find_owned_tvdb_series(tvdb_id)
            if existing:
                result.update({'matched': True, 'match': self._library_candidate(existing)})
                title = getattr(existing, 'title', None) or getattr(existing, 'name', '')
                return self._item_error(
                    result,
                    f'Anime already exists in library: {title}',
                    action='already_exists', status=409)
            return self._item_error(
                result, str(error), action='already_exists', outcome='error', status=409)
        except DuplicateAddShowException as error:
            if error.queue_item is not None:
                result['queueItem'] = error.queue_item.to_json
            return self._item_error(result, str(error), action='conflict', outcome='error', status=409)
        except Exception as error:
            log.warning('Failed to add anime to queue: {error}', error=error)
            return self._item_error(result, str(error), action='error', status=500)

        result['queueItem'] = queue_item_obj.to_json
        if not created:
            result.update({
                'action': 'already_queued',
                'outcome': 'already_queued',
                'status': 202,
                'message': 'An add for this TVDB series is already pending.',
            })
            return result
        if verify:
            owned = find_owned_tvdb_series(tvdb_id)
            if owned:
                result.update({'matched': True, 'match': self._library_candidate(owned)})
        return result

    @staticmethod
    def _library_candidate(show):
        return {
            'slug': show.identifier.slug,
            'title': getattr(show, 'title', None) or getattr(show, 'name', ''),
        }

    @staticmethod
    def _is_tvdb_add_pending(queue, tvdb_id):
        if isinstance(queue, ShowQueue):
            return queue.find_pending_add(INDEXER_TVDBV2, tvdb_id) is not None
        return any(isinstance(item, QueueItemAdd) and item.indexer == INDEXER_TVDBV2
                   and item.indexer_id == tvdb_id for item in (*queue.queue, queue.current_item))

    @staticmethod
    def _parse_optional_int(value):
        """Parse an optional integer without raising, for per-item bulk errors."""
        if value is None:
            return None
        try:
            return int(value)
        except (TypeError, ValueError):
            return False

    @staticmethod
    def _item_error(result, error, action='invalid', status=400, outcome=None):
        """Update a per-item result with an error."""
        result.update({
            'success': False,
            'action': action,
            'outcome': outcome or action,
            'status': status,
            'error': error,
        })
        return result

    @staticmethod
    def _clean_bulk_result(result):
        """Remove internal response fields from bulk add item results."""
        cleaned = result.copy()
        cleaned.pop('status', None)
        cleaned.pop('queueItem', None)
        return cleaned

    @staticmethod
    def _parse_episode_status(status):
        """Parse an API status value into Medusa's numeric episode status."""
        if status in (None, ''):
            return None

        try:
            status_id = int(status)
        except (TypeError, ValueError):
            status_id = None

        if status_id in statusStrings:
            return status_id

        status_text = str(status).strip().lower()
        for status_id, status_name in statusStrings.items():
            if status_name.lower() == status_text:
                return status_id

        return None

    def _search_tvdb_candidates(self, anime: AnimeSeries):
        """Return distinct TVDB IDs with an exact title or alias and compatible year.

        The result carries completeness evidence so callers can tell a genuinely
        empty complete search from a lookup that was cut short by an initializer
        or per-title failure.
        """
        evidence = {
            'init_failed': False,
            'init_error': None,
            'searched_titles': [],
            'failed_titles': {},
        }
        titles = {title_tokens(title): title for title in anime_titles(anime) if title_tokens(title)}
        if not titles:
            return TvdbCandidateList(evidence=evidence)
        try:
            tvdb_api = indexerApi(INDEXER_TVDBV2)
            tvdb = tvdb_api.indexer(**tvdb_api.api_params)
        except Exception as error:
            log.warning('Unable to initialize TVDB search for {title}: {error}', title=anime.display_title, error=error)
            evidence['init_failed'] = True
            evidence['init_error'] = str(error)
            return TvdbCandidateList(evidence=evidence)

        candidates = {}
        for title in titles.values():
            try:
                results = tvdb.search(title) or []
            except Exception as error:
                log.debug('TVDB search failed for {title}: {error}', title=title, error=error)
                evidence['failed_titles'][title] = str(error)
                continue
            evidence['searched_titles'].append(title)
            for result in results:
                name = result.get('seriesname')
                names = [name, *(result.get('aliases') or '').split('|')]
                if not any(title_tokens(name) in titles for name in names):
                    continue
                year = (result.get('firstaired') or '')[:4]
                if anime.year and year.isdigit() and int(year) != anime.year:
                    continue
                try:
                    tvdb_id = int(result.get('id'))
                except (TypeError, ValueError):
                    continue
                if tvdb_id > 0:
                    candidates[tvdb_id] = {'tvdbId': tvdb_id, 'title': name, 'year': year or None}
        return TvdbCandidateList(candidates.values(), evidence=evidence)

    def _get_client(self, source: str):
        """Get the appropriate anime client.

        Args:
            source: Source identifier

        Returns:
            Anime client instance or None
        """
        client_class = self.SOURCE_MAP.get(source)
        if client_class:
            return client_class()
        return None

    def _paginated_object(self, data, serialize):
        """Return object-shaped pagination metadata for filtered seasonal responses."""
        page = self._get_page()
        limit = self._get_limit()
        total = len(data)
        start = (page - 1) * limit
        end = start + limit

        return self._ok(data={
            'items': [serialize(row) for row in data[start:end]],
            'page': page,
            'limit': limit,
            'total': total,
            'hasNextPage': end < total,
        })

    @classmethod
    def _filter_seasonal(cls, data, anime_types=None, min_num_list_users=None, include_genres=None,
                         exclude_genres=None, first_season_only=False):
        """Apply catalog filters before resolving library ownership."""
        anime_types = cls._normalize_filter_values(anime_types)
        include_genres = cls._normalize_filter_values(include_genres)
        exclude_genres = cls._normalize_filter_values(exclude_genres)
        filtered = []

        for anime in data:
            if anime_types and cls._normalize_value(anime.anime_type) not in anime_types:
                continue

            num_list_users = anime.num_list_users
            if min_num_list_users is not None and (num_list_users is None or num_list_users < min_num_list_users):
                continue

            if include_genres or exclude_genres:
                genres = cls._normalize_filter_values(anime.genres)
                if include_genres and not include_genres.intersection(genres):
                    continue
                if exclude_genres.intersection(genres):
                    continue

            if first_season_only and cls._is_likely_later_season(anime):
                continue

            filtered.append(anime)

        return filtered

    @classmethod
    def _is_likely_later_season(cls, anime):
        """Heuristic to exclude sequels and continuations from seasonal results."""
        haystack = ' '.join(filter(None, [
            anime.display_title,
            anime.title_english,
            anime.title_romanji,
            anime.synopsis,
        ])).lower()

        patterns = (
            r'\b(second|third|fourth|fifth|sixth|seventh|eighth|ninth|tenth) season\b',
            r'\bseason\s*[2-9]\b',
            r'\bs[2-9]\b',
            r'\bpart\s*[2-9]\b',
            r'\b(sequel|continuation) to\b',
            r'\b(final|second|third) part of\b',
        )
        return any(re.search(pattern, haystack) for pattern in patterns)

    @staticmethod
    def _normalize_filter_values(values):
        """Normalize string/list filter values for case-insensitive comparisons."""
        if not values:
            return set()
        return {AnimeHandler._normalize_value(value) for value in values if value is not None}

    @staticmethod
    def _normalize_value(value):
        """Normalize a scalar value for case-insensitive comparisons."""
        return str(value).strip().lower()

    @staticmethod
    def _parse_fields(fields):
        """Parse a comma-separated field projection list."""
        if not fields:
            return None

        parsed = [field.strip() for field in fields.split(',') if field.strip()]
        return parsed or None

    @staticmethod
    def _project_fields(data, fields):
        """Return only requested response fields when a projection is supplied."""
        if not fields:
            return data

        return {field: data.get(field) for field in fields}

    def _anime_to_json(self, anime: AnimeSeries) -> dict:
        """Convert AnimeSeries to JSON-serializable dict.

        Args:
            anime: AnimeSeries object

        Returns:
            Dictionary suitable for JSON response
        """
        return {
            'animeId': anime.anime_id,
            'source': anime.source,
            'titleJapanese': anime.title_japanese,
            'titleRomanji': anime.title_romanji,
            'titleEnglish': anime.title_english,
            'titleSynonyms': anime.title_synonyms,
            'synopsis': anime.synopsis,
            'animeType': anime.anime_type,
            'status': anime.status,
            'startDate': anime.start_date,
            'endDate': anime.end_date,
            'season': anime.season,
            'year': anime.year,
            'episodes': anime.episodes,
            'episodeDurationMinutes': anime.episode_duration_minutes,
            'episodeInfo': anime.episode_info,
            'score': anime.score,
            'numListUsers': anime.num_list_users,
            'genres': anime.genres,
            'tags': anime.tags,
            'studios': anime.studios,
            'nextEpisodeNumber': anime.next_episode_number,
            'nextEpisodeRelease': anime.next_episode_release,
            'nextEpisodeCountdown': anime.next_episode_countdown,
            'imageUrl': anime.image_url,
            'anidbId': anime.anidb_id,
            'anilistId': anime.anilist_id,
            'tvdbId': anime.tvdb_id,
            'malId': anime.mal_id,
            'url': anime.url,
            'displayTitle': anime.display_title,
            'directoryName': anime.directory_name,
        }


class AnimeRecommendedHandler(BaseRequestHandler):
    """Request handler for anime recommendations from AniList."""

    name = 'anime/recommended'
    identifier = ('identifier', r'\w+')
    path_param = ('path_param', r'\w+')
    allowed_methods = ('GET', 'POST')

    def get(self, identifier, path_param=None):
        """Get anime recommendations.

        Args:
            identifier: Year (e.g., '2026') or season (e.g., 'spring')
        """
        from medusa.show.recommendations.anilist import AniListPopular

        try:
            year = int(identifier) if identifier else None
            season = path_param.upper() if path_param else None

            if not year:
                from datetime import datetime
                now = datetime.now()
                year = now.year
                season = 'SPRING'

            if not season:
                season = 'SPRING'

            anilist = AniListPopular()
            shows = anilist.fetch_popular_shows(year, season)

            data = [show.to_json() for show in shows]
            return self._paginate(data, sort='-rating')

        except Exception as error:
            log.warning('Failed to get recommendations: {error}', error=error)
            return self._internal_server_error(str(error))
