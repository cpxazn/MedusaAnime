# coding=utf-8
"""Optional synchronous Linux name-change checks for a single rename request."""
import os
import struct
import sys
from collections import Counter
from contextlib import suppress


_FROM = 0x40
_TO = 0x80
# Also reject create/delete, delete_self/move_self, modify and attribute changes.
_MASK = _FROM | _TO | 0x100 | 0x200 | 0x400 | 0x800 | 0x02 | 0x04
_EVENT = struct.Struct('iIII')


def _local_devices():
    # Local notifications cannot establish coverage for FUSE, network or layered mounts.
    devices = set()
    with open('/proc/self/mountinfo', 'rb') as mounts:
        for line in mounts:
            fields, _, details = line.partition(b' - ')
            if details.split()[0] in (b'ext4', b'xfs', b'btrfs', b'tmpfs'):
                devices.add(os.makedev(*map(int, fields.split()[2].split(b':'))))
    return devices


class RenameEvents:
    """Share one nonblocking queue so overflow or ambiguity rejects the entire delta."""

    def __init__(self):
        self.fd = None
        self.watches = {}
        self.watched_files = {}
        self.file_watches = 0
        if sys.platform != 'linux':
            return
        try:
            import ctypes
            self.devices = _local_devices()
            libc = ctypes.CDLL(None)
            self._add = libc.inotify_add_watch
            fd = libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
            if fd >= 0:
                self.fd = fd
        except (AttributeError, ImportError, OSError, ValueError, IndexError, OverflowError, TypeError):
            pass

    def __bool__(self):
        """Only an open queue can attest changes."""
        return self.fd is not None

    def close(self):
        """Drop all watches, including any queued events."""
        self.watches.clear()
        self.watched_files.clear()
        if self.fd is not None:
            fd, self.fd = self.fd, None
            with suppress(OSError):
                os.close(fd)

    def watch(self, path):
        """Arm before enumeration. Never mix watched and unwatched snapshots."""
        if self.fd is None:
            return
        try:
            before = os.lstat(path)
            if before.st_dev in self.devices:
                # IN_ONLYDIR | IN_DONT_FOLLOW
                wd = self._add(self.fd, os.fsencode(path), _MASK | 0x03000000)
                if wd >= 0 and wd not in self.watches.values() and os.path.samestat(before, os.lstat(path)):
                    self.watches[path] = wd
                    return before.st_dev, before.st_ino
        except (OSError, ValueError):
            pass
        self.close()

    def watch_files(self, paths):
        """Watch archive candidates by inode, including writes through future hardlinks."""
        # Bound our share of the user's kernel watch quota. Fall back to
        # stamp checks for the entire batch if any inode cannot be covered.
        if self.file_watches + len(paths) > 4096:
            self.close()
            return
        try:
            for path in paths:
                # IN_DONT_FOLLOW | IN_MODIFY | IN_ATTRIB; renames alone are fine.
                wd = self._add(self.fd, os.fsencode(path), 0x02000000 | 0x02 | 0x04)
                if wd < 0:
                    self.close()
                    return
                self.watched_files[os.path.abspath(path)] = wd
                self.file_watches += 1
        except (OSError, ValueError):
            self.close()

    def matches(self, moves=(), *, captures=()):
        """Require exact rename pairs or a complete publication and quarantine sequence."""
        if self.fd is None:
            return False
        # The API publishes all links first and only then retires originals.
        # Never accept unpaired events for ordinary rename callers.
        attrib_budget = Counter()
        if captures:
            creates = [self._event(dst, 0x100, 0) for _, dst in moves]
            # Match each private directory by exact name, not a wildcard prefix.
            if len(captures) != len(moves):
                return False
            for (src, _), folder in zip(moves, captures):
                creates.extend((self._event(folder, 0x40000100, 0), self._event(src, _FROM, 0),
                                self._event(folder, 0x40000200, 0)))
            expected = iter(creates)
            # Linking and unlinking a watched regular file updates nlink/ctime (IN_ATTRIB).
            for src, _ in moves:
                fwd = self.watched_files.get(os.path.abspath(src))
                if fwd is not None:
                    attrib_budget[fwd] += 2
        else:
            expected = iter(moves)
        pending = None
        while True:
            try:
                data = os.read(self.fd, 16384)
            except BlockingIOError:
                if pending is None and next(expected, None) is None and not attrib_budget:
                    if captures:
                        for src, dst in moves:
                            src_abs = os.path.abspath(src)
                            if src_abs in self.watched_files:
                                self.watched_files[os.path.abspath(dst)] = self.watched_files.pop(src_abs)
                    return True
                return False
            except OSError:
                return False
            if not data:
                return False
            offset = 0
            while offset < len(data):
                if len(data) - offset < _EVENT.size:
                    return False
                wd, mask, cookie, size = _EVENT.unpack_from(data, offset)
                offset += _EVENT.size
                raw = data[offset:offset + size]
                offset += size
                if len(raw) != size:
                    return False
                if captures and size == 0 and mask == 0x04 and cookie == 0:
                    if not attrib_budget[wd]:
                        return False
                    attrib_budget[wd] -= 1
                    if not attrib_budget[wd]:
                        del attrib_budget[wd]
                    continue
                if (not captures and not cookie) or not raw.endswith(b'\0'):
                    return False  # includes overflow, ignored watches and non-move events
                event = (wd, mask, cookie, raw.rstrip(b'\0'))
                if captures:
                    if mask == _FROM and cookie:
                        event = (wd, mask, 0, event[3])
                    elif mask == _FROM:
                        return False
                    if event != next(expected, None):
                        return False
                    continue
                if pending is None:
                    pair = next(expected, None)
                    if pair is None or event != self._event(pair[0], _FROM, cookie):
                        return False
                    pending = self._event(pair[1], _TO, cookie)
                elif event != pending:
                    return False
                else:
                    pending = None

    def _event(self, path, mask, cookie):
        directory, name = os.path.split(path)
        return self.watches.get(directory), mask, cookie, os.fsencode(name)
