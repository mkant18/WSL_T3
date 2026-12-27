"""Offline tests for scripts/claude-rc: temp HOME, stubbed claude/systemctl, never the real service."""

import os
import shutil
import signal
import subprocess
import time
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "scripts" / "claude-rc"
CLI, RUN, INSTALL = SRC / "claude-rc", SRC / "claude-rc-run.sh", SRC / "install.sh"


def stub(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/usr/bin/env bash\n" + body)
    path.chmod(0o755)


@pytest.fixture
def env(tmp_path):
    home = tmp_path / "home"
    (home / "dev" / "plain").mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(home / "dev" / "repo")], check=True)
    stub(tmp_path / "bin" / "systemctl", f'echo "$*" >> "{tmp_path}/systemctl.log"\n')
    return {
        "HOME": str(home),
        "PATH": f"{tmp_path}/bin:/usr/bin:/bin",
        "TMUX_TMPDIR": str(tmp_path),
    }


def run(env, *argv, check=True):
    res = subprocess.run([str(a) for a in argv], env=env, capture_output=True, text=True, timeout=30)
    if check:
        assert res.returncode == 0, res.stdout + res.stderr
    return res


def cmd(env, name):
    return run(env, RUN, "--print-cmd", name).stdout.splitlines()


def conf(env, rel, text):
    path = Path(env["HOME"]) / ".config" / "claude-rc" / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


@pytest.mark.parametrize("script", [CLI, RUN, INSTALL])
def test_syntax_and_executable(script):
    subprocess.run(["bash", "-n", str(script)], check=True)
    assert os.access(script, os.X_OK)


def test_unit_sections():
    text = (SRC / "claude-rc@.service").read_text()
    for needed in ("[Unit]", "[Service]", "[Install]", "StartLimitBurst=5", "KillMode=mixed",
                   "ExecStart=%h/.local/libexec/claude-rc/claude-rc-run.sh %i", "WantedBy=default.target"):
        assert needed in text


def test_print_cmd_defaults(env):
    argv = cmd(env, "repo")
    assert argv[:2] == ["claude", "remote-control"]
    assert argv[argv.index("--spawn") + 1] == "worktree"
    assert argv[argv.index("--capacity") + 1] == "8"
    assert argv[argv.index("--name") + 1] == "wsl-repo"
    assert argv[argv.index("--remote-control-session-name-prefix") + 1] == "wsl-repo"
    assert "--no-chrome" in argv
    assert not {"--settings", "--permission-mode", "--no-create-session-in-dir"} & set(argv)
    plain = cmd(env, "plain")
    assert plain[plain.index("--spawn") + 1] == "same-dir"


def test_env_files_and_repos_conf(env, tmp_path):
    other = tmp_path / "other dir"
    other.mkdir()
    conf(env, "repos.conf", f"# comment\n\nalias={other}\n")
    conf(env, "env/default.env", "CLAUDE_RC_CAPACITY=3\nCLAUDE_RC_CHROME=1\n")
    conf(env, "env/alias.env", "CLAUDE_RC_CAPACITY=4\nCLAUDE_RC_CREATE_SESSION_IN_DIR=0\n"
                               "CLAUDE_RC_PERMISSION_MODE=plan\nCLAUDE_RC_SETTINGS_FILE=/x.json\n"
                               "CLAUDE_RC_EXTRA_ARGS='--verbose -d'\n")
    argv = cmd(env, "alias")
    assert argv[argv.index("--capacity") + 1] == "4"
    assert argv[argv.index("--permission-mode") + 1] == "plan"
    assert argv[argv.index("--settings") + 1] == "/x.json"
    assert {"--chrome", "--no-create-session-in-dir", "--verbose", "-d"} <= set(argv)
    assert run(env, RUN, "--print-dir", "alias").stdout.strip() == str(other)


def test_missing_dir_and_bad_name_fail(env):
    res = run(env, RUN, "--print-cmd", "nope", check=False)
    assert res.returncode != 0 and "does not exist" in res.stderr
    assert run(env, CLI, "enable", "../x", check=False).returncode != 0


