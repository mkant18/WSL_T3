"""Pillar 4: multi-host parsers, label harvest, offline rule eval, bounded patcher, prepare/finalize."""
import json
from pathlib import Path

import pytest
import yaml

from wsl_t3 import telemetry, telemetry_opt
from wsl_t3.store import Store

SRC = Path(__file__).resolve().parents[1]
FIXTURES = SRC / "fixtures" / "telemetry"


# ---- multi-host parsers ------------------------------------------------------------

def _kinds(events):
    return [e["kind"] for e in events]


def test_parse_pi_user_assistant_tool():
    user = telemetry_opt.parse_pi_line({
        "type": "message", "timestamp": "2026-12-10T10:00:01Z", "cwd": "/tmp/p", "model": "pi-1",
        "message": {"role": "user", "content": [{"type": "text", "text": "Fix the build"}]},
    })
    assert _kinds(user) == ["meta", "human"]
    assert user[0]["cwd"] == "/tmp/p" and user[0]["model"] == "pi-1"
    assert user[1]["text"] == "Fix the build"

    asst = telemetry_opt.parse_pi_line({
        "type": "message", "timestamp": "2026-12-10T10:00:02Z", "model": "pi-1",
        "message": {"role": "assistant", "content": [
            {"type": "text", "text": "Running it."},
            {"type": "toolCall", "toolCallId": "t1", "name": "shell", "input": {"command": "ls"}},
        ]},
    })
    assert _kinds(asst) == ["meta", "assistant_text", "tool_call"]
    assert asst[-1]["name"] == "Bash" and asst[-1]["id"] == "t1"

    result = telemetry_opt.parse_pi_line({
        "type": "message", "timestamp": "2026-12-10T10:00:03Z",
        "message": {"role": "toolResult", "is_error": True, "content": [{"type": "text", "text": "boom"}]},
    })
    assert _kinds(result) == ["tool_result"]
    assert result[0]["is_error"] is True and result[0]["text"] == "boom"


def test_parse_hermes_user_tool_calls_and_result():
    user = telemetry_opt.parse_hermes_line({
        "role": "user", "content": "Add a test", "timestamp": "2026-12-10T10:00:01Z",
        "cwd": "/tmp/h", "model": "hermes-1",
    })
    assert _kinds(user) == ["meta", "human"]

    asst = telemetry_opt.parse_hermes_line({
        "role": "assistant", "timestamp": "2026-12-10T10:00:02Z",
        "content": "Let me patch that.",
        "tool_calls": [{
            "id": "call_1", "type": "function",
            "function": {"name": "apply_patch", "arguments": "{\"file_path\": \"x.py\"}"},
        }],
    })
    assert _kinds(asst) == ["assistant_text", "tool_call"]
    tc = asst[-1]
    assert tc["name"] == "Edit" and tc["input"]["file_path"] == "x.py"

    result = telemetry_opt.parse_hermes_line({
        "role": "tool", "tool_call_id": "call_1", "content": "ok", "timestamp": "2026-12-10T10:00:03Z",
    })
    assert _kinds(result) == ["tool_result"]
    assert result[0]["tool_use_id"] == "call_1" and result[0]["text"] == "ok"


def test_parse_antigravity_roles_and_tools():
    assert _kinds(telemetry_opt.parse_antigravity_line({
        "type": "user", "content": "hello", "timestamp": "2026-12-10T10:00:01Z",
        "cwd": "/tmp/a", "model": "ag-1",
    })) == ["meta", "human"]

    asst = telemetry_opt.parse_antigravity_line({
        "type": "assistant", "timestamp": "2026-12-10T10:00:02Z",
        "content": [{"type": "tool_use", "id": "u1", "name": "Write", "input": {"file_path": "a.py"}}],
    })
    assert _kinds(asst) == ["tool_call"]
    assert asst[0]["id"] == "u1" and asst[0]["name"] == "Write"

    result = telemetry_opt.parse_antigravity_line({
        "type": "tool_result", "tool_use_id": "u1", "content": "denied", "is_error": True,
        "timestamp": "2026-12-10T10:00:03Z",
    })
    assert _kinds(result) == ["tool_result"]
    assert result[0]["is_error"] is True

    assert _kinds(telemetry_opt.parse_antigravity_line({"type": "task_complete"})) == ["task_complete"]


def test_extra_parsers_export():
    assert set(telemetry_opt.EXTRA_PARSERS) == {"pi", "hermes", "antigravity"}
    assert telemetry_opt.EXTRA_PARSERS["pi"] is telemetry_opt.parse_pi_line


# ---- label harvest -----------------------------------------------------------------

