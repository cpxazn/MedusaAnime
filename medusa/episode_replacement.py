"""Stage episode upgrades beside each destination and retain originals until SQL commits."""
import logging
import os
import shutil
import stat
import tempfile
from contextlib import ExitStack

from medusa import helpers
from medusa.helper.exceptions import EpisodePostProcessingFailedException


log = logging.getLogger(__name__)


def _identity(path):
    """Do not follow a library symlink when tracking the entry we may retire."""
    info = os.lstat(path)
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _fingerprint(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _sync_dir(path):
    """Persist directory changes on platforms with directory descriptors."""
    if hasattr(os, 'O_DIRECTORY'):
        fd = os.open(path, os.O_DIRECTORY | os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _retire(path, identity, link_to=None):
    """Never remove a newer download or roll back a committed upgrade on cleanup failure."""
    try:
        if _identity(path) != identity:
            log.warning('Keeping changed file %s', path)
            return
        if link_to:
            with tempfile.TemporaryDirectory(dir=os.path.dirname(path)) as directory:
                link = os.path.join(directory, 'link')
                helpers.symlink(os.path.abspath(link_to), link)
                os.replace(link, path)
        else:
            os.unlink(path)
    except OSError:
        log.warning('Unable to retire %s after episode commit', path, exc_info=True)


def _restore(target, identity, backup):
    """Leave both the backup and a concurrent writer's entry intact on conflict."""
    if os.path.lexists(target):
        if _identity(target) != identity:
            log.error('Concurrent change at %s; retaining backup %s', target, backup)
            return
        if not backup:
            os.unlink(target)
    if backup:
        os.replace(backup, target)


class Replacement:
    """A short-lived file transaction. Never remove a backup if restoration fails."""

    def __init__(self, old_files, priority_source=None):
        """Record ownership before staging starts."""
        self.old = {os.path.abspath(path): _identity(path) for path in old_files}
        self.priority_source = priority_source
        self.output = None
        self.fingerprint = None
        self.publication_verified = False
        self.backup_identity = None
        self.staged = {}
        self.published = {}
        self.retire = {}
        self.rollback = ExitStack()
        self.cleanup = ExitStack()

    def __enter__(self):
        """Acquire cleanup responsibility."""
        return self

    def __exit__(self, *exc):
        """Undo uncommitted changes in reverse order, retaining failed recovery files."""
        try:
            self.rollback.close()
        finally:
            self.cleanup.close()

    def stage(self, source, target, action, method):
        """Prepare one verified output without consuming the download."""
        source, target = os.path.abspath(source), os.path.abspath(target)
        if (source in self.old or source == target or target in self.staged or
                any(not os.path.islink(old) and os.path.samefile(old, source) for old in self.old)):
            raise OSError('Overlapping episode file paths: ' + target)
        if os.path.lexists(target) and target not in self.old:
            raise OSError('Destination is not owned by this episode: ' + target)
        folder = tempfile.mkdtemp(prefix='.medusa-upgrade-', dir=os.path.dirname(target))
        # A crash leaves the original basename under its destination parent for manual recovery.
        staged = os.path.join(folder, 'incoming.part')
        self.cleanup.callback(self._clean, folder, staged)
        identity = _identity(source)
        if self.priority_source is not None:
            # Never reopen or chmod a pathname substituted during the copy.
            output = self.cleanup.enter_context(action(source, staged))
            self.output = output
            mode = helpers.file_bit_filter(stat.S_IMODE(os.stat(os.path.dirname(target)).st_mode))
            os.fchmod(output.fileno(), mode)
            os.fsync(output.fileno())
            self._bind_output(staged)
        else:
            self._stage_file(source, target, staged, action, method)
        if identity != _identity(source):
            raise OSError('Source changed during transfer: ' + source)
        self.staged[target] = staged
        if method in ('move', 'symlink'):
            self.retire[source] = (identity, target if method == 'symlink' else None)

    def _stage_file(self, source, target, staged, action, method):
        action(source, staged)
        if method not in ('hardlink', 'keeplink') and os.name != 'nt':
            mode = helpers.file_bit_filter(stat.S_IMODE(os.stat(os.path.dirname(target)).st_mode))
            os.chmod(staged, mode)
        if not os.path.isfile(staged) or os.path.getsize(staged) != os.path.getsize(source):
            raise OSError('Incomplete staged file: ' + target)
        with open(staged, 'rb') as handle:
            if not handle.read(1) and not self.staged:
                raise OSError('Empty episode: ' + target)
            if not os.path.islink(staged):
                os.fsync(handle.fileno())

    def _bind_output(self, path, expected_identity=None):
        if self.output is None:
            raise OSError('Missing priority output')
        if expected_identity is not None:
            # Reopen the published path so FUSE/network filesystems cannot serve stale pre-link fd data.
            flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, 'O_NONBLOCK', 0)
            handle = self.cleanup.enter_context(os.fdopen(os.open(path, flags), 'rb', buffering=0))
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or (info.st_dev, info.st_ino) != expected_identity:
                raise OSError('Priority output changed: ' + path)
            self.output = handle
        else:
            info = os.fstat(self.output.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise OSError('Invalid priority output')
        candidate = _fingerprint(info)
        self.priority_source.verify_copy(self.output)
        self._verify_output(path, candidate)
        self.fingerprint = candidate

    def _verify_output(self, path, expected=None):
        self.priority_source.verify()
        expected = self.fingerprint if expected is None else expected
        if (self.output is None or _fingerprint(os.fstat(self.output.fileno())) != expected
                or _fingerprint(os.lstat(path)) != expected):
            raise OSError('Priority output changed: ' + path)

    def verify_published(self):
        """Revalidate the exact published resource before SQL and on every commit attempt."""
        if len(self.published) != 1:
            raise EpisodePostProcessingFailedException('Expected one published priority file')
        self._verify_output(next(iter(self.published)))

    def _copy_backup(self, target, backup):
        if self.priority_source is None:
            shutil.copy2(target, backup)
            with open(backup, 'rb') as handle:
                os.fsync(handle.fileno())
            return
        # Keep the descriptor until cleanup, including on partial writes or failed flushes.
        with open(target, 'rb') as src:
            dest = self.cleanup.enter_context(open(backup, 'x+b', buffering=0))
            self.cleanup.callback(self._discard_unused_backup, target, backup)
            try:
                shutil.copyfileobj(src, dest)
                dest.flush()
                if os.fstat(dest.fileno()).st_size != self.old[target][2]:
                    raise OSError('Incomplete priority backup')
                shutil.copystat(target, backup)
                os.fsync(dest.fileno())
            finally:
                fingerprint = _fingerprint(os.fstat(dest.fileno()))
                self.backup_identity = fingerprint[:4]
            # A successful copy and matching size do not prove a usable rollback file.
            flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, 'O_NONBLOCK', 0)
            with os.fdopen(os.open(backup, flags), 'rb', buffering=0) as check:
                if _fingerprint(os.fstat(check.fileno())) != fingerprint or _fingerprint(os.lstat(backup)) != fingerprint:
                    raise OSError('Priority backup changed during verification')
                src.seek(0)
                while True:
                    block = src.read(1024 * 1024)
                    if check.read(1024 * 1024) != block:
                        raise OSError('Priority backup differs from original')
                    if not block:
                        break
                if _fingerprint(os.fstat(check.fileno())) != fingerprint or _fingerprint(os.lstat(backup)) != fingerprint:
                    raise OSError('Priority backup changed during verification')

    def _discard_unused_backup(self, target, backup):
        # A backup created before a failed sync is redundant only while the original survives.
        if (target not in self.published and os.path.lexists(target) and os.path.lexists(backup)
                and _identity(target) == self.old[target] and _identity(backup) == self.backup_identity):
            os.unlink(backup)

    def _restore_priority(self, target, backup):
        if backup and (not os.path.lexists(backup) or _identity(backup) != self.backup_identity):
            log.error('Changed episode backup; retaining files at %s', backup)
            return
        if os.path.lexists(target):
            current = _fingerprint(os.lstat(target))
            if current[:2] != self.fingerprint[:2]:
                log.error('Concurrent replacement at %s; retaining backup %s', target, backup)
                return
            if not self.publication_verified or current != self.fingerprint:
                # Preserve in-place edits to our pinned inode before undoing publication.
                recovery = tempfile.mkdtemp(prefix='.medusa-conflict-', dir=os.path.dirname(target))
                os.link(target, os.path.join(recovery, 'changed.part'), follow_symlinks=False)
                log.error('Retained concurrent edits at %s', recovery)
            if not backup:
                os.unlink(target)
        if backup:
            os.replace(backup, target)

    @staticmethod
    def _clean(folder, staged):
        try:
            if os.path.lexists(staged):
                os.unlink(staged)
            os.rmdir(folder)  # Never recursively remove an unrestored backup.
        except OSError:
            log.warning('Check retained upgrade files at %s', folder, exc_info=True)

    def discard_after_commit(self, paths):
        """Defer configured discards until the media transfer succeeds."""
        for path in paths:
            self.retire[path] = (_identity(path), None)

    def publish(self):
        """Keep a recoverable copy before each atomic same-volume replace."""
        if self.priority_source is not None:
            self.priority_source.verify()
        for target, staged in self.staged.items():
            folder = os.path.dirname(staged)
            parent = os.path.dirname(target)
            backup = None
            if target in self.old:
                if self.old[target] != _identity(target):
                    raise OSError('Destination changed during transfer: ' + target)
                backup = os.path.join(folder, os.path.basename(target) + '.bak')
                copied = False
                if os.path.islink(target):
                    os.symlink(os.readlink(target), backup)
                else:
                    try:
                        os.link(target, backup)
                    except OSError:
                        self._copy_backup(target, backup)
                        copied = True
                if self.priority_source is not None and not copied:
                    self.backup_identity = _identity(backup)
                    self.cleanup.callback(self._discard_unused_backup, target, backup)
                _sync_dir(folder)
                _sync_dir(parent)
            elif os.path.lexists(target):
                raise OSError('New destination already exists: ' + target)
            identity = _identity(staged)
            if self.priority_source is not None:
                # Backup and sync may be slow. Never adopt a new identity at publication.
                self._verify_output(staged)
                identity = self.fingerprint[:4]
            if backup:
                if self.priority_source is not None and _identity(backup) != self.backup_identity:
                    raise OSError('Priority backup changed: ' + backup)
                if _identity(target) != self.old[target]:
                    raise OSError('Destination changed during backup: ' + target)
                os.replace(staged, target)
            else:
                # Link atomically without overwriting an entry created during staging.
                os.link(staged, target, follow_symlinks=False)
            self.published[target] = identity
            if self.priority_source is not None:
                self.rollback.callback(self._restore_priority, target, backup)
                if self.fingerprint is None:
                    raise OSError('Missing priority fingerprint')
                # link/rename changes ctime. Verify bytes from the published path before accepting that transition.
                self._bind_output(target, expected_identity=self.fingerprint[:2])
                self.publication_verified = True
            else:
                self.rollback.callback(_restore, target, identity, backup)
            _sync_dir(parent)

    def commit(self):
        """SQL is durable. Only now retire old names, backups and move sources."""
        self.rollback.pop_all()
        if self.priority_source is not None:
            self.verify_published()
        # SQL succeeded; never roll files back beneath it. If another writer intervened,
        # keep the entire batch of originals and sources for manual reconciliation.
        for target, identity in self.published.items():
            try:
                unchanged = _identity(target) == identity and os.path.isfile(target)
            except OSError:
                unchanged = False
            if not unchanged:
                raise EpisodePostProcessingFailedException('Published file changed; retained recovery files: ' + target)
        for path, identity in self.old.items():
            if path not in self.staged:
                _retire(path, identity)
            else:
                backup = os.path.join(os.path.dirname(self.staged[path]), os.path.basename(path) + '.bak')
                try:
                    if self.priority_source is not None and _identity(backup) != self.backup_identity:
                        raise OSError('Changed episode backup')
                    os.unlink(backup)
                except OSError:
                    log.warning('Retained old episode backup %s', backup, exc_info=True)
        for source, (identity, link_to) in self.retire.items():
            _retire(source, identity, link_to)
