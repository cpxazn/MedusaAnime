# coding=utf-8

"""qBittorrent Client."""

from __future__ import unicode_literals

import logging
import math
import os
import re
from pathlib import PurePosixPath, PureWindowsPath

from medusa import app
from medusa.clients.torrent.generic import GenericClient
from medusa.helper.exceptions import DownloadClientConnectionException
from medusa.logger.adapters.style import BraceAdapter
from medusa.schedulers.download_handler import ClientStatus

from requests.auth import HTTPDigestAuth
from requests.compat import urljoin
from requests.exceptions import RequestException

log = BraceAdapter(logging.getLogger(__name__))
log.logger.addHandler(logging.NullHandler())

# qBittorrent 5.0 reports Web API 2.11.2 and replaces pause/resume with stop/start.
QBITTORRENT_START_STOP_API = (2, 11, 2)
_INFO_HASH_RE = re.compile(r'(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})', re.ASCII)
_WINDOWS_DRIVE_RE = re.compile(r'^[A-Za-z]:')
_UPLOAD_COMPLETE_STATES = (
    'uploading', 'queuedUP', 'checkingUP', 'forcedUP', 'stalledUP', 'pausedUP', 'stoppedUP'
)


class APIUnavailableError(Exception):
    """Raised when the API version is not available."""


