# coding=utf-8
"""Request handler for series release group configuration, search, and diagnosis."""
from __future__ import unicode_literals

import logging
import re

from medusa.black_and_white_list import (
    check_release_group,
    normalize_release_group_name,
)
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
    UNSET,
    WANTED,
    statusStrings,
)
from medusa.helper.exceptions import EpisodeNotFoundException, MultipleEpisodesInDatabaseException
from medusa.logger.adapters.style import BraceAdapter
from medusa.server.api.v2.base import BaseRequestHandler
from medusa.server.api.v2.series import SeriesHandler
from medusa.tv.series import Series, SeriesIdentifier

from tornado.escape import json_decode

log = BraceAdapter(logging.getLogger(__name__))
log.logger.addHandler(logging.NullHandler())


def _normalized_names(names):
    """Return lowercased known release group names."""
    normalized = []
    for name in names or []:
        value = normalize_release_group_name(name)
        if value is not None:
            normalized.append(value.lower())
    return normalized


def _episode_state_info(status):
    """Classify an episode status explicitly for search/diagnosis decisions."""
    if status in (DOWNLOADED, SUBTITLED):
        return {
            'state': 'downloaded' if status == DOWNLOADED else 'subtitled',
            'stateCategory': 'file_present',
            'filePresent': True,
            'downloaded': True,
            'snatched': False,
            'missing': False,
            'excluded': False,
            'failed': False,
            'searchAppropriate': False,
            'searchReason': 'Episode file is already present.',
        }
    if status == ARCHIVED:
        return {
            'state': 'archived',
            'stateCategory': 'archived',
            'filePresent': False,
            'downloaded': False,
            'snatched': False,
            'missing': False,
            'excluded': False,
            'failed': False,
            'searchAppropriate': False,
            'searchReason': 'Episode is archived.',
        }
    if status in (SNATCHED, SNATCHED_PROPER, SNATCHED_BEST):
        states = {
            SNATCHED: 'snatched',
            SNATCHED_PROPER: 'snatched_proper',
            SNATCHED_BEST: 'snatched_best',
        }
        return {
            'state': states[status],
            'stateCategory': 'snatched',
            'filePresent': False,
            'downloaded': False,
            'snatched': True,
            'missing': False,
            'excluded': False,
            'failed': False,
            'searchAppropriate': False,
            'searchReason': 'Episode is already snatched and awaiting download.',
        }
    if status in (SKIPPED, IGNORED):
        return {
            'state': 'skipped' if status == SKIPPED else 'ignored',
            'stateCategory': 'excluded',
            'filePresent': False,
            'downloaded': False,
            'snatched': False,
            'missing': False,
            'excluded': True,
            'failed': False,
            'searchAppropriate': False,
            'searchReason': 'Episode is intentionally excluded from searches.',
        }
    if status == FAILED:
        return {
            'state': 'failed',
            'stateCategory': 'failed',
            'filePresent': False,
            'downloaded': False,
            'snatched': False,
            'missing': False,
            'excluded': False,
            'failed': True,
            'searchAppropriate': True,
            'searchReason': None,
        }
    if status == UNAIRED:
        return {
            'state': 'unaired',
            'stateCategory': 'missing',
            'filePresent': False,
            'downloaded': False,
            'snatched': False,
            'missing': True,
            'excluded': False,
            'failed': False,
            'searchAppropriate': False,
            'searchReason': 'Episode has not aired yet.',
        }
    if status in (WANTED, UNSET, INVALID):
        states = {WANTED: 'wanted', UNSET: 'unset', INVALID: 'invalid'}
        return {
            'state': states[status],
            'stateCategory': 'missing',
            'filePresent': False,
            'downloaded': False,
            'snatched': False,
            'missing': True,
            'excluded': False,
            'failed': False,
            'searchAppropriate': True,
            'searchReason': None,
        }
    return {
        'state': 'unknown',
        'stateCategory': 'unknown',
        'filePresent': False,
        'downloaded': False,
        'snatched': False,
        'missing': True,
        'excluded': False,
        'failed': False,
        'searchAppropriate': True,
        'searchReason': None,
    }


def _is_quality_allowed(quality_num, config):
    """Return whether a quality passes the series quality configuration."""
    allowed = config.get('allowedQualities')
    preferred = config.get('preferredQualities')
    if allowed is None and preferred is None:
        return True
    allowed = [int(q) for q in (allowed or [])]
    preferred = [int(q) for q in (preferred or [])]
    if not allowed and not preferred:
        return True
    return int(quality_num) in allowed + preferred


