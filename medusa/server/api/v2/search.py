# coding=utf-8
"""Request handler for searches."""
from __future__ import unicode_literals

import re
from collections import defaultdict

from medusa import app, db, ws
from medusa.common import WANTED
from medusa.helper.exceptions import EpisodeNotFoundException, MultipleEpisodesInDatabaseException
from medusa.search.manual import collect_episodes_from_search_thread
from medusa.search.queue import (
    BacklogQueueItem,
    FailedQueueItem,
    ManualSearchQueueItem
)
from medusa.server.api.v2.base import BaseRequestHandler
from medusa.tv.episode import Episode, EpisodeNumber
from medusa.tv.series import Series, SeriesIdentifier, commit_episode_changes

from six import itervalues

from tornado.escape import json_decode


class SearchHandler(BaseRequestHandler):
    """Search queue request handler."""

    #: resource name
    name = 'search'
    #: identifier
    identifier = ('identifier', r'\w+')
    #: allowed HTTP methods
    allowed_methods = ('GET', 'PUT',)

    def get(self, identifier):
        """Collect ran, running and queued searches for a specific show.

        :param identifier:
        """
        if not identifier:
            return self._bad_request('You need to add the show slug to the route')

        series = SeriesIdentifier.from_slug(identifier)
        if not series:
            return self._bad_request('Invalid series slug')

        series_obj = Series.find_by_identifier(series)
        if not series_obj:
            return self._not_found('Series not found')

        return {
            'results': collect_episodes_from_search_thread(series_obj)
        }

    def put(self, identifier):
        """Queue a search for a range of episodes or a season.

        :param identifier: The search type from the URL.
        :example:
            Start a backlog search for episodes s01e01, s01e02, and s03e03 of show tvdb1234.

            PUT /api/v2/search/backlog
            {
                "showSlug": "tvdb1234",
                "episodes": ["s01e01", "s01e02", "s03e03"]
            }
        """
        if not self.request.body:
            if identifier == 'daily':
                return self._search_daily()
            if identifier == 'backlog':
                return self._search_backlog()
            if identifier == 'proper':
                return self._search_proper()
            if identifier == 'subtitles':
                return self._search_subtitles()

            return self._bad_request("Body required for search type '{0}'".format(identifier))

        try:
            data = json_decode(self.request.body)
        except ValueError:
            return self._bad_request('Search body must be a valid JSON object')
        if not isinstance(data, dict):
            return self._bad_request('Search body must be a JSON object')

        episode_slugs = data.get('episodes', [])
        if not isinstance(episode_slugs, list):
            return self._bad_request('The episodes field must be a list of episode identifiers')
        episode_numbers = []
        for index, slug in enumerate(episode_slugs):
            number = EpisodeNumber.from_slug(slug, strict=True)
            if number is None:
                return self._bad_request(
                    'Invalid episodes[{0}]: expected an episode identifier such as '
                    's01e02, e123 or 2024-02-29'.format(index)
                )
            episode_numbers.append(number)

        show_slug = data.get('showSlug')
        season_slugs = data.get('season', [])
        if not isinstance(season_slugs, list):
            return self._bad_request('The season field must be a list of full season identifiers')
        seasons = []
        seen_seasons = set()
        for index, slug in enumerate(season_slugs):
            if not isinstance(slug, str) or not re.fullmatch(r's\d{1,4}', slug, re.IGNORECASE):
                return self._bad_request(
                    'Invalid season[{0}]: expected a full season identifier such as s01'.format(index)
                )
            number = EpisodeNumber.from_slug(slug + 'e01', strict=True)
            if number is None or getattr(number, 'season', None) is None:
                return self._bad_request(
                    'Invalid season[{0}]: expected a full season identifier such as s01'.format(index)
                )
            season = number.season
            if season not in seen_seasons:
                seen_seasons.add(season)
                seasons.append(slug)
        if identifier == 'backlog':
            return self._search_backlog(show_slug, episode_numbers, seasons, data.get('options'))
        if identifier == 'failed':
            return self._search_failed(show_slug, episode_numbers)
        if identifier == 'manual':
            return self._search_manual(show_slug, episode_numbers, seasons)

        return self._bad_request("Invalid search type '{0}'".format(identifier))

    def _search_backlog(self, show_slug=None, episode_numbers=(), seasons=(), options=None):
        """Queue a targeted search or control the full backlog."""
        if not show_slug:
            if episode_numbers or seasons:
                return self._bad_request('You need to provide a show slug for an episode or season search')

            if options:
                if options.get('paused', False):
                    app.search_queue_scheduler.action.pause_backlog()
                    return self._accepted('Backlog search paused')
                app.search_queue_scheduler.action.unpause_backlog()
                return self._accepted('Backlog search continued')

            # Trigger a full backlog search
            if app.backlog_search_scheduler.forceRun():
                return self._accepted('Full backlog search started')

            return self._bad_request('Triggering a full backlog search failed')

        identifier = SeriesIdentifier.from_slug(show_slug)
        if not identifier:
            return self._bad_request('Invalid series slug')

        series = Series.find_by_identifier(identifier)
        if not series:
            return self._not_found('Series not found')

        if not episode_numbers and not seasons:
            # Queue a backlog search for a show.
            app.backlog_search_scheduler.action.search_backlog([series])
            return self._accepted('Backlog search for {0} started'.format(show_slug))

        unresolved = []
        episode_segments = self._get_episode_segments(series, episode_numbers, unresolved=unresolved)
        seen_episodes = SearchHandler._segment_episode_keys(episode_segments)

        # Backlog searches need every episode in a requested season to choose between individual releases and packs.
        for season_slug in seasons:
            season = int(season_slug[1:])
            for episode in series.get_all_episodes(season):
                key = SearchHandler._episode_key(episode)
                if key not in seen_episodes:
                    episode_segments.setdefault(season, []).append(episode)
                    seen_episodes.add(key)

        admission = self._new_admission(unresolved)
        if not episode_segments:
            return self._search_not_found(
                'Could not find any episode for show {show}. Did you provide the correct format?'
                .format(show=series.name), admission
            )

        main_db_con = db.DBConnection()
        for segment in itervalues(episode_segments):
            # Change the status for the searched eps to 'Wanted'
            ep_sql_l = []
            episode_updates = []
            for episode in segment:
                ep_sql = episode.mass_update_episode_status(WANTED)
                if ep_sql:
                    ep_sql_l.append(ep_sql)
                    episode_updates.append(episode.to_json())

            if ep_sql_l:
                if commit_episode_changes(main_db_con, ep_sql_l, [series]):
                    for episode_data in episode_updates:
                        ws.Message('episodeUpdated', episode_data).push()

            cur_backlog_queue_item = BacklogQueueItem(series, segment)
            outcome = app.forced_search_queue_scheduler.action.add_item(cur_backlog_queue_item)
            self._record_admission(admission, cur_backlog_queue_item, outcome)

        return self._search_accepted('Backlog search for {0} started'.format(show_slug), admission)

    def _search_daily(self):
        """Queue a daily search.

        :return:
        """
        if app.daily_search_scheduler.forceRun():
            return self._accepted('Daily search started')

        return self._bad_request('Daily search already running')

    def _search_proper(self):
        """Queue a proper search.

        :return:
        """
        if app.proper_finder_scheduler.forceRun():
            return self._accepted('Proper search started')

        return self._bad_request('Proper search already running')

    def _search_subtitles(self):
        """Queue a subtitle search.

        :return:
        """
        if app.subtitles_finder_scheduler.forceRun():
            return self._accepted('Subtitle search started')

        return self._bad_request('Subtitle search already running')

    def _search_failed(self, show_slug, episode_numbers):
        """Queue a failed search for the selected episodes."""
        if not show_slug:
            return self._bad_request('For a failed search you need to provide a show slug')

        if not episode_numbers:
            return self._bad_request('For a failed search you need to provide a list of episodes')

        identifier = SeriesIdentifier.from_slug(show_slug)
        if not identifier:
            return self._bad_request('Invalid series slug')

        series = Series.find_by_identifier(identifier)
        if not series:
            return self._not_found('Series not found')

        unresolved = []
        season_segments = self._get_episode_segments(series, episode_numbers, unresolved=unresolved)
        admission = self._new_admission(unresolved)
        if not season_segments:
            return self._search_not_found(
                'Could not find any episode for show {show}. Did you provide the correct format?'
                .format(show=series.name), admission
            )

        for segment in itervalues(season_segments):
            cur_failed_queue_item = FailedQueueItem(series, segment)
            outcome = app.forced_search_queue_scheduler.action.add_item(cur_failed_queue_item)
            self._record_admission(admission, cur_failed_queue_item, outcome)

        return self._search_accepted('Failed search for {0} started'.format(show_slug), admission)

    def _search_manual(self, show_slug, episode_numbers, seasons):
        """Queue a manual search for the selected episodes or seasons."""
        if not show_slug:
            return self._bad_request('For a manual search you need to provide a show slug')

        if not episode_numbers and not seasons:
            return self._bad_request('For a manual search you need to provide a list of episodes or seasons')

        identifier = SeriesIdentifier.from_slug(show_slug)
        if not identifier:
            return self._bad_request('Invalid series slug')

        series = Series.find_by_identifier(identifier)
        if not series:
            return self._not_found('Series not found')

        unresolved = []
        episode_segments = self._get_episode_segments(series, episode_numbers, unresolved=unresolved)
        season_segments = self._get_season_segments(series, seasons, unresolved=unresolved)
        admission = self._new_admission(unresolved)

        for segments in ({'segment': episode_segments, 'manual_search_type': 'episode'},
                         {'segment': season_segments, 'manual_search_type': 'season'}):
            for segment in itervalues(segments['segment']):
                cur_manual_search_queue_item = ManualSearchQueueItem(
                    series, segment, manual_search_type=segments['manual_search_type']
                )
                outcome = app.forced_search_queue_scheduler.action.add_item(cur_manual_search_queue_item)
                self._record_admission(admission, cur_manual_search_queue_item, outcome)

        if not episode_segments and not season_segments:
            return self._search_not_found(
                'Could not find any episode for show {show}. Did you provide the correct format?'
                .format(show=series.name), admission
            )

        return self._search_accepted('Manual search for {0} started'.format(show_slug), admission)

    @staticmethod
    def _episode_key(episode):
        """Return a stable identity without invoking Episode.__eq__."""
        return getattr(episode, 'season', None), getattr(episode, 'episode', None)

    @classmethod
    def _segment_episode_keys(cls, segments):
        """Return all resolved episode identities in a segment mapping."""
        return {
            cls._episode_key(episode)
            for segment in itervalues(segments) for episode in segment
        }

    @staticmethod
    def _get_episode_segments(series, episode_numbers, unresolved=None):
        """Group unique library episodes by season in selector order."""
        episode_segments = defaultdict(list)
        seen_selectors = set()
        seen_episodes = set()
        for number in episode_numbers:
            if number in seen_selectors:
                continue
            seen_selectors.add(number)
            reason = 'not_found'
            try:
                episode = Episode.find_by_series_and_episode(series, number, db_only=True)
            except MultipleEpisodesInDatabaseException:
                episode = None
                reason = 'ambiguous'
            except EpisodeNotFoundException:
                episode = None
            if episode:
                key = SearchHandler._episode_key(episode)
                if key not in seen_episodes:
                    episode_segments[episode.season].append(episode)
                    seen_episodes.add(key)
            elif unresolved is not None:
                unresolved.append({'selector': str(number), 'reason': reason})
        return episode_segments

    @staticmethod
    def _get_season_segments(series, seasons, unresolved=None):
        """Group unique representative episodes used for season-pack searches."""
        season_segments = defaultdict(list)
        seen_seasons = set()
        seen_episodes = set()
        for season_slug in seasons:
            if not isinstance(season_slug, str) or not re.fullmatch(
                    r's\d{1,4}', season_slug, re.IGNORECASE):
                if unresolved is not None:
                    unresolved.append({'selector': season_slug, 'reason': 'invalid'})
                continue
            number = EpisodeNumber.from_slug(season_slug + 'e01', strict=True)
            season = getattr(number, 'season', None)
            if number is None or season is None or season in seen_seasons:
                continue
            seen_seasons.add(season)
            reason = 'not_found'
            try:
                episode = Episode.find_by_series_and_episode(series, number, db_only=True)
            except MultipleEpisodesInDatabaseException:
                episode = None
                reason = 'ambiguous'
            except EpisodeNotFoundException:
                episode = None
            if episode:
                key = SearchHandler._episode_key(episode)
                if key not in seen_episodes:
                    season_segments[episode.season].append(episode)
                    seen_episodes.add(key)
            elif unresolved is not None:
                unresolved.append({'selector': season_slug, 'reason': reason})
        return season_segments

    @staticmethod
    def _new_admission(unresolved=None):
        return {
            'queued': [],
            'already_queued': [],
            'rejected': [],
            'unresolved': list(unresolved or []),
        }

    @staticmethod
    def _admission_item(item, segment=None):
        if segment is None:
            segment = getattr(item, 'segment', [])
        episodes = segment if isinstance(segment, (list, tuple, set)) else [segment]
        identifiers = []
        for episode in episodes:
            identifier = getattr(episode, 'identifier', None)
            if isinstance(identifier, str):
                identifiers.append(identifier)
            else:
                season = getattr(episode, 'season', None)
                number = getattr(episode, 'episode', None)
                if isinstance(season, int) and isinstance(number, int):
                    identifiers.append('s{0:02d}e{1:02d}'.format(season, number))
                else:
                    identifiers.append(str(episode))
        return {
            'kind': item.__class__.__name__,
            'mode': getattr(item, 'manual_search_type', None),
            'episodes': identifiers,
        }

    @classmethod
    def _record_admission(cls, admission, item, outcome):
        details = getattr(item, '_admission_details', None)
        if details is not None:
            for bucket in ('queued', 'already_queued'):
                episodes = details.get(bucket, [])
                if episodes:
                    admission[bucket].append(cls._admission_item(item, episodes))
            return
        bucket = 'already_queued' if outcome == 'already_queued' else (
            'queued' if outcome == 'queued' else 'rejected'
        )
        admission[bucket].append(cls._admission_item(item))

    def _search_admission_requested(self):
        value = self.get_argument('admission', default=False)
        return value is True or (
            isinstance(value, str) and value.lower() in ('1', 'true', 'yes', 'on')
        )

    def _search_accepted(self, message, admission):
        if self._search_admission_requested():
            return self._accepted({'message': message, 'admission': admission})
        return self._accepted(message)

    def _search_not_found(self, error, admission):
        if self._search_admission_requested():
            return self.api_response(404, data={'message': error, 'admission': admission})
        return self._not_found(error)
