# coding=utf-8
"""Short-lived association indexes for organizer planning and batch rename."""
import os
import re
import stat
from collections import Counter, defaultdict
from contextlib import contextmanager
from dataclasses import dataclass
from types import MappingProxyType
from typing import NamedTuple

from medusa import helpers
from medusa.post_processor import ASSOCIATED_EXTENSIONS, PostProcessor
from medusa.rename_events import RenameEvents


class _Stamp(NamedTuple):
    device: int
    inode: int
    mode: int
    size: int
    modified: int
    changed: int
    attributes: int
    directory_link: bool
    links: int


def _stamp(path):
    info = os.lstat(path)
    return _Stamp(info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns,
                  getattr(info, 'st_file_attributes', 0), stat.S_ISLNK(info.st_mode) and os.path.isdir(path),
                  info.st_nlink)


@dataclass
class _Directory:
    stamp: _Stamp
    entries: dict
    recheck: set
    children: tuple
    files: dict
    media: Counter
    buckets: dict


def _archive_candidates(directory):
    # A cached regular entry may have become a link since enumeration.
    for path in directory.files:
        if _stamp(path) != directory.entries[path]:
            raise OSError('Archive candidate changed during discovery: {0}'.format(path))
        yield path


def _scan(directory, allowed):
    stamp = _stamp(directory)
    if not stat.S_ISDIR(stamp.mode) or os.path.normcase(os.path.realpath(directory)) != os.path.normcase(directory):
        raise OSError('Unsafe discovery directory: {0}'.format(directory))
    entries = {}
    recheck = set()
    media = Counter()
    buckets = defaultdict(list)
    files = {}
    children = []
    with os.scandir(directory) as listing:
        for entry in listing:
            path = entry.path
            entries[path] = _stamp(path)
            mode = entries[path].mode
            # A parent watch misses external symlink targets and writes via
            # other hard links, including previously negative archive probes.
            if stat.S_ISLNK(mode) or (stat.S_ISREG(mode) and entries[path].links > 1):
                recheck.add(path)
            if stat.S_ISDIR(mode):
                if entry.name.casefold() in allowed and not helpers.is_hidden_folder(path):
                    children.append(path)
                continue
            # os.walk counts symlinks to files (even broken ones) as possible
            # competing media, but never as movable companions or archives.
            if entries[path].directory_link:
                continue
            if helpers.has_media_extension(path):
                media[os.path.splitext(entry.name)[0].lower()] += 1
            if not stat.S_ISREG(mode):
                continue
            files[path] = None
            for key in _file_keys(path):
                buckets[key].append(path)
    return _Directory(stamp, entries, recheck, tuple(children), files, media, buckets)


def _file_keys(path):
    stem, extension = os.path.splitext(os.path.basename(path).lower())
    if extension[1:] in ASSOCIATED_EXTENSIONS:
        return _bucket_keys(stem, extension[1:])
    return ()


def _bucket_keys(stem, extension):
    """Return all index bucket keys for an associated filename stem."""
    keys = [stem]
    for match in re.finditer(r'[._ -]', stem):
        if PostProcessor._companion_tag(stem[match.start():], extension):
            keys.append(stem[:match.start()])
    return keys


def _unchanged(path, directory, watched=False):
    if _stamp(path) != directory.stamp:
        return False
    if watched:
        return all(_stamp(item) == directory.entries[item] for item in directory.recheck)
    # Own moves can mask another replacement in the directory stamp. Check
    # all entries, including failed archive probes regardless of extension.
    names = set(os.listdir(path))
    return (len(names) == len(directory.entries) and
            all(os.path.join(path, name) in directory.entries for name in names) and
            all(_stamp(item) == stamp for item, stamp in directory.entries.items()) and
            _stamp(path) == directory.stamp)


