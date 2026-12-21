# coding=utf-8
"""Safe, preflighted organization of episode files into season folders."""
from __future__ import unicode_literals

import errno
import logging
import os
import re
import shutil
import stat
import tempfile

from medusa import app, db, helpers
from medusa.logger.adapters.style import BraceAdapter
from medusa.metadata import plex as plex_metadata
from medusa.post_processor import PostProcessor
from medusa.season_discovery import AssociationIndex
from medusa.tv.local_files import invalidate_local_file_inventory
from medusa.tv.series import commit_episode_changes

log = BraceAdapter(logging.getLogger(__name__))
log.logger.addHandler(logging.NullHandler())

_UNSAFE_PATH_CHARS = '\r\n\v\f\x1c\x1d\x1e\x85\u2028\u2029\x00'
_SHOW_METADATA_FILES = frozenset((
    '.plexmatch',
    'tvshow.nfo',
    'series.xml',
    'fanart.jpg',
    'poster.jpg',
    'banner.jpg',
    'folder.jpg',
    'season-all-poster.jpg',
    'season-all-banner.jpg',
    'season-all.tbn',
    'season-specials-poster.jpg',
    'season-specials-banner.jpg',
    'season-specials.tbn',
))
_SEASON_ARTWORK_PATTERN = re.compile(
    r'^season\d{2,}(?:-poster\.jpg|-banner\.jpg|\.tbn)$',
    re.IGNORECASE,
)


class OrganizeConflictError(Exception):
    """Raised when preflight or concurrency checks detect an unsafe conflict."""

    def __init__(self, message, errors=None, unmapped_leftovers=None):
        super(OrganizeConflictError, self).__init__(message)
        self.message = message
        self.errors = list(errors or [])
        self.unmapped_leftovers = list(unmapped_leftovers or [])


class OrganizeExecutionError(Exception):
    """Raised when an I/O or database failure aborts and rolls back organization."""

    def __init__(self, message, errors=None, unmapped_leftovers=None):
        super(OrganizeExecutionError, self).__init__(message)
        self.message = message
        self.errors = list(errors or [])
        self.unmapped_leftovers = list(unmapped_leftovers or [])


def _norm_path(path):
    """Return canonical normalized path key for comparisons."""
    return os.path.normcase(os.path.normpath(os.path.abspath(path)))


def _stat_identity(info):
    """Extract comparable identity tuple from a stat_result."""
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _identity(path):
    """Capture lstat identity without following symlinks."""
    return _stat_identity(os.lstat(path))


