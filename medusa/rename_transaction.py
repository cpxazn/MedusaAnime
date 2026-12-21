# coding=utf-8
"""No-clobber publication for one API rename group, including its sidecars."""
import errno
import hashlib
import logging
import os
import secrets
import shutil
import stat
import sys
from contextlib import ExitStack, contextmanager

from medusa.logger.adapters.style import BraceAdapter
from medusa.season_discovery import _Stamp, _stamp
from medusa.season_organizer import _sync_dir, _validate_inside_show_dir

log = BraceAdapter(logging.getLogger(__name__))
log.logger.addHandler(logging.NullHandler())

_RECOVERY_DIR = '.medusa-recovery'
_FALLBACK_ERRNOS = (errno.EXDEV, errno.EPERM, errno.ENOTSUP, getattr(errno, 'EOPNOTSUPP', errno.ENOTSUP))
_NO_LINK_ERRNOS = (errno.EXDEV, errno.EPERM, errno.ENOTSUP, getattr(errno, 'EOPNOTSUPP', errno.ENOTSUP))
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


def _open_recovery(root_fd, create=True):
    """Pin the persistent owner-only recovery workspace directly under the show root."""
    flags = os.O_DIRECTORY | os.O_NOFOLLOW
    created = False
    try:
        fd = os.open(_RECOVERY_DIR, flags, dir_fd=root_fd)
    except FileNotFoundError:
        if not create:
            raise
        try:
            os.mkdir(_RECOVERY_DIR, 0o700, dir_fd=root_fd)
            created = True
        except FileExistsError:
            pass
        fd = os.open(_RECOVERY_DIR, flags, dir_fd=root_fd)
    try:
        info = os.fstat(fd)
        root_info = os.fstat(root_fd)
        if (info.st_mode & 0o077 or info.st_uid != os.geteuid() or
                info.st_dev != root_info.st_dev or
                not os.path.samestat(info, os.lstat(_RECOVERY_DIR, dir_fd=root_fd))):
            raise OSError('Private rename recovery directory unavailable: {0}'.format(_RECOVERY_DIR))
    except BaseException:
        os.close(fd)
        raise
    return fd, created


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


def _move_noreplace(src_path, dst_directory, dst_name, *, src_dir_fd=None, kind='file'):
    src_fd = -100 if src_dir_fd is None else src_dir_fd
    error = _renameat2_noreplace(src_fd, src_path, dst_directory, dst_name)
    if error == 0:
        return
    if error == errno.EEXIST:
        raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), dst_name)
    if error not in _NO_RENAMEAT2_ERRNOS:
        raise OSError(error, os.strerror(error), src_path, None, dst_name)

    # Fallback for filesystems rejecting RENAME_NOREPLACE (e.g. FUSE):
    # atomically reserve the destination inside the private recovery workspace
    # instead of relying on a non-atomic negative lookup.
    if kind == 'dir':
        os.mkdir(dst_name, 0o700, dir_fd=dst_directory)
        placeholder = os.lstat(dst_name, dir_fd=dst_directory)
    else:
        fd = os.open(dst_name, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=dst_directory)
        try:
            placeholder = os.fstat(fd)
        finally:
            os.close(fd)
    try:
        os.rename(src_path, dst_name, src_dir_fd=src_dir_fd, dst_dir_fd=dst_directory)
    except BaseException:
        try:
            if os.path.samestat(placeholder, os.lstat(dst_name, dir_fd=dst_directory)):
                if kind == 'dir':
                    os.rmdir(dst_name, dir_fd=dst_directory)
                else:
                    os.unlink(dst_name, dir_fd=dst_directory)
        except OSError:
            pass
        raise


def _restore(recovery_fd, entry_name, dst_dir_fd, dst_name, recovery_path):
    # renameat2(RENAME_NOREPLACE) also restores symlinks without following them.
    # If unsupported or occupied, leave the captured entry for manual recovery.
    error = _renameat2_noreplace(recovery_fd, entry_name, dst_dir_fd, dst_name)
    if error:
        if error == errno.ENOSYS:
            raise OSError('No atomic no-replace restore available; recovery entry kept at {0}'.format(recovery_path))
        raise OSError(error, 'Cannot safely restore captured entry at {0}'.format(recovery_path), dst_name)


