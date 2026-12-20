# coding=utf-8
"""No-clobber publication for one API rename group, including its sidecars."""
import errno
import hashlib
import logging
import os
import shutil
import stat
import sys
import tempfile
from contextlib import ExitStack, contextmanager

from medusa.logger.adapters.style import BraceAdapter
from medusa.season_discovery import _Stamp, _stamp
from medusa.season_organizer import _sync_dir, _validate_inside_show_dir

log = BraceAdapter(logging.getLogger(__name__))
log.logger.addHandler(logging.NullHandler())

_FALLBACK_ERRNOS = (errno.EXDEV, errno.EPERM, errno.ENOTSUP, getattr(errno, 'EOPNOTSUPP', errno.ENOTSUP))
_NO_LINK_ERRNOS = (errno.EPERM, errno.ENOTSUP, getattr(errno, 'EOPNOTSUPP', errno.ENOTSUP))
_NO_RENAMEAT2_ERRNOS = (errno.EINVAL, errno.ENOSYS, errno.ENOTSUP, getattr(errno, 'EOPNOTSUPP', errno.ENOTSUP))


def publication_supported():
    """Check platform prerequisites before starting a batch."""
    return sys.platform == 'linux' and os.path.isdir('/proc/self/fd')


def _publish(source, target, handle, parent):
    """Force linkat(AT_SYMLINK_FOLLOW) on a pinned Linux file, never the public source."""
    directory = os.open('/proc/self/fd', os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.link(str(handle.fileno()), os.path.basename(target), src_dir_fd=directory, dst_dir_fd=parent,
                follow_symlinks=True)
    finally:
        os.close(directory)


def _stamp_fd(fd):
    info = os.fstat(fd)
    return _Stamp(info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns,
                  getattr(info, 'st_file_attributes', 0), stat.S_ISLNK(info.st_mode), info.st_nlink)


def _digest(handle, expected):
    # Link and rename both mask ctime changes. Never infer content from the new stamp.
    if _stamp_fd(handle.fileno()) != expected:
        raise OSError('File replaced before verification')
    handle.seek(0)
    digest = hashlib.sha256()
    for block in iter(lambda: handle.read(1024 * 1024), b''):
        digest.update(block)
    if handle.tell() != expected.size or _stamp_fd(handle.fileno()) != expected:
        raise OSError('File changed during verification')
    return digest.digest()


def _open_read(path, directory=None):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    return os.fdopen(fd, 'rb', buffering=0)


def _open_parent(parent):
    if parent.startswith('/proc/self/fd/'):
        tail = parent[len('/proc/self/fd/'):]
        if tail.isdigit():
            return os.dup(int(tail))
    return os.open(parent, os.O_DIRECTORY | os.O_NOFOLLOW)


@contextmanager
def _private(parent):
    """Never recursively clean a recovery directory, even after an exception."""
    parent_fd = _open_parent(parent)
    folder = None
    name = None
    fd = None
    info = None
    verified = False
    location = None
    try:
        pinned = '/proc/self/fd/{0}'.format(parent_fd)
        folder = tempfile.mkdtemp(prefix='.medusa-rename-', dir=pinned)
        name = os.path.basename(folder)
        location = os.path.join(os.path.realpath(pinned), name)
        fd = os.open(name, os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
        info = os.fstat(fd)
        if info.st_mode & 0o077 or info.st_uid != os.geteuid():
            raise OSError('Private rename directory unavailable: {0}'.format(location))
        if not os.path.samestat(info, os.lstat(name, dir_fd=parent_fd)):
            raise OSError('Private rename directory changed: {0}'.format(location))
        verified = True
        yield location, fd
    finally:
        try:
            if fd is not None:
                os.close(fd)
            if verified:
                try:
                    if not os.path.samestat(info, os.lstat(name, dir_fd=parent_fd)):
                        raise OSError('Recovery directory changed')
                    # POSIX/Linux has no inode-pinned rmdir; non-empty swaps fail with ENOTEMPTY.
                    os.rmdir(name, dir_fd=parent_fd)
                except OSError as error:
                    log.error('Manual recovery required at {path}: {error!r}',
                              {'path': location or folder, 'error': error})
        finally:
            os.close(parent_fd)


def _renameat2_noreplace(src_dir_fd, src_path, dst_dir_fd, dst_path):
    import ctypes
    try:
        rename = ctypes.CDLL(None, use_errno=True).renameat2
    except AttributeError:
        return errno.ENOSYS
    rename.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    rename.restype = ctypes.c_int
    if rename(src_dir_fd, os.fsencode(src_path), dst_dir_fd, os.fsencode(dst_path), 1):
        return ctypes.get_errno()
    return 0


def _move_noreplace(src_path, dst_directory, dst_name, *, src_dir_fd=None):
    src_fd = -100 if src_dir_fd is None else src_dir_fd
    error = _renameat2_noreplace(src_fd, src_path, dst_directory, dst_name)
    if error == 0:
        return
    if error == errno.EEXIST:
        raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), dst_name)
    if error not in _NO_RENAMEAT2_ERRNOS:
        raise OSError(error, os.strerror(error), src_path, None, dst_name)
    try:
        os.lstat(dst_name, dir_fd=dst_directory)
    except FileNotFoundError:
        pass
    else:
        raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), dst_name)
    os.rename(src_path, dst_name, src_dir_fd=src_dir_fd, dst_dir_fd=dst_directory)