class QBittorrentAPI(GenericClient):
    """qBittorrent API class."""

    def __init__(self, host=None, username=None, password=None):
        """Constructor.

        :param host:
        :type host: string
        :param username:
        :type username: string
        :param password:
        :type password: string
        """
        super(QBittorrentAPI, self).__init__('qBittorrent', host, username, password)
        self.url = self.host
        # Auth for API v1.0.0 (qBittorrent v3.1.x and older)
        self.session.auth = HTTPDigestAuth(self.username, self.password)

        self.api = None
        self._get_auth()

    def _get_auth(self):
        """Authenticate with the client using the most recent API version available for use."""
        try:
            auth = self._get_auth_v2()
            version = 2
        except APIUnavailableError:
            auth = self._get_auth_legacy()
            version = 1

        if not auth:
            # Authentication failed
            return auth

        # Get API version
        if version == 2:
            self.url = urljoin(self.host, 'api/v2/app/webapiVersion')
            try:
                response = self.session.get(self.url, verify=app.TORRENT_VERIFY_CERT)
                if not response or not response.text:
                    raise ValueError('Response from client is empty. [Status: {0}]'.format(response.status_code))
                # Make sure version is using the (major, minor, release) format
                version = tuple(map(int, response.text.split('.')))
                # Fill up with zeros to get the correct format. e.g: (2, 3) => (2, 3, 0)
                self.api = version + (0,) * (3 - len(version))
            except (AttributeError, ValueError) as error:
                log.error('{name}: Unable to get API version. Error: {error!r}',
                          {'name': self.name, 'error': error})
        elif version == 1:
            try:
                self.url = urljoin(self.host, 'version/api')
                version = int(self.session.get(self.url, verify=app.TORRENT_VERIFY_CERT).text)
                # Convert old API versioning to new versioning (major, minor, release)
                self.api = (1, version % 100, 0)
            except Exception:
                self.api = (1, 0, 0)

        return auth

    def _get_auth_v2(self):
        """Authenticate using API v2."""
        self.url = urljoin(self.host, 'api/v2/auth/login')
        data = {
            'username': self.username,
            'password': self.password,
        }
        try:
            self.response = self.session.post(self.url, data=data, verify=app.TORRENT_VERIFY_CERT)
        except Exception as error:
            log.warning('{name}: Exception while trying to authenticate: {error}',
                        {'name': self.name, 'error': error}, exc_info=1)
            return None

        if self.response is None:
            log.warning('{name}: Could not connect, check your config',
                        {'name': self.name})
            return None

        if self.response.status_code in (200, 204):
            if self.response.text == 'Fails.':
                log.warning('{name}: Invalid Username or Password, check your config',
                            {'name': self.name})
                return None

            # Successful log in. qBittorrent WebAPI 2.14.0 no longer returns
            # "Ok."; preserve the legacy auth value when it exists.
            self.auth = self.response.text or True

            return self.auth

        if self.response.status_code == 401:
            log.warning('{name}: Invalid Username or Password, check your config',
                        {'name': self.name})
            return None

        if self.response.status_code == 404:
            # API v2 is not available
            raise APIUnavailableError()

        if self.response.status_code == 403:
            log.warning('{name}: Your IP address has been banned after too many failed authentication attempts.'
                        ' Restart {name} to unban.',
                        {'name': self.name})
            return None

    def _get_auth_legacy(self):
        """Authenticate using legacy API."""
        self.url = urljoin(self.host, 'login')
        data = {
            'username': self.username,
            'password': self.password,
        }
        try:
            self.response = self.session.post(self.url, data=data, verify=app.TORRENT_VERIFY_CERT)
        except Exception as error:
            log.warning('{name}: Exception while trying to authenticate: {error}',
                        {'name': self.name, 'error': error}, exc_info=1)
            return None

        # API v1.0.0 (qBittorrent v3.1.x and older)
        if self.response.status_code == 404:
            try:
                self.response = self.session.get(self.host, verify=app.TORRENT_VERIFY_CERT)
            except Exception as error:
                log.warning('{name}: Exception while trying to authenticate: {error}',
                            {'name': self.name, 'error': error}, exc_info=1)
                return None

        self.session.cookies = self.response.cookies
        self.auth = (self.response.status_code != 404) or None

        return self.auth

    def _add_torrent_uri(self, result):

        command = 'api/v2/torrents/add' if self.api >= (2, 0, 0) else 'command/download'
        self.url = urljoin(self.host, command)
        data = {
            'urls': result.url,
        }
        if self.api >= (2, 0, 0):
            if os.path.isabs(app.TORRENT_PATH):
                data['savepath'] = app.TORRENT_PATH

            label = app.TORRENT_LABEL_ANIME if result.series.is_anime else app.TORRENT_LABEL

            if label:
                data['category'] = label

        return self._request(method='post', data=data, cookies=self.session.cookies)

    def _add_torrent_file(self, result):

        command = 'api/v2/torrents/add' if self.api >= (2, 0, 0) else 'command/upload'
        self.url = urljoin(self.host, command)
        files = {
            'torrents': result.content
        }
        data = {}
        if self.api >= (2, 0, 0):
            if os.path.isabs(app.TORRENT_PATH):
                data['savepath'] = app.TORRENT_PATH

            label = app.TORRENT_LABEL_ANIME if result.series.is_anime else app.TORRENT_LABEL

            if label:
                data['category'] = label

        return self._request(method='post', data=data, files=files, cookies=self.session.cookies)

    def _set_torrent_label(self, result):

        label = app.TORRENT_LABEL_ANIME if result.series.is_anime else app.TORRENT_LABEL
        if not label:
            return True

        api = self.api
        if api >= (2, 0, 0):
            self.url = urljoin(self.host, 'api/v2/torrents/setCategory')
            label_key = 'category'
        elif api > (1, 6, 0):
            label_key = 'Category' if api >= (1, 10, 0) else 'Label'
            self.url = urljoin(self.host, 'command/set' + label_key)

        data = {
            'hashes': result.hash.lower(),
            label_key.lower(): label.replace(' ', '_'),
        }
        ok = self._request(method='post', data=data, cookies=self.session.cookies)

        if self.response.status_code == 409:
            log.warning('{name}: Unable to set torrent label. You need to create the label '
                        ' in {name} first.', {'name': self.name})
            ok = True

        return ok

    def _set_torrent_priority(self, result):

        command = 'api/v2/torrents' if self.api >= (2, 0, 0) else 'command'
        method = 'increase' if result.priority == 1 else 'decrease'
        self.url = urljoin(self.host, '{command}/{method}Prio'.format(command=command, method=method))
        data = {
            'hashes': result.hash.lower(),
        }
        ok = self._request(method='post', data=data, cookies=self.session.cookies)

        if self.response.status_code == (409 if self.api >= (2, 0, 0) else 403):
            log.info('{name}: Unable to set torrent priority because torrent queueing'
                     ' is disabled in {name} settings.', {'name': self.name})
            ok = True

        return ok

    def _uses_start_stop_api(self):
        """Return whether the connected qBittorrent Web API uses start/stop endpoints."""
        return bool(self.api) and self.api >= QBITTORRENT_START_STOP_API

    def _torrent_state_endpoint(self, active):
        """Return the torrent-state endpoint for the reported Web API version."""
        if self._uses_start_stop_api():
            return 'start' if active else 'stop'
        return 'resume' if active else 'pause'

    def _normalize_torrent_state(self, state):
        """Translate state names to the API generation reported by the client."""
        if self._uses_start_stop_api():
            if state == 'resume':
                return 'start'
            if state == 'pause':
                return 'stop'
            return state

        if state == 'start':
            return 'resume'
        if state == 'stop':
            return 'pause'
        return state

    def _set_torrent_state(self, result):
        """Set torrent active or suspended state using a single API request."""
        suspended = app.TORRENT_PAUSED or app.TORRENT_STOPPED
        state = self._torrent_state_endpoint(active=not suspended)
        return self.pause_torrent(result.hash, state=state)

    def pause_torrent(self, info_hash, state='pause'):
        """Pause or resume/start torrent depending on the connected Web API version."""
        state = self._normalize_torrent_state(state)
        command = 'api/v2/torrents' if self.api >= (2, 0, 0) else 'command'
        hashes_key = 'hashes' if self.api >= (1, 18, 0) else 'hash'
        self.url = urljoin(self.host, '{command}/{state}'.format(command=command, state=state))
        data = {
            hashes_key: info_hash.lower()
        }
        return self._request(method='post', data=data, cookies=self.session.cookies)

    def stop_torrent(self, info_hash, state='stop'):
        """Stop or start torrent depending on the connected Web API version."""
        return self.pause_torrent(info_hash, state=state)

    def _remove(self, info_hash, from_disk=False):
        """Remove torrent from client using given info_hash.

        :param info_hash: Info hash
        :type info_hash: string
        :param from_disk:
        :type from_disk: boolean
        :return
        :rtype: bool
        """
        data = {
            'hashes': info_hash.lower(),
        }

        data['deleteFiles'] = from_disk

        if self.api >= (2, 0, 0):
            self.url = urljoin(self.host, 'api/v2/torrents/delete')
        else:
            self.url = urljoin(self.host, 'command/deletePerm')

        return self._request(method='post', data=data, cookies=self.session.cookies)

    def remove_torrent(self, info_hash):
        """Remove torrent from client and disk using given info_hash.

        :param info_hash:
        :type info_hash: string
        :return
        :rtype: bool
        """
        return self._remove(info_hash)

    def remove_torrent_data(self, info_hash):
        """Remove torrent from client and disk using given info_hash.

        :param info_hash:
        :type info_hash: string
        :return
        :rtype: bool
        """
        return self._remove(info_hash, from_disk=True)

    def status_config_key(self):
        """Return the combined client-instance and app configuration identity for status reads.

        Includes credentials so edits invalidate status decisions. Never include
        this value in a log message.
        """
        return (
            getattr(self, 'host', None),
            getattr(self, 'username', None),
            getattr(self, 'password', None),
            getattr(self, 'api', None),
            getattr(self, 'torrent_path', None),
            app.USE_TORRENTS,
            app.TORRENT_METHOD,
            bool(getattr(app, 'TORRENT_VERIFY_CERT', False)),
            getattr(app, 'TORRENT_HOST', None),
            getattr(app, 'TORRENT_USERNAME', None),
            getattr(app, 'TORRENT_PASSWORD', None),
        )

    @classmethod
    def _index_torrents(cls, torrents):
        """Index a validated snapshot by lowercase info hash, rejecting ambiguous identities."""
        index = {}
        for torrent in torrents:
            key = torrent['hash'].lower()
            if key in index:
                raise DownloadClientConnectionException('Duplicate qBittorrent torrent identity in response.')
            index[key] = torrent
        return index

    def _local_get_json(self, url, params, config):
        """GET and parse JSON using a response that is local to this request.

        Never reads the shared self.response attribute, so an interleaved client
        call cannot change the payload the caller looks up. Any transport error,
        unexpected status, invalid payload or configuration drift raised between
        the request and its use yields DownloadClientConnectionException (unknown).
        """
        try:
            response = self.session.request(
                'get', url, params=params, cookies=self.session.cookies, timeout=60,
                verify=self.verify if app.TORRENT_VERIFY_CERT else False
            )
        except RequestException as error:
            raise DownloadClientConnectionException('Error while fetching torrent. Error: {0}'.format(error))

        status_code = getattr(response, 'status_code', None)
        if status_code != 200:
            log.warning('Unexpected HTTP status {status} while fetching torrents.', {'status': status_code})
            raise DownloadClientConnectionException(
                'Unexpected HTTP status {0} while fetching torrents.'.format(status_code))
        try:
            payload = response.json()
        except (AttributeError, TypeError, ValueError) as error:
            raise DownloadClientConnectionException(
                'Invalid response while fetching torrents. Error: {0}'.format(error)) from error

        if self.status_config_key() != config:
            raise DownloadClientConnectionException('Configuration changed while fetching torrents.')
        return payload

    def _get_torrents(self, filter=None, category=None, sort=None):
        """Fetch the complete torrent list afresh.

        Nothing is cached on the client: callers own any snapshot lifetime, so a
        snapshot can never outlive the caller's cycle or leak between threads.
        """
        config = self.status_config_key()
        if not self.api:
            raise DownloadClientConnectionException('Error while fetching torrent. Not authenticated.')

        params = {}
        if self.api >= (2, 0, 0):
            url = urljoin(self.host, 'api/v2/torrents/info')
            if filter:
                params['filter'] = filter
            if category:
                params['category'] = category
            if sort:
                params['sort'] = sort
        else:
            url = urljoin(self.host, 'json/torrents')

        return self._validate_torrents(self._local_get_json(url, params, config))

    def build_status_snapshot(self):
        """Return a fresh {lowercase info hash: torrent record} snapshot for the caller's cycle.

        The snapshot is non-authoritative: a miss never proves removal, and only
        confirm_status() may authorize a destructive decision. The caller must
        discard the snapshot when its cycle ends.
        """
        return self._index_torrents(self._get_torrents())

    def confirm_status(self, info_hash):
        """Confirm the current state of one torrent immediately before an authoritative action.

        Returns a ClientStatus when the hash is present, None when its absence is
        confirmed, and raises DownloadClientConnectionException when the state is
        unknown. WebAPI v2 uses a hash-scoped torrents/info query; rows that are
        unrelated to the requested hash never count as proof of absence. Older
        APIs have no hash filter and use a safe fresh full read instead.
        """
        if not self.api:
            raise DownloadClientConnectionException('Error while fetching torrent. Not authenticated.')
        if not isinstance(info_hash, str) or not _INFO_HASH_RE.fullmatch(info_hash):
            raise DownloadClientConnectionException('Cannot confirm status of a malformed torrent hash.')

        torrent = None
        if self.api >= (2, 0, 0):
            config = self.status_config_key()
            payload = self._local_get_json(
                urljoin(self.host, 'api/v2/torrents/info'), {'hashes': info_hash.lower()}, config)
            rows = self._validate_torrents(payload)
            if not rows:
                # Complete hash-scoped result: confirmed absent.
                return
            exact = [row for row in rows if row['hash'].lower() == info_hash.lower()]
            if len(exact) > 1:
                raise DownloadClientConnectionException('Duplicate qBittorrent torrent identity in response.')
            if exact:
                torrent = exact[0]
            else:
                # The response ignored hash scoping. Unrelated filtered rows are
                # not evidence of absence: use a fresh complete snapshot instead.
                torrent = self._torrent_properties(info_hash)
        else:
            # Older API: no hash filter available, fresh full read fallback.
            torrent = self._torrent_properties(info_hash)

        if not torrent:
            return
        return self._status_from_torrent(torrent, info_hash)

    def _validate_torrents(self, torrents):
        """Return a complete torrent snapshot, rejecting malformed or partial responses."""
        if not isinstance(torrents, list) or not all(
                isinstance(torrent, dict)
                and isinstance(torrent.get('hash'), str)
                and _INFO_HASH_RE.fullmatch(torrent['hash'])
                for torrent in torrents):
            raise DownloadClientConnectionException('Incomplete response while fetching torrents.')
        seen = set()
        for row in torrents:
            identity = row['hash'].lower()
            if identity in seen:
                raise DownloadClientConnectionException('Duplicate qBittorrent torrent identity in response.')
            seen.add(identity)
            self._status_from_torrent(row, identity, log_status=False)
        return torrents

    @staticmethod
    def _is_windows_path(path):
        """Return whether path uses Windows separators or a drive prefix."""
        return '\\' in path or bool(_WINDOWS_DRIVE_RE.match(path))

    @classmethod
    def _parse_path_parts(cls, path, allow_trailing_sep=False, require_absolute=False):
        """Validate path segments and return (is_windows, parts)."""
        if not isinstance(path, str) or not path or '\0' in path:
            raise ValueError('Invalid path')
        if not allow_trailing_sep and path.endswith(('/', '\\')):
            raise ValueError('Trailing separator in path')
        raw_parts = path.replace('\\', '/').split('/')
        if any(part in ('.', '..') for part in raw_parts):
            raise ValueError('Path traversal segment in path')
        is_windows = cls._is_windows_path(path)
        pure_path = PureWindowsPath(path) if is_windows else PurePosixPath(path)
        if require_absolute and not pure_path.is_absolute():
            raise ValueError('Relative path is not allowed')
        if not pure_path.parts:
            raise ValueError('Empty path parts')
        return is_windows, pure_path.parts

    @staticmethod
    def _parse_finite_float(value, field_name):
        """Parse a finite non-boolean numeric value."""
        if value is None or isinstance(value, bool):
            raise ValueError('Invalid {0}'.format(field_name))
        number = float(value)
        if not math.isfinite(number):
            raise ValueError('Non-finite {0}'.format(field_name))
        return number

    @classmethod
    def _torrent_resource_with_source(cls, torrent, save_path=None):
        """Return (resource_name, from_fallback) scoped to save_path."""
        if save_path is None:
            save_path = torrent.get('save_path')
        try:
            save_is_windows, save_parts = cls._parse_path_parts(
                save_path, allow_trailing_sep=True, require_absolute=True)
        except ValueError as error:
            raise DownloadClientConnectionException(
                'Invalid qBittorrent save path. Error: {0}'.format(error)) from error

        content_path = torrent.get('content_path')
        if content_path is not None and content_path != '':
            try:
                content_is_windows, content_parts = cls._parse_path_parts(
                    content_path, allow_trailing_sep=False, require_absolute=True)
            except ValueError as error:
                raise DownloadClientConnectionException(
                    'Invalid qBittorrent torrent resource path. Error: {0}'.format(error)) from error
            if content_is_windows != save_is_windows:
                raise DownloadClientConnectionException('Mismatched qBittorrent path style.')
            if len(content_parts) != len(save_parts) + 1:
                raise DownloadClientConnectionException('Uncontained qBittorrent torrent resource path.')
            if save_is_windows:
                prefix_matches = [part.lower() for part in content_parts[:-1]] == [part.lower() for part in save_parts]
            else:
                prefix_matches = content_parts[:-1] == save_parts
            if not prefix_matches:
                raise DownloadClientConnectionException('Uncontained qBittorrent torrent resource path.')
            resource = content_parts[-1]
            if resource in ('.', '..') or any(character in resource for character in ('/', '\\', '\0')):
                raise DownloadClientConnectionException('Invalid qBittorrent torrent resource path.')
            return resource, False

        name = torrent.get('name')
        if name is None or name == '':
            return '', False
        if not isinstance(name, str) or name in ('.', '..') or any(
                character in name for character in ('/', '\\', '\0')):
            raise DownloadClientConnectionException('Invalid qBittorrent torrent resource name.')
        return name, True

    @classmethod
    def _torrent_resource(cls, torrent, save_path=None):
        """Return a safe single-component resource name for the current torrent."""
        return cls._torrent_resource_with_source(torrent, save_path=save_path)[0]

    def _torrent_properties(self, info_hash, snapshot=None):
        """Return the torrent record for info_hash from a snapshot or a fresh full read."""
        if not isinstance(info_hash, str) or not info_hash:
            return
        if snapshot is not None:
            return snapshot.get(info_hash.lower())

        torrent_list = self._get_torrents()
        if not torrent_list:
            log.debug('Could not get any torrent from qbittorrent api.')
            return

        torrent = self._index_torrents(torrent_list).get(info_hash.lower())
        if torrent is not None:
            return torrent

        log.debug('Could not locate torrent with {hash} status.', {'hash': info_hash})

    def _torrent_contents(self, info_hash):
        """
        Get torrent contents.

        Used to get the torrent status.
        The torrents/properties route, will provide if the torrent has finished downloading.
        But we also want to know if seeding has been completed.
        """
        self.url = urljoin(self.host, 'api/v2/torrents/contents')
        data = {
            'hash': info_hash.lower(),
        }

        log.info('Checking {client} torrent {hash} contents.', {'client': self.name, 'hash': info_hash})
        if not self._request(method='post', data=data, cookies=self.session.cookies):
            log.warning('Torrent hash {hash} not found.', {'hash': info_hash})
            return {}

        return self.response.json()

    def torrent_completed(self, info_hash):
        """Check if torrent has finished downloading."""
        get_status = self.get_status(info_hash)
        if not get_status:
            return False

        return str(get_status) == 'Completed'

    def torrent_seeded(self, info_hash):
        """Check if torrent has finished seeding."""
        get_status = self.get_status(info_hash)
        if not get_status:
            return False

        return str(get_status) == 'Seeded'

    def torrent_ratio(self, info_hash):
        """Get torrent ratio."""
        get_status = self.get_status(info_hash)
        if not get_status:
            return False

        return get_status.ratio

    def torrent_progress(self, info_hash):
        """Get torrent download progress."""
        get_status = self.get_status(info_hash)
        if not get_status:
            return False

        return get_status.progress

    def get_status(self, info_hash, snapshot=None):
        """Return torrent status, resolved from a cycle snapshot when one is supplied."""
        torrent = self._torrent_properties(info_hash, snapshot=snapshot)
        if not torrent:
            return

        return self._status_from_torrent(torrent, info_hash)

    def _status_from_torrent(self, torrent, info_hash, log_status=True):
        """Build a ClientStatus from one torrent record."""
        client_status = ClientStatus()
        try:
            state = torrent['state']
            if not isinstance(state, str) or not state.strip():
                raise ValueError('Invalid torrent state')
            destination = torrent['save_path']
            self._parse_path_parts(destination, allow_trailing_sep=True, require_absolute=True)

            # Store ratio (API may return numbers as strings depending on client/proxy)
            ratio = self._parse_finite_float(torrent['ratio'], 'ratio')
            if ratio < 0:
                raise ValueError('Negative torrent ratio')

            # Store progress. Prefer the API progress field (0.0-1.0); fall back to downloaded/size.
            # Coerce to float: some qBittorrent setups return these fields as strings.
            if torrent.get('progress') is not None:
                progress_ratio = self._parse_finite_float(torrent['progress'], 'progress')
                if not 0.0 <= progress_ratio <= 1.0:
                    raise ValueError('Torrent progress out of range')
                progress = int(progress_ratio * 100)
                complete_progress = progress_ratio == 1.0
            else:
                raw_size = torrent['size']
                raw_downloaded = torrent['downloaded']
                size = self._parse_finite_float(raw_size, 'size')
                downloaded = self._parse_finite_float(raw_downloaded, 'downloaded')
                if size < 0 or downloaded < 0:
                    raise ValueError('Negative torrent size or downloaded')
                if size == 0:
                    if downloaded > 0:
                        raise ValueError('Downloaded bytes exceed zero torrent size')
                    progress = 0
                    complete_progress = False
                else:
                    if downloaded > size:
                        raise ValueError('Downloaded bytes exceed torrent size')
                    progress = int(downloaded / size * 100)
                    if (isinstance(raw_size, int) and not isinstance(raw_size, bool)
                            and isinstance(raw_downloaded, int) and not isinstance(raw_downloaded, bool)):
                        complete_progress = raw_downloaded == raw_size
                    else:
                        complete_progress = downloaded == size

            if state in _UPLOAD_COMPLETE_STATES and (not complete_progress or progress < 100):
                raise ValueError(
                    'Contradictory qBittorrent upload state [{0}] with incomplete progress'.format(state)
                )

            resource, from_fallback = self._torrent_resource_with_source(torrent, save_path=destination)
        except DownloadClientConnectionException:
            raise
        except (AttributeError, KeyError, OverflowError, TypeError, ValueError) as error:
            raise DownloadClientConnectionException(
                'Incomplete data for qBittorrent torrent {0}. Error: {1}'.format(info_hash, error)) from error

        if state in ('downloading', 'checkingDL', 'forcedDL', 'metaDL', 'queuedDL'):
            client_status.set_status_string('Downloading')

        # Might want to separate these into a PausedDl and PausedUl in future.
        # qBittorrent 5.0+ reports stoppedDL instead of pausedDL.
        if state in ('pausedDL', 'stalledDL', 'stoppedDL'):
            client_status.set_status_string('Paused')

        if state == 'error':
            client_status.set_status_string('Failed')

        if state in _UPLOAD_COMPLETE_STATES:
            client_status.set_status_string('Completed')

        # if torrent['ratio'] >= torrent['max_ratio']:
        #     client_status.set_status_string('Seeded')

        client_status.ratio = ratio
        client_status.progress = progress
        # Store destination and resource
        client_status.destination = destination
        client_status.resource = resource
        client_status.resource_from_fallback = from_fallback

        if log_status:
            log.info('Qbittorrent torrent: [{name}] using state: [{state}]', {
                'name': client_status.resource, 'state': state
            })

        return client_status


api = QBittorrentAPI