def _capture(parent_fd, leaf_name, expected, digest, recovery_fd, recovery_dir, other=None, survivor=None):
    """Move out of the public namespace first. Only unlink inside our persistent recovery workspace."""
    pinned = '/proc/self/fd/{0}/{1}'.format(parent_fd, leaf_name)
    entry_name = 'capture-{0}'.format(secrets.token_hex(12))
    recovery_path = os.path.join(recovery_dir, entry_name)
    _move_noreplace(pinned, recovery_fd, entry_name)
    try:
        if not stat.S_ISREG(os.lstat(entry_name, dir_fd=recovery_fd).st_mode):
            raise OSError('Unexpected recovery entry')
        with _open_read(entry_name, recovery_fd) as handle:
            live = _stamp_fd(handle.fileno())
            if live._replace(changed=expected.changed) != expected:
                raise OSError('Concurrent replacement at {0}'.format(pinned))
            if _digest(handle, live) != digest:
                raise OSError('Concurrent edit at {0}'.format(pinned))
            if other is not None:
                # Renaming a hardlink changes ctime on its surviving alias too.
                if _stamp(other) != (live if survivor == expected else survivor):
                    raise OSError('Surviving name changed: {0}'.format(other))
            if (_stamp_fd(handle.fileno()) != live or
                    not os.path.samestat(os.fstat(handle.fileno()), os.lstat(entry_name, dir_fd=recovery_fd))):
                raise OSError('Recovery entry changed')
        os.unlink(entry_name, dir_fd=recovery_fd)
    except BaseException:
        _restore(recovery_fd, entry_name, parent_fd, leaf_name, recovery_path)
        raise
    return recovery_path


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


def _exclusive_copy(staged, parent_fd, leaf_name, target, info, original, recovery_fd, recovery_dir):
    fd = os.open(leaf_name, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600, dir_fd=parent_fd)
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
                _capture(parent_fd, leaf_name, partial, prefix, recovery_fd, recovery_dir)
            except OSError as error:
                log.error('Manual recovery required at {path}: {error!r}', {'path': target, 'error': error})
            raise


def _discard_stage(staged, directory, name, expected):
    if (_stamp_fd(staged.fileno()) != expected or
            not os.path.samestat(os.fstat(staged.fileno()), os.lstat(name, dir_fd=directory))):
        raise OSError('Staging entry changed')
    staged.close()
    os.unlink(name, dir_fd=directory)


def _copy_across_devices(source, target, before, handle, digest, public, parent, recovery_fd, recovery_dir):
    # Stage privately in the show recovery workspace. Only the exclusive fallback streams publicly.
    name = 'stage-{0}.part'.format(secrets.token_hex(12))
    stage_path = os.path.join(recovery_dir, name)
    fd = os.open(name, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600, dir_fd=recovery_fd)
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
                _publish(stage_path, public, staged, parent)
            except OSError as error:
                if error.errno not in _NO_LINK_ERRNOS:
                    raise
                result = _exclusive_copy(staged, parent, os.path.basename(public), target, info, original,
                                         recovery_fd, recovery_dir)
                _discard_stage(staged, recovery_fd, name, original)
                return result
        except OSError:
            # Even private names can be replaced. Check both the inode and
            # its bytes against the unchanged input before discarding it.
            if not staged.closed:
                partial = _stamp_fd(fd)
                if (partial.links == 1 and _digest(staged, partial) == _prefix_digest(handle, partial.size)
                        and _stamp_fd(handle.fileno()) == before):
                    _discard_stage(staged, recovery_fd, name, partial)
            raise
        linked = _stamp_fd(fd)
        if (linked._replace(changed=original.changed, links=original.links) != original
                or linked.links != original.links + 1 or _stamp(target) != linked):
            raise OSError('Publication changed; check recovery paths {0}, {1}'.format(stage_path, target))
        _discard_stage(staged, recovery_fd, name, linked)
    return original


def _link(source, public, before, parent, recovery_fd, recovery_dir):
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
            original = _copy_across_devices(source, target, before, handle, digest, public, parent,
                                            recovery_fd, recovery_dir)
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
    return source, retained, target, after, digest, public, parent


def _verify(source, retained, target, after, digest, public, target_parent):
    if _stamp(source) != retained or _stamp(target) != after:
        raise OSError('Concurrent change to {0} or {1}'.format(source, target))


