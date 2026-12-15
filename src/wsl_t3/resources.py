"""Bounded, model-free Linux observations and a cooperative optional-work queue."""
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import time


def _read(path, limit=65536):
    try:
        with open(path) as f:
            return f.read(limit)
    except OSError:
        return ""


def observe(proc=Path('/proc')):
    mem = {k: int(v) * 1024 for k, v in re.findall(r'^(\w+):\s+(\d+) kB', _read(proc / 'meminfo'), re.M)}
    vm = {k: int(v) for k, v in re.findall(r'^(pswpin|pswpout) (\d+)$', _read(proc / 'vmstat'), re.M)}
    psi = {}
    for line in _read(proc / 'pressure/memory').splitlines():
        parts = line.split()
        try:
            psi[parts[0]] = {k: float(v) for k, v in (p.split('=') for p in parts[1:])}
        except (ValueError, IndexError):
            continue
    tmp = []
    for path in ('/tmp', '/dev/shm'):
        try:
            s = os.statvfs(path)
            tmp.append({'path': path, 'filesystem': filesystem(Path(path)),
                        'used_bytes': (s.f_blocks - s.f_bfree) * s.f_frsize})
        except OSError:
            pass
    return {'ts': time.time(), 'boot': _read(proc / 'sys/kernel/random/boot_id', 80).strip(),
            'total_bytes': mem.get('MemTotal'), 'available_bytes': mem.get('MemAvailable'),
            'cache_bytes': mem.get('Cached'), 'shmem_bytes': mem.get('Shmem'),
            'swap_used_bytes': mem.get('SwapTotal', 0) - mem.get('SwapFree', 0),
            'swap_pages': vm, 'psi': psi, 'tmp': tmp}


def filesystem(path):
    """Use the longest containing mount, resolving symlinks before checking."""
    path = path.resolve()
    best = ('', None)
    mounts = _read('/proc/self/mountinfo', 262145)
    if len(mounts) > 262144:
        return None
    for line in mounts.splitlines():
        left, sep, right = line.partition(' - ')
        fields = left.split()
        if not sep or len(fields) < 5:
            continue
        mount = re.sub(r'\\([0-7]{3})', lambda m: chr(int(m[1], 8)), fields[4])
        if path.is_relative_to(mount) and len(mount) >= len(best[0]):
            best = (mount, right.split()[0])
    return best[1]


@contextmanager
def _locked(cfg, name, blocking=True):
    root = Path(cfg['paths']['state_dir']) / 'resources'
    root.mkdir(parents=True, exist_ok=True)
    with (root / (name + '.lock')).open('a') as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        except BlockingIOError:
            yield None
            return
        try:
            yield root
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def _load(path, default):
    try:
        with path.open() as f:
            # Six JSON characters per input character, plus job metadata, for
            # all 16 maximum-size jobs. Never mistake truncated state for empty.
            text = f.read(512 * 1024 + 1)
    except FileNotFoundError:
        return default
    if len(text) > 512 * 1024:
        raise ValueError(f'{path}: resource state exceeds 512 KiB read limit')
    return json.loads(text)


def _save(path, data):
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(data))
    tmp.replace(path)


def status(cfg):
    """Cache samples for 15s; retain only the latest 64. Never sleep or load a model."""
    with _locked(cfg, 'samples') as root:
        path = root / 'samples.json'
        samples = _load(path, [])
        if samples and 0 <= time.time() - samples[-1]['ts'] < 15:
            return samples[-1]
        s = observe()
        prev = samples[-1] if samples else {}
        elapsed = s['ts'] - prev.get('ts', s['ts'])
        rate = None
        if elapsed > 0 and s['boot'] and prev.get('boot') == s['boot'] and len(s['swap_pages']) == len(prev.get('swap_pages', {})) == 2:
            delta = sum(s['swap_pages'].values()) - sum(prev.get('swap_pages', {}).values())
            if delta >= 0:
                rate = delta / elapsed
        s['swap_pages_per_second'] = rate
        some = s['psi'].get('some', {})
        full = s['psi'].get('full', {})
        low = s['total_bytes'] and s['available_bytes'] is not None and s['available_bytes'] / s['total_bytes'] < .05
        reasons = []
        if some.get('avg60', 0) >= 5 or full.get('avg60', 0) >= 1:
            reasons.append('sustained memory stalls (PSI)')
        if low and (some.get('avg10', 0) >= 1 or (rate or 0) >= 256):
            reasons.append('low available memory with stalls or active swapping')
        s['pressure'] = bool(reasons)
        s['reasons'] = reasons
        s['availability'] = 'ok' if s['total_bytes'] and s['available_bytes'] is not None and some else 'partial'
        _save(path, (samples + [s])[-64:])
        return s


def _valid_job(argv):
    if not isinstance(argv, list) or not argv or len(argv) > 32:
        return False
    if not all(isinstance(a, str) and len(a) <= 1024 for a in argv) or sum(map(len, argv)) > 4096:
        return False
    return argv[0] in ('sleep', 'audit') or argv[:2] in (['log', 'sync'], ['log', 'cluster'])


