import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

import pytest

from wsl_t3 import cli, resources, safe_temp


def sample(pressure=False):
    return {'pressure': pressure, 'reasons': ['PSI'] if pressure else [], 'ts': time.time()}


def test_pressure_uses_stalls_not_free_ram_and_cache_is_bounded(cfg, tmp_path, monkeypatch):
    proc = tmp_path / 'proc'
    (proc / 'pressure').mkdir(parents=True)
    (proc / 'meminfo').write_text('MemTotal: 10000 kB\nMemAvailable: 9000 kB\nMemFree: 1 kB\nCached: 8000 kB\n')
    (proc / 'vmstat').write_text('pswpin 100\npswpout 100\n')
    psi = proc / 'pressure/memory'
    psi.write_text('some avg10=0 avg60=0 avg300=0 total=0\nfull avg10=0 avg60=0 avg300=0 total=0\n')
    real_observe = resources.observe
    monkeypatch.setattr(resources, 'observe', lambda: real_observe(proc))
    now = time.time()
    monkeypatch.setattr(resources.time, 'time', lambda: now)
    assert not resources.status(cfg)['pressure']
    psi.write_text('some avg10=10 avg60=6 avg300=0 total=100\n')
    assert not resources.status(cfg)['pressure']  # cached, no hot polling
    for _ in range(70):
        now += 16
        assert resources.status(cfg)['pressure']
    rows = json.loads((cfg['paths']['state_dir'] / 'resources/samples.json').read_text())
    assert len(rows) == 64
    assert rows[-1]['available_bytes'] == 9000 * 1024


def test_queue_defers_deduplicates_and_resumes_after_recovery(cfg, monkeypatch):
    clock = time.time()
    monkeypatch.setattr(resources.time, 'time', lambda: clock)
    monkeypatch.setattr(resources, 'status', lambda cfg: sample(True))
    calls = []
    execute = lambda argv: calls.append(argv) or 0
    argv = ['sleep', '--no-issues']
    assert resources.run_optional(cfg, argv, execute)['deferred']
    resources.run_optional(cfg, argv, execute)
    assert len(resources.pending(cfg)) == 1 and not calls
    monkeypatch.setattr(resources, 'status', lambda cfg: sample(False))
    assert resources.resume(cfg, execute)['deferred']
    clock += 61
    assert resources.resume(cfg, execute)['resumed'] == argv
    assert calls == [argv] and resources.pending(cfg) == []


def test_failure_backoff_force_and_single_worker(cfg, monkeypatch):
    monkeypatch.setattr(resources, 'status', lambda cfg: sample(False))
    argv = ['audit', '--prepare']
    with resources._locked(cfg, 'worker'):
        assert resources.run_optional(cfg, argv, lambda a: 0)['deferred']
    def fail(argv):
        raise RuntimeError('fixture failure')
    assert resources.resume(cfg, fail)['deferred']
    assert resources.pending(cfg)[0]['next_ts'] > time.time()
    assert resources.resume(cfg, lambda a: pytest.fail('retried before backoff')) == {'pending': 1}
    monkeypatch.setattr(resources, 'status', lambda cfg: sample(True))
    assert resources.resume(cfg, lambda a: 0, force=True)['resumed'] == argv


def test_cli_background_defers_foreground_is_usable(cfg, monkeypatch, capsys):
    monkeypatch.setattr(resources, 'status', lambda cfg: sample(True))
    from wsl_t3 import telemetry
    calls = []
    monkeypatch.setattr(telemetry, 'sync', lambda *a, **kw: calls.append(kw) or {})
    assert cli.main(['log', 'sync', '--quiet', '--background']) == 0
    assert not calls
    assert 'deferred' in capsys.readouterr().err
    assert cli.main(['log', 'sync', '--quiet']) == 0
    assert len(calls) == 1


def test_tmpfs_and_insufficient_space_rejected(cfg, monkeypatch):
    monkeypatch.setattr(safe_temp, 'filesystem', lambda p: 'tmpfs')
    with pytest.raises(RuntimeError, match='unverified'):
        with safe_temp.artifact(cfg, 10):
            pytest.fail('admitted tmpfs')
    monkeypatch.setattr(safe_temp, 'filesystem', lambda p: 'ext4')
    class Full:
        f_bavail, f_frsize = 0, 4096
    monkeypatch.setattr(safe_temp.os, 'statvfs', lambda p: Full())
    with pytest.raises(OSError, match='space'):
        with safe_temp.artifact(cfg, 10):
            pytest.fail('admitted full disk')


