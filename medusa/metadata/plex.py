# coding=utf-8
"""Plex metadata module."""

from __future__ import unicode_literals

import errno
import logging
import os
import re
import stat
import tempfile
import threading

from medusa import helpers
from medusa.indexers.imdb.api import ImdbIdentifier
from medusa.logger.adapters.style import BraceAdapter
from medusa.metadata import generic

log = BraceAdapter(logging.getLogger(__name__))
log.logger.addHandler(logging.NullHandler())

_EPISODE_KEY_PATTERN = re.compile(r'^s(\d+)e(\d+)$')
_SPECIAL_KEY_PATTERN = re.compile(r'^(?:s0+e)?(\d+)$')
_MANAGED_SHOW_HEADERS = frozenset(('title', 'year', 'tvdbid', 'tmdbid', 'imdbid'))
# Reject every separator recognized by str.splitlines(), plus NUL.
_UNSAFE_FIELD_CHARS = '\r\n\v\f\x1c\x1d\x1e\x85\u2028\u2029\x00'
_PLEXMATCH_LOCKS = {}
_PLEXMATCH_LOCKS_LOCK = threading.Lock()


def _coerce_path(path):
    """Return path as a string, or None if missing or invalid."""
    if path is None:
        return None
    try:
        path = os.fspath(path)
    except TypeError:
        return None
    if not isinstance(path, str):
        return None
    return path


def _is_safe_path(path):
    """Return True if path is non-empty and free of control chars or traversal."""
    if not isinstance(path, str):
        return False
    if not path or not path.strip():
        return False
    if any(char in path for char in _UNSAFE_FIELD_CHARS):
        return False
    if '..' in path.replace('\\', '/').split('/'):
        return False
    return True


def _get_plexmatch_lock(path):
    """Return a process-wide re-entrant lock for one series .plexmatch file."""
    key = os.path.realpath(path)
    with _PLEXMATCH_LOCKS_LOCK:
        lock = _PLEXMATCH_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _PLEXMATCH_LOCKS[key] = lock
        return lock


def _inspect_plexmatch(path):
    """Inspect metadata target without following a symlinked target file."""
    try:
        target_stat = os.lstat(path)
    except OSError as error:
        if error.errno == errno.ENOENT:
            return 'absent', None
        log.error(
            'Unable to inspect metadata file at {location}: {error}',
            {'location': path, 'error': error},
        )
        return 'error', None

    if stat.S_ISLNK(target_stat.st_mode):
        log.error(
            'Refusing symlinked metadata target at {location}',
            {'location': path},
        )
        return 'error', None

    if not stat.S_ISREG(target_stat.st_mode):
        log.error(
            'Refusing non-regular metadata target at {location}',
            {'location': path},
        )
        return 'error', None

    return 'exists', stat.S_IMODE(target_stat.st_mode)


def _target_file_mode(directory, existing_mode):
    """Return POSIX file mode to apply to temp file before atomic replace."""
    if os.name in ('nt', 'ce'):
        return None
    if existing_mode is not None:
        return existing_mode
    parent_stat = os.stat(directory)
    return helpers.file_bit_filter(stat.S_IMODE(parent_stat.st_mode))


def _parse_header_key(line):
    """Parse a managed show header key, or return None for other lines."""
    stripped = line.strip()
    if not stripped or stripped.startswith('#') or ':' not in stripped:
        return None
    key = stripped.split(':', 1)[0].strip().lower()
    if key in _MANAGED_SHOW_HEADERS:
        return key
    return None


def _merge_show_data(existing_content, header_data):
    """Refresh managed show headers while preserving mappings, comments, and directives."""
    header_lines = [line for line in header_data.splitlines() if line.strip()]
    if not header_lines:
        return ''

    if existing_content is None:
        return '\n'.join(header_lines) + '\n'

    preserved_before = []
    preserved_after = []
    seen_header = False
    for line in existing_content.splitlines():
        if _parse_header_key(line) is not None:
            seen_header = True
            continue
        if not seen_header:
            preserved_before.append(line)
        else:
            preserved_after.append(line)

    if seen_header:
        merged_lines = preserved_before + header_lines + preserved_after
    else:
        merged_lines = header_lines + preserved_before

    return '\n'.join(merged_lines) + '\n'