def pending(cfg):
    with _locked(cfg, 'queue') as root:
        return _load(root / 'queue.json', [])


def _enqueue(cfg, argv, reason):
    with _locked(cfg, 'queue') as root:
        path = root / 'queue.json'
        jobs = _load(path, [])
        for job in jobs:
            if job['argv'] == argv:
                return job
        if len(jobs) >= 16:
            raise RuntimeError('optional-work queue full (16); run resources resume or run the command in foreground')
        job = {'argv': argv, 'queued_ts': time.time(), 'next_ts': time.time(), 'attempts': 0, 'reason': reason}
        jobs.append(job)
        _save(path, jobs)
        return job


def _update(cfg, argv, error=None, increment=True):
    with _locked(cfg, 'queue') as root:
        path = root / 'queue.json'
        jobs = _load(path, [])
        for job in jobs[:]:
            if job['argv'] == argv:
                if error:
                    job['attempts'] += int(increment)
                    job['reason'] = str(error)[:300]
                    job['next_ts'] = time.time() + min(3600, 60 * 2 ** min(job['attempts'], 6))
                else:
                    jobs.remove(job)
        _save(path, jobs)


def run_optional(cfg, argv, execute, force=False):
    """Single cooperative worker; retain jobs until successful, including after SIGKILL."""
    if not _valid_job(argv):
        raise ValueError('unsupported optional command')
    _enqueue(cfg, argv, 'awaiting admission')
    return resume(cfg, execute, force=force, only=argv)


def resume(cfg, execute, force=False, only=None):
    with _locked(cfg, 'worker', blocking=False) as worker:
        if worker is None:
            return {'deferred': True, 'reason': 'optional worker already active'}
        sample = status(cfg)
        with _locked(cfg, 'queue') as root:
            recovery = root / 'recovery.json'
            last = _load(recovery, {}).get('pressure_ts', 0)
            if sample['pressure']:
                last = time.time()
                _save(recovery, {'pressure_ts': last})
        reason = '; '.join(sample['reasons']) if sample['pressure'] else 'recovery backoff (60s)'
        if not force and (sample['pressure'] or time.time() - last < 60):
            with _locked(cfg, 'queue') as root:
                jobs = _load(root / 'queue.json', [])
                for job in jobs:
                    if only is None or job['argv'] == only:
                        job['reason'] = reason
                _save(root / 'queue.json', jobs)
            return {'deferred': True, 'reason': reason, 'pending': len(pending(cfg))}
        jobs = pending(cfg)
        for job in jobs:
            argv = job['argv']
            if (only is not None and argv != only) or (not force and (job['next_ts'] > time.time() or job['attempts'] >= 5)):
                continue
            if not _valid_job(argv):
                return {'deferred': True, 'reason': 'invalid queued command; inspect queue.json'}
            # Persist retry time before starting: a killed worker cannot create a retry storm.
            _update(cfg, argv, 'interrupted or failed optional run')
            try:
                rc = execute(argv)
                if rc:
                    raise RuntimeError(f'command returned {rc}')
            except (Exception, SystemExit) as e:
                _update(cfg, argv, str(e) or type(e).__name__, increment=False)
                return {'deferred': True, 'reason': str(e)[:300], 'argv': argv}
            _update(cfg, argv)
            return {'resumed': argv, 'pending': len(pending(cfg))}
        return {'pending': len(jobs)}


def notice(cfg):
    jobs = pending(cfg)
    if jobs:
        paused = sum(j['attempts'] >= 5 for j in jobs)
        return f"wsl-t3: {len(jobs)} optional job(s) pending ({paused} paused after repeated interruptions/failures); wsl-t3 resources resume [--force]"
    return ''


def kernel_warnings(cfg):
    """Explicit diagnostic only; bounded journal selection, disk output, timeout, no privilege escalation."""
    import subprocess
    from .safe_temp import artifact
    try:
        with artifact(cfg, 1024 * 1024) as item:
            import selectors
            with subprocess.Popen(['journalctl', '-k', '--since=-10min', '-n', '40', '--no-pager'],
                                  stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as process:
                try:
                    with selectors.DefaultSelector() as selector:
                        selector.register(process.stdout, selectors.EVENT_READ)
                        deadline = time.monotonic() + 2
                        while True:
                            remaining = deadline - time.monotonic()
                            if remaining <= 0 or not selector.select(remaining):
                                raise subprocess.TimeoutExpired('journalctl', 2)
                            chunk = os.read(process.stdout.fileno(), 8192)
                            if not chunk:
                                break
                            item.write(chunk)
                    rc = process.wait(timeout=max(.01, deadline - time.monotonic()))
                finally:
                    if process.poll() is None:
                        process.kill()
                        process.wait()
            if rc:
                return {'available': False, 'reason': 'kernel journal unavailable'}
            text = _read(item.path)
        lines = [s[:400] for s in text.splitlines() if re.search(r'allocation failure|out of memory|oom-kill|killed process', s, re.I)]
        return {'available': True, 'window': '10min / last 40 entries', 'warnings': lines[-10:], 'truncated': item.size > 65536}
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as e:
        return {'available': False, 'reason': str(e)[:200]}