def _seed_signal(cfg, window_hash, text, polarity="FRICTION"):
    Store(cfg).put_signal({
        "session_path": "/tmp/s.jsonl", "host": "claude", "project": "p", "model": "m",
        "ts": 1.0, "polarity": polarity, "trigger_type": "user_correction",
        "severity": 1, "confidence": 0.8, "turn_idx": 1, "struct_tags": "host:claude",
        "window_text": text, "window_hash": window_hash, "cluster_id": None,
    })


def test_label_signal_enriches_and_redacts(cfg):
    _seed_signal(cfg, "h1", "USER: no, key sk-ant-abcdefghijklmnopqrstuvwxyz")
    label = telemetry_opt.label_signal(cfg, "h1", "friction", true_trigger="user_correction")
    assert label["true_polarity"] == "FRICTION"
    assert label["predicted_polarity"] == "FRICTION"
    assert "sk-ant-abcdefghijklmnopqrstuvwxyz" not in label["window_text"]
    assert "[REDACTED]" in label["window_text"]
    assert label["split"] == telemetry_opt._split_for("h1")
    stored = Store(cfg).telemetry_labels()
    assert len(stored) == 1 and stored[0]["window_hash"] == "h1"


def test_label_signal_redacts_notes_and_trigger(cfg):
    # --notes / --trigger are free text typed at the CLI; they must not persist a secret either.
    label = telemetry_opt.label_signal(
        cfg, "h2", "WIN", true_trigger="sk-ant-abcdefghijklmnopqrstuvwxyz",
        notes="api_key=sk-ant-abcdefghijklmnopqrstuvwxyz",
    )
    assert "sk-ant-abcdefghijklmnopqrstuvwxyz" not in label["notes"]
    assert "sk-ant-abcdefghijklmnopqrstuvwxyz" not in label["true_trigger"]
    stored = Store(cfg).telemetry_labels()
    assert stored and "sk-ant-abcdefghijklmnopqrstuvwxyz" not in (stored[0]["notes"] + stored[0]["true_trigger"])


def test_label_signal_deterministic_split(cfg):
    a = telemetry_opt.label_signal(cfg, "same-hash", "WIN")
    b = telemetry_opt.label_signal(cfg, "same-hash", "WIN")
    assert a["split"] == b["split"] in ("dev", "held")


def test_label_signal_rejects_bad_polarity(cfg):
    with pytest.raises(ValueError):
        telemetry_opt.label_signal(cfg, "h1", "SOMETIMES")


# ---- offline evaluation ------------------------------------------------------------

def test_evaluate_rules_default_is_perfect_on_fixtures(cfg):
    rules = telemetry.load_telemetry_rules(cfg)
    m = telemetry_opt.evaluate_rules(cfg, rules)
    assert m["total_cases"] >= 7
    assert (m["precision"], m["recall"], m["f1"]) == (1.0, 1.0, 1.0)
    assert m["secret_redaction_ok"] is True
    assert m["rule_count"] == 9


def test_evaluate_rules_extra_win_pattern_recovers_label(cfg):
    Store(cfg).put_telemetry_label({
        "window_hash": "wz", "window_text": "absolute wizardry on that refactor",
        "true_polarity": "WIN", "split": "dev",
    })
    rules = telemetry.load_telemetry_rules(cfg)
    base = telemetry_opt.evaluate_rules(cfg, rules)
    assert base["recall"] < 1.0

    rules["detectors"]["extra_win_patterns"] = [r"\bwizardry\b"]
    cand = telemetry_opt.evaluate_rules(cfg, rules)
    assert cand["f1"] > base["f1"]


def test_evaluate_rules_benign_phrase_suppresses_friction(cfg):
    rules = telemetry.load_telemetry_rules(cfg)
    rules["detectors"]["extra_benign_phrases"] = ["wrong shade"]
    m = telemetry_opt.evaluate_rules(cfg, rules)
    assert m["recall"] < 1.0 and m["f1"] < 1.0


def test_evaluate_rules_held_pool(cfg):
    base = telemetry_opt.evaluate_rules(cfg, telemetry.load_telemetry_rules(cfg))["held_cases"]
    Store(cfg).put_telemetry_label({
        "window_hash": "held1", "window_text": "perfect work, ship it",
        "true_polarity": "WIN", "split": "held",
    })
    m = telemetry_opt.evaluate_rules(cfg, telemetry.load_telemetry_rules(cfg))
    assert m["held_cases"] == base + 1
    assert (m["held_precision"], m["held_recall"], m["held_f1"]) == (1.0, 1.0, 1.0)