class AssociationIndex:
    """Memoize private directory observations, never publication decisions."""

    def __init__(self):
        self._allowed = frozenset(PostProcessor._subtitle_folders())
        self._directories = {}
        self._archives = {}
        self._archive_files = {}
        self._events = None
        self._needs_refresh = False

    @contextmanager
    def rename_session(self):
        """Only the rename caller owns watches; organizer planning remains read-only."""
        self.invalidate()
        self._events = RenameEvents()
        try:
            yield self
        finally:
            self._events.close()
            self._events = None
            self.invalidate()

    def _directory(self, path):
        if self._needs_refresh:
            self.refresh_if_stale()
        if path not in self._directories:
            identity = self._events.watch(path) if self._events else None
            directory = _scan(path, self._allowed)
            if identity and directory.stamp[:2] != identity:
                self.invalidate()
                raise OSError('Watched directory changed during discovery: {0}'.format(path))
            self._directories[path] = directory
        return self._directories[path]

    def invalidate(self, paths=None):
        """Discard cached directory and archive observations."""
        if self._events:
            self._events.close()
            paths = None  # A shared queue cannot be partly trusted after drift.
        if paths is None:
            self._needs_refresh = False
            self._directories.clear()
            self._archives.clear()
            self._archive_files.clear()
            return
        for raw_path in paths:
            directory = os.path.abspath(raw_path)
            self._directories.pop(directory, None)
            self._archives.pop(directory, None)
            self._archive_files.pop(directory, None)

    def refresh_if_stale(self):
        """Invalidate directories or archives whose live stamps changed externally."""
        if self._allowed != PostProcessor._subtitle_folders():
            self.invalidate()
            self._allowed = frozenset(PostProcessor._subtitle_folders())
            return
        if self._events and not self._events.matches():
            self.invalidate()
            return
        stale = []
        for path, directory in list(self._directories.items()):
            try:
                if not _unchanged(path, directory, self._events):
                    stale.append(path)
            except OSError:
                stale.append(path)
        for source, archives in list(self._archive_files.items()):
            if source not in self._directories:
                stale.append(source)
                continue
            entries = self._directories[source].entries
            try:
                if any(_stamp(arc) != entries.get(arc) for arc in archives):
                    stale.append(source)
            except OSError:
                stale.append(source)
        if stale:
            self.invalidate()  # One failed check rejects the whole multi-directory delta.
        self._needs_refresh = False

    def validate_for(self, source, companions):
        """Verify live stamps for a source, its scanned directories, archives, and companions."""
        if self._allowed != PostProcessor._subtitle_folders():
            return False
        source_abs = os.path.abspath(source)
        source_dir = os.path.dirname(source_abs)
        dirs_to_check = []
        root = self._directories.get(source_dir)
        if root is not None:
            dirs_to_check.append((source_dir, root))
            for child in root.children:
                child_dir = self._directories.get(child)
                if child_dir is not None:
                    dirs_to_check.append((child, child_dir))
        for dir_path, dir_obj in dirs_to_check:
            try:
                if not _unchanged(dir_path, dir_obj, self._events):
                    return False
            except OSError:
                return False
        if root is not None:
            for archive in self._archive_files.get(source_dir, ()):
                try:
                    if _stamp(archive) != root.entries.get(archive):
                        return False
                except OSError:
                    return False
        for item in [source_abs] + [os.path.abspath(c) for c in companions]:
            try:
                live = _stamp(item)
            except OSError:
                return False
            if not stat.S_ISREG(live.mode):
                return False
            item_dir = self._directories.get(os.path.dirname(item))
            if item_dir is not None and item_dir.entries.get(item) != live:
                return False
        return not self._events or self._events.matches()

    def apply_moves(self, moves, *, captures=()):
        """Reconcile expected moves into cached directories or explicitly invalidate on drift."""
        if not self._directories or not moves:
            return
        normalized = [(os.path.abspath(src), os.path.abspath(dst)) for src, dst in moves]
        touched = {os.path.dirname(src) for src, _ in normalized} | {os.path.dirname(dst) for _, dst in normalized}
        try:
            for src, dst in normalized:
                path = os.path.dirname(src)
                directory = self._directories.get(path)
                if (directory is None or path != os.path.dirname(dst) or src not in directory.files or
                        dst in directory.entries or src in self._archive_files.get(path, ())):
                    self.invalidate(touched)
                    return
                live = _stamp(dst)
                if not stat.S_ISREG(live.mode):
                    self.invalidate(touched)
                    return
                self._replace(directory, src, dst, live)
            for path in touched:
                directory = self._directories[path]
                stamp = _stamp(path)
                if stamp[:3] != directory.stamp[:3]:
                    self.invalidate(touched)
                    return
                directory.stamp = stamp
            if captures:
                recovery_dir, _ = captures
                recovery_parent = os.path.dirname(os.path.abspath(recovery_dir))
                parent_dir = self._directories.get(recovery_parent)
                if parent_dir is not None:
                    live = _stamp(recovery_dir)
                    if not stat.S_ISDIR(live.mode):
                        self.invalidate(touched)
                        return
                    existing = parent_dir.entries.get(recovery_dir)
                    if existing is not None and (existing.device, existing.inode) != (live.device, live.inode):
                        self.invalidate(touched)
                        return
                    if existing is not None or recovery_parent in touched:
                        parent_dir.entries[recovery_dir] = live
            # Sample stamps before the final drain; later events remain queued
            # for refresh_if_stale and the pre-publication guard.
            if self._events:
                if not self._events.matches(normalized, captures=captures):
                    self.invalidate(touched)
            elif self._events is None:
                # Standalone callers have no batch refresh contract.
                for path in touched:
                    if not _unchanged(path, self._directories[path]):
                        self.invalidate(touched)
                        return
            else:
                # On untrusted mounts defer the full bracketed listing until
                # just before reuse, not once here and again on the next episode.
                self._needs_refresh = True
        except OSError:
            self.invalidate(touched)

    @staticmethod
    def _replace(directory, src, dst, live):
        # Private to this request. A rejected batch discards every touched index.
        directory.recheck.discard(src)
        if live.links > 1:
            directory.recheck.add(dst)
        del directory.entries[src]
        del directory.files[src]
        directory.entries[dst] = live
        directory.files[dst] = None
        for path, change in ((src, -1), (dst, 1)):
            if helpers.has_media_extension(path):
                key = os.path.splitext(os.path.basename(path))[0].lower()
                directory.media[key] += change
                if not directory.media[key]:
                    del directory.media[key]
        for key in _file_keys(src):
            directory.buckets[key].remove(src)
        for key in _file_keys(dst):
            directory.buckets[key].append(dst)

    def lookup(self, path, stem, subfolders):
        """Probe only matching buckets; subtract just this video from ambiguity counts."""
        source, name = os.path.split(os.path.abspath(path))
        root = self._directory(source)
        directories = [root]
        if subfolders:
            directories.extend(self._directory(child) for child in root.children)
        if source not in self._archives:
            aliases = {}
            archive_files = []
            if self._events:
                # Any regular file can be an archive. Arm before the candidate
                # stamp check so a newly linked alias cannot bypass discovery.
                self._events.watch_files(root.files)
            for archive, members in PostProcessor._archive_members(_archive_candidates(root)):
                archive_files.append(archive)
                alias = os.path.splitext(os.path.basename(archive))[0].lower() + '.'
                for member in members:
                    aliases.setdefault(member, alias)
            self._archives[source] = MappingProxyType(aliases)
            self._archive_files[source] = tuple(archive_files)
        archive_name = self._archives[source].get(name)
        keys = {stem}
        if archive_name:
            keys.add(archive_name.rstrip('.'))
        candidates = {item for directory in directories for key in keys for item in directory.buckets.get(key, ())}
        own_media = os.path.abspath(path) in root.entries and helpers.has_media_extension(path)

        def competing(key):
            return sum(directory.media.get(key, 0) for directory in directories) > int(own_media and key == stem)

        return candidates, competing, archive_name

    def validate(self):
        """Reject changed inputs, including new siblings and in-place archive edits."""
        if self._allowed != PostProcessor._subtitle_folders():
            raise OSError('Subtitle configuration changed during planning')
        for path, directory in self._directories.items():
            if (_stamp(path) != directory.stamp or
                    any(_stamp(item) != stamp for item, stamp in directory.entries.items()) or
                    _stamp(path) != directory.stamp):
                raise OSError('Directory changed during planning: {0}'.format(path))