def _sync_dir(path):
    """Flush directory metadata on platforms supporting directory descriptors."""
    if hasattr(os, 'O_DIRECTORY'):
        fd = os.open(path, os.O_DIRECTORY | os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _has_unsafe_chars(path):
    """Return True if path is missing or contains control/line-separator characters."""
    if not isinstance(path, str) or not path or not path.strip():
        return True
    return any(char in path for char in _UNSAFE_PATH_CHARS)


def _validate_inside_show_dir(path, show_dir, allow_missing_leaf=False, expect_dir=False):
    """Verify path is lexically and physically contained in show_dir without symlinks."""
    if _has_unsafe_chars(path):
        raise ValueError('Unsafe path characters in {0!r}'.format(path))
    if '..' in path.replace('\\', '/').split('/'):
        raise ValueError('Path traversal segment in {0}'.format(path))

    show_abs = os.path.abspath(show_dir)
    show_real = os.path.realpath(show_abs)
    path_abs = os.path.abspath(path)
    show_abs_norm = os.path.normcase(show_abs)
    path_abs_norm = os.path.normcase(path_abs)

    try:
        common = os.path.commonpath([path_abs_norm, show_abs_norm])
    except ValueError as error:
        raise ValueError('Path outside show directory: {0}'.format(path)) from error

    if common != show_abs_norm or path_abs_norm == show_abs_norm:
        raise ValueError('Path outside show directory: {0}'.format(path))

    rel = os.path.relpath(path_abs, show_abs)
    parts = [part for part in rel.split(os.sep) if part and part != '.']
    if not parts:
        raise ValueError('Path equals show directory: {0}'.format(path))

    cur = show_abs
    for idx, part in enumerate(parts):
        cur = os.path.join(cur, part)
        is_leaf = idx == len(parts) - 1
        if os.path.islink(cur):
            raise ValueError('Symlink path not allowed: {0}'.format(cur))
        if not is_leaf or expect_dir:
            if is_leaf and not allow_missing_leaf and not os.path.isdir(cur):
                raise ValueError('Expected directory at: {0}'.format(cur))
            if os.path.lexists(cur) and not os.path.isdir(cur):
                raise ValueError('Non-directory path component: {0}'.format(cur))
        else:
            if not allow_missing_leaf:
                if not os.path.isfile(cur):
                    raise ValueError('Expected regular file at: {0}'.format(cur))
            elif os.path.lexists(cur) and not os.path.isfile(cur):
                raise ValueError('Non-regular path at destination: {0}'.format(cur))

    path_real = os.path.realpath(path_abs)
    show_real_norm = os.path.normcase(show_real)
    path_real_norm = os.path.normcase(path_real)
    try:
        real_common = os.path.commonpath([path_real_norm, show_real_norm])
    except ValueError as error:
        raise ValueError('Symlink escape detected for: {0}'.format(path)) from error

    if real_common != show_real_norm or path_real_norm == show_real_norm:
        raise ValueError('Symlink escape detected for: {0}'.format(path))


def _episode_slug(season, episode):
    """Format canonical sXXeYY label."""
    return 's{0:02d}e{1:02d}'.format(int(season), int(episode))


def _scan_unmapped_leftovers(show_dir, episode_locations):
    """Return sorted paths inside show_dir not mapped to episodes, sidecars, or show metadata."""
    show_abs = os.path.abspath(show_dir)
    if not os.path.isdir(show_abs):
        return []

    index = AssociationIndex()
    mapped_norms = set()
    for ep_loc in episode_locations:
        if not ep_loc or not os.path.isfile(ep_loc) or os.path.islink(ep_loc):
            continue
        try:
            _validate_inside_show_dir(ep_loc, show_abs, allow_missing_leaf=False)
        except ValueError:
            continue
        mapped_norms.add(_norm_path(ep_loc))
        try:
            associated = PostProcessor(ep_loc).list_associated_files(ep_loc, subfolders=True, index=index)
        except OSError:
            associated = []
        for assoc in associated:
            if assoc and os.path.isfile(assoc) and not os.path.islink(assoc):
                try:
                    _validate_inside_show_dir(assoc, show_abs, allow_missing_leaf=False)
                    mapped_norms.add(_norm_path(assoc))
                except ValueError:
                    continue

    leftovers = []
    for dirpath, dirnames, filenames in os.walk(show_abs, followlinks=False):
        dirnames[:] = [d for d in dirnames if d != '.medusa-recovery']
        for dname in dirnames:
            dpath = os.path.join(dirpath, dname)
            if os.path.islink(dpath):
                leftovers.append(dpath)
        for fname in filenames:
            full_path = os.path.join(dirpath, fname)
            if _norm_path(full_path) in mapped_norms:
                continue
            if dirpath == show_abs and (
                fname.lower() in _SHOW_METADATA_FILES or _SEASON_ARTWORK_PATTERN.match(fname)
            ):
                continue
            leftovers.append(full_path)

    return sorted(leftovers)


class _OrganizeTransaction(object):
    """Stage/publish episode and sidecar moves no-clobber with rollback and safe retirement."""

    def __init__(self, show_dir):
        self.show_dir = os.path.abspath(show_dir)
        self.created_dirs = []
        self.staging_dirs = []
        self.published = []  # list of (src_path, src_identity, dst_path, dst_identity)

    def __enter__(self):
        return self

    def cleanup_staging(self):
        """Remove temporary staging files and directories."""
        while self.staging_dirs:
            stage_dir = self.staging_dirs.pop()
            try:
                staged = os.path.join(stage_dir, 'incoming.part')
                if os.path.lexists(staged):
                    os.unlink(staged)
                if os.path.isdir(stage_dir):
                    os.rmdir(stage_dir)
            except OSError:
                log.warning('Unable to clean staging directory {dir}', {'dir': stage_dir})

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.cleanup_staging()

    def ensure_season_dir(self, season_dir):
        """Create season_dir without following symlinks and track newly created dirs."""
        season_abs = os.path.abspath(season_dir)
        if os.path.lexists(season_abs):
            if os.path.islink(season_abs) or not os.path.isdir(season_abs):
                raise OrganizeConflictError('Unsafe target season directory: {0}'.format(season_abs))
            return

        missing = []
        cur = season_abs
        show_norm = _norm_path(self.show_dir)
        while _norm_path(cur) != show_norm:
            if os.path.lexists(cur):
                if os.path.islink(cur) or not os.path.isdir(cur):
                    raise OrganizeConflictError('Unsafe directory component: {0}'.format(cur))
                break
            missing.append(cur)
            parent = os.path.dirname(cur)
            if parent == cur:
                raise OrganizeConflictError('Invalid season directory: {0}'.format(season_abs))
            cur = parent

        for directory in reversed(missing):
            try:
                os.mkdir(directory)
            except FileExistsError:
                if os.path.islink(directory) or not os.path.isdir(directory):
                    raise OrganizeConflictError('Unsafe directory component: {0}'.format(directory))
                continue
            self.created_dirs.append(directory)
            helpers.chmod_as_parent(directory)

    def _publish_single_file(self, src_path, expected_src_identity, dst_path):
        """Publish src_path to dst_path without overwriting any existing entry."""
        if not os.path.isfile(src_path) or os.path.islink(src_path):
            raise OrganizeConflictError('Source file missing or unsafe: {0}'.format(src_path))
        if _identity(src_path) != expected_src_identity:
            raise OrganizeConflictError('Source changed before publication: {0}'.format(src_path))
        if os.path.lexists(dst_path):
            raise OrganizeConflictError('Destination already exists: {0}'.format(dst_path))

        dst_dir = os.path.dirname(dst_path)
        try:
            os.link(src_path, dst_path, follow_symlinks=False)
            dst_identity = _identity(dst_path)
            cur_src_identity = _identity(src_path)
            if dst_identity == expected_src_identity:
                self.published.append((src_path, expected_src_identity, dst_path, expected_src_identity))
                if cur_src_identity != expected_src_identity:
                    raise OrganizeConflictError('Source changed during publication: {0}'.format(src_path))
            else:
                if dst_identity == cur_src_identity:
                    self.published.append((src_path, expected_src_identity, dst_path, dst_identity))
                    raise OrganizeConflictError('Source changed during publication: {0}'.format(src_path))
                raise OrganizeConflictError('Destination changed during publication: {0}'.format(dst_path))
            _sync_dir(dst_dir)
            return
        except FileExistsError as error:
            raise OrganizeConflictError('Destination already exists: {0}'.format(dst_path)) from error
        except OSError as error:
            if error.errno not in (errno.EXDEV, errno.EPERM, errno.ENOTSUP, getattr(errno, 'EOPNOTSUPP', errno.ENOTSUP)):
                raise

        # Cross-device or non-hardlink fallback: stage into destination folder then link / O_EXCL
        stage_dir = tempfile.mkdtemp(prefix='.medusa-organize-', dir=dst_dir)
        self.staging_dirs.append(stage_dir)
        staged = os.path.join(stage_dir, 'incoming.part')
        expected_size = expected_src_identity[2]

        shutil.copy2(src_path, staged, follow_symlinks=False)
        if not os.path.isfile(staged) or os.path.getsize(staged) != expected_size:
            raise OrganizeExecutionError('Incomplete staged copy for {0}'.format(dst_path))
        with open(staged, 'rb') as handle:
            os.fsync(handle.fileno())
        if _identity(src_path) != expected_src_identity:
            raise OrganizeConflictError('Source changed during staged copy: {0}'.format(src_path))

        target_mode = None
        if os.name not in ('nt', 'ce'):
            target_mode = helpers.file_bit_filter(stat.S_IMODE(os.stat(dst_dir).st_mode))
            os.chmod(staged, target_mode)
            try:
                helpers.fix_set_group_id(staged)
            except OSError:
                pass

        staged_identity = _identity(staged)
        our_identity = None
        try:
            os.link(staged, dst_path, follow_symlinks=False)
            our_identity = staged_identity
        except FileExistsError as error:
            raise OrganizeConflictError('Destination already exists: {0}'.format(dst_path)) from error
        except OSError as error:
            if error.errno not in (errno.EPERM, errno.ENOTSUP, getattr(errno, 'EOPNOTSUPP', errno.ENOTSUP)):
                raise
            flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
            if hasattr(os, 'O_BINARY'):
                flags |= os.O_BINARY
            mode = target_mode if target_mode is not None else 0o644
            try:
                fd = os.open(dst_path, flags, mode)
            except FileExistsError as exc:
                raise OrganizeConflictError('Destination already exists: {0}'.format(dst_path)) from exc
            try:
                with os.fdopen(fd, 'wb') as out_handle, open(staged, 'rb') as in_handle:
                    shutil.copyfileobj(in_handle, out_handle)
                    out_handle.flush()
                    os.fsync(out_handle.fileno())
                    our_identity = _stat_identity(os.fstat(out_handle.fileno()))
            except Exception:
                try:
                    if os.path.lexists(dst_path):
                        os.unlink(dst_path)
                except OSError:
                    pass
                raise

        if _identity(dst_path) != our_identity:
            raise OrganizeConflictError('Destination changed during publication: {0}'.format(dst_path))
        self.published.append((src_path, expected_src_identity, dst_path, our_identity))
        _sync_dir(dst_dir)

    def publish_units(self, units):
        """Publish all files for all planned units before committing database changes."""
        for unit in units:
            self.ensure_season_dir(unit['season_dir'])
            for src_path, src_identity, dst_path in unit['file_moves']:
                self._publish_single_file(src_path, src_identity, dst_path)

    def rollback_published(self):
        """Undo uncommitted published files only when their identity is unchanged."""
        self.cleanup_staging()
        for _, _, dst_path, pub_identity in reversed(self.published):
            if not os.path.lexists(dst_path):
                continue
            try:
                if _identity(dst_path) != pub_identity:
                    log.error(
                        'Concurrent change at {path}; preserving competing writer bytes during rollback',
                        {'path': dst_path},
                    )
                    continue
                os.unlink(dst_path)
            except OSError as error:
                log.warning(
                    'Unable to roll back published file {path}: {error!r}',
                    {'path': dst_path, 'error': error},
                )

        for directory in reversed(self.created_dirs):
            try:
                if os.path.isdir(directory) and not os.listdir(directory):
                    os.rmdir(directory)
            except OSError:
                pass

    def retire_sources(self):
        """Remove original source paths after commit only if identity is unchanged."""
        retired_dirs = set()
        show_norm = _norm_path(self.show_dir)

        for src_path, src_identity, dst_path, _ in self.published:
            try:
                try:
                    dst_stat = os.lstat(dst_path)
                except OSError:
                    dst_stat = None
                if dst_stat is None or not stat.S_ISREG(dst_stat.st_mode):
                    log.warning(
                        'Destination missing after commit at {dst}; keeping source {src}',
                        {'dst': dst_path, 'src': src_path},
                    )
                    continue
                if not os.path.lexists(src_path):
                    continue
                if _identity(src_path) != src_identity:
                    log.warning(
                        'Source changed before retirement at {src}; preserving competing writer bytes',
                        {'src': src_path},
                    )
                    continue
                os.unlink(src_path)
                src_dir = os.path.dirname(os.path.abspath(src_path))
                if _norm_path(src_dir) != show_norm:
                    retired_dirs.add(src_dir)
            except OSError as error:
                log.warning(
                    'Unable to retire source {src} after commit: {error!r}',
                    {'src': src_path, 'error': error},
                )

        # Clean up empty subdirectories that held retired files (e.g. Subs/)
        for src_dir in sorted(retired_dirs, key=len, reverse=True):
            cur = src_dir
            while _norm_path(cur) != show_norm:
                if os.path.islink(cur) or not os.path.isdir(cur):
                    break
                try:
                    if not os.listdir(cur):
                        os.rmdir(cur)
                        cur = os.path.dirname(cur)
                    else:
                        break
                except OSError:
                    break


def _get_plex_provider():
    """Return the configured Plex metadata provider instance if registered."""
    provider = app.metadata_provider_dict.get('Plex')
    if provider is not None:
        return provider
    for candidate in app.metadata_provider_dict.values():
        if getattr(candidate, 'name', None) == 'Plex':
            return candidate
    return None


def _read_existing_plexmatch_mappings(plexmatch_path):
    """Inspect .plexmatch and return (status, {episode_key: rel_path})."""
    status, _ = plex_metadata._inspect_plexmatch(plexmatch_path)
    if status != 'exists':
        return status, {}

    mappings = {}
    try:
        with open(plexmatch_path, 'r', encoding='utf-8', errors='replace') as handle:
            for line in handle:
                key = plex_metadata._parse_episode_key(line)
                if key is not None:
                    parts = line.strip().split(':', 2)
                    mappings[key] = parts[2].strip() if len(parts) > 2 else ''
    except OSError as error:
        log.error('Unable to read .plexmatch at {path}: {error!r}', {'path': plexmatch_path, 'error': error})
        return 'error', {}

    return status, mappings


def _refresh_plexmatch(series, moved_episodes, all_db_rows):
    """Refresh .plexmatch after commit when Plex metadata is enabled or mappings exist."""
    plex_provider = _get_plex_provider()
    provider_enabled = bool(plex_provider and getattr(plex_provider, 'episode_metadata', False))
    plexmatch_path = os.path.join(series.location, '.plexmatch')

    status, existing_mappings = _read_existing_plexmatch_mappings(plexmatch_path)
    if status == 'error':
        if provider_enabled or os.path.lexists(plexmatch_path):
            target_eps = moved_episodes or []
            if target_eps:
                return [{
                    'episode': _episode_slug(ep.season, ep.episode),
                    'provider': 'Plex',
                    'error': 'Unsafe .plexmatch target at {0}'.format(plexmatch_path),
                } for ep in target_eps]
            return [{
                'episode': None,
                'provider': 'Plex',
                'error': 'Unsafe .plexmatch target at {0}'.format(plexmatch_path),
            }]
        return []

    has_existing_mappings = bool(existing_mappings)
    if not provider_enabled and not has_existing_mappings:
        return []

    if plex_provider is None:
        plex_provider = plex_metadata.PlexMetadata()

    to_refresh = []
    seen_keys = set()

    for ep_obj in moved_episodes:
        key = plex_metadata._episode_key(ep_obj)
        seen_keys.add(key)
        if provider_enabled or key in existing_mappings:
            to_refresh.append((ep_obj, provider_enabled))

    # On repeat runs or recovery, repair any existing .plexmatch mappings whose path is stale
    if has_existing_mappings:
        for row in all_db_rows:
            season = int(row['season'])
            episode = int(row['episode'])
            key = ('sp', episode) if season == 0 else ('ep', season, episode)
            if key in seen_keys or key not in existing_mappings:
                continue
            ep_obj = series.get_episode(season, episode)
            if not ep_obj:
                continue
            ep_obj._location = row['location']
            ep_obj._accept_fields({'location': row['location']})
            ep_obj.reset_dirty()
            rel = plex_metadata._episode_relative_location(ep_obj)
            if rel and existing_mappings[key] != rel:
                seen_keys.add(key)
                to_refresh.append((ep_obj, provider_enabled))

    metadata_errors = []
    for ep_obj, use_create in to_refresh:
        try:
            if use_create:
                ok = plex_provider.create_episode_metadata(ep_obj)
            else:
                ok = plex_provider.write_ep_file(ep_obj)
            if not ok:
                metadata_errors.append({
                    'episode': _episode_slug(ep_obj.season, ep_obj.episode),
                    'provider': 'Plex',
                    'error': 'Plex metadata update failed for {0}'.format(
                        _episode_slug(ep_obj.season, ep_obj.episode)
                    ),
                })
        except Exception as error:
            log.warning(
                'Plex metadata refresh failed for {ep}: {error!r}',
                {'ep': _episode_slug(ep_obj.season, ep_obj.episode), 'error': error},
            )
            metadata_errors.append({
                'episode': _episode_slug(ep_obj.season, ep_obj.episode),
                'provider': 'Plex',
                'error': str(error) or repr(error),
            })

    return metadata_errors


def _read_owners(main_db_con, series):
    """Keep global normalized ownership, including noncanonical path spellings."""
    rows = main_db_con.select(
        'SELECT episode_id, season, episode, location '
        'FROM tv_episodes '
        "WHERE indexer = ? AND showid = ? AND location IS NOT NULL AND location != '' "
        'ORDER BY season ASC, episode ASC',
        [series.indexer, series.series_id],
    )

    other_rows = main_db_con.select(
        'SELECT location '
        'FROM tv_episodes '
        "WHERE NOT (indexer = ? AND showid = ?) AND location IS NOT NULL AND location != ''",
        [series.indexer, series.series_id],
    )
    return rows, {_norm_path(row['location']) for row in other_rows}


def _validate_plan(index, main_db_con, series, show_dir, rows, units):
    """Recheck observations at the read/write boundary without retaining the index."""
    current, other_owners = _read_owners(main_db_con, series)
    if current != rows or series.location != show_dir:
        raise ValueError('Series changed during planning')
    for unit in units:
        _validate_inside_show_dir(unit['season_dir'], show_dir, allow_missing_leaf=True, expect_dir=True)
        for source, identity, target in unit['file_moves']:
            _validate_inside_show_dir(source, show_dir)
            _validate_inside_show_dir(target, show_dir, allow_missing_leaf=True)
            if _norm_path(source) in other_owners or _norm_path(target) in other_owners:
                raise ValueError('Cross-series ownership changed during planning: {0}'.format(source))
            if _identity(source) != identity or os.path.lexists(target):
                raise ValueError('Move changed during planning: {0}'.format(source))
    index.validate()


def _plan(main_db_con, series, show_dir):
    rows, other_series_owners = _read_owners(main_db_con, series)
    index = AssociationIndex()
    grouped_by_loc = {}
    for row in rows:
        norm_loc = _norm_path(row['location'])
        grouped_by_loc.setdefault(norm_loc, []).append(row)

    conflicts = []
    missing_errors = []
    units = []
    already_in_place_norms = set()

    for norm_loc, ep_rows in grouped_by_loc.items():
        primary = ep_rows[0]
        primary_slug = _episode_slug(primary['season'], primary['episode'])
        seasons = sorted({int(r['season']) for r in ep_rows})

        if len(seasons) > 1:
            conflicts.append({
                'episode': primary_slug,
                'error': 'Ambiguous cross-season ownership for {0}: seasons {1}'.format(
                    primary['location'], ', '.join(str(s) for s in seasons)
                ),
            })
            continue

        if norm_loc in other_series_owners:
            conflicts.append({
                'episode': primary_slug,
                'error': 'Cross-series ownership conflict for {0}'.format(primary['location']),
            })
            continue

        # Ensure all DB rows in a same-season multi-ep group point to equivalent disk paths safely
        raw_locations = {r['location'] for r in ep_rows}
        path_unsafe = False
        for raw_loc in raw_locations:
            try:
                _validate_inside_show_dir(raw_loc, show_dir, allow_missing_leaf=True)
            except ValueError as error:
                conflicts.append({'episode': primary_slug, 'error': str(error)})
                path_unsafe = True
                break
        if path_unsafe:
            continue

        old_path = os.path.abspath(primary['location'])
        if not os.path.lexists(old_path):
            missing_errors.append({
                'episode': primary_slug,
                'error': 'File not found: {0}'.format(primary['location']),
            })
            continue

        if os.path.islink(old_path) or not os.path.isfile(old_path):
            conflicts.append({
                'episode': primary_slug,
                'error': 'Source path is not a regular file: {0}'.format(old_path),
            })
            continue

        season = seasons[0]
        season_dir = os.path.join(os.path.abspath(show_dir), 'Season {0:02d}'.format(season))
        filename = os.path.basename(old_path)
        new_path = os.path.join(season_dir, filename)
        norm_new = _norm_path(new_path)

        try:
            _validate_inside_show_dir(season_dir, show_dir, allow_missing_leaf=True, expect_dir=True)
            _validate_inside_show_dir(new_path, show_dir, allow_missing_leaf=True)
        except ValueError as error:
            conflicts.append({'episode': primary_slug, 'error': str(error)})
            continue

        if norm_new in other_series_owners:
            conflicts.append({
                'episode': primary_slug,
                'error': 'Cross-series ownership conflict at destination {0}'.format(new_path),
            })
            continue

        if norm_loc == norm_new:
            already_in_place_norms.add(norm_loc)
            continue

        if os.path.lexists(new_path):
            conflicts.append({
                'episode': primary_slug,
                'error': 'Target already exists: {0}'.format(new_path),
            })
            continue

        try:
            src_identity = _identity(old_path)
            associated_files = PostProcessor(old_path).list_associated_files(old_path, subfolders=True, index=index)
        except OSError as error:
            conflicts.append({'episode': primary_slug, 'error': str(error)})
            continue
        file_moves = [(old_path, src_identity, new_path)]
        assoc_error = False

        for assoc_file in sorted(associated_files):
            assoc_abs = os.path.abspath(assoc_file)
            try:
                _validate_inside_show_dir(assoc_abs, show_dir, allow_missing_leaf=False)
            except ValueError as error:
                conflicts.append({'episode': primary_slug, 'error': str(error)})
                assoc_error = True
                break

            assoc_norm = _norm_path(assoc_abs)
            if assoc_norm in other_series_owners:
                conflicts.append({
                    'episode': primary_slug,
                    'error': 'Cross-series ownership conflict for sidecar {0}'.format(assoc_abs),
                })
                assoc_error = True
                break

            assoc_new = os.path.join(season_dir, os.path.basename(assoc_abs))
            assoc_new_norm = _norm_path(assoc_new)
            try:
                _validate_inside_show_dir(assoc_new, show_dir, allow_missing_leaf=True)
            except ValueError as error:
                conflicts.append({'episode': primary_slug, 'error': str(error)})
                assoc_error = True
                break

            if assoc_new_norm in other_series_owners:
                conflicts.append({
                    'episode': primary_slug,
                    'error': 'Cross-series ownership conflict at sidecar destination {0}'.format(assoc_new),
                })
                assoc_error = True
                break

            if assoc_norm == assoc_new_norm:
                continue

            if os.path.lexists(assoc_new):
                conflicts.append({
                    'episode': primary_slug,
                    'error': 'Sidecar target already exists: {0}'.format(assoc_new),
                })
                assoc_error = True
                break

            try:
                file_moves.append((assoc_abs, _identity(assoc_abs), assoc_new))
            except OSError as error:
                conflicts.append({'episode': primary_slug, 'error': str(error)})
                assoc_error = True
                break

        if assoc_error:
            continue

        units.append({
            'primary_slug': primary_slug,
            'season': season,
            'season_dir': season_dir,
            'old_path': old_path,
            'new_path': new_path,
            'episodes': ep_rows,
            'file_moves': file_moves,
        })

    # Whole-plan collision checks across competing sources, targets, and sidecars
    claimed_sources = {}
    claimed_targets = {}
    for norm_loc in already_in_place_norms:
        claimed_targets[norm_loc] = 'already_in_place'

    for unit in units:
        slug = unit['primary_slug']
        for src_path, _, dst_path in unit['file_moves']:
            src_norm = _norm_path(src_path)
            dst_norm = _norm_path(dst_path)

            if src_norm in claimed_sources:
                conflicts.append({
                    'episode': slug,
                    'error': 'Competing source claim for {0} (also claimed by {1})'.format(
                        src_path, claimed_sources[src_norm]
                    ),
                })
            else:
                claimed_sources[src_norm] = slug

            if dst_norm in claimed_targets:
                conflicts.append({
                    'episode': slug,
                    'error': 'Target collision at {0} (conflicts with {1})'.format(
                        dst_path, claimed_targets[dst_norm]
                    ),
                })
            else:
                claimed_targets[dst_norm] = slug

    # Also ensure no planned destination collides with another planned source
    for unit in units:
        slug = unit['primary_slug']
        for _, _, dst_path in unit['file_moves']:
            dst_norm = _norm_path(dst_path)
            if dst_norm in claimed_sources and claimed_sources[dst_norm] != slug:
                conflicts.append({
                    'episode': slug,
                    'error': 'Target {0} collides with source owned by {1}'.format(
                        dst_path, claimed_sources[dst_norm]
                    ),
                })

    if units and not conflicts:
        try:
            _validate_plan(index, main_db_con, series, show_dir, rows, units)
        except (OSError, ValueError) as error:
            conflicts.append({'episode': None, 'error': str(error)})

    if conflicts:
        leftovers = _scan_unmapped_leftovers(show_dir, [r['location'] for r in rows])
        raise OrganizeConflictError(
            conflicts[0]['error'],
            errors=conflicts + missing_errors,
            unmapped_leftovers=leftovers,
        )

    return rows, units, missing_errors


def organize_season_folders(series):
    """Preflight, safely publish, commit, retire, and refresh Plex metadata for a series."""
    show_dir = series.location
    main_db_con = db.DBConnection()
    rows, units, missing_errors = _plan(main_db_con, series, show_dir)

    moved = []
    moved_ep_objects = []
    final_locations_by_ep_id = {int(r['episode_id']): r['location'] for r in rows}

    if units:
        with _OrganizeTransaction(show_dir) as tx:
            try:
                tx.publish_units(units)

                queries = []
                for unit in units:
                    new_path = unit['new_path']
                    new_size = unit['file_moves'][0][1][2]
                    for ep_row in unit['episodes']:
                        queries.append([
                            'UPDATE tv_episodes '
                            'SET location = ?, file_size = ? '
                            'WHERE episode_id = ? AND indexer = ? AND showid = ? '
                            'AND season = ? AND episode = ? AND location = ?',
                            [
                                new_path,
                                new_size,
                                ep_row['episode_id'],
                                series.indexer,
                                series.series_id,
                                ep_row['season'],
                                ep_row['episode'],
                                ep_row['location'],
                            ],
                        ])

                commit_episode_changes(main_db_con, queries, [series], expected_rowcount=1)
            except OrganizeConflictError as error:
                tx.rollback_published()
                leftovers = _scan_unmapped_leftovers(show_dir, [r['location'] for r in rows])
                raise OrganizeConflictError(
                    error.message,
                    errors=[{'episode': None, 'error': error.message}] + missing_errors,
                    unmapped_leftovers=leftovers,
                ) from error
            except db.StaleRecordError as error:
                tx.rollback_published()
                leftovers = _scan_unmapped_leftovers(show_dir, [r['location'] for r in rows])
                raise OrganizeConflictError(
                    str(error),
                    errors=[{'episode': None, 'error': str(error)}] + missing_errors,
                    unmapped_leftovers=leftovers,
                ) from error
            except OrganizeExecutionError as error:
                tx.rollback_published()
                leftovers = _scan_unmapped_leftovers(show_dir, [r['location'] for r in rows])
                raise OrganizeExecutionError(
                    error.message,
                    errors=[{'episode': None, 'error': error.message}] + missing_errors,
                    unmapped_leftovers=leftovers,
                ) from error
            except Exception as error:
                tx.rollback_published()
                leftovers = _scan_unmapped_leftovers(show_dir, [r['location'] for r in rows])
                raise OrganizeExecutionError(
                    str(error),
                    errors=[{'episode': None, 'error': str(error)}] + missing_errors,
                    unmapped_leftovers=leftovers,
                ) from error

            # SQLite commit succeeded; now retire sources only if unchanged
            tx.retire_sources()

        # Sync in-memory Episode objects and invalidate local file inventory
        for unit in units:
            new_path = unit['new_path']
            for ep_row in unit['episodes']:
                final_locations_by_ep_id[int(ep_row['episode_id'])] = new_path
                ep_obj = series.get_episode(int(ep_row['season']), int(ep_row['episode']))
                if ep_obj is not None:
                    with ep_obj.lock:
                        ep_obj.location = new_path
                        ep_obj._accept_fields({'location': new_path, 'file_size': unit['file_moves'][0][1][2]})
                        ep_obj.reset_dirty()
                    moved_ep_objects.append(ep_obj)
            moved.append({
                'episode': unit['primary_slug'],
                'from': unit['old_path'],
                'to': new_path,
            })

        invalidate_local_file_inventory(series)

    if not series.season_folders:
        series.season_folders = True
        series.save_to_db()
        log.info('Enabled season folders for {series}', {'series': series.name})

    updated_rows = [
        dict(r, location=final_locations_by_ep_id[int(r['episode_id'])])
        for r in rows
    ]
    metadata_errors = _refresh_plexmatch(series, moved_ep_objects, updated_rows)
    unmapped_leftovers = _scan_unmapped_leftovers(
        show_dir,
        [r['location'] for r in updated_rows],
    )

    return {
        'seasonFoldersEnabled': bool(series.season_folders),
        'moved': moved,
        'errors': missing_errors,
        'unmappedLeftovers': unmapped_leftovers,
        'metadataErrors': metadata_errors,
    }