def test_artifact_budget_cleanup_active_and_user_files(cfg, monkeypatch):
    monkeypatch.setattr(safe_temp, 'filesystem', lambda p: 'ext4')
    root = safe_temp.temp_root(cfg)
    user = root / 'user.txt'
    user.write_text('preserve')
    stale = root / 'artifact-stale'
    stale.write_text('old')
    os.utime(stale, (0, 0))
    with safe_temp.artifact(cfg, 4) as item:
        assert not stale.exists()
        item.write(b'abcd')
        os.utime(item.path, (0, 0))
        assert safe_temp.cleanup(cfg) == 0  # old but locked by live job
        with pytest.raises(ValueError, match='budget'):
            item.write(b'e')
        path = item.path
    assert not path.exists() and user.read_text() == 'preserve'
    with pytest.raises(KeyboardInterrupt):
        with safe_temp.artifact(cfg, 4) as item:
            path = item.path
            raise KeyboardInterrupt
    assert not path.exists()


def test_artifact_handled_signal_and_forced_exit(cfg):
    # Tiny subprocess fixtures exercise real locks/signals without stressing memory.
    script = '''
import os, signal, sys
from wsl_t3 import config, safe_temp
safe_temp.filesystem = lambda p: 'ext4'  # tiny recorded filesystem fixture
with safe_temp.artifact(config.load(), 8) as item:
    item.write(b'tiny')
    print(item.path, flush=True)
    os.kill(os.getpid(), int(sys.argv[1]))
'''
    for sig in (signal.SIGTERM, signal.SIGKILL):
        r = subprocess.run([sys.executable, '-c', script, str(sig)], capture_output=True, text=True)
        assert r.returncode
        path = Path(r.stdout.strip())
        if sig == signal.SIGTERM:
            assert not path.exists()
        else:
            assert path.exists()
            os.utime(path, (0, 0))
            assert safe_temp.cleanup(cfg) == 1
            assert not path.exists()


def test_missing_counters_fail_open_with_visible_partial_status(cfg, tmp_path, monkeypatch):
    real = resources.observe
    monkeypatch.setattr(resources, 'observe', lambda: real(tmp_path))
    s = resources.status(cfg)
    assert s['availability'] == 'partial' and not s['pressure']


def test_repeated_failures_pause_until_explicit_force(cfg, monkeypatch):
    clock = time.time()
    monkeypatch.setattr(resources.time, 'time', lambda: clock)
    monkeypatch.setattr(resources, 'status', lambda cfg: sample(False))
    argv = ['log', 'cluster']
    resources.run_optional(cfg, argv, lambda a: 1)
    for _ in range(4):
        clock += 4000
        resources.resume(cfg, lambda a: 1)
    clock += 4000
    assert resources.pending(cfg)[0]['attempts'] == 5
    resources.resume(cfg, lambda a: pytest.fail('paused job ran'))
    assert '1 paused' in resources.notice(cfg)
    assert resources.resume(cfg, lambda a: 0, force=True)['resumed'] == argv


def test_queue_capacity_preserves_existing_work(cfg):
    for n in range(16):
        resources._enqueue(cfg, ['sleep', '--days', str(n)], 'fixture')
    with pytest.raises(RuntimeError, match='queue full'):
        resources._enqueue(cfg, ['audit'], 'fixture')
    assert len(resources.pending(cfg)) == 16


def test_maximum_escaped_queue_round_trips_without_losing_jobs(cfg):
    for n in range(16):
        # Repeated options are valid argparse input; all are retained for replay.
        argv = ['sleep'] + ['--skill', chr(0x4e00 + n) * 1000] * 4
        assert resources._valid_job(argv)
        resources._enqueue(cfg, argv, 'fixture')
    assert len(resources.pending(cfg)) == 16
    path = cfg['paths']['state_dir'] / 'resources/queue.json'
    assert path.stat().st_size > 262144
    original = path.read_bytes()
    with pytest.raises(RuntimeError, match='queue full'):
        resources._enqueue(cfg, ['audit'], 'fixture')
    assert path.read_bytes() == original


@pytest.mark.parametrize('text', ['{broken', ' ' * (512 * 1024 + 1)])
def test_unreadable_queue_is_reported_and_preserved(cfg, text):
    with resources._locked(cfg, 'queue') as root:
        path = root / 'queue.json'
        path.write_text(text)
    with pytest.raises(ValueError):
        resources._enqueue(cfg, ['audit'], 'fixture')
    assert path.read_text() == text