def _restore(directory, path):
    # renameat2(RENAME_NOREPLACE) also restores symlinks without following them.
    # If unsupported or occupied, leave the captured entry for manual recovery.
    error = _renameat2_noreplace(directory, 'captured', -100, path)
    if error:
        if error == errno.ENOSYS:
            raise OSError('No atomic no-replace restore available')
        raise OSError(error, 'Cannot safely restore captured entry', path)


def _capture(path, expected, digest, other=None, survivor=None):
    """Move out of the public namespace first. Only unlink inside our pinned directory."""
    with _private(os.path.dirname(path)) as (folder, directory):
        _move_noreplace(path, directory, 'captured')
        try:
            if not stat.S_ISREG(os.lstat('captured', dir_fd=directory).st_mode):
                raise OSError('Unexpected recovery entry')
            with _open_read('captured', directory) as handle:
                live = _stamp_fd(handle.fileno())
                if live._replace(changed=expected.changed) != expected:
                    raise OSError('Concurrent replacement at {0}'.format(path))
                if _digest(handle, live) != digest:
                    raise OSError('Concurrent edit at {0}'.format(path))
                if other is not None:
                    # Renaming a hardlink changes ctime on its surviving alias too.
                    if _stamp(other) != (live if survivor == expected else survivor):
                        raise OSError('Surviving name changed: {0}'.format(other))
                if (_stamp_fd(handle.fileno()) != live or
                        not os.path.samestat(os.fstat(handle.fileno()), os.lstat('captured', dir_fd=directory))):
                    raise OSError('Recovery entry changed')
            os.unlink('captured', dir_fd=directory)
        except BaseException:
            _restore(directory, path)
            raise
        return folder


def _copy_metadata(handle, info):
    fd = handle.fileno()
    os.utime(fd, ns=(info.st_atime_ns, info.st_mtime_ns))
    os.fchmod(fd, stat.S_IMODE(info.st_mode) & 0o777)
    os.fsync(fd)


def _prefix_digest(handle, remaining):
    handle.seek(0)
    prefix = hashlib.sha256()
    while remaining:
        block = handle.read(min(remaining, 1024 * 1024))
        if not block:
            raise OSError('Partial file exceeds input')
        prefix.update(block)
        remaining -= len(block)
    return prefix.digest()


class _CheckedWriter:
    """copyfileobj ignores the return count of unbuffered writes."""

    def __init__(self, handle):
        self.handle = handle

    def write(self, data):
        count = self.handle.write(data)
        if count != len(data):
            raise OSError(errno.EIO, 'Short rename copy')
        return count