def _retire(source, retained, target, after, digest, public, target_parent, *,
            rollback, source_parent=None, recovery_fd, recovery_dir):
    """Only retire a verified duplicate. Preserve both names on ambiguous recovery."""
    try:
        _verify(source, retained, target, after, digest, public, target_parent)
        if rollback:
            return _capture(target_parent, os.path.basename(public), after, digest,
                            recovery_fd, recovery_dir, source, retained)
        return _capture(source_parent, os.path.basename(source), retained, digest,
                        recovery_fd, recovery_dir, public, after)
    except OSError as error:
        log.error('Manual recovery required; check {src} and {dst}: {error!r}',
                  {'src': source, 'dst': public, 'error': error})


class _Parents:
    """Keep directory handles alive through rollback, including newly created parents."""

    def __init__(self, stack, root, recovery_fd=None):
        self.stack = stack
        self.handles = {}
        self.created = {}
        self.notify_created = []
        self.recovery_fd = recovery_fd
        self.root = os.path.abspath(root)
        self.pin(self.root, create=False)

    def _create_dir(self, base, name, flags):
        mode = stat.S_IMODE(os.fstat(base).st_mode)
        if self.recovery_fd is not None:
            stage_name = 'dir-{0}'.format(secrets.token_hex(12))
            os.mkdir(stage_name, 0o700, dir_fd=self.recovery_fd)
            stage_fd = None
            try:
                stage_fd = os.open(stage_name, flags, dir_fd=self.recovery_fd)
                os.fchmod(stage_fd, mode)
                error = _renameat2_noreplace(self.recovery_fd, stage_name, base, name)
            except BaseException:
                if stage_fd is not None:
                    os.close(stage_fd)
                try:
                    os.rmdir(stage_name, dir_fd=self.recovery_fd)
                except OSError:
                    pass
                raise
            if error == 0:
                return stage_fd, True, True
            os.close(stage_fd)
            try:
                os.rmdir(stage_name, dir_fd=self.recovery_fd)
            except OSError:
                pass
            if error == errno.EEXIST:
                return os.open(name, flags, dir_fd=base), False, False
            if error not in _NO_RENAMEAT2_ERRNOS and error != errno.EXDEV:
                raise OSError(error, os.strerror(error), stage_name, None, name)
        try:
            os.mkdir(name, mode, dir_fd=base)
        except FileExistsError:
            return os.open(name, flags, dir_fd=base), False, False
        # Without atomic RENAME_NOREPLACE, another process can swap the public
        # directory between mkdir and open; never chmod or rmdir it on rollback.
        return os.open(name, flags, dir_fd=base), False, True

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
            fd, verified, notify = self._create_dir(base, name, flags)
            self.stack.callback(os.close, fd)
            self.handles[path] = fd
            if verified:
                self.created[path] = base
            if notify:
                self.notify_created.append(path)
            return fd
        self.stack.callback(os.close, fd)
        self.handles[path] = fd
        return fd

    def verify(self):
        for path, fd in self.handles.items():
            if not os.path.samestat(os.fstat(fd), os.lstat(path)):
                raise OSError('Destination directory changed: {0}'.format(path))

    def rollback(self, recovery_fd, recovery_dir):
        for path, base in reversed(list(self.created.items())):
            name = os.path.basename(path)
            try:
                fd = self.handles[path]
                expected = os.fstat(fd)
                with os.scandir(fd) as entries:
                    if next(entries, None) is not None:
                        continue
                if os.path.samestat(expected, os.lstat(name, dir_fd=base)):
                    _capture_empty_child(base, name, expected, recovery_fd, recovery_dir)
            except OSError:
                log.warning('Cannot remove rename directory {path}', {'path': path})


def _capture_empty_child(parent, name, expected, recovery_fd, recovery_dir):
    # Never rmdir directly in a public parent; isolate into the show recovery workspace first.
    entry_name = 'empty-{0}'.format(secrets.token_hex(12))
    recovery_path = os.path.join(recovery_dir, entry_name)
    _move_noreplace(name, recovery_fd, entry_name, src_dir_fd=parent, kind='dir')
    try:
        if not os.path.samestat(expected, os.lstat(entry_name, dir_fd=recovery_fd)):
            raise OSError('Directory changed during cleanup')
        os.rmdir(entry_name, dir_fd=recovery_fd)
    except BaseException as error:
        try:
            _restore(recovery_fd, entry_name, parent, name, recovery_path)
        except OSError as restore_error:
            log.error('Manual recovery required at {path}: {error!r}',
                      {'path': recovery_path, 'error': restore_error})
            raise restore_error from error
        raise


