"""Phase 2 telemetry, clustering, audit, and closed-loop evaluation tests."""
import datetime
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from wsl_t3 import apply, audit, cluster, config, notion, stage, telemetry, tokens
from wsl_t3.store import Store

SRC = Path(__file__).resolve().parents[1]
FIXTURES_TELEMETRY = SRC / "fixtures" / "telemetry"


def _iso(ts: float) -> str:
    return datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _rewrite_jsonl_timestamps(root: Path, base_ts: float) -> None:
    """Rewrite all JSONL record timestamps sequentially relative to base_ts."""
    offset = 0
    for p in sorted(root.rglob("*.jsonl")):
        lines = []
        for raw in p.read_text().splitlines():
            if not raw.strip():
                continue
            rec = json.loads(raw)
            rec["timestamp"] = _iso(base_ts + offset)
            offset += 1
            lines.append(json.dumps(rec))
        p.write_text("\n".join(lines) + "\n")


@pytest.fixture
def tcfg(tmp_path, monkeypatch):
    """Isolated telemetry config with freshly timestamped fixtures."""
    fx = tmp_path / "telemetry_fx"
    shutil.copytree(FIXTURES_TELEMETRY, fx)
    _rewrite_jsonl_timestamps(fx, time.time() - 3600)

    monkeypatch.setenv("WSL_T3_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("WSL_T3_STAGED_DIR", str(tmp_path / "staged"))
    monkeypatch.setenv("WSL_T3_TELEMETRY_CLAUDE_GLOB", str(fx / "claude" / "**" / "*.jsonl"))
    monkeypatch.setenv("WSL_T3_TELEMETRY_CODEX_GLOB", str(fx / "codex" / "**" / "*.jsonl"))
    monkeypatch.setenv("WSL_T3_TELEMETRY_EXCLUDE_GLOBS", "")
    return config.load()


def _claude_user(ts: float, text: str, *, cwd: str | None = None, is_meta: bool = False) -> str:
    rec = {"type": "user", "timestamp": _iso(ts), "message": {"role": "user", "content": text}}
    if cwd:
        rec["cwd"] = cwd
    if is_meta:
        rec["isMeta"] = True
    return json.dumps(rec)


def _claude_tool_use(ts: float, tool_id: str, name: str, inp: dict) -> str:
    return json.dumps({
        "type": "assistant",
        "timestamp": _iso(ts),
        "message": {
            "role": "assistant",
            "model": "claude-sonnet-4-5",
            "content": [{"type": "tool_use", "id": tool_id, "name": name, "input": inp}],
        },
    })


def _claude_tool_result(ts: float, tool_id: str, content: str, *, is_error: bool = False) -> str:
    return json.dumps({
        "type": "user",
        "timestamp": _iso(ts),
        "message": {
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": tool_id, "is_error": is_error, "content": content}],
        },
    })


def test_token_gates_phase2():
    assert tokens.count((SRC / "skills/wsl-t3-audit/SKILL.md").read_text()) <= 400
    assert tokens.count((SRC / "harness/instructions/wsl_t3_self.md").read_text()) <= 150


def test_incremental_sync_zero_cost_and_fast(tcfg):
    first = telemetry.sync(tcfg)
    assert first["llm_tokens"] == 0
    assert first["files_seen"] == 7
    assert first["files_read"] == 7
    assert first["signals_added"] == 7

    st = Store(tcfg)
    for sig in st.signals():
        wt = sig["window_text"] or ""
        tags = sig["struct_tags"] or ""
        assert "FAKEKEY" not in wt and "FAKEKEY" not in tags
        assert "ghp_" not in wt and "ghp_" not in tags

    second = telemetry.sync(tcfg)
    assert second["llm_tokens"] == 0
    assert second["bytes_read"] == 0
    assert second["files_read"] == 0
    assert second["files_skipped"] == 7


def test_noop_sync_with_project_exclude_opens_no_session_files(tcfg, monkeypatch):
    """Fast-skip invariant: with manifest.project_exclude configured, a no-op sync must not open any
    unchanged session file (bytes_read stays 0 either way, so count opens directly)."""
    import builtins

    telemetry.sync(tcfg)
    tcfg.setdefault("manifest", {})["project_exclude"] = ["no-such-project"]
    opens = []
    real_open = builtins.open

    def counting_open(file, *a, **k):
        opens.append(str(file))
        return real_open(file, *a, **k)

    monkeypatch.setattr(builtins, "open", counting_open)
    res = telemetry.sync(tcfg)
    assert res["files_read"] == 0 and res["files_skipped"] == 7
    assert not [f for f in opens if f.endswith(".jsonl")], f"unchanged session files opened: {opens}"

    # exclusion still works when the project matches: files are skipped without ever being opened
    st = Store(tcfg)
    projects = sorted({c["project"] for c in st.cursors() if c.get("project")})
    assert projects, "cursors must record a project for the cursor-based exclusion check"
    tcfg["manifest"]["project_exclude"] = projects
    opens.clear()
    res = telemetry.sync(tcfg)
    assert res["files_seen"] == 0 and res["files_skipped"] == 0
    assert not [f for f in opens if f.endswith(".jsonl")], f"excluded session files opened: {opens}"


def test_signal_precision_recall_and_distractors(tcfg):
    telemetry.sync(tcfg)
    st = Store(tcfg)
    labels = json.loads((FIXTURES_TELEMETRY / "labels.json").read_text())
    expected = {
        (x["session"], x["turn_idx"], x["polarity"], x["trigger_type"])
        for x in labels["signals"]
    }
    actual = {
        (Path(s["session_path"]).name, s["turn_idx"], s["polarity"], s["trigger_type"])
        for s in st.signals()
    }
    tp = len(expected & actual)
    precision = tp / len(actual) if actual else 0.0
    recall = tp / len(expected) if expected else 0.0
    assert precision >= 0.90, f"precision={precision}, extra={actual - expected}"
    assert recall >= 0.90, f"recall={recall}, missing={expected - actual}"
    assert len(actual) == labels["expected_counts"]["total"]

    summary = telemetry.health_summary(tcfg, st, days=7)
    roi_skills = {r["skill"]: r for r in summary["skill_roi"]}
    assert "delusional-amplifier" in roi_skills
    assert roi_skills["delusional-amplifier"]["sessions"] == 1


def test_partial_eof_rotation_tool_loop_edit_thrash_interrupt(tmp_path, monkeypatch):
    claude_dir = tmp_path / "claude" / "proj_edge"
    claude_dir.mkdir(parents=True)
    monkeypatch.setenv("WSL_T3_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("WSL_T3_STAGED_DIR", str(tmp_path / "staged"))
    monkeypatch.setenv("WSL_T3_TELEMETRY_CLAUDE_GLOB", str(tmp_path / "claude" / "**" / "*.jsonl"))
    monkeypatch.setenv("WSL_T3_TELEMETRY_CODEX_GLOB", str(tmp_path / "codex" / "**" / "*.jsonl"))
    monkeypatch.setenv("WSL_T3_TELEMETRY_EXCLUDE_GLOBS", "")
    cfg = config.load()

    now = time.time() - 600
    # 1) Partial EOF line should not advance cursor past the incomplete line
    sess_partial = claude_dir / "partial.jsonl"
    complete_part = "\n".join([
        _claude_user(now, "Edit config.py", cwd="/tmp/proj_edge"),
        _claude_tool_use(now + 1, "t1", "Edit", {"file_path": "config.py"}),
        _claude_tool_use(now + 2, "t2", "Bash", {"command": "pip install badpkg"}),
    ]) + "\n"
    incomplete_tail = _claude_user(now + 3, "No, stop — why did you run pip? Revert that")  # no trailing newline
    sess_partial.write_text(complete_part + incomplete_tail)

    r1 = telemetry.sync(cfg)
    assert r1["signals_added"] == 0
    st = Store(cfg)
    cur1 = st.cursor(str(sess_partial))
    assert cur1["byte_offset"] == len(complete_part.encode("utf-8"))

    # Complete the line and add git restore on next turn
    sess_partial.write_text(
        complete_part
        + incomplete_tail
        + "\n"
        + _claude_tool_use(now + 4, "t3", "Bash", {"command": "git restore config.py"})
        + "\n"
    )
    r2 = telemetry.sync(cfg)
    assert r2["signals_added"] == 1
    assert st.signals()[0]["trigger_type"] == "git_revert"

    # 2) Truncated / rotated file resets cursor cleanly without duplicating window_hash
    rotated = claude_dir / "rotated.jsonl"
    rotated.write_text(
        "\n".join([
            _claude_user(now + 10, "Fix bug", cwd="/tmp/proj_edge"),
            _claude_user(now + 11, "No, that's wrong"),
        ]) + "\n"
    )
    assert telemetry.sync(cfg)["signals_added"] == 1
    # Truncate & rewrite same content -> resets offset, window_hash deduplicates
    rotated.write_text(_claude_user(now + 10, "Fix bug", cwd="/tmp/proj_edge") + "\n")
    r_rot = telemetry.sync(cfg)
    assert r_rot["signals_added"] == 0

    # 3) tool_error_loop (3 repeated errors), edit_thrash (>=3 edits + >=2 fails), user_interrupt
    edge = claude_dir / "edge_triggers.jsonl"
    edge.write_text(
        "\n".join([
            _claude_user(now + 20, "Run checks and fix foo.py", cwd="/tmp/proj_edge"),
            _claude_tool_use(now + 21, "e1", "Edit", {"file_path": "foo.py"}),
            _claude_tool_use(now + 22, "b1", "Bash", {"command": "pytest"}),
            _claude_tool_result(now + 23, "b1", "AssertionError: boom", is_error=True),
            _claude_tool_use(now + 24, "e2", "Edit", {"file_path": "foo.py"}),
            _claude_tool_use(now + 25, "b2", "Bash", {"command": "pytest"}),
            _claude_tool_result(now + 26, "b2", "AssertionError: boom", is_error=True),
            _claude_tool_use(now + 27, "e3", "Edit", {"file_path": "foo.py"}),  # triggers edit_thrash
            _claude_tool_use(now + 28, "b3", "Bash", {"command": "pytest"}),
            _claude_tool_result(now + 29, "b3", "AssertionError: boom", is_error=True),  # 3rd same error -> tool_error_loop
            _claude_tool_use(now + 30, "b4", "Bash", {"command": "rm -rf build"}),
            _claude_tool_result(now + 31, "b4", "The user doesn't want to proceed with this tool use", is_error=True),
        ]) + "\n"
    )
    telemetry.sync(cfg)
    triggers = {s["trigger_type"] for s in st.signals() if Path(s["session_path"]).name == "edge_triggers.jsonl"}
    assert {"edit_thrash", "tool_error_loop", "user_interrupt"} <= triggers


def test_tfidf_clustering_candidates_noise_anchors(tcfg):
    telemetry.sync(tcfg)
    st = Store(tcfg)
    c1 = cluster.cluster_signals(tcfg, st, embedder="tfidf")
    assert c1["llm_tokens"] == 0
    assert c1["candidates"] == 1
    assert c1["noise"] == 1
    assert c1["anchors"] >= 1

    cand = st.clusters(polarity="FRICTION", status="candidate")[0]
    assert cand["session_count"] == 3
    assert set(cand["exemplar"]["hosts"]) == {"claude", "codex"}

    fp_before = cand["fingerprint"]
    c2 = cluster.cluster_signals(tcfg, st, embedder="tfidf")
    assert c2["embedded_count"] == 0
    assert c2["llm_tokens"] == 0
    assert st.clusters(polarity="FRICTION", status="candidate")[0]["fingerprint"] == fp_before


def test_audit_budget_stress_and_lever_validation(tcfg):
    telemetry.sync(tcfg)
    st = Store(tcfg)
    cluster.cluster_signals(tcfg, st, embedder="tfidf")

    # Stress test with 30 synthetic clusters -> total <= 4000 tokens ALWAYS
    for i in range(30):
        st.upsert_cluster({
            "polarity": "FRICTION",
            "embedder": "tfidf",
            "fingerprint": f"stressfp{i:08d}",
            "count": 5 + i,
            "session_count": 3,
            "impact_score": 10.0 + i,
            "first_ts": time.time() - 1000,
            "last_ts": time.time() - 100,
            "centroid_blob": b"",
            "exemplar": {
                "title": f"Recurring stress issue number {i} with long description " + ("word " * 20),
                "exemplars": ["ACTION: Bash(long command " + ("x " * 100) + ")"] * 3,
                "top_tags": ["trigger:git_revert", "tool:Bash", "cmd:pip_install"],
                "projects": ["proj_alpha", "proj_beta"],
                "hosts": ["claude", "codex"],
                "recommended_lever": "hook",
            },
            "status": "candidate",
        })

    pkt = audit.prepare(tcfg, days=7, embedder="tfidf", run_sync=False)
    assert pkt["total"] <= 4000
    assert tokens.count(pkt["system"]) + tokens.count(pkt["user"]) <= 4000

    # Test finalize accepts valid hook, skill, instruction and rejects invalid ones
    cand = st.clusters(polarity="FRICTION", status="candidate")[0]
    valid_hook = {
        "cluster_id": cand["id"],
        "fingerprint": cand["fingerprint"],
        "slug": "block-pip-install",
        "title": "Block pip install in uv repos",
        "lever": "hook",
        "confidence": 90,
        "summary": "Enforce uv instead of pip.",
        "rationale": "3 sessions across claude and codex hit pip friction.",
        "prune_target": "",
        "artifact": {"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "echo guard"}]}]}},
    }
    valid_skill = {
        "slug": "uv-env-skill",
        "title": "UV environment skill",
        "lever": "skill",
        "confidence": 80,
        "summary": "Guide uv usage.",
        "artifact": "---\nname: uv-env-skill\ndescription: Use uv instead of pip.\n---\n\n# UV\nUse `uv run`.\n",
    }
    valid_inst = {
        "slug": "uv-rule",
        "title": "UV instruction rule",
        "lever": "instruction",
        "confidence": 75,
        "summary": "Short rule.",
        "prune_target": "stale pip note in CLAUDE.md",
        "artifact": "- Always use `uv run` instead of `pip`.",
    }
    bad_inst_lines = {
        "slug": "bad-inst-lines",
        "lever": "instruction",
        "prune_target": "old line",
        "artifact": "line 1\nline 2\nline 3\nline 4",
    }
    bad_inst_prune = {
        "slug": "bad-inst-prune",
        "lever": "instruction",
        "prune_target": "",
        "artifact": "- One line only.",
    }
    bad_skill_big = {
        "slug": "bad-skill-big",
        "lever": "skill",
        "artifact": "---\nname: bad-skill-big\ndescription: Too big.\n---\n\n" + ("word " * 500),
    }

    res = audit.finalize(
        tcfg,
        [valid_hook, valid_skill, valid_inst, bad_inst_lines, bad_inst_prune, bad_skill_big],
        billed=pkt["total"],
        dry_run=True,
        no_notion=True,
    )
    assert len(res["staged"]) == 3
    assert len(res["rejected"]) == 3

    for s in res["staged"]:
        d = Path(s["staged_dir"])
        assert (d / "audit_meta.json").is_file()
        assert (d / "proposal.md").is_file()
        payload = json.loads((d / "payload.json").read_text())
        assert notion.validate_payload(tcfg, payload)

    # Test dismiss excludes from candidates and surfaces in patch_history
    other_cand = st.clusters(polarity="FRICTION", status="candidate")[0]
    audit.dismiss(tcfg, other_cand["id"], reason="wontfix test")
    pkt2 = audit.prepare(tcfg, days=7, embedder="tfidf", run_sync=False)
    assert all(c["id"] != other_cand["id"] for c in pkt2["candidates"])
    assert any(h["type"] == "dismissed" and h["cluster_id"] == other_cand["id"] for h in pkt2["patch_history"])


def test_closed_loop_apply_evaluate_rollback(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    for rel in ("skills", "harness", ".githooks", "config.yaml", ".gitignore"):
        s = SRC / rel
        shutil.copytree(s, repo / rel) if s.is_dir() else shutil.copy(s, repo / rel)

    fx = tmp_path / "telemetry_fx"
    shutil.copytree(FIXTURES_TELEMETRY, fx)
    base_ts = time.time() - 3600
    _rewrite_jsonl_timestamps(fx, base_ts)

    env = {
        **{k: v for k, v in os.environ.items() if not k.startswith("WSL_T3_")},
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@t",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@t",
    }
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("WSL_T3_HOME", str(repo))
    monkeypatch.setattr(config, "ROOT", repo)
    monkeypatch.setenv("WSL_T3_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("WSL_T3_STAGED_DIR", str(tmp_path / "staged"))
    monkeypatch.setenv("WSL_T3_VERIFY_CMD", "true")
    monkeypatch.setenv("WSL_T3_TELEMETRY_CLAUDE_GLOB", str(fx / "claude" / "**" / "*.jsonl"))
    monkeypatch.setenv("WSL_T3_TELEMETRY_CODEX_GLOB", str(fx / "codex" / "**" / "*.jsonl"))
    monkeypatch.setenv("WSL_T3_TELEMETRY_EXCLUDE_GLOBS", "")

    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, env=env, check=True)
    subprocess.run(["git", "add", "-A"], cwd=repo, env=env, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=repo, env=env, check=True)

    cfg = config.load()
    telemetry.sync(cfg)
    st = Store(cfg)
    cluster.cluster_signals(cfg, st, embedder="tfidf")
    cand = st.clusters(polarity="FRICTION", status="candidate")[0]

    # Stage audit hook patch
    slug = "guard-pip"
    fin = audit.finalize(
        cfg,
        [{
            "cluster_id": cand["id"],
            "fingerprint": cand["fingerprint"],
            "slug": slug,
            "title": "Guard pip install",
            "lever": "hook",
            "confidence": 90,
            "summary": "Enforce uv.",
            "artifact": {"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "echo guard"}]}]}},
        }],
        dry_run=True,
        no_notion=True,
    )
    assert len(fin["staged"]) == 1

    # Apply creates patch_evals row (PENDING_MERGE)
    assert apply.apply(cfg, slug, local_only=True) == 0
    pe = st.patch_eval(slug)
    assert pe and pe["verdict"] == "PENDING_MERGE"
    assert audit.evaluate(cfg, slug)["verdict"] == "PENDING_MERGE"

    # Merge to main -> INSUFFICIENT_DATA before 10 post-merge turns
    subprocess.run(["git", "merge", "--no-ff", "-qm", "merge guard-pip", f"upgrade/{slug}"], cwd=repo, env=env, check=True)
    ev_insuff = audit.evaluate(cfg, slug, min_turns=10)
    assert ev_insuff["verdict"] == "INSUFFICIENT_DATA"

    # Add clean post-patch sessions (>=12 turns, 0 pip friction, >=2 wins) -> IMPROVED
    t_clean = time.time() + 60
    clean_lines = [_claude_user(t_clean, "Clean work start", cwd="/tmp/proj_alpha")]
    for i in range(1, 11):
        clean_lines.append(_claude_tool_use(t_clean + i * 2, f"tc_{i}", "Edit", {"file_path": "src/ok.py"}))
        clean_lines.append(_claude_user(t_clean + i * 2 + 1, f"Continue step {i}"))
    clean_lines.append(_claude_user(t_clean + 30, "looks good, ship it"))
    clean_lines.append(_claude_user(t_clean + 31, "perfect, ship it"))
    (fx / "claude" / "proj_alpha" / "post_clean.jsonl").write_text("\n".join(clean_lines) + "\n")
    telemetry.sync(cfg)
    ev_imp = audit.evaluate(cfg, slug, since=t_clean - 1, min_turns=10)
    assert ev_imp["verdict"] == "IMPROVED"

    # Add friction-spike session -> DEGRADED
    t_spike = time.time() + 300
    spike_lines = [_claude_user(t_spike, "Do task", cwd="/tmp/proj_alpha")]
    for i in range(1, 11):
        spike_lines.append(_claude_tool_use(t_spike + i * 3, f"sp_{i}", "Edit", {"file_path": "pyproject.toml"}))
        spike_lines.append(_claude_user(t_spike + i * 3 + 1, "No, stop — why did you run pip install? Revert that"))
        spike_lines.append(_claude_tool_use(t_spike + i * 3 + 2, f"sr_{i}", "Bash", {"command": "git restore pyproject.toml"}))
    (fx / "claude" / "proj_alpha" / "post_spike.jsonl").write_text("\n".join(spike_lines) + "\n")
    telemetry.sync(cfg)
    ev_deg = audit.evaluate(cfg, slug, since=t_spike - 1, min_turns=10)
    assert ev_deg["verdict"] == "DEGRADED"
    assert f"wsl-t3 rollback {slug}" in ev_deg["display"]

    # Add WIN-drop session (0 wins across 12 turns when pre_win >= 2.0) -> DEGRADED
    t_drop = time.time() + 600
    drop_lines = [_claude_user(t_drop, "Routine task", cwd="/tmp/proj_alpha")]
    for i in range(1, 12):
        drop_lines.append(_claude_user(t_drop + i, f"Next neutral step {i}"))
    (fx / "claude" / "proj_alpha" / "post_windrop.jsonl").write_text("\n".join(drop_lines) + "\n")
    telemetry.sync(cfg)
    ev_wdrop = audit.evaluate(cfg, slug, since=t_drop - 1, min_turns=10)
    assert ev_wdrop["verdict"] == "DEGRADED"
    assert ev_wdrop["win_regressed"] is True

    # A local-only rollback never reached main: the patch stays live, nothing is recorded
    assert apply.rollback(cfg, slug, local_only=True) == 0
    assert st.patch_eval(slug)["verdict"] == "DEGRADED"  # kept as-is, not marked ROLLED_BACK
    wt = cfg["paths"]["state_dir"] / "worktrees" / "rollback-guard-pip"
    subprocess.run(["git", "worktree", "remove", "--force", str(wt)], cwd=repo, env=env, check=True)
    subprocess.run(["git", "branch", "-D", "rollback/guard-pip"], cwd=repo, env=env, check=True)
    # A real rollback updates patch_evals.verdict == 'ROLLED_BACK' and reopens cluster
    monkeypatch.setattr(apply, "_publish", lambda *a: 0)
    assert apply.rollback(cfg, slug) == 0
    assert st.patch_eval(slug)["verdict"] == "ROLLED_BACK"
    assert st.cluster(cand["id"])["status"] == "candidate"


def test_merge_hook_missing_settings(tmp_path):
    script = SRC / "scripts" / "merge_hook.py"
    snippet = SRC / "harness" / "hooks" / "telemetry-sync.json"
    settings = tmp_path / ".claude" / "settings.json"

    r_dry = subprocess.run(
        [sys.executable, str(script), str(snippet), "--settings", str(settings), "--root", str(SRC), "--dry-run"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "would add" in r_dry.stdout
    assert not settings.exists()

    r_add = subprocess.run(
        [sys.executable, str(script), str(snippet), "--settings", str(settings), "--root", str(SRC)],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "added" in r_add.stdout
    assert settings.is_file()
    data = json.loads(settings.read_text())
    assert "hooks" in data and data["hooks"]

    r_again = subprocess.run(
        [sys.executable, str(script), str(snippet), "--settings", str(settings), "--root", str(SRC)],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "already present" in r_again.stdout


def test_synthetic_t3_and_compaction_wrappers_ignored(tmp_path, monkeypatch):
    claude_dir = tmp_path / "claude" / "proj_wrappers"
    claude_dir.mkdir(parents=True)
    monkeypatch.setenv("WSL_T3_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("WSL_T3_STAGED_DIR", str(tmp_path / "staged"))
    monkeypatch.setenv("WSL_T3_TELEMETRY_CLAUDE_GLOB", str(tmp_path / "claude" / "**" / "*.jsonl"))
    monkeypatch.setenv("WSL_T3_TELEMETRY_CODEX_GLOB", str(tmp_path / "codex" / "**" / "*.jsonl"))
    monkeypatch.setenv("WSL_T3_TELEMETRY_EXCLUDE_GLOBS", "")
    cfg = config.load()

    now = time.time() - 300
    f = claude_dir / "wrappers.jsonl"
    f.write_text(
        "\n".join([
            _claude_user(now, '[T3 Code: the agent in T3 thread "abc" sent this message, not the user.]\n\nDo not commit. Fix broken tests.', cwd="/tmp/proj_wrappers"),
            _claude_user(now + 1, "This session is being continued from a previous conversation that ran out of context. Earlier it was broken and wrong."),
            _claude_user(now + 2, "<task-notification><status>completed</status><summary>No, wrong path</summary></task-notification>"),
            _claude_user(now + 3, "You are a bounded worker in a multi-provider coding team.\nNever commit, push. Stop on error."),
            _claude_user(now + 4, 'Please implement this spec:\n<pasted_content id="1">Do not touch main. Currently broken.</pasted_content>'),
        ]) + "\n"
    )
    telemetry.sync(cfg)
    st = Store(cfg)
    assert len(st.signals(polarity="FRICTION")) == 0

    with open(f, "a") as fh:
        fh.write(_claude_user(now + 5, "No, that cap doesn't make sense. Do not give a cap.") + "\n")
    telemetry.sync(cfg)
    sigs = st.signals(polarity="FRICTION")
    assert len(sigs) == 1 and sigs[0]["trigger_type"] == "user_correction"


def test_audit_prepare_stdout_is_pure_json(tcfg, monkeypatch, capsys):
    """sync() prints a notice to stdout in quiet mode; `audit --prepare` must still emit parseable JSON only."""
    from wsl_t3 import cli

    real_sync = telemetry.sync

    def noisy_sync(cfg, quiet=False):
        res = real_sync(cfg, quiet=quiet)
        print("Audit due: noise on stdout")
        return res

    monkeypatch.setattr(telemetry, "sync", noisy_sync)
    assert cli.main(["audit", "--prepare", "--embedder", "tfidf"]) == 0
    out, err = capsys.readouterr()
    assert json.loads(out)["prepare"] is True
    assert "Audit due: noise" in err
