"""Owned disk-backed scratch files with streaming budgets and lock-based stale cleanup."""
from contextlib import contextmanager
import fcntl
from itertools import islice
import os
from pathlib import Path
import signal
import tempfile
import threading
import time

from .resources import filesystem

DISK_FILESYSTEMS = {'ext2', 'ext3', 'ext4', 'xfs', 'btrfs', 'ntfs', 'ntfs3', '9p', 'drvfs', 'fuseblk', 'zfs'}
RESERVE = 64 * 1024 * 1024


def _check(root, budget):
    if budget <= 0:
        raise ValueError('temporary artifact budget must be positive')
    fs = filesystem(root)
    if fs not in DISK_FILESYSTEMS:
        raise RuntimeError(f'{root}: unverified disk filesystem {fs!r}; configure resources.temp_dir on disk')
    s = os.statvfs(root)
    if s.f_bavail * s.f_frsize < budget + RESERVE:
        raise OSError('insufficient disk space for artifact budget plus 64 MiB reserve')


def temp_root(cfg):
    value = (cfg.get('resources') or {}).get('temp_dir')
    root = Path(value).expanduser() if value else Path(cfg['paths']['state_dir']) / 'resource-tmp'
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    if root.is_symlink() or root.stat().st_uid != os.getuid() or root.stat().st_mode & 0o077:
        raise RuntimeError(f'{root}: scratch directory must be owned by you with mode 0700')
    return root


def cleanup(cfg, age=86400):
    """Inspect <=100 entries; only unlink old, unlocked, owned regular artifacts."""
    root = temp_root(cfg)
    removed = 0
    with os.scandir(root) as entries:
        for entry in islice(entries, 100):
            if not entry.name.startswith('artifact-') or not entry.is_file(follow_symlinks=False):
                continue
            try:
                fd = os.open(entry.path, os.O_RDONLY | os.O_NOFOLLOW)
            except FileNotFoundError:  # another bounded cleanup already removed it
                continue
            with os.fdopen(fd, 'rb') as f:
                st = os.fstat(f.fileno())
                if st.st_uid != os.getuid() or time.time() - st.st_mtime < age:
                    continue
                try:
                    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    continue
                try:
                    os.unlink(entry.path)
                    removed += 1
                except FileNotFoundError:
                    pass
    return removed


class Artifact:
    def __init__(self, file, budget, path):
        self.file, self.budget, self.size = file, budget, 0
        self.path = Path(path)

    def write(self, data):
        if self.size + len(data) > self.budget:
            raise ValueError('temporary artifact exceeds explicit size budget')
        _check(self.path.parent, len(data) or 1)
        self.file.write(data)
        self.file.flush()
        self.size += len(data)


@contextmanager
def artifact(cfg, budget):
    root = temp_root(cfg)
    _check(root, budget)
    cleanup(cfg)
    fd, name = tempfile.mkstemp(prefix='artifact-', dir=root)
    handlers = {}
    def interrupted(signum, frame):
        raise SystemExit(128 + signum)
    try:
        with os.fdopen(fd, 'wb') as raw:
            fcntl.flock(raw, fcntl.LOCK_EX)
            item = Artifact(raw, budget, name)
            if threading.current_thread() is threading.main_thread():
                for sig in (signal.SIGTERM, signal.SIGHUP):
                    handlers[sig] = signal.signal(sig, interrupted)
            yield item
    finally:
        try:
            Path(name).unlink(missing_ok=True)
        finally:
            for sig, handler in handlers.items():
                signal.signal(sig, handler)
