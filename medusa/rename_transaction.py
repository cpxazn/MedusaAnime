# coding=utf-8
"""No-clobber publication for one API rename group, including its sidecars."""
import errno
import logging
import os
import shutil
import stat
import tempfile
from contextlib import contextmanager

from medusa.logger.adapters.style import BraceAdapter
from medusa.season_discovery import _Stamp, _stamp
from medusa.season_organizer import _OrganizeTransaction, _sync_dir, _validate_inside_show_dir

log = BraceAdapter(logging.getLogger(__name__))
log.logger.addHandler(logging.NullHandler())

_FALLBACK_ERRNOS = (errno.EXDEV, errno.EPERM, errno.ENOTSUP, getattr(errno, 'EOPNOTSUPP', errno.ENOTSUP))
_NO_LINK_ERRNOS = (errno.EPERM, errno.ENOTSUP, getattr(errno, 'EOPNOTSUPP', errno.ENOTSUP))


def _publish(source, target):
    """Keep original names until commit. link(2) atomically refuses an occupied name."""
    os.link(source, target, follow_symlinks=False)


def _stamp_fd(fd):
    info = os.fstat(fd)
    return _Stamp(info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns,
                  getattr(info, 'st_file_attributes', 0), stat.S_ISLNK(info.st_mode), info.st_nlink)


def _copy_across_devices(source, target, before):
    # Stage privately on the target volume. Never stream into an exposed final name.
    target_dir = os.path.dirname(target)
    with tempfile.TemporaryDirectory(prefix='.medusa-rename-', dir=target_dir) as folder:
        staged = os.path.join(folder, 'incoming.part')
        shutil.copy2(source, staged, follow_symlinks=False)
        with open(staged, 'rb') as handle:
            os.fsync(handle.fileno())
        original = _stamp(staged)
        if original.size != before.size or _stamp(source) != before:
            raise OSError('Incomplete or stale staged copy: {0}'.format(source))
        try:
            _publish(staged, target)
        except OSError as error:
            if error.errno not in _NO_LINK_ERRNOS:
                raise
            flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
            if hasattr(os, 'O_BINARY'):
                flags |= os.O_BINARY
            mode = stat.S_IMODE(before.mode) or 0o644
            fd = os.open(target, flags, mode)
            created = _stamp_fd(fd)
            try:
                with os.fdopen(fd, 'wb') as out_handle, open(staged, 'rb') as in_handle:
                    shutil.copyfileobj(in_handle, out_handle)
                    out_handle.flush()
                    os.fsync(out_handle.fileno())
                    original = _stamp_fd(out_handle.fileno())
            except Exception:
                try:
                    if os.path.lexists(target):
                        live = _stamp(target)
                        if (live.device, live.inode) == (created.device, created.inode):
                            os.unlink(target)
                except OSError:
                    pass
                raise
            try:
                shutil.copystat(staged, target, follow_symlinks=False)
            except OSError:
                pass
            updated = _stamp(target)
            if (updated.device, updated.inode) != (created.device, created.inode):
                raise OSError('Destination replaced during metadata copy: {0}'.format(target))
            original = updated
    _sync_dir(target_dir)
    return original


def _link(source, target, before):
    if _stamp(source) != before:
        raise OSError('Source changed before rename: {0}'.format(source))
    try:
        _publish(source, target)
    except OSError as error:
        if error.errno not in _FALLBACK_ERRNOS:
            raise
        original = _copy_across_devices(source, target, before)
        retained = before
    else:
        original = before
        retained = _stamp(source)
        _sync_dir(os.path.dirname(target))
    after = _stamp(target)
    # Only link count and ctime should change. Bind the published name to the
    # original inode, not whatever a racing writer left at the destination.
    if (after._replace(changed=original.changed, links=original.links) != original
            or (original is before and retained != after)):
        raise OSError('Publication changed; check recovery paths {0}, {1}'.format(source, target))
    return source, retained, target, after


def _verify(source, retained, target, after):
    if _stamp(source) != retained or _stamp(target) != after:
        raise OSError('Concurrent change to {0} or {1}'.format(source, target))


def _retire(source, retained, target, after, *, rollback):
    """Only retire a verified duplicate. Preserve both names on ambiguous recovery."""
    try:
        _verify(source, retained, target, after)
        os.unlink(target if rollback else source)
        return True
    except OSError as error:
        log.error('Manual recovery required; check {src} and {dst}: {error!r}',
                  {'src': source, 'dst': target, 'error': error})
        return False


@contextmanager
def publish_group(root, moves):
    """Keep the entire source group available until the checked SQLite commit."""
    directories = _OrganizeTransaction(root)
    published = []
    state = {'retired': True}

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
        if not _retire(*item, rollback=False):
            state['retired'] = False
