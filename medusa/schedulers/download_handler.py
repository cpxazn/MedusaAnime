# coding=utf-8
# Author: fernandog
#
# This file is part of Medusa.
#
# Medusa is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# Medusa is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with Medusa. If not, see <http://www.gnu.org/licenses/>.
"""Download handler module."""
from __future__ import unicode_literals

import datetime
import logging
import math
import os
from builtins import object
from contextlib import contextmanager
from enum import Enum
from uuid import uuid4

from medusa import app, db, ws
from medusa.clients import torrent
from medusa.clients.nzb import nzbget, sab
from medusa.clients.torrent.generic import GenericClient
from medusa.helper.common import ConstsBitwize
from medusa.helper.exceptions import DownloadClientConnectionException
from medusa.logger.adapters.style import BraceAdapter
from medusa.process_tv import PostProcessQueueItem
from medusa.show.show import Show

from requests import RequestException

log = BraceAdapter(logging.getLogger(__name__))
log.logger.addHandler(logging.NullHandler())


class ClientStatusEnum(Enum):
    """Enum to keep track of all the client statusses."""

    SNATCHED = 0  # 0
    PAUSED = 1  # 1
    DOWNLOADING = 1 << 1  # 2
    DOWNLOADED = 1 << 2  # 4
    SEEDED = 1 << 3  # 8
    # Can trigger a new snatch if configured.
    FAILED = 1 << 4  # 16
    # Failed, but won't trigger a new snatch.
    # Can be manually aborted, or Failed by client because it's a Dupe (see nzbget)
    ABORTED = 1 << 5  # 32
    EXTRACTING = 1 << 6  # 64
    COMPLETED = 1 << 7  # 128
    POSTPROCESSED = 1 << 8  # 256
    SEEDACTION = 1 << 9  # 512
    REMOVED = 1 << 10  # 1024


status_strings = {
    ClientStatusEnum.SNATCHED: 'Snatched',
    ClientStatusEnum.PAUSED: 'Paused',
    ClientStatusEnum.DOWNLOADING: 'Downloading',
    ClientStatusEnum.DOWNLOADED: 'Downloaded',
    ClientStatusEnum.SEEDED: 'Seeded',
    ClientStatusEnum.FAILED: 'Failed',
    ClientStatusEnum.ABORTED: 'Aborted',
    ClientStatusEnum.EXTRACTING: 'Extracting',
    ClientStatusEnum.COMPLETED: 'Completed',
    # Reserved for the Medusa postprocessing (not that of the client!).
    ClientStatusEnum.POSTPROCESSED: 'Postprocessed',
    ClientStatusEnum.SEEDACTION: 'SeededAction',
    ClientStatusEnum.REMOVED: 'Removed'
}


class ClientStatus(ConstsBitwize):
    """ClientStatus Class."""

    CONSTANTS = ClientStatusEnum
    STRINGS = status_strings

    def __init__(self, status=0, status_string=None):
        """Initialize ClientStatus object."""
        super(ClientStatus, self).__init__(status)
        self.ratio = 0.0
        self.progress = 0
        self.destination = ''
        self.resource = ''
        self.resource_from_fallback = False

        # Overwrite the default set status using a string.
        if status_string:
            self.set_status_string(status_string)

    @property
    def download_finished(self):
        """Return whether the client currently reports a finished download."""
        if self.status & (ClientStatusEnum.DOWNLOADING.value | ClientStatusEnum.EXTRACTING.value |
                          ClientStatusEnum.FAILED.value):
            return False
        # Deluge can report Seeded as soon as the ratio is met, even during a download.
        return ClientStatusEnum.COMPLETED in self or (ClientStatusEnum.SEEDED in self and self.progress == 100)


