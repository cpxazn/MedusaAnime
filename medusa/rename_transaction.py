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
from contextlib import contextmanager

from medusa.logger.adapters.style import BraceAdapter
from medusa.season_discovery import _Stamp, _stamp
from medusa.season_organizer import _OrganizeTransaction, _sync_dir, _validate_inside_show_dir

log = BraceAdapter(logging.getLogger(__name__))
log.logger.addHandler(logging.NullHandler())

_FALLBACK_ERRNOS = (errno.EXDEV, errno.EPERM, errno.ENOTSUP, getattr(errno, 'EOPNOTSUPP', errno.ENOTSUP))
_NO_LINK_ERRNOS = (errno.EPERM, errno.ENOTSUP, getattr(errno, 'EOPNOTSUPP', errno.ENOTSUP))


def _publish(source, target, handle):
    """Force linkat(AT_SYMLINK_FOLLOW) on a pinned Linux file, never the public source."""
    directory = os.open('/proc/self/fd', os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.link(str(handle.fileno()), target, src_dir_fd=directory, follow_symlinks=True)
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


@contextmanager
def _private(parent):
    """Never recursively clean a recovery directory, even after an exception."""
    folder = tempfile.mkdtemp(prefix='.medusa-rename-', dir=parent)
    fd = os.open(folder, os.O_DIRECTORY | os.O_NOFOLLOW)
    info = None
    try:
        info = os.fstat(fd)
        if info.st_mode & 0o077 or info.st_uid != os.geteuid():
            raise OSError('Private rename directory unavailable')
        yield folder, fd
    finally:
        os.close(fd)
        try:
            if info is None or not os.path.samestat(info, os.lstat(folder)):
                raise OSError('Recovery directory changed')
            os.rmdir(folder)
        except OSError as error:
            log.error('Manual recovery required at {path}: {error!r}', {'path': folder, 'error': error})


def _restore(directory, path):
    # renameat2(RENAME_NOREPLACE) also restores symlinks without following them.
    # If unsupported or occupied, leave the captured entry for manual recovery.
    import ctypes
    try:
        restore = ctypes.CDLL(None, use_errno=True).renameat2
    except AttributeError:
        raise OSError('No atomic no-replace restore available')
    if restore(directory, b'captured', -100, os.fsencode(path), 1):
        raise OSError(ctypes.get_errno(), 'Cannot safely restore captured entry', path)


def _capture(path, expected, digest, other=None, survivor=None):
    """Move out of the public namespace first. Only unlink inside our pinned directory."""
    with _private(os.path.dirname(path)) as (folder, directory):
        os.rename(path, 'captured', dst_dir_fd=directory)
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


def _exclusive_copy(staged, target, info):
    fd = os.open(target, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
    with os.fdopen(fd, 'w+b', buffering=0) as out:
        staged.seek(0)
        try:
            shutil.copyfileobj(staged, out)
        except OSError:
            partial = _stamp_fd(fd)
            out.close()
            try:
                # Only discard an actual prefix of our copy, not arbitrary edits
                # made to the exclusive output before the error surfaced.
                staged.seek(0)
                remaining = partial.size
                prefix = hashlib.sha256()
                while remaining:
                    block = staged.read(min(remaining, 1024 * 1024))
                    if not block:
                        raise OSError('Partial file exceeds staged copy')
                    prefix.update(block)
                    remaining -= len(block)
                _capture(target, partial, prefix.digest())
            except OSError as error:
                log.error('Manual recovery required at {path}: {error!r}', {'path': target, 'error': error})
            raise
        _copy_metadata(out, info)
        return _stamp_fd(fd)


def _discard_stage(staged, directory, name, expected):
    if (_stamp_fd(staged.fileno()) != expected or
            not os.path.samestat(os.fstat(staged.fileno()), os.lstat(name, dir_fd=directory))):
        raise OSError('Staging entry changed')
    staged.close()
    os.unlink(name, dir_fd=directory)


def _copy_across_devices(source, target, before, handle, digest):
    # Stage privately on the target volume. Only the exclusive fallback streams publicly.
    with _private(os.path.dirname(target)) as (folder, directory):
        name = 'incoming.part'
        fd = os.open(name, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600, dir_fd=directory)
        with os.fdopen(fd, 'w+b', buffering=0) as staged:
            info = os.fstat(handle.fileno())
            handle.seek(0)
            shutil.copyfileobj(handle, staged)
            _copy_metadata(staged, info)
            original = _stamp_fd(fd)
            if _digest(staged, original) != digest or _stamp(source) != before:
                raise OSError('Incomplete or stale staged copy: {0}'.format(source))
            try:
                _publish(os.path.join(folder, name), target, staged)
            except OSError as error:
                if error.errno not in _NO_LINK_ERRNOS:
                    raise
                try:
                    return _exclusive_copy(staged, target, info)
                finally:
                    _discard_stage(staged, directory, name, original)
            linked = _stamp_fd(fd)
            if (linked._replace(changed=original.changed, links=original.links) != original
                    or linked.links != original.links + 1 or _stamp(target) != linked):
                raise OSError('Publication changed; check recovery paths {0}, {1}'.format(folder, target))
            _discard_stage(staged, directory, name, linked)
    return original


def _link(source, target, before):
    with _open_read(source) as handle:
        digest = _digest(handle, before)
        if _stamp(source) != before:
            raise OSError('Source changed before rename: {0}'.format(source))
        try:
            _publish(source, target, handle)
        except OSError as error:
            if error.errno not in _FALLBACK_ERRNOS:
                raise
            original = _copy_across_devices(source, target, before, handle, digest)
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
    return source, retained, target, after, digest


def _verify(source, retained, target, after, digest):
    if _stamp(source) != retained or _stamp(target) != after:
        raise OSError('Concurrent change to {0} or {1}'.format(source, target))


def _retire(source, retained, target, after, digest, *, rollback):
    """Only retire a verified duplicate. Preserve both names on ambiguous recovery."""
    try:
        _verify(source, retained, target, after, digest)
        if rollback:
            return _capture(target, after, digest, source, retained)
        return _capture(source, retained, digest, target, after)
    except OSError as error:
        log.error('Manual recovery required; check {src} and {dst}: {error!r}',
                  {'src': source, 'dst': target, 'error': error})


@contextmanager
def publish_group(root, moves):
    """Keep the entire source group available until the checked SQLite commit."""
    if sys.platform != 'linux':
        raise OSError('Pinned rename publication unavailable')
    directories = _OrganizeTransaction(root)
    published = []
    state = {'retired': True, 'captures': []}

    def verify():
        for item in published:
            _verify(*item)

    try:
        for source, target, before in moves:
            _validate_inside_show_dir(source, root)
            _validate_inside_show_dir(target, root, allow_missing_leaf=True)
            directories.ensure_season_dir(os.path.dirname(target))
            published.append(_link(source, target, before))
        yield verify, tuple(directories.created_dirs), state
    except BaseException:
        for item in reversed(published):
            _retire(*item, rollback=True)
        directories.rollback_published()
        raise
    for item in published:
        folder = _retire(*item, rollback=False)
        if folder:
            state['captures'].append(folder)
        else:
            state['retired'] = False