def test_cli_resume_keeps_stdout_as_one_json_result(cfg, monkeypatch, capsys):
    from wsl_t3 import telemetry
    monkeypatch.setattr(resources, 'status', lambda cfg: sample(False))
    monkeypatch.setattr(telemetry, 'sync', lambda *a, **kw: {'fixture': True})
    argv = ['log', 'sync', '--json']
    resources._enqueue(cfg, argv, 'fixture')
    assert cli.main(['resources', 'resume']) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out)['resumed'] == argv
    assert json.loads(captured.err) == {'fixture': True}


def test_kernel_reads_are_bounded_and_model_free(cfg, monkeypatch):
    monkeypatch.setattr(safe_temp, 'filesystem', lambda p: 'ext4')
    real_popen = subprocess.Popen
    def fake_popen(argv, **kw):
        assert argv[0] == 'journalctl'
        return real_popen([sys.executable, '-c', "print('page allocation failure: fixture')"], **kw)
    monkeypatch.setattr(subprocess, 'Popen', fake_popen)
    result = resources.kernel_warnings(cfg)
    assert result['available'] and result['warnings'] == ['page allocation failure: fixture']
    assert list(safe_temp.temp_root(cfg).iterdir()) == []


def test_mount_selection_resolves_symlinks_and_rejects_truncated_table(tmp_path, monkeypatch):
    (tmp_path / 'link').symlink_to('/dev/shm')
    mounts = '1 0 0:1 / / rw - ext4 /dev/sda rw\n2 1 0:2 / /dev/shm rw - tmpfs tmpfs rw\n'
    monkeypatch.setattr(resources, '_read', lambda *a: mounts)
    assert resources.filesystem(tmp_path / 'link/file') == 'tmpfs'
    assert resources.filesystem(tmp_path / 'disk') == 'ext4'
    monkeypatch.setattr(resources, '_read', lambda *a: 'x' * 262145)
    assert resources.filesystem(tmp_path) is None


def test_low_available_requires_stalls_or_measured_swap_activity(cfg, monkeypatch):
    now = time.time()
    current = {
        'ts': now, 'boot': 'fixture-boot', 'total_bytes': 1000, 'available_bytes': 10,
        'swap_pages': {'pswpin': 0, 'pswpout': 0},
        'psi': {'some': {'avg10': 0, 'avg60': 0}, 'full': {'avg60': 0}},
    }
    monkeypatch.setattr(resources.time, 'time', lambda: now)
    monkeypatch.setattr(resources, 'observe', lambda: dict(current, ts=now))
    assert not resources.status(cfg)['pressure']
    now += 16
    current['swap_pages'] = {'pswpin': 8192, 'pswpout': 0}
    s = resources.status(cfg)
    assert s['pressure'] and s['swap_pages_per_second'] == 512
    now += 16
    current['boot'] = 'new-boot'
    assert resources.status(cfg)['swap_pages_per_second'] is None


def test_killed_worker_keeps_job_and_releases_lock(cfg, monkeypatch):
    script = '''
import os, signal
from wsl_t3 import config, resources
resources.status = lambda cfg: {'pressure': False, 'reasons': []}
def interrupted(argv):
    os.kill(os.getpid(), signal.SIGKILL)
resources.run_optional(config.load(), ['log', 'cluster'], interrupted)
'''
    r = subprocess.run([sys.executable, '-c', script], capture_output=True, text=True)
    assert r.returncode == -signal.SIGKILL
    assert resources.pending(cfg)[0]['attempts'] == 1
    monkeypatch.setattr(resources, 'status', lambda cfg: sample(False))
    assert resources.resume(cfg, lambda a: 0, force=True)['resumed'] == ['log', 'cluster']


def test_kernel_output_budget_cleans_partial_file(cfg, monkeypatch):
    monkeypatch.setattr(safe_temp, 'filesystem', lambda p: 'ext4')
    real_popen = subprocess.Popen
    monkeypatch.setattr(subprocess, 'Popen', lambda argv, **kw: real_popen(
        [sys.executable, '-c', "import sys; sys.stdout.write('x' * (1024 * 1024 + 1))"], **kw))
    result = resources.kernel_warnings(cfg)
    assert not result['available'] and 'budget' in result['reason']
    assert list(safe_temp.temp_root(cfg).iterdir()) == []