def test_evaluate_rules_secret_canary_failure(cfg, monkeypatch):
    monkeypatch.setattr(telemetry, "redact_secrets", lambda text: text)
    m = telemetry_opt.evaluate_rules(cfg, telemetry.load_telemetry_rules(cfg))
    assert m["secret_redaction_ok"] is False


def test_evaluate_rules_labels_path_override(cfg, tmp_path):
    custom = tmp_path / "labels.json"
    custom.write_text(json.dumps({
        "signals": [
            {"session": "missing.jsonl", "turn_idx": 1, "polarity": "FRICTION",
             "trigger_type": "user_correction"},
        ]
    }))
    m = telemetry_opt.evaluate_rules(cfg, telemetry.load_telemetry_rules(cfg), labels_path=custom)
    assert m["total_cases"] == 1
    assert m["recall"] == 1.0  # synthetic fallback is a clean correction


# ---- bounded YAML patcher ----------------------------------------------------------

def _base_yaml() -> str:
    return yaml.safe_dump({
        "version": 1,
        "thresholds": {"window_max_tokens": 150, "tfidf_threshold": 0.35},
        "detectors": {
            "extra_benign_phrases": ["no problem"],
            "extra_friction_patterns": [],
            "extra_win_patterns": [],
            "provenance_markers": ["[wsl-t3:opt:v1]"],
        },
    }, sort_keys=False)


def test_apply_set_threshold_with_bounds():
    text, report = telemetry_opt.apply_bounded_edits(
        _base_yaml(), [{"op": "set_threshold", "key": "window_max_tokens", "value": 300}]
    )
    assert report[0]["status"] == "applied"
    assert yaml.safe_load(text)["thresholds"]["window_max_tokens"] == 300

    bad_key, r2 = telemetry_opt.apply_bounded_edits(
        _base_yaml(), [{"op": "set_threshold", "key": "not_a_key", "value": 1}]
    )
    assert r2[0]["status"] == "rejected"

    _, r3 = telemetry_opt.apply_bounded_edits(
        _base_yaml(), [{"op": "set_threshold", "key": "tfidf_threshold", "value": 99}]
    )
    assert r3[0]["status"] == "rejected"


def test_apply_phrase_and_pattern_ops():
    text, report = telemetry_opt.apply_bounded_edits(_base_yaml(), [
        {"op": "add_benign_phrase", "phrase": "no worries"},
        {"op": "add_friction_pattern", "pattern": r"\bwrong shade\b"},
    ])
    assert [r["status"] for r in report] == ["applied", "applied"]
    data = yaml.safe_load(text)
    assert "no worries" in data["detectors"]["extra_benign_phrases"]
    assert r"\bwrong shade\b" in data["detectors"]["extra_friction_patterns"]

    _, r2 = telemetry_opt.apply_bounded_edits(
        _base_yaml(), [{"op": "add_win_pattern", "pattern": "("}]
    )
    assert r2[0]["status"] == "rejected"

    _, r3 = telemetry_opt.apply_bounded_edits(
        _base_yaml(), [{"op": "remove_benign_phrase", "phrase": "no problem"}]
    )
    assert r3[0]["status"] == "applied"
    assert yaml.safe_load(
        telemetry_opt.apply_bounded_edits(
            _base_yaml(), [{"op": "remove_benign_phrase", "phrase": "no problem"}]
        )[0]
    )["detectors"]["extra_benign_phrases"] == []


def test_apply_budget_clips_edits():
    text, report = telemetry_opt.apply_bounded_edits(_base_yaml(), [
        {"op": "add_benign_phrase", "phrase": "a"},
        {"op": "add_benign_phrase", "phrase": "b"},
        {"op": "add_benign_phrase", "phrase": "c"},
    ], budget=2)
    assert [r["status"] for r in report] == ["applied", "applied", "skipped"]
    assert yaml.safe_load(text)["detectors"]["extra_benign_phrases"] == ["no problem", "a", "b"]


def test_apply_rejects_non_mapping_yaml():
    text, report = telemetry_opt.apply_bounded_edits("- a\n- b\n", [{"op": "add_benign_phrase", "phrase": "x"}])
    assert text == "- a\n- b\n"
    assert report[0]["status"] == "rejected"


# ---- prepare / finalize ------------------------------------------------------------

def _rules_file(tmp_path: Path, *, benign=None) -> Path:
    data = yaml.safe_load((SRC / "harness" / "telemetry_rules.yaml").read_text())
    if benign is not None:
        data["detectors"]["extra_benign_phrases"] = list(benign)
    p = tmp_path / "telemetry_rules.yaml"
    p.write_text(yaml.safe_dump(data, sort_keys=False))
    return p