class DownloadHandler(object):
    """Download handler checker class."""

    # Class-level defaults so partially constructed handlers (e.g. via
    # object.__new__ in tests) still enter a status cycle safely.
    _status_cycle_active = False
    _status_snapshot = None
    _status_snapshot_client = None
    _status_snapshot_config = None
    _torrent_setup_config = None

    def __init__(self):
        """Initialize the class."""
        self.name = 'DOWNLOADHANDLER'
        self.amActive = False
        self.main_db_con = db.DBConnection()
        self.forced = False
        self.queueTime = str(datetime.datetime.utcnow())
        self.identifier = str(uuid4())
        self._status_cycle_active = False
        self._status_snapshot = None
        self._status_snapshot_client = None
        self._status_snapshot_config = None

    @property
    def _to_json(self):
        return {
            'isActive': self.amActive,
            'identifier': self.identifier,
            'name': self.name,
            'queueTime': self.queueTime,
            'force': self.forced
        }

    def _get_history_results_from_db(self, client, exclude_status=None, include_status=None):
        is_torrent = isinstance(client, GenericClient)
        params = ['torrent' if is_torrent else 'nzb']
        query = 'SELECT * FROM history WHERE info_hash is not null AND provider_type = ?'
        if is_torrent:
            task_id_prefix = getattr(client, 'task_id_prefix', None)
            if task_id_prefix:
                query += ' AND info_hash GLOB ?'
                params.append(task_id_prefix + '*')
            else:
                query += " AND info_hash NOT GLOB '*:*'"

        format_param = {}
        if exclude_status:
            params += exclude_status
            query += ' AND client_status not in ({exclude})'
            format_param['exclude'] = ','.join(['?'] * (len(exclude_status)))

        if include_status:
            params += include_status
            query += ' AND client_status in ({include})'
            format_param['include'] = ','.join(['?'] * (len(include_status)))

        # We don't want any results for client_status removed. This is a bit-set status.
        # So we check for > 1024.
        query += ' AND client_status < 1024'

        history_results = self.main_db_con.select(query.format(**format_param), params)

        # If a history item is part of a batch, only return the first occurrence.

        batch_results = {}
        for result in history_results:
            if result['part_of_batch']:
                if result['info_hash'] not in batch_results:
                    batch_results[result['info_hash']] = result
            else:
                yield result

        for result in batch_results.values():
            yield result

    def save_status_to_history(self, history_row, status):
        """Update history record with a new status."""
        log.info('Updating status to [{status}] for {resource} with info_hash {info_hash}',
                 {'status': status, 'resource': history_row['resource'], 'info_hash': history_row['info_hash']})
        self.main_db_con.action('UPDATE history set client_status = ? WHERE info_hash = ? AND resource = ?',
                                [status.status, history_row['info_hash'], history_row['resource']])

    @contextmanager
    def _status_cycle(self):
        """Share one client snapshot across every phase of a download-handler cycle.

        The snapshot is held only for the duration of the cycle and never stored
        on a client instance, so it cannot leak outside the cycle or to a thread
        reading the same client concurrently.
        """
        top_level = not self._status_cycle_active
        if top_level:
            self._status_cycle_active = True
            self._reset_status_snapshot()
        try:
            yield
        finally:
            if top_level:
                self._status_cycle_active = False
                self._reset_status_snapshot()

    def _reset_status_snapshot(self):
        """Drop the cycle snapshot so no stale data can leak between cycles."""
        self._status_snapshot = None
        self._status_snapshot_client = None
        self._status_snapshot_config = None
        self._torrent_setup_config = None

    @staticmethod
    def _torrent_settings():
        """Capture selection and account before login. Never log the returned values."""
        return (app.USE_TORRENTS, app.TORRENT_METHOD, app.TORRENT_HOST,
                app.TORRENT_USERNAME, app.TORRENT_PASSWORD, app.TORRENT_VERIFY_CERT, app.TORRENT_PATH)

    @staticmethod
    def _client_config_key(client):
        """Return a stable configuration identity (never logged) for a client instance."""
        method = getattr(type(client), 'status_config_key', None)
        if callable(method):
            try:
                return method(client)
            except Exception:
                return None
        name = getattr(client, 'name', None)
        host = getattr(client, 'host', None)
        return (
            name if isinstance(name, str) else None,
            host if isinstance(host, str) else None,
        )

    @staticmethod
    def _uses_status_snapshot(client):
        """Return whether a client offers a cycle snapshot plus per-hash confirmation."""
        return (callable(getattr(client, 'build_status_snapshot', None)) and
                callable(getattr(client, 'confirm_status', None)))

    def _get_client_status(self, client, info_hash):
        """Return a non-authoritative status: cycle snapshot for qBittorrent, fresh otherwise.

        Clients without snapshot support (SABnzbd, nzbget, other torrent clients)
        keep fresh reads: the handler caches nothing for them. A snapshot is
        bound to one client instance and one configuration; any drift between
        reads abandons the decision instead of mixing snapshots or hosts.
        """
        if not self._uses_status_snapshot(client):
            return client.get_status(info_hash)

        if self._status_snapshot_client is None:
            # Pin before I/O. A bound client with no snapshot means the first
            # read failed: do not retry or rebind until the next cycle.
            self._status_snapshot_client = client
            self._status_snapshot_config = self._client_config_key(client)
            self._check_snapshot_identity(client)
            snapshot = client.build_status_snapshot()
            self._check_snapshot_identity(client)
            self._status_snapshot = snapshot

        self._check_snapshot_identity(client)
        if self._status_snapshot is None:
            raise DownloadClientConnectionException('No trusted snapshot for this cycle.')
        status = client.get_status(info_hash, snapshot=self._status_snapshot)
        self._check_snapshot_identity(client)
        return status

    def _check_snapshot_identity(self, client):
        if (self._status_snapshot_client is not client or self._status_snapshot_config is None
                or (self._torrent_setup_config is not None and self._torrent_settings() != self._torrent_setup_config)
                or self._client_config_key(client) != self._status_snapshot_config):
            self._status_snapshot = None
            raise DownloadClientConnectionException('Download client configuration changed during cycle.')

    def _confirm_client_status(self, client, info_hash, status):
        """Re-confirm exactly one hash immediately before an authoritative action.

        Snapshot clients with an active cycle snapshot must re-confirm this hash;
        one confirmation never extends to any other row. Clients already served
        by fresh reads need no second read: the fresh status is the strongest
        evidence available to them.
        """
        if not self._uses_status_snapshot(client):
            return status
        self._check_snapshot_identity(client)
        if self._status_snapshot is None:
            raise DownloadClientConnectionException('No trusted snapshot for confirmation.')
        try:
            return client.confirm_status(info_hash)
        finally:
            self._check_snapshot_identity(client)

    def _update_status(self, client):
        """Update status (in db) with current state on client."""
        excluded = [
            ClientStatusEnum.COMPLETED.value | ClientStatusEnum.POSTPROCESSED.value,
            ClientStatusEnum.FAILED.value | ClientStatusEnum.POSTPROCESSED.value,
            ClientStatusEnum.SEEDED.value | ClientStatusEnum.POSTPROCESSED.value,
            ClientStatusEnum.ABORTED.value,
            ClientStatusEnum.SEEDACTION.value
        ]

        client_type = 'torrent' if isinstance(client, GenericClient) else 'nzb'
        with self._status_cycle():
            for history_result in self._get_history_results_from_db(client, exclude_status=excluded):
                try:
                    status = self._get_client_status(client, history_result['info_hash'])
                except DownloadClientConnectionException as error:
                    log.warning('The client cannot be reached or authentication is failing.'
                                '\nError: {error}', {'error': error})
                    continue

                if not status:
                    continue

                log.debug(
                    'Found {client_type} on {client} with info_hash {info_hash}',
                    {
                        'client_type': client_type,
                        'client': app.TORRENT_METHOD if client_type == 'torrent' else app.NZB_METHOD,
                        'info_hash': history_result['info_hash']
                    }
                )
                if history_result['client_status'] != status.status:
                    self.save_status_to_history(history_result, status)

    def _check_postprocess(self, client):
        """Check the history table for ready available downlaods, that need to be post-processed."""
        client_type = 'torrent' if isinstance(client, GenericClient) else 'nzb'

        with self._status_cycle():
            for history_result in self._get_history_results_from_db(
                client,
                include_status=[
                    ClientStatusEnum.COMPLETED.value,
                    ClientStatusEnum.FAILED.value,
                    ClientStatusEnum.SEEDED.value,
                    ClientStatusEnum.COMPLETED.value | ClientStatusEnum.SEEDED.value,
                    ClientStatusEnum.COMPLETED.value | ClientStatusEnum.PAUSED.value,
                    ClientStatusEnum.COMPLETED.value | ClientStatusEnum.SEEDED.value | ClientStatusEnum.PAUSED.value,
                ],
            ):
                try:
                    status = self._get_client_status(client, history_result['info_hash'])
                    if not status:
                        continue

                    # Re-confirm this exact hash before enqueuing work for its files.
                    status = self._confirm_client_status(client, history_result['info_hash'], status)
                    if not status:
                        continue

                    # A task can resume checking/downloading after its history was marked
                    # complete. Use the current state before touching its files.
                    failed = ClientStatusEnum.FAILED in status
                    if not failed and not status.download_finished:
                        continue

                    log.debug(
                        'Sending postprocess job for {client_type} with info_hash: {info_hash}'
                        '\nstatus: {status}\nclient: {client}'
                        '\ndestination: {destination}\nresource: {resource}',
                        {
                            'client_type': client_type,
                            'info_hash': history_result['info_hash'],
                            'status': status,
                            'client': app.TORRENT_METHOD if client_type == 'torrent' else app.NZB_METHOD,
                            'destination': status.destination,
                            'resource': status.resource or history_result['resource']
                        }
                    )

                    resource = self._resolve_postprocess_resource(
                        status, history_result, failed=failed, client_type=client_type)
                    if not resource:
                        log.warning('Not starting postprocessing for info_hash {info_hash}, need a resource name.',
                                    {'info_hash': history_result['info_hash']})
                        continue

                    self._postprocess(
                        status.destination, history_result['info_hash'], resource,
                        failed=failed, client_type=client_type
                    )
                except DownloadClientConnectionException as error:
                    log.warning('The client cannot be reached or authentication is failing.'
                                '\nAbandon check postprocess. error: {error}', {'error': error})
                    continue

    @staticmethod
    def _is_valid_resource_name(resource):
        """Return whether the resource is a single path component."""
        if not isinstance(resource, str) or resource in ('', '.', '..'):
            return False
        return (os.path.basename(resource) == resource
                and not any(character in resource for character in ('/', '\\', '\0')))

    @staticmethod
    def _history_resource(history_result):
        """Return the history resource field if available."""
        try:
            return history_result['resource']
        except (KeyError, IndexError, TypeError):
            return None

    def _resolve_postprocess_resource(self, status, history_result, failed=False, client_type=None):
        """Return a scoped resource name, or None when processing must be postponed."""
        history_resource = self._history_resource(history_result)
        if status.resource:
            if not self._is_valid_resource_name(status.resource):
                log.warning(
                    'Not starting postprocessing for info_hash {info_hash}, invalid resource {resource}.',
                    {'info_hash': history_result['info_hash'], 'resource': status.resource})
                return None
            if client_type == 'torrent' and status.resource.lower().endswith('.nzb'):
                log.warning(
                    'Not starting postprocessing for info_hash {info_hash}, invalid torrent resource {resource}.',
                    {'info_hash': history_result['info_hash'], 'resource': status.resource})
                return None
            if getattr(status, 'resource_from_fallback', False) and history_resource and status.resource != history_resource:
                log.warning(
                    'Not starting postprocessing for info_hash {info_hash}, resource {resource} '
                    'does not match history resource {history_resource}.',
                    {'info_hash': history_result['info_hash'], 'resource': status.resource,
                     'history_resource': history_resource})
                return None
            if status.destination and (
                    os.path.islink(status.destination)
                    or os.path.islink(os.path.join(status.destination, status.resource))):
                log.warning(
                    'Not starting postprocessing for info_hash {info_hash}, symlink target rejected for {resource}.',
                    {'info_hash': history_result['info_hash'], 'resource': status.resource})
                return None
            return status.resource

        if failed and not status.destination:
            if not history_resource:
                return ''
            if not self._is_valid_resource_name(history_resource):
                log.warning(
                    'Not starting postprocessing for info_hash {info_hash}, invalid history resource {resource}.',
                    {'info_hash': history_result['info_hash'], 'resource': history_resource})
                return None
            if client_type == 'torrent' and history_resource.lower().endswith('.nzb'):
                log.warning(
                    'Not starting postprocessing for info_hash {info_hash}, invalid torrent resource {resource}.',
                    {'info_hash': history_result['info_hash'], 'resource': history_resource})
                return None
            return history_resource

        return None

    def _check_torrent_ratio(self, client):
        """Perform configured action after seed ratio reached (or by configuration)."""
        if app.TORRENT_SEED_ACTION == '':
            log.debug(
                'No global ratio or provider ratio configured for {client}, skipping actions.',
                {'client': client.name}
            )
            return

        # The base ClienStatus to include in the query.
        include = [
            ClientStatusEnum.COMPLETED.value | ClientStatusEnum.POSTPROCESSED.value
        ]

        from medusa.providers import get_provider_class
        from medusa.providers.generic_provider import GenericProvider

        with self._status_cycle():
            for history_result in self._get_history_results_from_db(
                client, include_status=include,
            ):
                provider_id = GenericProvider.make_id(history_result['provider'])
                provider = get_provider_class(provider_id)
                if not provider:
                    log.debug('Skip provider {provider} with id: {provider_id}',
                              {'provider': history_result['provider'], 'provider_id': provider_id})
                    continue

                action, ratio, default_ratio = app.TORRENT_SEED_ACTION, provider.ratio, app.TORRENT_SEED_RATIO
                provider_ratio = -1 if ratio == '' else ratio
                try:
                    desired_ratio = provider_ratio if provider_ratio > -1 else default_ratio
                except TypeError:
                    log.warning('could not get provider ratio {ratio} for provider {provider}', {
                        'ratio': provider_ratio, 'provider': provider_id
                    })
                    desired_ratio = default_ratio

                if desired_ratio == -1:
                    # Not sure if this option is of use.
                    continue

                info_hash = history_result['info_hash']
                try:
                    status = self._get_client_status(client, info_hash)
                    if not status or not status.download_finished:
                        continue

                    if (isinstance(status.ratio, bool)
                            or not isinstance(status.ratio, (int, float))
                            or not math.isfinite(status.ratio)
                            or status.ratio < 0):
                        log.warning('Invalid ratio {ratio} reported for torrent {info_hash} on {client}.',
                                    {'ratio': status.ratio, 'info_hash': info_hash, 'client': client.name})
                        continue

                    action_after_seeding = desired_ratio * 1.0 > 0.0
                    if status.ratio < desired_ratio * action_after_seeding:
                        continue
                except DownloadClientConnectionException as error:
                    log.warning('The client cannot be reached or authentication is failing.'
                                '\nAbandon check torrent ratio. error: {error}', {'error': error})
                    continue

                if action not in ('remove', 'pause', 'remove_with_data'):
                    log.debug('Invalid action {action}', {'action': action})
                    continue

                # Re-confirm this exact hash immediately before mutating the client.
                # A snapshot (shared or stale) never authorizes a seed action.
                try:
                    status = self._confirm_client_status(client, info_hash, status)
                    if not status or not status.download_finished:
                        continue
                    if (isinstance(status.ratio, bool)
                            or not isinstance(status.ratio, (int, float))
                            or not math.isfinite(status.ratio)
                            or status.ratio < 0):
                        log.warning('Invalid ratio {ratio} reported for torrent {info_hash} on {client}.',
                                    {'ratio': status.ratio, 'info_hash': info_hash, 'client': client.name})
                        continue
                    if status.ratio < desired_ratio * action_after_seeding:
                        continue
                except DownloadClientConnectionException as error:
                    log.warning('The client cannot be reached or authentication is failing.'
                                '\nAbandon check torrent ratio. error: {error}', {'error': error})
                    continue

                log.debug(
                    'Ratio of ({ratio}) reached for torrent {info_hash}, starting action: {action}.',
                    {'ratio': status.ratio, 'info_hash': info_hash, 'action': action}
                )
                current_provider = get_provider_class(provider_id)
                if (not current_provider or action != app.TORRENT_SEED_ACTION
                        or ratio != current_provider.ratio or default_ratio != app.TORRENT_SEED_RATIO):
                    continue
                if action == 'remove':
                    result = client.remove_torrent(info_hash)
                elif action == 'pause':
                    result = client.pause_torrent(info_hash)
                else:
                    result = client.remove_torrent_data(info_hash)

                # rTorrent can return integer zero on success.
                if result is False or result is None:
                    log.warning('Seed action {action} failed for torrent {info_hash} on {client}.',
                                {'action': action, 'info_hash': info_hash, 'client': client.name})
                    continue

                self.save_status_to_history(history_result, ClientStatus(status_string='SeededAction'))

    def _postprocess(self, path, info_hash, resource_name, failed=False, client_type=None):
        """Queue a postprocess action.

        :param path: Path to process
        :type path: str
        :param info_hash: info hash
        :type info_hash: str
        :param resource_name: Resource name
        :type resource_name: str
        :param failed: Flag to determin if this was a failed download
        :type failed: bool
        :param client_type: Client type ('nzb', 'torrent')
        :type client_type: str
        """
        # Use the info hash get a segment of episodes.
        history_items = self.main_db_con.select(
            'SELECT * FROM history WHERE info_hash = ?',
            [info_hash]
        )

        episodes = []
        for history_item in history_items:
            # Search for show in library
            show = Show.find_by_id(app.showList, history_item['indexer_id'], history_item['showid'])
            if not show:
                # Show is "no longer" available in library.
                continue
            episodes.append(show.get_episode(history_item['season'], history_item['episode']))

        queue_item = PostProcessQueueItem(
            path, info_hash, resource_name=resource_name,
            failed=failed, episodes=episodes, client_type=client_type,
            process_single_resource=True
        )
        try:
            app.post_processor_queue_scheduler.action.add_item(queue_item)
        except ValueError as error:
            log.debug(
                'Skipping postprocess queue item for path {path} resource {resource}: {error}',
                {'path': path, 'resource': resource_name, 'error': error}
            )

    def _clean(self, client):
        """Update status in the history table for torrents/nzb's that can't be located anymore."""
        client_type = 'torrent' if isinstance(client, GenericClient) else 'nzb'

        with self._status_cycle():
            for history_result in self._get_history_results_from_db(client):
                try:
                    status = self._get_client_status(client, history_result['info_hash'])
                    if status:
                        continue

                    # A miss in the shared snapshot proves nothing: retire only
                    # when this hash's own fresh check confirms its absence.
                    # Unknown state raises and never retires.
                    if self._confirm_client_status(client, history_result['info_hash'], None):
                        continue

                    log.debug(
                        'Cannot find {client_type} on {client} with info_hash {info_hash}'
                        'Adding status Removed, to prevent from future processing.',
                        {
                            'client_type': client_type,
                            'client': app.TORRENT_METHOD if client_type == 'torrent' else app.NZB_METHOD,
                            'info_hash': history_result['info_hash']
                        }
                    )
                    new_status = ClientStatus(int(history_result['client_status']))
                    new_status.add_status_string('Removed')
                    self.save_status_to_history(history_result, new_status)
                except DownloadClientConnectionException as error:
                    log.warning('The client cannot be reached or authentication is failing.'
                                '\nAbandon cleanup. error: {error}', {'error': error})

    def run(self, force=False):
        """Start the Download Handler Thread."""
        if self.amActive:
            log.debug('Download handler is still running, not starting it again')
            return

        self.amActive = True
        # Push an update to any open Web UIs through the WebSocket
        ws.Message('QueueItemUpdate', self._to_json).push()

        try:
            settings = self._torrent_settings()
            enabled, method = settings[:2]
            if enabled and method != 'blackhole':
                torrent_client = torrent.get_client_class(method)()
                with self._status_cycle():
                    self._torrent_setup_config = settings
                    if self._torrent_settings() != settings:
                        raise DownloadClientConnectionException('Torrent settings changed during client setup.')
                    self._update_status(torrent_client)
                    self._check_postprocess(torrent_client)
                    self._check_torrent_ratio(torrent_client)
                    self._clean(torrent_client)
        except NotImplementedError:
            log.warning('Feature not currently implemented for this torrent client({torrent_client})',
                        torrent_client=app.TORRENT_METHOD)
        except (RequestException, DownloadClientConnectionException) as error:
            log.warning('Unable to connect to {torrent_client}. Error: {error}',
                        torrent_client=app.TORRENT_METHOD, error=error)
        except Exception as error:
            log.exception('Exception while checking torrent status. with error: {error}', {'error': error})

        try:
            if app.USE_NZBS and app.NZB_METHOD != 'blackhole':
                nzb_client = sab if app.NZB_METHOD == 'sabnzbd' else nzbget
                with self._status_cycle():
                    self._update_status(nzb_client)
                    self._check_postprocess(nzb_client)
                    self._clean(nzb_client)
        except NotImplementedError:
            log.warning('Feature not currently implemented for this torrent client({torrent_client})',
                        torrent_client=app.TORRENT_METHOD)
        except (RequestException, DownloadClientConnectionException) as error:
            log.warning('Unable to connect to {torrent_client}. Error: {error}',
                        torrent_client=app.TORRENT_METHOD, error=error)
        except Exception as error:
            log.exception('Exception while checking torrent status. with error: {error}', {'error': error})

        self.amActive = False
        # Push an update to any open Web UIs through the WebSocket
        ws.Message('QueueItemUpdate', self._to_json).push()
