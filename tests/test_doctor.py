"""Hermetic tests for the AI-stack doctor checks (HOME and PATH lookups are faked; nothing reads the real ~)."""
import json
import subprocess

import pytest

from wsl_t3 import config, doctor


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "home"
    h.mkdir()
    monkeypatch.setenv("HOME", str(h))
    return h


def _skill(home, name, root=".agents/skills"):
    d = home / root / name
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text(f"# {name}\n")


def _write(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj))


# ---- ponytail ----

def test_ponytail_ok_and_warn(home):
    ok, detail = doctor._ponytail_check()
    assert not ok and "ponytail" in detail and str(home) in detail
    _skill(home, "ponytail")
    ok, detail = doctor._ponytail_check()
    assert ok and detail.endswith("ponytail/SKILL.md")


def test_ponytail_dir_without_skill_md_is_warn(home):
    (home / ".agents/skills/ponytail").mkdir(parents=True)
    assert doctor._ponytail_check()[0] is False


# ---- mattpocock pack ----

def test_mattpocock_warn_when_absent(home):
    _skill(home, "unrelated-skill")
    ok, detail = doctor._mattpocock_check()
    assert not ok and "mattpocock/skills" in detail


def test_mattpocock_counts_across_roots_and_dedupes(home):
    _skill(home, "tdd")
    _skill(home, "grill-me")
    _skill(home, "grill-me", root=".claude/skills")  # same skill in two roots counts once
    _skill(home, "wayfinder", root=".claude/skills")
    _skill(home, "unrelated-skill")
    (home / ".agents/skills/zoom-out").mkdir()  # no SKILL.md -> not counted
    ok, detail = doctor._mattpocock_check()
    assert ok and detail.startswith("3 installed") and "tdd" in detail


def test_mattpocock_plugin_cache(home):
    d = home / ".claude/plugins/marketplaces/mattpocock-skills/skills/diagnosing-bugs"
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text("x")
    ok, detail = doctor._mattpocock_check()
    assert ok and detail.startswith("1 installed") and "diagnosing-bugs" in detail


# ---- ast-grep ----

def _fake_run(out, rc=0):
    def run(cmd, **kw):
        assert kw.get("stdin") == subprocess.DEVNULL and kw.get("timeout")
        return subprocess.CompletedProcess(cmd, rc, stdout=out, stderr="")
    return run


def test_ast_grep_ok_via_ast_grep_binary(monkeypatch):
    monkeypatch.setattr(doctor, "_which", lambda n: "/opt/bin/ast-grep" if n == "ast-grep" else None)
    monkeypatch.setattr(doctor.subprocess, "run", _fake_run("ast-grep 0.38.0\n"))
    ok, detail = doctor._ast_grep_check()
    assert ok and "/opt/bin/ast-grep" in detail and "0.38.0" in detail


def test_ast_grep_ok_via_sg_alias(monkeypatch):
    monkeypatch.setattr(doctor, "_which", lambda n: "/opt/bin/sg" if n == "sg" else None)
    monkeypatch.setattr(doctor.subprocess, "run", _fake_run("ast-grep 0.38.0"))
    ok, detail = doctor._ast_grep_check()
    assert ok and "/opt/bin/sg" in detail


def test_ast_grep_rejects_util_linux_sg(monkeypatch):
    monkeypatch.setattr(doctor, "_which", lambda n: "/usr/bin/sg" if n == "sg" else None)
    monkeypatch.setattr(doctor.subprocess, "run", _fake_run("sg: invalid option -- '-'", rc=1))
    ok, detail = doctor._ast_grep_check()
    assert not ok and "ast-grep" in detail and "util-linux" in detail


def test_ast_grep_warn_when_missing_and_exec_failure(monkeypatch):
    monkeypatch.setattr(doctor, "_which", lambda n: None)
    assert doctor._ast_grep_check()[0] is False
    monkeypatch.setattr(doctor, "_which", lambda n: "/opt/bin/ast-grep")

    def boom(*a, **k):
        raise OSError("exec format error")
    monkeypatch.setattr(doctor.subprocess, "run", boom)
    assert doctor._ast_grep_check()[0] is False


# ---- context7 ----

def test_context7_warn_when_unconfigured(home):
    _write(home / ".claude/settings.json", {"mcpServers": {"other": {"command": "x"}}})
    _write(home / ".claude.json", {"mcpServers": {"web": {"command": "y"}}})
    ok, detail = doctor._context7_check()
    assert not ok and "context7" in detail


