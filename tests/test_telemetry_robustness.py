"""Robustness regression tests for the telemetry logger (PR #28 review findings)."""
import datetime
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from wsl_t3 import config, telemetry
from wsl_t3.store import Store

SRC = Path(__file__).resolve().parents[1]


def _iso(ts: float) -> str:
    return datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _user(ts, text, cwd=None):
    rec = {"type": "user", "timestamp": _iso(ts), "message": {"role": "user", "content": text}}
    if cwd:
        rec["cwd"] = cwd
    return json.dumps(rec)


def _tool_use(ts, tid, name, inp):
    return json.dumps({"type": "assistant", "timestamp": _iso(ts), "message": {
        "role": "assistant", "model": "m", "content": [{"type": "tool_use", "id": tid, "name": name, "input": inp}]}})


def _tool_result(ts, tid, content, is_error=False):
    return json.dumps({"type": "user", "timestamp": _iso(ts), "message": {
        "role": "user", "content": [{"type": "tool_result", "tool_use_id": tid, "content": content, "is_error": is_error}]}})


@pytest.fixture
def env(tmp_path, monkeypatch):
    d = tmp_path / "claude" / "proj"
    d.mkdir(parents=True)
    monkeypatch.setenv("WSL_T3_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("WSL_T3_STAGED_DIR", str(tmp_path / "staged"))
    monkeypatch.setenv("WSL_T3_TELEMETRY_CLAUDE_GLOB", str(tmp_path / "claude" / "**" / "*.jsonl"))
    monkeypatch.setenv("WSL_T3_TELEMETRY_CODEX_GLOB", str(tmp_path / "codex" / "**" / "*.jsonl"))
    monkeypatch.setenv("WSL_T3_TELEMETRY_EXCLUDE_GLOBS", "")
    cfg = config.load()
    return cfg, d, Store(cfg)


def _now():
    return time.time() - 7200  # old enough to count as idle


# 1 / 2: malformed records never stall the cursor; codex argv commands
def test_malformed_records_are_skipped_and_cursor_advances(env):
    cfg, d, st = env
    now = _now()
    f = d / "bad.jsonl"
    f.write_text("\n".join([
        json.dumps({"type": "user", "message": "hi", "timestamp": _iso(now)}),
        json.dumps({"type": "user", "timestamp": _iso(now + 1), "message": {"content": [{"type": "text", "text": ["a", {"text": "b"}]}]}}),
        json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": ["x"]}, {"type": "tool_use", "name": ["Bash"], "input": {"command": {"x": 1}}}]}}),
        json.dumps([1, 2, 3]),
        _user(now + 2, "No, that's wrong"),
    ]) + "\n")
    r = telemetry.sync(cfg)
    assert r["files_failed"] == 0
    assert st.cursor(str(f))["byte_offset"] == f.stat().st_size
    assert [s["trigger_type"] for s in st.signals()] == ["user_correction"]


def test_per_record_exception_is_counted_not_fatal(env, monkeypatch):
    cfg, d, st = env
    now = _now()
    f = d / "boom.jsonl"
    f.write_text(_user(now, "one") + "\n" + _user(now + 1, "No, stop") + "\n")
    real = telemetry._process_event

    def flaky(st_, cfg_, ctx, ts_state, ev):
        if ev.get("text") == "one":
            raise RuntimeError("boom")
        return real(st_, cfg_, ctx, ts_state, ev)

    monkeypatch.setattr(telemetry, "_process_event", flaky)
    r = telemetry.sync(cfg)
    assert r["records_skipped"] == 1
    assert st.cursor(str(f))["byte_offset"] == f.stat().st_size
    assert len(st.signals()) == 1


def test_codex_list_command_normalized():
    rec = {"type": "response_item", "payload": {"type": "function_call", "name": "shell", "call_id": "c1",
                                                  "arguments": json.dumps({"command": ["bash", "-lc", "git reset --hard HEAD"]})}}
    ev = telemetry.parse_codex_line(rec)[0]
    assert ev["input"]["command"] == "git reset --hard HEAD"
    assert telemetry._is_git_revert(ev["input"]["command"])


# 3 / 4 / 5: redaction and tags
def test_tags_do_not_leak_secrets():
    assert telemetry._cmd_tag("export GITHUB_TOKEN=ghp_" + "a" * 30) == "cmd:export"
    assert telemetry._cmd_tag("FOO=bar uv run pytest") == "cmd:uv_run"
    assert telemetry._cmd_tag("cd /x && git status -s") == "cmd:git_status"
    sig = telemetry._err_sig("Exit code 1\nerror: bad token ghp_" + "b" * 30)
    assert "ghp" not in sig and "bbbb" not in sig


def test_redaction_gaps_and_false_positive():
    r = telemetry.redact_secrets
    assert "hunter2" not in r('{"api_key": "hunter2"}')
    assert "hunter2" not in r("password: hunter2")
    assert "hunter2" not in r("curl --token hunter2 x")
    assert "hunter2" not in r("tool --password=hunter2")
    assert "hunter2" not in r("tool --api-key hunter2")
    assert "MIIEvQIBADANBg" not in r("x -----BEGIN PRIVATE KEY-----\nMIIEvQIBADANBg")
    assert "task-management-system-notes" in r("see task-management-system-notes")
    assert "sk-" not in r("key sk-" + "a" * 24)


def test_redaction_false_positives():
    """Flags whose name merely CONTAINS a secret word, and prose after a bare key header, must survive."""
    r = telemetry.redact_secrets
    # (a) --max-tokens 3000 is a plain numeric flag value, not a secret
    assert "--max-tokens 3000" in r("run wsl-t3 ingest URL --max-tokens 3000")
    assert "--max-tokens=3000" in r("run wsl-t3 ingest URL --max-tokens=3000")
    assert "--token-count 5" in r("tool --token-count 5")
    # genuine secret flags still redact
    assert "sk-abc123" not in r("tool --api-key sk-abc123def456")
    assert "hunter2" not in r("curl --token hunter2 x")
    # (b) prose after a BEGIN header is not swallowed by the key-body pattern
    out = r("-----BEGIN RSA PRIVATE KEY-----\nAnd here is my plain explanation of the bug")
    assert "And here is my plain explanation of the bug" in out
    assert "[REDACTED_KEY]" in out  # the bare header itself is still redacted
    # a genuine truncated key paste (base64 body lines) still redacts entirely
    body = "MIIEvQIBADANBg+" + "A" * 40 + "\n" + "B" * 64
    out2 = r("x -----BEGIN RSA PRIVATE KEY-----\n" + body)
    assert "MIIEvQIBADANBg" not in out2 and "B" * 64 not in out2
    # full key blocks with END still redact
    assert "SECRETKEYMATERIAL" not in r(
        "-----BEGIN RSA PRIVATE KEY-----\n" + "C" * 64 + "\nSECRETKEYMATERIAL\n-----END RSA PRIVATE KEY-----"
    )


def test_outcome_redacted_before_truncation(env):
    cfg, d, st = env
    now = _now()
    secret = "ghp_" + "Z" * 36
    pad = "x" * 140
    f = d / "trunc.jsonl"
    f.write_text("\n".join([
        _user(now, "run it", cwd="/tmp/p"),
        _tool_use(now + 1, "t1", "Bash", {"command": "pytest"}),
        # the secret straddles the 160-char outcome cut
        _tool_result(now + 2, "t1", "The user doesn't want to proceed " + pad[:100] + secret, is_error=True),
    ]) + "\n")
    telemetry.sync(cfg)
    sigs = st.signals()
    assert sigs and all("ZZZZ" not in s["window_text"] for s in sigs)
    assert "ZZZZ" not in json.dumps(st.cursor(str(f))["tail_state"])


# 6: idle gate for the session_eof flush
def test_pending_win_flushed_only_when_idle(env):
    cfg, d, st = env
    f = d / "win.jsonl"
    fresh = time.time() - 30
    f.write_text("\n".join([
        _user(fresh, "Fix it", cwd="/tmp/p"),
        _tool_use(fresh + 1, "t1", "Edit", {"file_path": "a.py"}),
        _user(fresh + 2, "perfect, looks good"),
    ]) + "\n")
    assert telemetry.sync(cfg)["signals_added"] == 0  # mid-session: still pending
    assert st.cursor(str(f))["tail_state"].get("pending_win")
    # session goes quiet: same file, no changes, flushed on a later run
    cfg["telemetry"]["session_idle_seconds"] = 0
    assert telemetry.sync(cfg)["signals_added"] == 1
    assert st.signals()[0]["polarity"] == "WIN"


# 7: tool_error_loop requires consecutive identical failures
def test_error_loop_resets_on_success_and_keys_on_error_line(env):
    cfg, d, st = env
    now = _now()
    lines = [_user(now, "go", cwd="/tmp/p")]
    i = 0
    for ok in (False, False, True, False, False, True, False, False):  # never 3 in a row
        i += 1
        lines += [_tool_use(now + i * 2, f"b{i}", "Bash", {"command": "make"}),
                  _tool_result(now + i * 2 + 1, f"b{i}", "ok" if ok else "Exit code 1\nerror: boom", is_error=not ok)]
    (d / "loop.jsonl").write_text("\n".join(lines) + "\n")
    telemetry.sync(cfg)
    assert not [s for s in st.signals() if s["trigger_type"] == "tool_error_loop"]

    lines2 = [_user(now, "go", cwd="/tmp/p")]
    msgs = ["Exit code 1\nerror: A", "Exit code 1\nerror: B", "Exit code 1\nerror: A", "Exit code 1\nerror: A", "Exit code 1\nerror: A"]
    for i, m in enumerate(msgs):
        lines2 += [_tool_use(now + i * 2 + 1, f"c{i}", "Bash", {"command": "make"}), _tool_result(now + i * 2 + 2, f"c{i}", m, is_error=True)]
    (d / "loop2.jsonl").write_text("\n".join(lines2) + "\n")
    telemetry.sync(cfg)
    loops = [s for s in st.signals() if s["trigger_type"] == "tool_error_loop"]
    assert len(loops) == 1 and "err:error_a" in loops[0]["struct_tags"]


# 8: project naming
def test_project_from_cwd_and_mangled_dirs(env, tmp_path):
    assert telemetry._project_from_cwd("C:\\Users\\me\\my-app") == "my-app"
    assert telemetry._project_from_cwd("\\\\wsl$\\Ubuntu\\home\\me\\proj") == "proj"
    assert telemetry._project_from_cwd("/home/me/wsl_t3/") == "wsl_t3"
    home = str(Path.home()).replace("/", "-")
    base = tmp_path / "claude"
    p = base / f"{home}-dev-wsl-t3" / "s.jsonl"
    p.parent.mkdir(parents=True)
    p.write_text(_user(_now(), "x") + "\n")
    assert telemetry._guess_project(p, base, "claude") == "dev-wsl-t3"  # not split to 't3'


def test_project_fixed_by_first_cwd_and_exclude_exact(env):
    cfg, d, st = env
    now = _now()
    f = d / "cwd.jsonl"
    f.write_text("\n".join([_user(now, "a", cwd="/tmp/first-proj"), _user(now + 1, "b", cwd="/tmp/other")]) + "\n")
    telemetry.sync(cfg)
    assert st.cursor(str(f))["project"] == "first-proj"
    cfg["manifest"] = {"project_exclude": ["proj"]}
    assert not telemetry._excluded(Path("/x/-home-me-my-proj/s.jsonl"), Path("/x"), "claude", cfg)
    cfg["manifest"] = {"project_exclude": ["first-proj"]}
    assert telemetry._excluded(f, d.parent, "claude", cfg)


# 9: tail_state cap
def test_tail_state_under_cap():
    big = {
        "last_asst": "a" * 500, "last_cmd": "c" * 500, "last_outcome": "o" * 500, "last_human": "h" * 500,
        "last_tool": "t" * 100, "last_edited_files": ["/very/long/" + "f" * 200 + f"{i}.py" for i in range(9)],
        "pending_win": {"ts": 1.0, "turn_idx": 3, "user_text": "u" * 400, "action_text": "x" * 400, "tags": ["tag:" + "z" * 80] * 9},
        "tool_map": {f"id{i}": {"tool": "Bash", "cmd": "c" * 80, "file": "f" * 80} for i in range(20)},
        "edit_thrash": {"p" * 150 + str(i): {"edits": 1, "fails": 1} for i in range(9)},
        "err_run": {"key": "abc", "n": 2}, "turn_idx": 5, "head": [4096, "a" * 16],
    }
    out = telemetry._compact_tail_state(big)
    assert len(json.dumps(out).encode()) <= 800
    assert out["head"] == [4096, "a" * 16] and out["turn_idx"] == 5


# 10: classifier precision
def test_correction_and_git_revert_precision():
    c = telemetry._USER_CORRECTION_RE
    assert not c.search(telemetry._WRONG_INQUIRY_RE.sub(" ", "what's wrong with the test?"))
    assert c.search("No, that's wrong")
    for cmd in ("git stash list", "git restore --staged a.py", 'git commit -m "git reset --hard"',
                "echo git revert", "git reset --soft HEAD~1", "git stash pop"):
        assert not telemetry._is_git_revert(cmd), cmd
    for cmd in ("git stash", "git stash push -m x", "git restore a.py", "git reset --hard HEAD~1",
                "git checkout -- a.py", "git revert abc", "cd x && git reset --hard", "bash -lc 'git restore a.py'"):
        assert telemetry._is_git_revert(cmd), cmd


# 11: slash skills
def test_slash_skill_only_at_message_start():
    m = telemetry._SLASH_SKILL_RE
    assert m.match("/wayfinder plan this")
    assert not m.match("look at /api and /mnt/c/foo")
    assert not m.match("see /api/users")


# 12: same-inode rewrite with different head is a new file
def test_same_inode_rewrite_with_different_head_resets(env):
    cfg, d, st = env
    now = _now()
    f = d / "rw.jsonl"
    old = "\n".join([_user(now, "Fix A", cwd="/tmp/p"), _user(now + 1, "ok"), _user(now + 2, "ok2")]) + "\n"
    f.write_text(old)
    telemetry.sync(cfg)
    ino = f.stat().st_ino
    new = "\n".join([_user(now + 10, "Totally different", cwd="/tmp/p"), _user(now + 11, "No, stop"),
                     _user(now + 12, "x" * 60), _user(now + 13, "y" * 60)]) + "\n"
    assert len(new) > len(old)
    with open(f, "r+b") as fh:  # same inode, bigger, different head
        fh.write(new.encode())
    assert f.stat().st_ino == ino
    telemetry.sync(cfg)
    assert any(s["trigger_type"] == "user_correction" for s in st.signals())


# 13: complete-but-invalid last line is skipped, not retried forever
def test_invalid_complete_last_line_skipped(env):
    cfg, d, st = env
    now = _now()
    f = d / "inv.jsonl"
    f.write_text(_user(now, "hello", cwd="/tmp/p") + "\n{not json}\n")
    r = telemetry.sync(cfg)
    assert r["records_skipped"] == 1
    assert st.cursor(str(f))["byte_offset"] == f.stat().st_size
    with open(f, "a") as fh:
        fh.write(_user(now + 1, "No, stop") + "\n")
    assert telemetry.sync(cfg)["signals_added"] == 1


# 14: bounded reads and budget resume
def test_budget_stops_early_and_resumes(env, monkeypatch):
    cfg, d, st = env
    now = _now()
    f = d / "big.jsonl"
    lines = [_user(now, "start", cwd="/tmp/p")] + [_user(now + i, f"No, stop {i}") for i in range(1, 60)]
    f.write_text("\n".join(lines) + "\n")
    monkeypatch.setattr(telemetry, "_READ_CHUNK_BYTES", 256)
    cfg["telemetry"]["sync_budget_bytes"] = 1024
    r1 = telemetry.sync(cfg, quiet=True)
    assert r1["budget_exhausted"] and r1["bytes_read"] < f.stat().st_size
    cur = st.cursor(str(f))
    assert 0 < cur["byte_offset"] < f.stat().st_size
    cfg["telemetry"]["sync_budget_bytes"] = None
    cfg["telemetry"]["sync_budget_seconds"] = None
    r2 = telemetry.sync(cfg, quiet=True)
    assert r2["files_read"] == 1 and not r2["budget_exhausted"]
    assert st.cursor(str(f))["byte_offset"] == f.stat().st_size
    assert len(st.signals()) == 59  # every line processed exactly once across both runs


# 15: hook-path notices never run the heavy evaluator
def test_sync_notices_are_cheap(env, monkeypatch):
    cfg, d, st = env
    from wsl_t3 import audit

    def boom(*a, **k):
        raise AssertionError("heavy path called")

    monkeypatch.setattr(audit, "check_degraded_patches", boom)
    st.put_patch_eval({"slug": "p1", "applied_ts": 1.0, "effective_ts": 1.0, "verdict": "DEGRADED"})
    r = telemetry.sync(cfg)
    assert any("p1" in n and "DEGRADED" in n for n in r["notices"])


# 16: hook must not put the session cwd on sys.path
def test_hook_command_isolated():
    cmd = json.loads((SRC / "harness" / "hooks" / "telemetry-sync.json").read_text())["hooks"]["SessionEnd"][0]["hooks"][0]["command"]
    assert " -I " in cmd or " -P " in cmd
    assert "{root}" in cmd


def test_quiet_notice_goes_to_stderr(env, capsys):
    cfg, d, st = env
    st.put_patch_eval({"slug": "p1", "applied_ts": 1.0, "effective_ts": 1.0, "verdict": "DEGRADED"})
    telemetry.sync(cfg, quiet=True)
    out = capsys.readouterr()
    assert out.out == "" and "p1" in out.err


def test_health_summary_prorates_straddling_sessions(env):
    cfg, d, st = env
    st.put_cursor({"path": "/s", "host": "claude", "project": "p", "turn_count": 100, "tool_calls": 50,
                   "tool_errors": 10, "first_ts": 1000.0, "last_ts": 2000.0, "updated_ts": 2000.0})
    h = telemetry.health_summary(cfg, st, since_ts=1500.0)
    assert h["turns"] == 50 and h["tool_calls"] == 25 and h["tool_errors"] == 5
    assert telemetry.health_summary(cfg, st, since_ts=500.0)["turns"] == 100


# ReDoS regression: redact_secrets runs on every tool result, so a pathological input must never stall sync.
_REDOS_SNIPPET = r"""
import sys, time
from wsl_t3 import telemetry
cases = {
    "dash_run": "-" * 200 + "x",
    "dash_run_flag": "-" * 5000 + " token",
    "word_dash": "--" + "ab-" * 5000 + "!",
    "underscore_dash": "--" + "a_-" * 5000,
    "md_rule_in_prose": ("intro text\n" + "-" * 80 + "\nrow | row\n") * 2000,
    "begin_no_end": "-----BEGIN PRIVATE KEY-----\n" * 40000,
    "big_prose": "the quick brown fox token: jumps over " * 30000,
}
for name, s in cases.items():
    t0 = time.time(); telemetry.redact_secrets(s); d = time.time() - t0
    print(name, round(d, 3)); sys.stdout.flush()
    if d > 2.0:
        sys.exit("SLOW " + name)
"""


def test_redact_secrets_no_catastrophic_backtracking():
    """Dash runs, unmatched BEGIN headers and big prose redact in bounded time (was exponential/quadratic)."""
    proc = subprocess.run(
        [sys.executable, "-I", "-c", _REDOS_SNIPPET],
        capture_output=True, text=True, timeout=60,
        env={**os.environ, "PYTHONPATH": str(SRC / "src")},
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_redact_secrets_dash_runs_keep_real_flags():
    r = telemetry.redact_secrets
    assert "hunter2" not in r("curl ---- --api-key hunter2 --- x")
    assert "hunter2" not in r("tool --my-api-key=hunter2")
    assert "--max-tokens 3000" in r("x " + "-" * 40 + " --max-tokens 3000")


def test_user_correction_precision_guards():
    """Pasted specs, handoffs, quoted assistant text and first-person self-doubt are not user corrections."""
    ok = telemetry._correction_text
    rx = telemetry._USER_CORRECTION_RE
    hit = lambda t: bool(rx.search(telemetry._WRONG_INQUIRY_RE.sub(" ", telemetry._BENIGN_PHRASE_RE.sub(" ", ok(t)))))
    # genuine corrections still fire
    assert hit("No that cap doesn't make sense. Do not give a cap.")
    assert hit("That's wrong, revert that please")
    assert hit("don't touch the config file")
    # false positives seen in real telemetry
    assert not hit("Maybe I'm wrong but can you give them to me again")
    assert not hit("I don't use those plugins and so I don't want to be wasting tokens")
    assert not hit("Context handoff (full_thread_summary): plan only (do NOT edit product code yet)")
    assert not hit("Please implement:\n<pasted_content id=\"a\">\nthe E5 claim is wrong\n</pasted_content>")
    assert not hit("Please implement:\n<pasted_content id=\"a\">\nthe E5 claim is wrong")  # unclosed paste
    assert not hit("fix ids\n<assistant_citations>my earlier wrong claim</assistant_citations>")
    assert not hit("This is the spec. " + "wrong " * 400)  # long prompt, not a reaction


# ---- redaction: no bound may open a leak, and every pass is linear (regression tests for bd3b8c9) ----

def _pem(body_chars, eol="\n", indent="", kind="PRIVATE KEY", extra_head="", blank_in_body=False, short_last=False):
    lines = [indent + "A1b2C3d4" * 8 for _ in range(max(1, body_chars // 64))]
    if short_last:
        lines.append(indent + "xyz=")
    if blank_in_body:
        lines.insert(len(lines) // 2, "")
    head = f"-----BEGIN {kind}-----{eol}{extra_head}"
    return head + eol.join(lines) + f"{eol}-----END {kind}-----"


@pytest.mark.parametrize("body_chars", [640, 9_000, 13_444, 200_000])
@pytest.mark.parametrize("variant", [
    {}, {"eol": "\r\n"}, {"indent": "    "}, {"blank_in_body": True}, {"short_last": True},
    {"extra_head": "Proc-Type: 4,ENCRYPTED\nDEK-Info: AES-128-CBC,0123456789ABCDEF\n\n"},
    {"kind": "RSA PRIVATE KEY", "eol": "\r\n", "short_last": True},
])
def test_private_key_fully_redacted_at_any_size_and_format(body_chars, variant):
    out = telemetry.redact_secrets("before\n" + _pem(body_chars, **variant) + "\nafter")
    assert out == "before\n[REDACTED_KEY]\nafter", out[:200]


def test_private_key_stray_end_and_nested_begin():
    r = telemetry.redact_secrets
    assert "A1b2C3d4" not in r("-----END PRIVATE KEY-----\n" + _pem(30_000))
    assert r("x " + _pem(640) + " y " + _pem(640) + " z") == "x [REDACTED_KEY] y [REDACTED_KEY] z"
    # a BEGIN nested before the first END is swallowed with its block (same as the unbounded regex)
    assert r("-----BEGIN PRIVATE KEY-----\nAAAA\n" + _pem(640)) == "[REDACTED_KEY]"
    # END-less (truncated) key: header plus LF/CRLF/indented base64 lines still go
    for eol in ("\n", "\r\n"):
        t = "-----BEGIN PRIVATE KEY-----" + eol + ("  " + "A1b2C3d4" * 8 + eol) * 5 + "tail"
        assert r(t) == "[REDACTED_KEY]tail"


@pytest.mark.parametrize("n", [41, 60, 61, 100, 500])
def test_long_secret_names_still_redacted(n):
    r = telemetry.redact_secrets
    name = "a" * n
    assert "SECRETVAL1234" not in r(f"--{name}-token SECRETVAL1234")
    assert "SECRETVAL1234" not in r(f"--{name}_api-key=SECRETVAL1234")
    assert "SECRETVAL1234" not in r(f"--{name}-password 'SECRETVAL1234'")
    assert "SECRETVAL1234" not in r(f"{name}_TOKEN=SECRETVAL1234")
    assert "SECRETVAL1234" not in r(f'{{"{name}_secret": "SECRETVAL1234"}}')
    assert "SECRETVAL1234" not in r(f"{name}.access_key: SECRETVAL1234")


def test_flag_redaction_semantics_unchanged():
    r = telemetry.redact_secrets
    # secret word with a non-flag prefix or no `--` is a flag false-positive, not redacted
    for keep in ("--max-tokens 3000", "--token-count 5", "--tokenizer fast", "-token abc", "token abc", "--passwords list"):
        assert r(keep) == keep, keep
    # a non-flag occurrence must not swallow a real flag that follows it
    assert "SECRETVAL1234" not in r("token --token SECRETVAL1234")
    assert "SECRETVAL1234" not in r("x --api-key SECRETVAL1234 --token SECRETVAL1234")
    assert r("--token=abc --max-tokens 3") == "--token=[REDACTED] --max-tokens 3"


def test_redaction_tail_beyond_cap_is_dropped_not_kept(monkeypatch):
    monkeypatch.setattr(telemetry, "_REDACT_MAX_CHARS", 5000)
    out = telemetry.redact_secrets("token=SECRETVAL1234\n" + "x\n" * 5000 + "--api-key TAILSECRET99\n" + "y" * 100)
    assert "SECRETVAL1234" not in out and "TAILSECRET99" not in out
    assert out.endswith("[TRUNCATED]") and len(out) < 5100


_LINEAR_SNIPPET = r'''
import sys, time
from wsl_t3 import telemetry
N = 1_000_000
b = "-----BEGIN PRIVATE KEY-----\n"
cases = {
    "dash_word": "--" + "a-" * (N // 2), "dashes": "-" * N, "word_dash": "--" + "word-" * (N // 5),
    "sk_dash": "sk-" + "a-" * (N // 2), "key_then_dash": "a-" * (N // 2) + "token=",
    "begin_many_one_end": b * (N // 28) + "-----END PRIVATE KEY-----",
    "end_then_begin_many": "-----END PRIVATE KEY-----" + b * (N // 28),
    "begin_crlf_noend": ("-----BEGIN PRIVATE KEY-----\r\n" + "A" * 64 + "\r\n") * (N // 96),
    "token_eq": "token=a " * (N // 8), "quoted_token": '"token": "' * (N // 10),
    "flag_runs": "--token " * (N // 8), "nonflag_then_flags": "token " + "--token " * (N // 8),
    "spaces": "token" + " " * N, "nested_key": "KEY=" * (N // 4), "alpha": "a" * N,
}
bad = []
for k, v in cases.items():
    t0 = time.perf_counter(); telemetry.redact_secrets(v); d = time.perf_counter() - t0
    if d > 1.5: bad.append(f"redact_secrets {k}: {d:.2f}s")
small = {
    "pasted_openers": "<pasted_content>" * 100000, "pasted_noattr_end": "<pasted_content " * 60000,
    "wrapper_openers": "<system-reminder>" * 60000, "command_openers": "<command-name>" * 70000,
    "agents_openers": "# AGENTS.md instructions for x\n" * 30000,
}
for k, v in small.items():
    t0 = time.perf_counter()
    telemetry._correction_text(v)
    telemetry._strip_patterns(v, telemetry._CLAUDE_WRAPPER_RES)
    telemetry._strip_patterns(v, telemetry._CODEX_WRAPPER_RES)
    d = time.perf_counter() - t0
    if d > 1.5: bad.append(f"strip {k}: {d:.2f}s")
t0 = time.perf_counter(); telemetry._HUMAN_SHIP_INTENT_RE.search("great " + "open " * 100000 + "create " * 100000)
d = time.perf_counter() - t0
if d > 1.5: bad.append(f"ship_intent: {d:.2f}s")
print("\n".join(bad)); sys.exit(1 if bad else 0)
'''


def test_redaction_and_stripping_linear_on_1mb_adversarial_input():
    """Every regex pass on the tool-result / human-message path stays linear on adversarial 1MB inputs."""
    proc = subprocess.run(
        [sys.executable, "-I", "-c", _LINEAR_SNIPPET],
        capture_output=True, text=True, timeout=120,
        env={**os.environ, "PYTHONPATH": str(SRC / "src")},
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_block_strippers_match_lazy_regex_semantics():
    p = telemetry._PASTED_CONTENT_RE
    assert p.sub(" ", "a <pasted_content id='x'>one</pasted_content> b <pasted_content>two</pasted_content> c") == "a   b   c"
    assert p.sub(" ", "a <pasted_content>unclosed") == "a <pasted_content>unclosed"
    assert p.sub(" ", "<pasted_content>1</pasted_content> <pasted_content>unclosed") == "  <pasted_content>unclosed"
    assert telemetry._strip_patterns("hi <system-reminder>x</system-reminder> there <system-reminder>open", telemetry._CLAUDE_WRAPPER_RES) \
        == "hi  there <system-reminder>open"
    assert telemetry._HUMAN_SHIP_INTENT_RE.search("great, please open a PR now")
    assert telemetry._HUMAN_SHIP_INTENT_RE.search("lgtm commit it")
    assert not telemetry._HUMAN_SHIP_INTENT_RE.search("great, nothing else to do")