def _exclusive_copy(staged, target, info, original):
    fd = os.open(target, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
    with os.fdopen(fd, 'w+b', buffering=0) as out:
        try:
            staged.seek(0)
            shutil.copyfileobj(staged, _CheckedWriter(out))
            if out.tell() != original.size or _stamp_fd(fd).size != original.size:
                raise OSError('Incomplete exclusive copy')
            _copy_metadata(out, info)
            return _stamp_fd(fd)
        except OSError:
            try:
                partial = _stamp_fd(fd)
                prefix = _prefix_digest(staged, partial.size)
                if _stamp_fd(staged.fileno()) != original:
                    raise OSError('Staged input changed')
                if _stamp(target) != partial or _digest(out, partial) != prefix:
                    raise OSError('Exclusive output changed')
                # FUSE may keep an unlinked open file in the recovery directory.
                out.close()
                _capture(target, partial, prefix)
            except OSError as error:
                log.error('Manual recovery required at {path}: {error!r}', {'path': target, 'error': error})
            raise


def _discard_stage(staged, directory, name, expected):
    if (_stamp_fd(staged.fileno()) != expected or
            not os.path.samestat(os.fstat(staged.fileno()), os.lstat(name, dir_fd=directory))):
        raise OSError('Staging entry changed')
    staged.close()
    os.unlink(name, dir_fd=directory)


def _copy_across_devices(source, target, before, handle, digest, public, parent):
    # Stage privately on the target volume. Only the exclusive fallback streams publicly.
    with _private(os.path.dirname(target)) as (folder, directory):
        name = 'incoming.part'
        fd = os.open(name, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600, dir_fd=directory)
        with os.fdopen(fd, 'w+b', buffering=0) as staged:
            try:
                info = os.fstat(handle.fileno())
                handle.seek(0)
                shutil.copyfileobj(handle, _CheckedWriter(staged))
                _copy_metadata(staged, info)
                original = _stamp_fd(fd)
                if _digest(staged, original) != digest or _stamp(source) != before:
                    raise OSError('Incomplete or stale staged copy: {0}'.format(source))
                try:
                    _publish(os.path.join(folder, name), public, staged, parent)
                except OSError as error:
                    if error.errno not in _NO_LINK_ERRNOS:
                        raise
                    result = _exclusive_copy(staged, target, info, original)
                    _discard_stage(staged, directory, name, original)
                    return result
            except OSError:
                # Even private names can be replaced. Check both the inode and
                # its bytes against the unchanged input before discarding it.
                if not staged.closed:
                    partial = _stamp_fd(fd)
                    if (partial.links == 1 and _digest(staged, partial) == _prefix_digest(handle, partial.size)
                            and _stamp_fd(handle.fileno()) == before):
                        _discard_stage(staged, directory, name, partial)
                raise
            linked = _stamp_fd(fd)
            if (linked._replace(changed=original.changed, links=original.links) != original
                    or linked.links != original.links + 1 or _stamp(target) != linked):
                raise OSError('Publication changed; check recovery paths {0}, {1}'.format(folder, target))
            _discard_stage(staged, directory, name, linked)
    return original


def _link(source, public, before, parent):
    target = '/proc/self/fd/{0}/{1}'.format(parent, os.path.basename(public))
    with _open_read(source) as handle:
        digest = _digest(handle, before)
        if _stamp(source) != before:
            raise OSError('Source changed before rename: {0}'.format(source))
        try:
            _publish(source, public, handle, parent)
        except OSError as error:
            if error.errno not in _FALLBACK_ERRNOS:
                raise
            original = _copy_across_devices(source, target, before, handle, digest, public, parent)
            retained = before
        else:
            original = before
            retained = _stamp_fd(handle.fileno())
        _sync_dir(os.path.dirname(target))
        after = _stamp(target)
        if (after._replace(changed=original.changed, links=original.links) != original
                or (original is before and retained != after) or _stamp(source) != retained):
            raise OSError('Publication changed; check recovery paths {0}, {1}'.format(source, target))
        with _open_read(target) as published:
            if _digest(published, after) != digest:
                raise OSError('Publication edited; check recovery paths {0}, {1}'.format(source, target))
    return source, retained, target, after, digest, public


def _verify(source, retained, target, after, digest, public):
    if _stamp(source) != retained or _stamp(target) != after:
        raise OSError('Concurrent change to {0} or {1}'.format(source, target))


def _retire(source, retained, target, after, digest, public, *, rollback, source_parent=None):
    """Only retire a verified duplicate. Preserve both names on ambiguous recovery."""
    try:
        _verify(source, retained, target, after, digest, public)
        if rollback:
            return _capture(target, after, digest, source, retained)
        pinned = '/proc/self/fd/{0}/{1}'.format(source_parent, os.path.basename(source))
        folder = _capture(pinned, retained, digest, public, after)
        return os.path.join(os.path.dirname(source), os.path.basename(folder))
    except OSError as error:
        log.error('Manual recovery required; check {src} and {dst}: {error!r}',
                  {'src': source, 'dst': public, 'error': error})


class _Parents:
    """Keep directory handles alive through rollback, including newly created parents."""

    def __init__(self, stack, root):
        self.stack = stack
        self.handles = {}
        self.created = {}
        self.root = os.path.abspath(root)
        self.pin(self.root, create=False)

    def pin(self, path, create=True):
        if path in self.handles:
            return self.handles[path]
        parent, name = os.path.split(path)
        base = self.pin(parent, create) if name else None
        flags = os.O_DIRECTORY | os.O_NOFOLLOW
        try:
            fd = os.open(name or '/', flags, dir_fd=base)
        except FileNotFoundError:
            if not create or base is None:
                raise
            os.mkdir(name, dir_fd=base)
            fd = os.open(name, flags, dir_fd=base)
            self.stack.callback(os.close, fd)
            self.created[path] = base
            self.handles[path] = fd
            os.fchmod(fd, stat.S_IMODE(os.fstat(base).st_mode))
            return fd
        self.stack.callback(os.close, fd)
        self.handles[path] = fd
        return fd

    def verify(self):
        for path, fd in self.handles.items():
            if not os.path.samestat(os.fstat(fd), os.lstat(path)):
                raise OSError('Destination directory changed: {0}'.format(path))

    def rollback(self):
        for path, base in reversed(list(self.created.items())):
            name = os.path.basename(path)
            try:
                fd = self.handles[path]
                expected = os.fstat(fd)
                with os.scandir(fd) as entries:
                    if next(entries, None) is not None:
                        continue
                if os.path.samestat(expected, os.lstat(name, dir_fd=base)):
                    _capture_empty_child(base, name, expected)
            except OSError:
                log.warning('Cannot remove rename directory {path}', {'path': path})


def _capture_empty_child(parent, name, expected):
    # No public rmdir: another writer may replace the name after lstat.
    base = '/proc/self/fd/{0}'.format(parent)
    with _private(base) as (_, directory):
        _move_noreplace(name, directory, 'captured', src_dir_fd=parent)
        try:
            if not os.path.samestat(expected, os.lstat('captured', dir_fd=directory)):
                raise OSError('Directory changed during cleanup')
            os.rmdir('captured', dir_fd=directory)
        except BaseException:
            _restore(directory, os.path.join(base, name))
            raise


def _remove_empty_children(path, parent, pending):
    from medusa import notifiers

    with os.scandir(parent) as entries:
        children = [entry.name for entry in entries if not entry.name.startswith('.medusa-rename-')
                    and entry.is_dir(follow_symlinks=False)]
    for name in children:
        child = os.path.join(path, name)
        try:
            fd = os.open(name, os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
            try:
                expected = os.fstat(fd)
                if child in pending:
                    # Already processed deepest first. Never descend into a
                    # replacement through a second, overlapping cleanup root.
                    if not os.path.samestat(expected, os.fstat(pending[child])):
                        continue
                else:
                    _remove_empty_children(child, fd, pending)
                with os.scandir(fd) as entries:
                    if next(entries, None) is not None:
                        continue
                if not os.path.samestat(expected, os.lstat(name, dir_fd=parent)):
                    continue
                _capture_empty_child(parent, name, expected)
            finally:
                os.close(fd)
        except OSError as error:
            if error.errno not in (errno.ENOENT, errno.ENOTEMPTY, errno.EEXIST):
                log.warning('Skipping rename cleanup at {path}: {error!r}', {'path': child, 'error': error})
        else:
            notifiers.synoindex_notifier.deleteFolder(child)


@contextmanager
def defer_rename_cleanup():
    """Keep one handle per source parent until the end of this batch."""
    with ExitStack() as stack:
        pending = {}
        disabled = False

        def remember(parents):
            nonlocal disabled
            if disabled:
                return
            for path, fd in parents.items():
                if path not in pending:
                    try:
                        pending[path] = os.dup(fd)
                    except OSError:
                        # Any ancestor may overlap an unverified subtree. Give
                        # back the descriptors and skip this entire batch.
                        disabled = True
                        pending.clear()
                        stack.close()
                        log.warning('Skipping batch cleanup: cannot pin {path}', {'path': path})
                        return
                    else:
                        stack.callback(os.close, pending[path])

        try:
            yield remember
        finally:
            for path in sorted(pending, key=len, reverse=True):
                fd = pending[path]
                try:
                    if os.path.samestat(os.fstat(fd), os.lstat(path)):
                        _remove_empty_children(path, fd, pending)
                except OSError as error:
                    log.warning('Skipping rename cleanup at {path}: {error!r}', {'path': path, 'error': error})


@contextmanager
def publish_group(root, moves, cleanup=None):
    """Keep the entire source group available until the checked SQLite commit."""
    if not publication_supported():
        raise OSError('Pinned rename publication unavailable')
    published = []
    state = {'retired': True, 'captures': [], 'committed': False}
    with ExitStack() as stack:
        directories = _Parents(stack, root)

        def verify():
            directories.verify()
            for item in published:
                _verify(*item)

        try:
            for source, target, before in moves:
                _validate_inside_show_dir(source, root)
                _validate_inside_show_dir(target, root, allow_missing_leaf=True)
                directories.pin(os.path.dirname(os.path.abspath(source)), create=False)
                parent = directories.pin(os.path.dirname(os.path.abspath(target)))
                published.append(_link(source, target, before, parent))
                directories.verify()
            yield verify, tuple(directories.created), state
        except BaseException:
            if not state['committed']:
                for item in reversed(published):
                    _retire(*item, rollback=True)
                directories.rollback()
            raise
        for item in published:
            parent = directories.handles[os.path.dirname(os.path.abspath(item[0]))]
            folder = _retire(*item, rollback=False, source_parent=parent)
            if folder:
                state['captures'].append(folder)
            else:
                state['retired'] = False
        if state['retired'] and cleanup is not None:
            paths = {os.path.dirname(os.path.abspath(item[0])) for item in published}
            cleanup({path: directories.handles[path] for path in paths})