def _parse_episode_key(line):
    """Parse a typed episode/special hint key, or return None for other lines."""
    stripped = line.strip()
    if not stripped or stripped.startswith('#'):
        return None

    parts = stripped.split(':', 2)
    if len(parts) < 2:
        return None

    hint_type = parts[0].strip().lower()
    token = parts[1].strip().lower()
    if hint_type == 'ep':
        match = _EPISODE_KEY_PATTERN.match(token)
        if not match:
            return None
        season = int(match.group(1))
        episode = int(match.group(2))
        if season == 0:
            return ('sp', episode)
        return ('ep', season, episode)
    if hint_type == 'sp':
        match = _SPECIAL_KEY_PATTERN.match(token)
        if not match:
            return None
        return ('sp', int(match.group(1)))
    return None


def _episode_key(ep_obj):
    if int(ep_obj.season) == 0:
        return ('sp', int(ep_obj.episode))
    return ('ep', int(ep_obj.season), int(ep_obj.episode))


def _episode_relative_location(ep_obj):
    """Return validated lexical relative path for ep_obj inside its series root, or None."""
    if not ep_obj or not getattr(ep_obj, 'series', None):
        return None

    series_location = _coerce_path(getattr(ep_obj.series, 'location', None))
    ep_location = _coerce_path(getattr(ep_obj, 'location', None))
    if not (_is_safe_path(series_location) and _is_safe_path(ep_location)):
        return None

    series_norm = os.path.normpath(series_location)
    ep_norm = os.path.normpath(ep_location)
    if series_norm in ('', '.') or ep_norm == series_norm:
        return None

    try:
        common = os.path.commonpath([series_norm, ep_norm])
    except ValueError:
        return None

    if common != series_norm:
        return None

    relative = os.path.relpath(ep_norm, series_norm)
    if (
        not relative
        or relative in ('.', '..')
        or relative.startswith('..' + os.path.sep)
        or os.path.isabs(relative)
        or not _is_safe_path(relative)
    ):
        return None

    return relative.replace(os.path.sep, '/')


def _format_episode_line(ep_obj, location):
    if int(ep_obj.season) == 0:
        return 'sp: {0:02d}: {1}'.format(int(ep_obj.episode), location)
    return 'ep: s{0:02d}e{1:02d}: {2}'.format(
        int(ep_obj.season), int(ep_obj.episode), location
    )


def _atomic_write(path, data):
    """Replace path with complete UTF-8 data without truncating the old file."""
    status, existing_mode = _inspect_plexmatch(path)
    if status == 'error':
        raise OSError(errno.EPERM, 'Refusing unsafe metadata target', path)

    encoded = data.encode('utf-8')
    directory = os.path.dirname(path) or '.'
    target_mode = _target_file_mode(directory, existing_mode)

    fd, temporary_path = tempfile.mkstemp(
        prefix='.plexmatch.', suffix='.tmp', dir=directory
    )
    try:
        with os.fdopen(fd, 'wb') as temporary_file:
            temporary_file.write(encoded)
            temporary_file.flush()
            os.fsync(temporary_file.fileno())
        if target_mode is not None:
            os.chmod(temporary_path, target_mode)
        os.replace(temporary_path, path)
    except BaseException:
        try:
            os.unlink(temporary_path)
        except OSError:
            pass
        raise