def test_context7_warn_when_no_files_or_corrupt(home):
    assert doctor._context7_check()[0] is False
    (home / ".claude.json").write_text("{not json")
    assert doctor._context7_check()[0] is False


@pytest.mark.parametrize("rel,obj,label", [
    (".claude/settings.json", {"mcpServers": {"context7": {"command": "npx"}}}, "settings.json"),
    (".claude.json", {"mcpServers": {"ctx": {"command": "npx", "args": ["-y", "@upstash/context7-mcp"]}}}, ".claude.json"),
    (".claude.json", {"projects": {"/p": {"mcpServers": {"context7": {}}}}}, ".claude.json"),
    (".gemini/config/mcp_config.json", {"mcpServers": {"context7": {"command": "npx"}}}, "mcp_config.json"),
    (".claude/settings.json", {"enabledPlugins": {"context7@marketplace": True}}, "settings.json"),
])
def test_context7_ok_each_source(home, rel, obj, label):
    _write(home / rel, obj)
    ok, detail = doctor._context7_check()
    assert ok and label in detail


# ---- guardrail hooks ----

def _hooks(*cmds):
    return {"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": c} for c in cmds]}]}}


def test_guardrails_ok(home):
    _write(home / ".claude/settings.json", _hooks("python3 ~/h/guard_destructive.py", "python3 ~/h/stop_verify.py"))
    ok, detail = doctor._guardrail_hooks_check()
    assert ok and "guard_destructive" in detail


def test_guardrails_warn_partial_and_none(home):
    assert doctor._guardrail_hooks_check()[0] is False  # no settings.json
    _write(home / ".claude/settings.json", _hooks("python3 ~/h/guard_destructive.py"))
    ok, detail = doctor._guardrail_hooks_check()
    assert not ok and "stop_verify" in detail and "guard_destructive" not in detail.split("->")[0] and "wsl-t3 sync" in detail
    _write(home / ".claude/settings.json", {"hooks": {}})
    ok, detail = doctor._guardrail_hooks_check()
    assert not ok and "guard_destructive" in detail and "stop_verify" in detail


# ---- wired into doctor.checks() ----

STACK = ["skill ponytail", "skills mattpocock", "cli ast-grep", "mcp context7", "hooks guardrails"]


def _checks(tmp_path, monkeypatch):
    monkeypatch.setenv("WSL_T3_STATE_DIR", str(tmp_path / "state"))
    return {n: (s, d) for n, s, d in doctor.checks(config.load(), offline=True)}


def test_checks_report_warn_for_all_stack_items_on_empty_home(home, tmp_path, monkeypatch):
    monkeypatch.setattr(doctor, "_which", lambda n: None)
    rows = _checks(tmp_path, monkeypatch)
    for n in STACK:
        assert rows[n][0] == "warn", (n, rows[n])


def test_checks_report_ok_for_all_stack_items_when_installed(home, tmp_path, monkeypatch):
    monkeypatch.setattr(doctor, "_which", lambda n: f"/opt/bin/{n}")
    _skill(home, "ponytail")
    _skill(home, "tdd")
    _write(home / ".claude/settings.json", {**_hooks("guard_destructive.py", "stop_verify.py"),
                                            "mcpServers": {"context7": {"command": "npx"}}})
    monkeypatch.setattr(doctor, "_ast_grep_check", lambda: (True, "/opt/bin/ast-grep (ast-grep 0.38.0)"))  # exec path covered above
    rows = _checks(tmp_path, monkeypatch)
    for n in STACK:
        assert rows[n][0] == "ok", (n, rows[n])


def test_stack_check_exception_does_not_crash_doctor(home, tmp_path, monkeypatch):
    def boom():
        raise RuntimeError("kaboom")
    monkeypatch.setattr(doctor, "_ponytail_check", boom)
    rows = _checks(tmp_path, monkeypatch)
    assert rows["skill ponytail"][0] == "warn" and "kaboom" in rows["skill ponytail"][1]


@pytest.mark.parametrize("cj", [
    {"projects": ["/p"]},
    {"projects": "oops"},
    {"projects": {"/p": ["mcpServers"]}},
    {"projects": {"/p": {"mcpServers": ["context7"]}}},
    {"mcpServers": ["context7"]},
    {"mcpServers": "context7"},
])
def test_context7_malformed_claude_json_is_not_configured(home, cj):
    _write(home / ".claude.json", cj)
    ok, detail = doctor._context7_check()
    assert ok is False and "not configured" in detail