def _remove_empty_children(path, parent, pending, get_recovery):
    from medusa import notifiers

    with os.scandir(parent) as entries:
        children = [entry.name for entry in entries
                    if entry.name != _RECOVERY_DIR and not entry.name.startswith('.medusa-rename-')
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
                    _remove_empty_children(child, fd, pending, get_recovery)
                with os.scandir(fd) as entries:
                    if next(entries, None) is not None:
                        continue
                if not os.path.samestat(expected, os.lstat(name, dir_fd=parent)):
                    continue
                recovery_fd, recovery_dir = get_recovery()
                _capture_empty_child(parent, name, expected, recovery_fd, recovery_dir)
            finally:
                os.close(fd)
        except OSError as error:
            if error.errno not in (errno.ENOENT, errno.ENOTEMPTY, errno.EEXIST):
                log.warning('Skipping rename cleanup at {path}: {error!r}', {'path': child, 'error': error})
        else:
            notifiers.synoindex_notifier.deleteFolder(child)


@contextmanager
def defer_rename_cleanup(root):
    """Keep one handle per source parent until the end of this batch."""
    with ExitStack() as stack:
        pending = {}
        pending_stack = stack.enter_context(ExitStack())
        disabled = False
        root_abs = os.path.abspath(root)
        recovery_dir = os.path.join(root_abs, _RECOVERY_DIR)
        root_fd = None
        root_info = None
        recovery = None
        try:
            root_fd = os.open(root_abs, os.O_DIRECTORY | os.O_NOFOLLOW)
            stack.callback(os.close, root_fd)
            root_info = os.fstat(root_fd)
        except OSError:
            disabled = True
            log.warning('Skipping batch cleanup: cannot pin {path}', {'path': root_abs})

        def get_recovery():
            nonlocal recovery
            if recovery is None:
                rfd, _ = _open_recovery(root_fd, create=True)
                stack.callback(os.close, rfd)
                recovery = (rfd, recovery_dir)
            return recovery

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
                        pending_stack.close()
                        log.warning('Skipping batch cleanup: cannot pin {path}', {'path': path})
                        return
                    else:
                        pending_stack.callback(os.close, pending[path])

        try:
            yield remember
        finally:
            if not disabled and pending:
                try:
                    if not os.path.samestat(root_info, os.lstat(root_abs)):
                        pending.clear()
                        log.warning('Skipping batch cleanup: show directory changed at {path}', {'path': root_abs})
                except OSError as error:
                    pending.clear()
                    log.warning('Skipping batch cleanup at {path}: {error!r}', {'path': root_abs, 'error': error})
            for path in sorted(pending, key=len, reverse=True):
                fd = pending[path]
                try:
                    if os.path.samestat(os.fstat(fd), os.lstat(path)):
                        _remove_empty_children(path, fd, pending, get_recovery)
                except OSError as error:
                    log.warning('Skipping rename cleanup at {path}: {error!r}', {'path': path, 'error': error})


@contextmanager
def publish_group(root, moves, cleanup=None):
    """Keep the entire source group available until the checked SQLite commit."""
    if not publication_supported():
        raise OSError('Pinned rename publication unavailable')
    published = []
    with ExitStack() as stack:
        directories = _Parents(stack, root)
        recovery_fd, recovery_created = _open_recovery(directories.handles[directories.root], create=True)
        stack.callback(os.close, recovery_fd)
        directories.recovery_fd = recovery_fd
        recovery_dir = os.path.join(directories.root, _RECOVERY_DIR)
        state = {'retired': True, 'captures': (recovery_dir, recovery_created), 'committed': False}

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
                published.append(_link(source, target, before, parent, recovery_fd, recovery_dir))
                directories.verify()
            yield verify, tuple(directories.notify_created), state
        except BaseException:
            if not state['committed']:
                for item in reversed(published):
                    _retire(*item, rollback=True, recovery_fd=recovery_fd, recovery_dir=recovery_dir)
                directories.rollback(recovery_fd, recovery_dir)
            raise
        for item in published:
            parent = directories.handles[os.path.dirname(os.path.abspath(item[0]))]
            if not _retire(*item, rollback=False, source_parent=parent,
                           recovery_fd=recovery_fd, recovery_dir=recovery_dir):
                state['retired'] = False
        if state['retired'] and cleanup is not None:
            paths = {os.path.dirname(os.path.abspath(item[0])) for item in published}
            cleanup({path: directories.handles[path] for path in paths})
