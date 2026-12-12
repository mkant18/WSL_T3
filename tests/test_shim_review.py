"""Deterministic shim review: budget lint, replay, injection log (metadata only), findings, audit packet wiring."""
import json
import subprocess
import sys

from wsl_t3 import audit, prompt_shim, shim_review


def _rules():
    """Live rules with instructions normalised, so these tests do not depend on the YAML wording PRs."""
    r = prompt_shim.load_rules()
    for p in r["practices"].values():
        p["instruction"] = "Short compliant instruction."
    return r


def test_budget_flags_over_limit_practice():
    r = _rules()
    r["practices"]["delusional_amplifier"]["instruction"] = "word " * 80
    b = shim_review.budget(r)
    assert "delusional_amplifier" in b["over"]
    assert shim_review.budget(_rules())["over"] == []


def test_budget_flags_intent_over_cap_and_rendered_overflow():
    r = _rules()
    r["practices"]["delusional_amplifier"]["instruction"] = "word " * 150
    r["practices"]["plan_invariants_and_gate"]["instruction"] = "word " * 150
    r["max_injected_tokens"] = 250  # pin the cap this fixture was written against
    b = shim_review.budget(r)
    assert "create_plan" in b["over_cap_intents"]
    assert b["untrimmed_worst_case_tokens"] > b["cap"]
    assert b["rendered_worst_case_tokens"] <= b["cap"]
    assert b["truncated"] == []
    assert any(x["kind"] == "budget" and x["target"] == "create_plan" for x in shim_review.findings(b, None, None, None, r))
    assert shim_review.budget(_rules())["over_cap_intents"] == []


def test_replay_precision_and_negated():
    rows = [
        {"intent": "create_plan", "label": "pos", "text": "create a plan to refactor the auth module"},
        {"intent": "create_plan", "label": "pos", "text": "completely unrelated sentence about lunch"},
        {"intent": "create_plan", "label": "neg", "text": "write me a prompt for the new agent"},
        {"intent": "create_plan", "label": "negated", "text": "create a plan to refactor the auth module"},
        {"intent": "absent_intent", "label": "pos", "text": "commit and push"},  # intent absent from rules: skipped
    ]
    rp = shim_review.replay(_rules(), rows)
    c = rp["intents"]["create_plan"]
    assert (c["tp"], c["fn"], c["fp"], c["tn"]) == (1, 1, 1, 1) and rp["skipped_rows"] == 1
    assert rp["false_positives"] == 1 and rp["negated_fired"] == 1


def test_injection_log_has_metadata_only(tmp_path, monkeypatch):
    monkeypatch.setenv("WSL_T3_STATE_DIR", str(tmp_path))
    monkeypatch.delenv("WSL_T3_SHIM_NO_LOG")
    secret = "create a plan for the zebra-9981 migration"
    payload = json.dumps({"prompt": secret, "session_id": "abc-123", "hook_event_name": "UserPromptSubmit"})
    prompt_shim.handle_host_payload("claude", payload, offline=True)
    line = (tmp_path / "shim_inject.jsonl").read_text()
    assert "zebra" not in line and "migration" not in line
    row = json.loads(line)
    assert row["session_id"] == "abc-123" and "plan_invariants_and_gate" in row["practices"] and len(row["turn_sha"]) == 12


def test_injection_log_opt_out_and_raw(tmp_path, monkeypatch):
    monkeypatch.setenv("WSL_T3_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("WSL_T3_SHIM_NO_LOG", "1")
    prompt_shim.handle_host_payload("claude", json.dumps({"prompt": "create a plan for x"}), offline=True)
    monkeypatch.delenv("WSL_T3_SHIM_NO_LOG")
    prompt_shim.handle_host_payload("raw", "create a plan for x", offline=True)
    assert not (tmp_path / "shim_inject.jsonl").exists()


def test_findings_rank_suppression_dead_and_effect():
    r = _rules()
    rows = [{"source": "yaml", "practices": ["plan_invariants_and_gate"], "suppressed": ["delusional_amplifier"]}] * 12
    rows += [{"source": "yaml", "practices": [], "suppressed": []}] * 30
    inj = shim_review.injection_stats(rows, r)
    eff = {"plan_invariants_and_gate": {"sessions_with": 6, "sessions_without": 9, "friction_delta": 3.5,
                                          "win_delta": -0.5, "verdict": "measured"}}
    f = shim_review.findings(shim_review.budget(r), {"intents": {}, "negated_fired": 0, "false_positives": 0}, inj, eff, r)
    kinds = [x["kind"] for x in f]
    assert kinds[0] == "effect" and "suppression" in kinds and "dead" in kinds
    assert all(x["lever"] in ("hook", "skill", "instruction") for x in f)


def test_no_log_yields_data_finding():
    r = _rules()
    f = shim_review.findings(shim_review.budget(r), None, None, None, r)
    assert [x["kind"] for x in f] == ["data"]


def test_review_cli_json(cfg, tmp_path):
    out = subprocess.run([sys.executable, "-m", "wsl_t3.cli", "shim", "review", "--json", "--corpus", str(tmp_path / "none.jsonl")],
                         capture_output=True, text=True, check=True)
    d = json.loads(out.stdout)
    assert set(d) >= {"budget", "replay", "injection", "findings"}


def test_audit_packet_carries_shim_block_within_budget(cfg):
    res = audit.prepare(cfg, days=7, run_sync=False)
    assert "SHIM REVIEW" in res["user"] and res["tokens"]["shim"] <= 200 and res["total"] <= 4000