class PlexMetadata(generic.GenericMetadata):
    """
    Metadata generation class for Plex (.plexmatch).

    The following file structure is used:
    show_root/.plexmatch (series level match file)
    """

    def __init__(self,
                 show_metadata=False,
                 episode_metadata=False,
                 fanart=False,
                 poster=False,
                 banner=False,
                 episode_thumbnails=False,
                 season_posters=False,
                 season_banners=False,
                 season_all_poster=False,
                 season_all_banner=False,
                 overwrite_nfo=False):
        """Plex Metadata constructor."""
        generic.GenericMetadata.__init__(self,
                                         show_metadata,
                                         episode_metadata,
                                         fanart,
                                         poster,
                                         banner,
                                         episode_thumbnails,
                                         season_posters,
                                         season_banners,
                                         season_all_poster,
                                         season_all_banner,
                                         overwrite_nfo)

        self.name = 'Plex'
        self._show_metadata_filename = '.plexmatch'

        # web-ui metadata template
        self.eg_show_metadata = '.plexmatch'
        self.eg_episode_metadata = '.plexmatch'
        # self.eg_fanart = '<i>not supported</i>'
        # self.eg_poster = 'cover.jpg'
        # self.eg_banner = '<i>not supported</i>'
        # self.eg_episode_thumbnails = 'Season##\\<i>filename</i>.ext.cover.jpg'
        # self.eg_season_posters = '<i>not supported</i>'
        # self.eg_season_banners = '<i>not supported</i>'
        # self.eg_season_all_poster = '<i>not supported</i>'
        # self.eg_season_all_banner = '<i>not supported</i>'

    def _get_validated_show_file_path(self, show_obj):
        if not show_obj:
            return None

        validate_location = _coerce_path(getattr(show_obj, 'validate_location', None))
        if not _is_safe_path(validate_location) or os.path.normpath(validate_location) == '.':
            return None

        plexmatch_file_path = _coerce_path(self.get_show_file_path(show_obj))
        if not _is_safe_path(plexmatch_file_path):
            return None

        plexmatch_file_dir = os.path.dirname(plexmatch_file_path)
        if not _is_safe_path(plexmatch_file_dir) or os.path.normpath(plexmatch_file_dir) == '.':
            return None

        return plexmatch_file_path

    def _has_show_metadata(self, show_obj):
        plexmatch_file_path = self._get_validated_show_file_path(show_obj)
        if not plexmatch_file_path:
            return False
        status, _ = _inspect_plexmatch(plexmatch_file_path)
        return status == 'exists'

    def _show_data(self, show_obj):
        """
        Create a .plexmatch file.

        returns the resulting data object.
        show_obj: a Series instance to create the .plexmatch for
        """
        lines = [
            f'Title: {show_obj.title}',
            f'Year: {show_obj.start_year}',
        ]

        # Add main indexer
        externals = {}
        if show_obj.identifier.indexer.slug in ('tvdb', 'tmdb', 'imdb'):
            show_id = show_obj.identifier.id
            if (show_obj.identifier.indexer.slug == 'imdb'):
                show_id = ImdbIdentifier(show_id).imdb_id

            externals[f'{show_obj.identifier.indexer.slug}id'] = str(show_id)

        for indexer_slug in ('tvdb', 'tmdb', 'imdb'):
            if indexer_slug == show_obj.identifier.indexer.slug:
                continue

            external_id = show_obj.externals.get(f'{indexer_slug}_id')
            if not external_id:
                continue

            if (indexer_slug == 'imdb'):
                external_id = ImdbIdentifier(external_id).imdb_id

            externals[f'{indexer_slug}id'] = str(external_id)

        for external, external_id in externals.items():
            lines.append(f'{external}: {external_id}')

        for line in lines:
            if any(char in line for char in _UNSAFE_FIELD_CHARS):
                log.warning('Refusing plexmatch show header with unsafe characters')
                return None

        return '\n'.join(lines) + '\n'

    def write_show_file(self, show_obj):
        """
        Generate and write show_obj's metadata under the given path to the filename given by get_show_file_path().

        show_obj: Series object for which to create the metadata

        Note that this method expects that _show_data will return a string,
        which will be written to a text file.
        """
        plexmatch_file_path = self._get_validated_show_file_path(show_obj)
        if not plexmatch_file_path:
            log.debug('Unable to write show plexmatch file because show location is invalid.')
            return False

        plexmatch_file_dir = os.path.dirname(plexmatch_file_path)

        with _get_plexmatch_lock(plexmatch_file_path):
            data = self._show_data(show_obj)
            if not data:
                return False

            status, _ = _inspect_plexmatch(plexmatch_file_path)
            if status == 'error':
                return False

            existing_content = None
            if status == 'exists':
                try:
                    with open(plexmatch_file_path, 'r', encoding='utf-8', errors='replace') as f:
                        existing_content = f.read()
                except OSError as error:
                    log.error(
                        'Unable to read file from {location}: {error}',
                        {'location': plexmatch_file_path, 'error': error},
                    )
                    return False

            merged_data = _merge_show_data(existing_content, data)
            if not merged_data:
                return False

            try:
                if not os.path.isdir(plexmatch_file_dir):
                    log.debug(
                        'Metadata directory did not exist, creating it at {location}',
                        {'location': plexmatch_file_dir}
                    )
                    os.makedirs(plexmatch_file_dir)
                    helpers.chmod_as_parent(plexmatch_file_dir)

                log.debug(
                    'Writing show plexmatch file to {location}',
                    {'location': plexmatch_file_dir}
                )

                _atomic_write(plexmatch_file_path, merged_data)
            except OSError as error:
                log.error(
                    'Unable to write file to {location} - are you sure the folder is writable? {error}',
                    {'location': plexmatch_file_path, 'error': error}
                )
                return False

        return True

    def _ep_data(self, current_content, ep_obj):
        """
        Create an array with show plus episode info.

        All existing lines are imported. And the line with episode info for this specific
        episode is replaced.

        show_obj: a Episode instance to create the new episode / special line for.
        """
        new_data = []
        episodes = []

        # Add the location for the new episode.
        new_line = None
        location = _episode_relative_location(ep_obj)
        if location:
            new_line = _format_episode_line(ep_obj, location)

        target_key = _episode_key(ep_obj)
        for line in current_content:
            line = line.strip()  # Remove the \n
            key = _parse_episode_key(line)
            if key is not None:
                # Replace only the exact typed key; longer episodes and other
                # hints remain untouched. Existing duplicates collapse to one.
                if new_line is not None and key == target_key:
                    continue

                episodes.append(line)
            else:
                new_data.append(line)

        if new_line is not None:
            episodes.append(new_line)

        return new_data + episodes

    def write_ep_file(self, ep_obj):
        """
        Add episode information to the .plexmatch file.

        The episode hint:value pairs are used to match an episode filename to a specific episode.

        Uses the format of:
        ep: S01E12: /Season 01/Episode 12 - Finale Part 2.mkv

        :param ep_obj: Episode object for which to create the metadata
        """
        if not ep_obj or not getattr(ep_obj, 'series', None):
            log.debug('Unable to write episode plexmatch file because episode or series is missing.')
            return False

        plexmatch_file_path = self._get_validated_show_file_path(ep_obj.series)
        if not plexmatch_file_path:
            log.debug('Unable to write episode plexmatch file because show location is invalid.')
            return False

        if _episode_relative_location(ep_obj) is None:
            log.debug('Unable to write episode plexmatch file because episode location is invalid.')
            return False

        plexmatch_file_dir = os.path.dirname(plexmatch_file_path)

        with _get_plexmatch_lock(plexmatch_file_path):
            status, _ = _inspect_plexmatch(plexmatch_file_path)
            if status == 'error':
                return False

            if status == 'exists':
                try:
                    with open(plexmatch_file_path, 'r', encoding='utf-8', errors='replace') as f:
                        current_content = f.readlines()
                except OSError as error:
                    log.error(
                        'Unable to read file from {location}: {error}',
                        {'location': plexmatch_file_path, 'error': error},
                    )
                    return False
            else:
                current_content = []

            data = self._ep_data(current_content, ep_obj)

            if not data:
                return False

            try:
                if not os.path.isdir(plexmatch_file_dir):
                    log.debug('Metadata directory missing, creating it at {location}',
                              {'location': plexmatch_file_dir})
                    os.makedirs(plexmatch_file_dir)
                    helpers.chmod_as_parent(plexmatch_file_dir)

                log.debug('Writing episode plexmatch file to {location}',
                          {'location': plexmatch_file_path})

                _atomic_write(plexmatch_file_path, '\n'.join(data) + '\n')
            except OSError as error:
                log.error(
                    'Unable to write file to {location}: {error}',
                    {'location': plexmatch_file_path, 'error': error},
                )
                return False

        return True

    def create_show_metadata(self, show_obj):
        """Create show metadata."""
        if not self.show_metadata or not show_obj:
            return False

        plexmatch_file_path = self._get_validated_show_file_path(show_obj)
        if not plexmatch_file_path:
            return False

        with _get_plexmatch_lock(plexmatch_file_path):
            status, _ = _inspect_plexmatch(plexmatch_file_path)
            if status == 'error':
                return False
            if status == 'exists' and not self.overwrite_nfo:
                return False

            log.debug(
                'Metadata provider {name} creating series metadata for {series}',
                {'name': self.name, 'series': getattr(show_obj, 'name', '')}
            )
            return self.write_show_file(show_obj)

    def create_episode_metadata(self, ep_obj):
        """Create episode metadata."""
        if not self.episode_metadata or not ep_obj or not getattr(ep_obj, 'series', None):
            return False

        plexmatch_file_path = self._get_validated_show_file_path(ep_obj.series)
        if not plexmatch_file_path:
            return False

        if _episode_relative_location(ep_obj) is None:
            return False

        with _get_plexmatch_lock(plexmatch_file_path):
            status, _ = _inspect_plexmatch(plexmatch_file_path)
            if status == 'error':
                return False

            if status == 'absent':
                if not self.write_show_file(ep_obj.series):
                    return False

            log.debug(
                'Metadata provider {name} creating episode metadata for {episode}',
                {
                    'name': self.name,
                    'episode': ep_obj.pretty_name() if hasattr(ep_obj, 'pretty_name') else getattr(ep_obj, 'slug', ''),
                },
            )
            return self.write_ep_file(ep_obj)

    # Override with empty methods for unsupported features
    def retrieveShowMetadata(self, folder):
        """Disable retrieve show by metadata."""
        return None, None, None

    def update_show_indexer_metadata(self, show_obj):
        """Disable update show metadata."""
        return


# present a standard "interface" from the module
metadata_class = PlexMetadata