def test_cli_help_enable_list(env, tmp_path):
    assert "doctor" in run(env, CLI, "help").stdout
    other = tmp_path / "custom"
    other.mkdir()
    res = run(env, CLI, "enable", "mine", "--path", other)
    assert "not trusted" in res.stderr
    run(env, CLI, "enable", "mine", "--path", other)
    repos = Path(env["HOME"]) / ".config/claude-rc/repos.conf"
    assert repos.read_text() == f"mine={other}\n"
    assert "enable --now claude-rc@mine.service" in (tmp_path / "systemctl.log").read_text()
    out = run(env, CLI, "list").stdout
    assert "mine" in out and str(other) in out
    assert run(env, CLI, "enable", "absent", check=False).returncode != 0


def test_install_idempotent_and_keeps_user_env(env):
    run(env, INSTALL)
    home = Path(env["HOME"])
    envfile = home / ".config/claude-rc/env/wsl_t3.env"
    assert envfile.is_file()
    assert "UV_PROJECT_ENVIRONMENT=" not in envfile.read_text()
    envfile.write_text("MINE=1\n")
    run(env, INSTALL)
    assert envfile.read_text() == "MINE=1\n"
    assert (home / ".local/bin/claude-rc").resolve() == CLI
    assert (home / ".local/libexec/claude-rc/claude-rc-run.sh").resolve() == RUN
    # A copy: `systemctl disable` deletes a symlinked unit file.
    unit = home / ".config/systemd/user/claude-rc@.service"
    assert unit.is_file() and not unit.is_symlink()
    assert "help" in run(env, home / ".local/bin/claude-rc", "help").stdout


@pytest.mark.skipif(not shutil.which("tmux"), reason="tmux not installed")
def test_tmux_exit_code_and_log(env, tmp_path):
    stub(tmp_path / "bin" / "claude", 'echo "UV=$UV_PROJECT_ENVIRONMENT"; exit 7\n')
    conf(env, "env/repo.env", "UV_PROJECT_ENVIRONMENT=/venv\n")
    for _ in range(2):  # second start must not collide with the first
        assert run(env, RUN, "repo", check=False).returncode == 7
    log = Path(env["HOME"]) / ".local/state/claude-rc/repo.log"
    for _ in range(50):
        if "UV=/venv" in log.read_text():
            break
        time.sleep(0.1)
    assert "UV=/venv" in log.read_text()


@pytest.mark.skipif(not shutil.which("tmux"), reason="tmux not installed")
def test_tmux_sigterm_is_clean_stop(env, tmp_path):
    marker = tmp_path / "got-int"
    stub(tmp_path / "bin" / "claude", f'trap \'touch "{marker}"; exit 0\' INT\necho up\nwhile :; do sleep 0.1; done\n')
    proc = subprocess.Popen([str(RUN), "repo"], env=env)
    log = Path(env["HOME"]) / ".local/state/claude-rc/repo.log"
    try:
        for _ in range(100):
            if log.exists() and "up" in log.read_text():
                break
            time.sleep(0.1)
        proc.send_signal(signal.SIGTERM)
        assert proc.wait(timeout=10) == 0
        assert marker.exists()
    finally:
        proc.kill()
        subprocess.run(["tmux", "-L", "claude-rc-repo", "kill-server"], env=env, capture_output=True)


@pytest.mark.skipif(not (shutil.which("tmux") and os.environ.get("XDG_RUNTIME_DIR")), reason="needs tmux + systemd user bus")
def test_tmux_pane_stays_in_unit_cgroup(env, tmp_path):
    out = tmp_path / "pane"
    stub(tmp_path / "bin" / "claude", f'{{ cat /proc/self/cgroup; echo "$XDG_RUNTIME_DIR"; }} > "{out}"\n')
    env["XDG_RUNTIME_DIR"] = os.environ["XDG_RUNTIME_DIR"]
    run(env, RUN, "repo")
    assert out.read_text() == Path("/proc/self/cgroup").read_text() + env["XDG_RUNTIME_DIR"] + "\n"