def test_prepare_packet_budget(cfg):
    packet = telemetry_opt.prepare(cfg, days=7)
    assert packet["prepare"] is True
    assert packet["total"] <= 4000
    assert packet["total"] == telemetry.tokens.count(packet["system"]) + telemetry.tokens.count(packet["user"]) + 8
    assert packet["metrics"]["f1"] == 1.0
    assert "CURRENT RULES" in packet["user"]


def test_finalize_accepts_tie_breaker_rule_reduction(cfg, tmp_path):
    cfg["paths"]["telemetry_rules"] = _rules_file(tmp_path, benign=["totally fine"])
    res = telemetry_opt.finalize(
        cfg, [{"op": "remove_benign_phrase", "phrase": "totally fine"}], slug="trim"
    )
    assert res["accepted"] is True, res["reason"]
    assert res["candidate"]["f1"] == res["baseline"]["f1"] == 1.0
    assert res["candidate"]["rule_count"] < res["baseline"]["rule_count"]
    d = Path(res["staged_dir"])
    assert d.name.endswith("-telemetryopt-trim")
    for name in ("telemetry_rules.yaml", "edit_apply_report.json", "audit_meta.json", "proposal.md"):
        assert (d / name).is_file()
    meta = json.loads((d / "audit_meta.json").read_text())
    assert meta["pillar"] == "telemetry" and meta["lever"] == "telemetry"
    runs = Store(cfg).opt_runs(pillar="telemetry")
    assert runs and runs[0]["accepted"] == 1


def test_finalize_rejects_regression(cfg):
    res = telemetry_opt.finalize(cfg, [{"op": "add_benign_phrase", "phrase": "wrong shade"}], slug="bad")
    assert res["accepted"] is False
    assert res["staged_dir"] is None
    assert "ratchet" in res["reason"] or "gate" in res["reason"]
    assert Store(cfg).rejected_edits(pillar="telemetry")


def test_finalize_rejects_invalid_edit(cfg):
    res = telemetry_opt.finalize(cfg, [{"op": "add_friction_pattern", "pattern": "("}], slug="broken")
    assert res["accepted"] is False
    assert "no applicable edits" == res["reason"]
    assert Store(cfg).rejected_edits(pillar="telemetry")


def test_finalize_hard_gate_blocks_leaky_redaction(cfg, tmp_path, monkeypatch):
    cfg["paths"]["telemetry_rules"] = _rules_file(tmp_path, benign=["totally fine"])
    monkeypatch.setattr(telemetry, "redact_secrets", lambda text: text)
    res = telemetry_opt.finalize(
        cfg, [{"op": "remove_benign_phrase", "phrase": "totally fine"}], slug="leak"
    )
    assert res["accepted"] is False
    assert "secret-redaction" in res["reason"]


def test_finalize_dry_run_writes_nothing(cfg, tmp_path):
    cfg["paths"]["telemetry_rules"] = _rules_file(tmp_path, benign=["totally fine"])
    res = telemetry_opt.finalize(
        cfg, [{"op": "remove_benign_phrase", "phrase": "totally fine"}], slug="dry", dry_run=True
    )
    assert res["accepted"] is True
    assert res["staged_dir"] is None
    assert not cfg["paths"]["staged_dir"].exists() or not any(cfg["paths"]["staged_dir"].iterdir())


def test_finalize_respects_edit_budget(cfg, tmp_path):
    cfg["paths"]["telemetry_rules"] = _rules_file(tmp_path, benign=["totally fine"])
    res = telemetry_opt.finalize(cfg, [
        {"op": "remove_benign_phrase", "phrase": "totally fine"},
        {"op": "add_benign_phrase", "phrase": "extra one"},
        {"op": "add_benign_phrase", "phrase": "extra two"},
    ], slug="budget")
    assert [r["status"] for r in res["report"]] == ["applied", "applied", "skipped"]
    assert res["edits_applied"] == 2


def test_fixture_corpus_exercises_held_pool(cfg):
    m = telemetry_opt.evaluate_rules(cfg, telemetry.load_telemetry_rules(cfg))
    assert m["held_cases"] >= 3
    assert m["held_precision"] >= 0.9 and m["held_recall"] >= 0.9


def test_rejected_edit_is_redacted_at_persistence(cfg):
    st = Store(cfg)
    secret = "sk-ant-api03-" + "A" * 40
    st.put_rejected_edit("skill", "demo", {"op": "add", "text": f"use key {secret}"}, -0.1, f"lint: {secret}")
    row = st.rejected_edits(pillar="skill", target="demo")[0]
    assert secret not in json.dumps(row)
    assert row["edit"]["op"] == "add"
