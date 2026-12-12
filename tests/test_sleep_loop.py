"""End-to-end offline tests for unified wsl-t3 sleep, SessionStart notice, DEGRADED issue filing, and apply expansion."""
import json
import subprocess
import time

from wsl_t3 import apply as applymod, audit, config, sleep as sleepmod, telemetry
from wsl_t3.store import Store


def _make_cfg(tmp_path, monkeypatch):
    monkeypatch.setenv("WSL_T3_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("WSL_T3_STAGED_DIR", str(tmp_path / "staged"))
    return config.load()


def test_sleep_prepare_stays_within_4k_tokens_and_zero_llm_cost(tmp_path, monkeypatch):
    cfg = _make_cfg(tmp_path, monkeypatch)
    res = sleepmod.prepare_sleep(cfg, pillar="all", days=7, dry_run=True, file_issues=False, run_sync=False)
    assert res["prepare"] is True
    assert res["llm_tokens"] == 0
    assert res["total"] <= 4000
    assert set(res["pillars"]) == {"harness", "shim", "skill", "telemetry"}
    assert "[wsl-t3:opt:v1]" in res["user"]


def test_cli_sleep_returns_zero_and_does_not_fall_through(tmp_path, monkeypatch, capsys):
    # Regression: the sleep dispatch branch must return, not fall through into the ingest tail (KeyError 'reel').
    from wsl_t3 import cli
    _make_cfg(tmp_path, monkeypatch)
    rc = cli.main(["sleep", "--prepare", "--no-issues", "--dry-run", "--json"])
    assert rc == 0
    assert json.loads(capsys.readouterr().out)["llm_tokens"] == 0


def test_degraded_issue_filing_dedupes_and_surfaces_in_session_notice(tmp_path, monkeypatch):
    cfg = _make_cfg(tmp_path, monkeypatch)
    st = Store(cfg)
    st.put_patch_eval({
        "slug": "bad-patch",
        "applied_ts": time.time() - 1000,
        "effective_ts": time.time() - 500,
        "cluster_id": 1,
        "fingerprint": "fp123",
        "lever": "skill",
        "pre_health": 85.0,
        "pre_cluster_rate": 2.0,
        "pre_win_rate": 5.0,
        "post_health": 70.0,
        "post_cluster_rate": 6.0,
        "post_win_rate": 2.0,
        "verdict": "DEGRADED",
    })

    calls = []
    def fake_run(cmd, **kw):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="https://github.com/org/repo/issues/99\n", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    r1 = audit.file_degraded_issue(cfg, st, {"slug": "bad-patch", "pre_health": 85.0, "post_health": 70.0})
    assert r1["filed"] is True and r1["url"].endswith("/issues/99")
    assert len(calls) == 1

    # Second call is deduplicated via kv store
    r2 = audit.file_degraded_issue(cfg, st, {"slug": "bad-patch", "pre_health": 85.0, "post_health": 70.0})
    assert r2["filed"] is False and r2.get("already_filed") is True
    assert len(calls) == 1

    # SessionStart notice surfaces both the issue URL and rollback command
    notice = sleepmod.session_notice(cfg)
    assert "DEGRADED" in notice
    assert "issues/99" in notice
    assert "wsl-t3 rollback bad-patch" in notice


def test_provenance_marker_skips_optimizer_session_transcript(tmp_path, monkeypatch):
    cfg = _make_cfg(tmp_path, monkeypatch)
    sess_dir = tmp_path / "claude" / "proj"
    sess_dir.mkdir(parents=True)
    opt_file = sess_dir / "opt_replay.jsonl"
    opt_file.write_text(json.dumps({
        "type": "user",
        "timestamp": "2026-12-12T10:00:00Z",
        "message": {"role": "user", "content": "[wsl-t3:opt:v1] wrong broken revert"},
    }) + "\n")
    cfg["telemetry"]["sources"] = [{"host": "claude", "glob": str(sess_dir / "*.jsonl")}]
    cfg["telemetry"]["exclude_globs"] = []
    res = telemetry.sync(cfg, quiet=True)
    assert res["files_read"] == 0
    assert res["signals_added"] == 0


def test_apply_changes_accepts_shim_and_telemetry_rules(tmp_path, monkeypatch):
    cfg = _make_cfg(tmp_path, monkeypatch)
    d = tmp_path / "staged" / "2026-12-12-both"
    d.mkdir(parents=True)
    (d / "prompt_practices.yaml").write_text((cfg["root"] / "harness" / "prompt_practices.yaml").read_text())
    (d / "telemetry_rules.yaml").write_text((cfg["root"] / "harness" / "telemetry_rules.yaml").read_text())
    changes = applymod._changes(d, "both", cfg=cfg)
    paths = [rel for rel, _ in changes]
    assert "harness/prompt_practices.yaml" in paths
    assert "harness/telemetry_rules.yaml" in paths