def _evaluate_release_entry(entry, config):
    """Annotate one aggregated release entry with shared group/quality decisions."""
    whitelist = config.get('whitelist') or []
    blacklist = config.get('blacklist') or []
    evaluation = check_release_group(entry.get('releaseGroup'), whitelist, blacklist)
    quality_allowed = _is_quality_allowed(entry.get('quality', 0), config)
    reasons = list(evaluation['reasons'])
    if not quality_allowed:
        reasons.append('quality_not_allowed')
    return {
        'knownReleaseGroup': evaluation['known'],
        'groupAllowed': evaluation['allowed'],
        'qualityAllowed': quality_allowed,
        'allowed': evaluation['allowed'] and quality_allowed,
        'rejectionReasons': reasons,
    }


class SeriesReleaseHandler(BaseRequestHandler):
    """Release group config request handler for series."""

    #: parent resource handler
    parent_handler = SeriesHandler
    #: resource name
    name = 'release'
    #: identifier
    identifier = None
    #: path param (handles both /release and /release/search)
    path_param = ('path_param', r'\w+')
    #: allowed HTTP methods
    allowed_methods = ('GET', 'POST')

    def get(self, series_slug, path_param=None):
        """Return release group configuration for a series.

        :param series_slug: series slug. E.g.: tvdb1234
        """
        if path_param:
            return self._bad_request('Invalid path parameter: {0}'.format(path_param))

        series_identifier = SeriesIdentifier.from_slug(series_slug)
        if not series_identifier:
            return self._bad_request('Invalid series slug')

        series = Series.find_by_identifier(series_identifier)
        if not series:
            return self._not_found('Series not found')

        return self._ok(data=self._get_release_config(series))

    def post(self, series_slug, path_param=None):
        """Dispatch to search or diagnose based on path_param.

        POST /api/v2/series/{slug}/release/search
        POST /api/v2/series/{slug}/release/diagnose

        :param series_slug: series slug. E.g.: tvdb1234
        :param path_param: 'search' or 'diagnose'
        """
        if path_param == 'search':
            return self._search(series_slug)
        elif path_param == 'diagnose':
            return self._diagnose(series_slug)
        else:
            return self._bad_request(
                'Invalid path parameter: {0}. Use /release/search or /release/diagnose'.format(path_param)
            )

    # --- Search ---

    def _parse_episode_request(self):
        """Parse and validate optional {"season", "episode"} JSON request body."""
        data = {}
        if self.request.body:
            try:
                data = json_decode(self.request.body)
            except (ValueError, TypeError):
                return None, None, self._bad_request('Invalid JSON body')
            if not isinstance(data, dict):
                return None, None, self._bad_request('Expected a JSON object')

        values = []
        for field in ('season', 'episode'):
            raw = data.get(field, 1)
            if isinstance(raw, bool):
                return None, None, self._bad_request('Invalid {0}'.format(field))
            if isinstance(raw, int):
                parsed = raw
            elif isinstance(raw, str) and re.fullmatch(r'\d+', raw):
                parsed = int(raw)
            else:
                return None, None, self._bad_request('Invalid {0}'.format(field))
            if parsed < 0:
                return None, None, self._bad_request('Invalid {0}'.format(field))
            values.append(parsed)
        return values[0], values[1], None

    def _library_episode(self, series, season, episode):
        """Resolve an API episode without falling through to indexer loading."""
        from medusa.tv.episode import _get_episode_with_optional_db_only

        try:
            ep_obj = _get_episode_with_optional_db_only(
                series, True, legacy_args=(season, episode), season=season, episode=episode
            )
        except MultipleEpisodesInDatabaseException:
            return None, self._conflict(
                'Episode {s}x{e:02d} is ambiguous in the database'.format(s=season, e=episode)
            )
        except EpisodeNotFoundException:
            return None, self._not_found('Episode {s}x{e:02d} not found'.format(s=season, e=episode))
        if isinstance(ep_obj, str) or not ep_obj:
            return None, self._not_found('Episode {s}x{e:02d} not found'.format(s=season, e=episode))
        return ep_obj, None

    def _search(self, series_slug):
        """Return cached release results or explicitly admit a search when cold.

        POST /api/v2/series/{slug}/release/search
        Optional JSON body: {"season": 1, "episode": 1} (defaults to episode 1)
        """
        series_identifier = SeriesIdentifier.from_slug(series_slug)
        if not series_identifier:
            return self._bad_request('Invalid series slug')

        series = Series.find_by_identifier(series_identifier)
        if not series:
            return self._not_found('Series not found')

        season, episode, error_response = self._parse_episode_request()
        if error_response is not None:
            return error_response

        ep_obj, error_response = self._library_episode(series, season, episode)
        if error_response is not None:
            return error_response

        episode_info = self._build_episode_info(season, episode, ep_obj)
        if not episode_info['searchAppropriate']:
            return self._ok(data={
                'episode': episode_info,
                'searchTriggered': False,
                'results': [],
                'searchState': 'not_eligible',
            })

        # Import here to avoid circular dependencies
        from medusa.search.manual import (
            get_cached_provider_results,
            inspect_search_state,
            record_completed_empty,
            start_manual_search,
        )

        provider_results = get_cached_provider_results(
            series,
            show_all_results=False,
            season=season,
            episode=episode,
            manual_search_type='episode',
        )

        error = provider_results.get('error')
        if error:
            log.warning('Error during release group search for {series} {ep}: {error}',
                        {'series': series.name,
                         'ep': '{s}x{e:02d}'.format(s=season, e=episode),
                         'error': error})

        config = self._get_release_config(series)
        cached_items = provider_results.get('found_items', [])
        if cached_items:
            results = self._aggregate_results(cached_items, config)
            return self._ok(data={
                'episode': episode_info,
                'searchTriggered': False,
                'results': results,
                'searchState': 'cached',
            })

        search_state = inspect_search_state(series, season, episode)
        state = search_state.get('state')
        if state in ('queued', 'running'):
            return self._ok(data={
                'episode': episode_info,
                'searchTriggered': False,
                'results': [],
                'searchState': state,
            })
        if state == 'completed_empty' or (state == 'completed' and search_state.get('fresh')):
            if state == 'completed':
                record_completed_empty(series, season, episode,
                                       completed_at=search_state.get('completed_at'))
            return self._ok(data={
                'episode': episode_info,
                'searchTriggered': False,
                'results': [],
                'searchState': 'completed_empty',
            })

        ep_queue_item = start_manual_search(series, ep_obj, 'episode')
        if ep_queue_item is None:
            refreshed_items = get_cached_provider_results(
                series,
                show_all_results=False,
                season=season,
                episode=episode,
                manual_search_type='episode',
            ).get('found_items', [])
            if refreshed_items:
                results = self._aggregate_results(refreshed_items, config)
                return self._ok(data={
                    'episode': episode_info,
                    'searchTriggered': False,
                    'results': results,
                    'searchState': 'cached',
                })
            current_info = inspect_search_state(series, season, episode)
            current_state = current_info.get('state', 'running')
            if current_state == 'completed_empty' or (current_state == 'completed' and current_info.get('fresh')):
                if current_state == 'completed':
                    record_completed_empty(series, season, episode,
                                           completed_at=current_info.get('completed_at'))
                return self._ok(data={
                    'episode': episode_info,
                    'searchTriggered': False,
                    'results': [],
                    'searchState': 'completed_empty',
                })
            return self._ok(data={
                'episode': episode_info,
                'searchTriggered': False,
                'results': [],
                'searchState': current_state,
            })

        return self._ok(data={
            'episode': episode_info,
            'searchTriggered': True,
            'results': [],
            'searchState': 'queued',
        })

    # --- Diagnose ---

    def _diagnose(self, series_slug):
        """Deterministic diagnosis: compare release config vs search results.

        POST /api/v2/series/{slug}/release/diagnose
        Optional JSON body: {"season": 1, "episode": 1} (defaults to episode 1)

        Returns a single response with config, available groups, and diagnosis.
        """
        series_identifier = SeriesIdentifier.from_slug(series_slug)
        if not series_identifier:
            return self._bad_request('Invalid series slug')

        series = Series.find_by_identifier(series_identifier)
        if not series:
            return self._not_found('Series not found')

        # Must be anime
        if not series.is_anime:
            return self._bad_request('Show must be anime')

        season, episode, error_response = self._parse_episode_request()
        if error_response is not None:
            return error_response

        ep_obj, error_response = self._library_episode(series, season, episode)
        if error_response is not None:
            return error_response

        episode_info = self._build_episode_info(season, episode, ep_obj)
        config = self._get_release_config(series)

        if not episode_info['searchAppropriate']:
            return self._ok(data={
                'diagnosis': self._diagnose_episode_state(season, episode, episode_info),
                'config': config,
                'episode': episode_info,
                'availableGroups': [],
                'searchTriggered': False,
                'searchState': episode_info['state'],
            })

        # Import here to avoid circular dependencies
        from medusa.search.manual import (
            get_cached_provider_results,
            inspect_search_state,
            record_completed_empty,
            start_manual_search,
        )

        # Pure read-only cache inspection (never schedules or sleeps).
        provider_results = get_cached_provider_results(
            series,
            show_all_results=False,
            season=season,
            episode=episode,
            manual_search_type='episode',
        )
        cached_items = provider_results.get('found_items', [])

        if cached_items:
            available_groups = self._aggregate_results(cached_items, config)
            diagnosis = self._diagnose_release_group_issue(config, available_groups)
            return self._ok(data={
                'diagnosis': diagnosis,
                'config': config,
                'episode': episode_info,
                'availableGroups': available_groups,
                'searchTriggered': False,
                'searchState': 'cached',
            })

        # Empty cache: distinguish queued/running, completed-empty and idle.
        search_state = inspect_search_state(series, season, episode)
        state = search_state.get('state')

        if state in ('queued', 'running'):
            return self._ok(data={
                'diagnosis': {
                    'code': 'search_in_progress',
                    'summary': 'A manual search is already running for this episode. Retry in a few seconds.',
                    'recommendation': None,
                },
                'config': config,
                'episode': episode_info,
                'availableGroups': [],
                'searchTriggered': True,
                'searchState': state,
            })

        if state == 'completed_empty' or (state == 'completed' and search_state.get('fresh')):
            if state == 'completed':
                record_completed_empty(series, season, episode,
                                       completed_at=search_state.get('completed_at'))
            return self._ok(data={
                'diagnosis': {
                    'code': 'no_releases_found',
                    'summary': 'A manual search completed but no releases were found for this episode.',
                    'recommendation': None,
                },
                'config': config,
                'episode': episode_info,
                'availableGroups': [],
                'searchTriggered': False,
                'searchState': 'completed_empty',
            })

        ep_queue_item = start_manual_search(series, ep_obj, 'episode')
        if ep_queue_item is None:
            refreshed_items = get_cached_provider_results(
                series,
                show_all_results=False,
                season=season,
                episode=episode,
                manual_search_type='episode',
            ).get('found_items', [])
            if refreshed_items:
                available_groups = self._aggregate_results(refreshed_items, config)
                diagnosis = self._diagnose_release_group_issue(config, available_groups)
                return self._ok(data={
                    'diagnosis': diagnosis,
                    'config': config,
                    'episode': episode_info,
                    'availableGroups': available_groups,
                    'searchTriggered': False,
                    'searchState': 'cached',
                })

            current_info = inspect_search_state(series, season, episode)
            current_state = current_info.get('state', 'running')
            if current_state == 'completed_empty' or (current_state == 'completed' and current_info.get('fresh')):
                if current_state == 'completed':
                    record_completed_empty(series, season, episode,
                                           completed_at=current_info.get('completed_at'))
                return self._ok(data={
                    'diagnosis': {
                        'code': 'no_releases_found',
                        'summary': 'A manual search completed but no releases were found for this episode.',
                        'recommendation': None,
                    },
                    'config': config,
                    'episode': episode_info,
                    'availableGroups': [],
                    'searchTriggered': False,
                    'searchState': 'completed_empty',
                })
            if current_state in ('queued', 'running'):
                return self._ok(data={
                    'diagnosis': {
                        'code': 'search_in_progress',
                        'summary': 'A manual search is already running for this episode. Retry in a few seconds.',
                        'recommendation': None,
                    },
                    'config': config,
                    'episode': episode_info,
                    'availableGroups': [],
                    'searchTriggered': True,
                    'searchState': current_state,
                })
            return self._ok(data={
                'diagnosis': {
                    'code': 'no_releases_found',
                    'summary': 'No releases found for this episode from any enabled provider.',
                    'recommendation': None,
                },
                'config': config,
                'episode': episode_info,
                'availableGroups': [],
                'searchTriggered': False,
                'searchState': current_state,
            })

        return self._ok(data={
            'diagnosis': {
                'code': 'search_in_progress',
                'summary': 'No cached results found. A manual search has been queued. Retry in a few seconds.',
                'recommendation': None,
            },
            'config': config,
            'episode': episode_info,
            'availableGroups': [],
            'searchTriggered': True,
            'searchState': 'queued',
        })

    # --- Helpers ---

    @staticmethod
    def _build_episode_info(season, episode, ep_obj):
        """Build episode info dict from episode object."""
        state_info = _episode_state_info(ep_obj.status)
        episode_info = {
            'season': season,
            'episode': episode,
            'downloaded': state_info['downloaded'],
            'status': statusStrings.get(ep_obj.status, 'Unknown'),
            'quality': Quality.qualityStrings.get(ep_obj.quality, 'Unknown'),
            'statusCode': ep_obj.status,
            'state': state_info['state'],
            'stateCategory': state_info['stateCategory'],
            'filePresent': state_info['filePresent'],
            'snatched': state_info['snatched'],
            'missing': state_info['missing'],
            'excluded': state_info['excluded'],
            'failed': state_info['failed'],
            'searchAppropriate': state_info['searchAppropriate'],
            'searchReason': state_info['searchReason'],
        }
        return episode_info

    @staticmethod
    def _diagnose_episode_state(season, episode, episode_info):
        """Return the diagnosis for an episode that should not be searched."""
        state = episode_info['state']
        ep_label = '{s}x{e:02d}'.format(s=season, e=episode)
        if state in ('downloaded', 'subtitled'):
            return {
                'code': 'already_downloaded',
                'summary': 'Episode {ep} is already downloaded. Release groups are not the issue.'.format(ep=ep_label),
                'recommendation': None,
            }
        if state == 'archived':
            return {
                'code': 'episode_archived',
                'summary': 'Episode {ep} is archived. Release groups are not the issue.'.format(ep=ep_label),
                'recommendation': None,
            }
        if episode_info['snatched']:
            return {
                'code': 'episode_snatched',
                'summary': 'Episode {ep} is already snatched and awaiting download.'.format(ep=ep_label),
                'recommendation': None,
            }
        if state == 'unaired':
            return {
                'code': 'episode_unaired',
                'summary': 'Episode {ep} has not aired yet.'.format(ep=ep_label),
                'recommendation': None,
            }
        if state == 'skipped':
            return {
                'code': 'episode_skipped',
                'summary': 'Episode {ep} is skipped and intentionally excluded from searches.'.format(ep=ep_label),
                'recommendation': None,
            }
        if state == 'ignored':
            return {
                'code': 'episode_ignored',
                'summary': 'Episode {ep} is ignored and intentionally excluded from searches.'.format(ep=ep_label),
                'recommendation': None,
            }
        return {
            'code': 'episode_not_searchable',
            'summary': 'Episode {ep} is not eligible for a release search.'.format(ep=ep_label),
            'recommendation': None,
        }

    @staticmethod
    def _get_series_qualities(series):
        """Return allowed and preferred quality masks when available."""
        quality = getattr(series, 'quality', None)
        if isinstance(quality, int):
            allowed, preferred = Quality.split_quality(quality)
            if allowed or preferred:
                return allowed, preferred
        current_qualities = getattr(series, 'current_qualities', None)
        if current_qualities is not None:
            try:
                allowed, preferred = current_qualities
            except (TypeError, ValueError):
                return None, None
            if isinstance(allowed, (list, tuple)) and isinstance(preferred, (list, tuple)):
                if allowed or preferred:
                    return list(allowed), list(preferred)
        return None, None

    @staticmethod
    def _get_release_config(series):
        """Extract release group configuration from series object."""
        whitelist = series.whitelist or []
        allowed_qualities, preferred_qualities = SeriesReleaseHandler._get_series_qualities(series)
        return {
            'whitelist': whitelist,
            'blacklist': series.blacklist or [],
            'fallbackGroups': series.anime_release_group_fallback_groups or [],
            'fallbackDays': series.anime_release_group_fallback_days,
            'lastSwitch': series.anime_release_group_last_switch,
            'activeGroup': whitelist[0] if whitelist else None,
            'allowedQualities': allowed_qualities,
            'preferredQualities': preferred_qualities,
        }

    @staticmethod
    def _aggregate_results(cached_items, config=None):
        """Aggregate cached provider results by (release_group, quality).

        Returns a sorted list of dicts (most common + highest quality first).
        """
        aggregated = {}
        for item in cached_items:
            rg = item.get('release_group') or 'None'
            quality_num = int(item.get('quality', 0))
            key = (rg, quality_num)

            if key not in aggregated:
                allowed_ints, _preferred_ints = Quality.split_quality(quality_num)
                primary_quality = (
                    Quality.qualityStrings.get(allowed_ints[0], 'Unknown')
                    if allowed_ints
                    else Quality.qualityStrings.get(quality_num, 'Unknown')
                )
                entry = {
                    'releaseGroup': rg,
                    'quality': quality_num,
                    'qualityName': primary_quality,
                    'qualityNames': [
                        Quality.qualityStrings.get(q, 'Unknown')
                        for q in allowed_ints
                    ],
                    'count': 0,
                    'providers': set(),
                }
                if config is not None:
                    entry.update(_evaluate_release_entry(entry, config))
                aggregated[key] = entry

            aggregated[key]['count'] += 1
            aggregated[key]['providers'].add(item.get('provider', 'Unknown'))

        results = []
        for agg in aggregated.values():
            agg['providers'] = sorted(agg['providers'])
            results.append(agg)

        results.sort(key=lambda r: (-r['count'], -r['quality']))
        return results

    @staticmethod
    def _annotate_available_groups(config, available_groups):
        """Return available groups annotated with current config decisions."""
        annotated = []
        for group in available_groups:
            entry = dict(group)
            entry.update(_evaluate_release_entry(entry, config))
            annotated.append(entry)
        return annotated

    @staticmethod
    def _diagnose_release_group_issue(config, available_groups):
        """Run deterministic diagnosis rules against config and available groups.

        Rules are evaluated in priority order. The first matching rule wins.
        Returns a dict with 'code', 'summary', and optional 'recommendation'.
        """
        whitelist = config.get('whitelist') or []
        blacklist = config.get('blacklist') or []

        # Rule: No releases found at all
        if not available_groups:
            return {
                'code': 'no_releases_found',
                'summary': 'No releases found for this episode from any enabled provider.',
                'recommendation': None,
            }

        evaluated = SeriesReleaseHandler._annotate_available_groups(config, available_groups)
        eligible_known = [
            entry for entry in evaluated
            if entry['allowed'] and entry['knownReleaseGroup']
        ]

        # Rule: The configured whitelist has an accepted group in results.
        if eligible_known and whitelist:
            allowed_group_names = {
                normalize_release_group_name(entry['releaseGroup']).lower()
                for entry in eligible_known
                if normalize_release_group_name(entry['releaseGroup']) is not None
            }
            matched = next(
                (rg for rg in whitelist
                 if normalize_release_group_name(rg) is not None
                 and normalize_release_group_name(rg).lower() in allowed_group_names),
                None,
            )
            if matched is not None:
                matched_norm = normalize_release_group_name(matched).lower()
                count = sum(
                    entry['count'] for entry in eligible_known
                    if (normalize_release_group_name(entry['releaseGroup']) or '').lower() == matched_norm
                )
                return {
                    'code': 'config_ok',
                    'summary': "Whitelisted group '{group}' has {count} releases available. "
                               'No changes needed.'.format(
                                   group=normalize_release_group_name(matched), count=count
                               ),
                    'recommendation': None,
                }

        # Rule: No whitelist configured but accepted results exist — suggest one.
        if eligible_known and not whitelist:
            best_group = SeriesReleaseHandler._pick_best_group(available_groups, config=config)
            if best_group:
                summary = "No release group is configured. '{group}' is available with {count} releases.".format(
                    group=best_group['releaseGroup'],
                    count=best_group['count'],
                )
                return {
                    'code': 'no_whitelist_configured',
                    'summary': summary,
                    'recommendation': {
                        'action': 'replace_whitelist',
                        'targetGroups': [best_group['releaseGroup']],
                        'reason': 'No release group is currently configured for this series',
                    },
                }

        known_evaluated = [entry for entry in evaluated if entry['knownReleaseGroup']]

        # Rule: Only releases without a usable release group.
        if not known_evaluated:
            return {
                'code': 'missing_release_group',
                'summary': 'Releases were found but no release group could be identified for them.',
                'recommendation': None,
            }

        # Rule: Whitelist and blacklist overlap rejects the configured groups.
        whitelist_normalized = _normalized_names(whitelist)
        blacklist_normalized = set(_normalized_names(blacklist))
        overlap = [
            rg for rg in whitelist
            if normalize_release_group_name(rg) is not None
            and normalize_release_group_name(rg).lower() in blacklist_normalized
        ]
        if whitelist and overlap and all(name in blacklist_normalized for name in whitelist_normalized):
            target_groups = sorted(set(overlap))
            summary = (
                'Whitelisted group(s) {groups} are also blacklisted, so no release '
                'can pass the release group filter.'
            ).format(groups=', '.join(target_groups))
            return {
                'code': 'whitelist_blacklist_overlap',
                'summary': summary,
                'recommendation': {
                    'action': 'remove_from_blacklist',
                    'targetGroups': target_groups,
                    'reason': 'Release groups present in both whitelist and blacklist are rejected by the blacklist',
                },
            }

        # Rule: Blacklist is blocking every known available group.
        if known_evaluated and all('blacklisted' in entry['rejectionReasons'] for entry in known_evaluated):
            blocked_groups = sorted({entry['releaseGroup'] for entry in known_evaluated})
            return {
                'code': 'blacklist_blocking_all',
                'summary': 'All available release groups are blacklisted.',
                'recommendation': {
                    'action': 'remove_from_blacklist',
                    'targetGroups': blocked_groups,
                    'reason': 'Blacklist is blocking the only available release groups',
                },
            }

        # Rule: Group filters pass, but every available quality is rejected.
        group_passing = [
            entry for entry in known_evaluated
            if entry['groupAllowed']
        ]
        if group_passing:
            return {
                'code': 'quality_not_allowed',
                'summary': 'Release groups pass the release filter, but the available qualities '
                           'are not allowed for this series.',
                'recommendation': None,
            }

        # Rule: Whitelist has entries, none appear in results.
        if whitelist:
            best_group = SeriesReleaseHandler._pick_best_group(available_groups, config=config)
            if best_group:
                first_group = next(
                    (rg for rg in whitelist if normalize_release_group_name(rg) is not None),
                    whitelist[0],
                )
                summary = "Whitelisted group '{old}' has no releases. '{new}' is available with {count} releases.".format(
                    old=first_group,
                    new=best_group['releaseGroup'],
                    count=best_group['count'],
                )
                return {
                    'code': 'whitelist_group_not_found',
                    'summary': summary,
                    'recommendation': {
                        'action': 'replace_whitelist',
                        'targetGroups': [best_group['releaseGroup']],
                        'reason': 'Only group with confirmed releases for this episode',
                    },
                }
            if any(not entry['qualityAllowed'] for entry in known_evaluated):
                return {
                    'code': 'quality_not_allowed',
                    'summary': 'Available releases do not match the allowed quality configuration.',
                    'recommendation': None,
                }
            return {
                'code': 'no_releases_found',
                'summary': 'No releases found for this episode from any enabled provider.',
                'recommendation': None,
            }

        # Rule: No whitelist and no eligible known groups.
        if any(not entry['qualityAllowed'] for entry in known_evaluated):
            return {
                'code': 'quality_not_allowed',
                'summary': 'Available releases do not match the allowed quality configuration.',
                'recommendation': None,
            }

        return {
            'code': 'unknown',
            'summary': 'Unable to determine release group issue.',
            'recommendation': None,
        }

    @staticmethod
    def _pick_best_group(available_groups, blacklist=None, config=None):
        """Pick the best known, non-blacklisted, quality-compatible release group.

        Best = highest count first, then highest quality.
        """
        if config is None:
            config = {'blacklist': blacklist or []}
        candidates = []
        for entry in available_groups:
            evaluation = check_release_group(
                entry.get('releaseGroup'), [], config.get('blacklist') or []
            )
            if not evaluation['known'] or not evaluation['allowed']:
                continue
            if not _is_quality_allowed(entry.get('quality', 0), config):
                continue
            candidates.append(entry)
        if not candidates:
            return None
        candidates.sort(key=lambda r: (-r['count'], -r['quality']))
        return candidates[0]
