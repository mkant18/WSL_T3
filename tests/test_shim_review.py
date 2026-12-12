"""Deterministic shim review: budget lint, replay, injection log (metadata only), findings, audit packet wiring."""
import json
import subprocess
import sys

from wsl_t3 import audit, prompt_shim, shim_review, tokens


def _rules():
    """Live rules with instructions normalised, so these tests do not depend on the YAML wording PRs."""
    r = prompt_shim.load_rules()
    for p in r["practices"].values():
        p["instruction"] = "Short compliant instruction."
        if p.get("levels"):
            p["levels"] = {k: "Short compliant instruction." for k in p["levels"]}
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
    monkeypatch.setenv("WSL_T3_SHIM_CACHE_PATH", str(tmp_path / "cache.sqlite3"))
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


def _ev(sid, tokens=50, turn_sha="x"):
    return {"session_id": sid, "tokens": tokens, "turn_sha": turn_sha, "source": "yaml"}


def test_compliance_rate_counts_only_injected_turns_with_replies():
    events = [_ev(f"s{i}") for i in range(12)] + [_ev("n", tokens=0)]
    replies = {f"s{i}": ["Active practices: X\nok"] if i < 9 else ["plain reply"] for i in range(12)}
    c = shim_review.compliance(events, assistant_replies=replies)
    assert (c["checked_turns"], c["compliant_turns"], c["rate"]) == (12, 9, 0.75)


def test_compliance_finding_only_when_enough_turns_and_low_rate():
    r = _rules()
    b = shim_review.budget(r)
    low = {"checked_turns": 10, "compliant_turns": 5, "rate": 0.5}
    assert any(x["kind"] == "compliance" for x in shim_review.findings(b, None, None, None, r, low))
    few = {"checked_turns": 9, "compliant_turns": 0, "rate": 0.0}
    assert not any(x["kind"] == "compliance" for x in shim_review.findings(b, None, None, None, r, few))
    ok = {"checked_turns": 20, "compliant_turns": 15, "rate": 0.75}
    assert not any(x["kind"] == "compliance" for x in shim_review.findings(b, None, None, None, r, ok))


def test_compliance_fail_open_without_data(tmp_path):
    c = shim_review.compliance([_ev("s")], projects_dir=tmp_path / "missing", db_path=tmp_path / "none.sqlite3")
    assert c == {"checked_turns": 0, "compliant_turns": 0, "rate": None}


def test_shadow_intent_scored_without_replay_finding():
    r = _rules()
    r["intents"]["ship_git"]["enabled"] = False
    rows = [
        {"intent": "ship_git", "label": "pos", "split": "held", "text": "commit and push this change"},
        {"intent": "ship_git", "label": "neg", "text": "the last commit was fine"},
        {"intent": "ship_git", "label": "negated", "text": "don't commit yet"},
    ]
    rp = shim_review.replay(r, rows)
    c = rp["intents"]["ship_git"]
    assert c["shadow"] is True and c["n_pos"] == 1 and c["held_pos"] == 1
    assert rp["skipped_rows"] == 0 and rp["negated_fired"] == 0
    assert c["precision"] is not None and c["held_precision"] == 1.0
    f = shim_review.findings(shim_review.budget(r), rp, None, None, r)
    assert not any(x["target"] == "ship_git" for x in f)
    text = shim_review.render_text({"days": 1, "budget": shim_review.budget(r), "replay": rp, "injection": None,
                                    "compliance": {}, "findings": f})
    assert "ship_git [shadow]" in text and "held=" in text


def test_session_dedup_and_cwd_are_metadata_only_in_log(tmp_path, monkeypatch):
    monkeypatch.setenv("WSL_T3_STATE_DIR", str(tmp_path))
    monkeypatch.delenv("WSL_T3_SHIM_NO_LOG", raising=False)
    payload = json.dumps({"prompt": "create a plan for zebra-9981", "session_id": "abc", "cwd": "/home/u/dev/wsl_t3"})
    prompt_shim.handle_host_payload("claude", payload, offline=True, session_db_path=tmp_path / "s.sqlite3")
    row = json.loads((tmp_path / "shim_inject.jsonl").read_text().splitlines()[0])
    assert "wsl_t3_repo_discipline" in row["practices"] and row["tokens"] > 0
    assert "zebra" not in json.dumps(row)


def test_budget_finding_lists_priority_dropped_practices_on_real_rules():
    r = _rules()
    r["practices"]["delusional_amplifier"]["instruction"] = "word " * 150
    r["practices"]["plan_invariants_and_gate"]["instruction"] = "word " * 150
    b = shim_review.budget(r)
    assert b["dropped_worst_case"]
    msgs = [x for x in shim_review.findings(b, None, None, None, r) if x["target"] == "dropped_practices"]
    assert len(msgs) == 1 and msgs[0]["kind"] == "budget"
    assert f"{len(b['dropped_worst_case'])} enabled practice(s) priority-dropped" in msgs[0]["msg"]
    assert all(pid in msgs[0]["msg"] for pid in b["dropped_worst_case"])
    clean = shim_review.findings(shim_review.budget(_rules()), None, None, None, _rules())
    assert not [x for x in clean if x["target"] == "dropped_practices"]


def test_transcript_thinking_only_entry_does_not_swallow_reply(tmp_path):
    import hashlib
    sid = "sid-think"
    prompt = "create a plan for the migration"
    sha = hashlib.sha1(prompt.encode("utf-8", "replace")).hexdigest()[:12]
    proj = tmp_path / "proj"
    proj.mkdir()
    lines = [
        {"type": "user", "message": {"content": prompt}},
        {"type": "assistant", "message": {"content": [{"type": "thinking", "thinking": "hmm"}]}},
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "Active practices: plan first."}]}},
    ]
    (proj / f"{sid}.jsonl").write_text("\n".join(json.dumps(x) for x in lines))
    events = [{"session_id": sid, "tokens": 40, "turn_sha": sha}]
    replies = shim_review._replies_from_transcripts({sid: events}, tmp_path)
    assert replies[sid] == ["Active practices: plan first."]
    c = shim_review.compliance(events, projects_dir=tmp_path)
    assert c["checked_turns"] >= 1 and c["compliant_turns"] == 1


# ── Phase 1: budget() checks (per-practice, per-intent+always_on+cwd, worst pair) ──

def test_budget_clean_on_live_rules_has_no_findings():
    r = prompt_shim.load_rules()
    b = shim_review.budget(r)
    assert b["cap"] == 350 and b["over"] == [] and b["over_cap_intents"] == [] and b["over_cap_pairs"] == []
    assert not any(b["per_intent_dropped"].values()) and not b["dropped_pairs"]
    assert b["ellipsis"] == [] and b["truncated"] == []
    assert b["worst_single_tokens"] <= b["cap"] and b["worst_pair_tokens"] <= b["cap"]
    assert not [f for f in shim_review.findings(b, None, None, None, r) if f["kind"] == "budget"]


def test_budget_does_not_sum_whole_catalog():
    """A large catalog of disjoint intents must not trip the cap: only intent+always_on+cwd (and pairs) count."""
    r = _rules()
    proto = r["practices"]["prove_it_works"]
    proto_intent = r["intents"]["create_plan"]
    for n in range(120):
        r["practices"][f"extra_{n}"] = dict(proto, id=f"extra_{n}", instruction="Short compliant instruction.", priority=10)
        r["intents"][f"extra_intent_{n}"] = dict(proto_intent, id=f"extra_intent_{n}", practices=[f"extra_{n}"])
    catalog = sum(tokens.count(p["instruction"]) for p in r["practices"].values())
    b = shim_review.budget(r)
    assert catalog > b["cap"]  # a whole-catalog sum would have been flagged
    assert b["over_cap_intents"] == [] and b["over_cap_pairs"] == [] and b["over"] == []


def test_budget_flags_practice_over_40_tokens():
    r = _rules()
    r["practices"]["ponytail_default"]["instruction"] = "word " * 60
    b = shim_review.budget(r)
    assert "ponytail_default" in b["over"]
    kinds = [(f["kind"], f["target"]) for f in shim_review.findings(b, None, None, None, r)]
    assert ("budget", "ponytail_default") in kinds


def test_budget_flags_level_variant_over_40_tokens():
    r = _rules()
    r["practices"]["ponytail_default"]["levels"]["ultra"] = "word " * 60
    assert "ponytail_default" in shim_review.budget(r)["over"]


def test_budget_flags_pair_over_cap_when_each_intent_alone_fits():
    r = _rules()
    for p in r["practices"].values():
        p["instruction"] = "word " * 35
        for k in p.get("levels") or {}:
            p["levels"][k] = "word " * 35
    # Make every enabled intent use a distinct single practice so singles fit but a pair does not.
    ids = [k for k, p in r["practices"].items() if not p.get("always_on") and not p.get("cwd_re")]
    enabled = [i for i, v in r["intents"].items() if v["enabled"]]
    for n, iid in enumerate(enabled):
        r["intents"][iid]["practices"] = [ids[n % len(ids)]]
    r["max_injected_tokens"] = 0
    b0 = shim_review.budget(r)
    r["max_injected_tokens"] = b0["worst_single_tokens"] + 5
    b = shim_review.budget(r)
    assert b["over_cap_intents"] == []
    assert b["over_cap_pairs"], b["worst_pair_tokens"]
    kinds = [f["kind"] for f in shim_review.findings(b, None, None, None, r)]
    assert "budget" in kinds


def test_budget_flags_priority_drop_and_ellipsis():
    r = _rules()
    r["max_injected_tokens"] = 60  # too small for plan intent + always_on + cwd practices
    b = shim_review.budget(r)
    assert b["over_cap_intents"] or any(b["per_intent_dropped"].values())
    msgs = " ".join(f["msg"] for f in shim_review.findings(b, None, None, None, r) if f["kind"] == "budget")
    assert "cap" in msgs or "dropped" in msgs
    r2 = _rules()
    r2["practices"]["ponytail_default"]["instruction"] = "Reuse helpers... then stop."
    assert shim_review.budget(r2)["ellipsis"]


def test_budget_counts_skill_hints_in_scenarios():
    r = _rules()
    base = shim_review.budget(r)["per_intent_tokens"]["create_plan"]
    r["intents"]["create_plan"]["skill_hints"] = list(r["intents"]["create_plan"].get("skill_hints") or []) + [
        "alpha-skill",
        "beta-skill",
        "gamma-skill",
    ]
    assert shim_review.budget(r)["per_intent_tokens"]["create_plan"] > base


def test_budget_includes_always_on_no_intent_scenario():
    r = _rules()
    b = shim_review.budget(r)
    assert "(always_on)" in b["per_intent_tokens"]
    r["practices"]["ponytail_default"]["enabled"] = False
    assert "ponytail_default" not in shim_review.budget(r).get("over", [])


def test_shim_review_cli_reports_budget_lines_and_no_budget_findings(tmp_path):
    env = {**__import__("os").environ, "WSL_T3_STATE_DIR": str(tmp_path), "WSL_T3_SHIM_NO_LOG": "1"}
    out = subprocess.run([sys.executable, "-m", "wsl_t3.cli", "shim", "review"], capture_output=True, text=True, env=env)
    text = out.stdout + out.stderr
    assert "over-40: none" in text, text
    assert "[budget" not in text, text


# ── Phase 4B: multi-host transcript compliance ──

def _sha(prompt):
    import hashlib
    return hashlib.sha1(prompt.encode("utf-8", "replace")).hexdigest()[:12]


def _write_jsonl(path, rows, raw_extra=()):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join([json.dumps(r) for r in rows] + list(raw_extra)))


def _hev(sid, prompt, host):
    return {"session_id": sid, "tokens": 40, "turn_sha": _sha(prompt), "host": host}


def _codex_rows(prompt, reply):
    return [
        {"type": "session_meta", "payload": {"id": "x", "cwd": "/w"}},
        {"type": "response_item", "payload": {"type": "message", "role": "developer",
                                              "content": [{"type": "input_text", "text": "sys"}]}},
        {"type": "response_item", "payload": {"type": "message", "role": "user",
                                              "content": [{"type": "input_text", "text": prompt}]}},
        {"type": "response_item", "payload": {"type": "function_call", "name": "shell", "arguments": "{}"}},
        {"type": "response_item", "payload": {"type": "message", "role": "assistant",
                                              "content": [{"type": "output_text", "text": reply}]}},
    ]


def _pi_rows(prompt, reply):
    return [
        {"type": "session", "id": "x"},
        {"type": "message", "message": {"role": "user", "content": [{"type": "text", "text": prompt}]}},
        {"type": "message", "message": {"role": "assistant", "content": [{"type": "toolCall", "name": "bash"}]}},
        {"type": "message", "message": {"role": "assistant", "content": [{"type": "text", "text": reply}]}},
    ]


def test_codex_transcript_compliant_and_noncompliant(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("WSL_T3_TELEMETRY_CODEX_GLOB", raising=False)
    day = tmp_path / ".codex" / "sessions" / "2026" / "12" / "01"
    _write_jsonl(day / "rollout-2026-12-01T00-00-00-cdx-ok.jsonl", _codex_rows("plan the migration", "Active practices: Plan\nok"))
    _write_jsonl(day / "rollout-2026-12-01T00-00-01-cdx-bad.jsonl", _codex_rows("fix the bug", "Sure, fixing."))
    events = [_hev("cdx-ok", "plan the migration", "codex"), _hev("cdx-bad", "fix the bug", "codex")]
    c = shim_review.compliance(events, projects_dir=tmp_path / "none")
    assert (c["checked_turns"], c["compliant_turns"], c["rate"]) == (2, 1, 0.5)


def test_codex_glob_env_override(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "emptyhome"))
    _write_jsonl(tmp_path / "custom" / "a" / "s-env.jsonl", _codex_rows("p1", "Active practices: X"))
    monkeypatch.setenv("WSL_T3_TELEMETRY_CODEX_GLOB", str(tmp_path / "custom" / "**" / "*.jsonl"))
    c = shim_review.compliance([_hev("s-env", "p1", "codex")], projects_dir=tmp_path / "none")
    assert (c["checked_turns"], c["compliant_turns"]) == (1, 1)


def test_pi_transcript_toolcall_entry_does_not_swallow_reply(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    _write_jsonl(tmp_path / ".pi" / "agent" / "sessions" / "--proj--" / "2026-12-10T05-06-11-608Z_pi-sid.jsonl",
                 _pi_rows("do it", "Active practices: Ponytail\ndone"))
    c = shim_review.compliance([_hev("pi-sid", "do it", "pi")], projects_dir=tmp_path / "none")
    assert (c["checked_turns"], c["compliant_turns"]) == (1, 1)


def test_antigravity_env_glob_flat_role_records(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "h"))
    d = tmp_path / "ag"
    _write_jsonl(d / "ag-good.jsonl", [{"role": "user", "content": "q1"}, {"role": "assistant", "content": "Active practices: A"}])
    _write_jsonl(d / "ag-bad.jsonl", [{"role": "user", "content": "q2"}, {"role": "assistant", "content": "no line"}])
    monkeypatch.setenv("WSL_T3_TELEMETRY_ANTIGRAVITY_GLOB", str(d / "*.jsonl"))
    events = [_hev("ag-good", "q1", "antigravity"), _hev("ag-bad", "q2", "antigravity")]
    c = shim_review.compliance(events, projects_dir=tmp_path / "none")
    assert (c["checked_turns"], c["compliant_turns"]) == (2, 1)


def test_claude_transcript_still_resolved_alongside_other_hosts(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "h"))
    proj = tmp_path / "projects"
    _write_jsonl(proj / "p" / "cl-sid.jsonl", [
        {"type": "user", "message": {"role": "user", "content": "claude q"}},
        {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "Active practices: Z"}]}},
    ])
    _write_jsonl(tmp_path / "h" / ".pi" / "agent" / "sessions" / "d" / "t_pi-sid.jsonl", _pi_rows("pi q", "nope"))
    events = [_hev("cl-sid", "claude q", "claude"), _hev("pi-sid", "pi q", "pi")]
    c = shim_review.compliance(events, projects_dir=proj)
    assert (c["checked_turns"], c["compliant_turns"]) == (2, 1)


def test_malformed_lines_and_unreadable_file_fail_open(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    d = tmp_path / ".codex" / "sessions"
    rows = _codex_rows("good prompt", "Active practices: Q")
    _write_jsonl(d / "rollout-bad-json-mal.jsonl", rows[:2], raw_extra=["{not json", "[1,2]", '"str"', "null"] +
                 [json.dumps(r) for r in rows[2:]])
    (d / "rollout-dir-sid.jsonl").mkdir()  # unreadable as a file: read_text raises OSError
    c = shim_review.compliance([_hev("mal", "good prompt", "codex"), _hev("sid", "x", "codex")], projects_dir=tmp_path / "none")
    assert (c["checked_turns"], c["compliant_turns"]) == (1, 1)
    # entirely garbage transcript -> no data, no exception
    (d / "rollout-garbage-g1.jsonl").write_text("\x00\x01 not json\n{{{")
    assert shim_review.compliance([_hev("g1", "x", "codex")], projects_dir=tmp_path / "none")["checked_turns"] == 0


def test_host_narrowing_and_empty_sessions_skip_scans(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    import glob as globmod
    calls = []
    real = globmod.iglob
    monkeypatch.setattr(globmod, "iglob", lambda *a, **k: (calls.append(a[0]), real(*a, **k))[1])
    assert shim_review._replies_from_transcripts({}, tmp_path) == {}
    ev = {"s1": [_hev("s1", "p", "claude")]}
    shim_review._replies_from_transcripts(ev, tmp_path / "missing")
    assert calls == []  # claude-only session never walks codex/pi trees
    shim_review._replies_from_transcripts({"s2": [_hev("s2", "p", "codex")]}, tmp_path / "missing")
    assert len(calls) == 1 and "codex" in calls[0]
    shim_review._replies_from_transcripts({"s3": [{"session_id": "s3", "turn_sha": "x"}]}, tmp_path / "missing")
    assert len(calls) > 1  # unknown host tries all globs


def test_config_sources_glob_is_honoured(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "h"))
    _write_jsonl(tmp_path / "src" / "t_cfg-sid.jsonl", _pi_rows("cfg q", "Active practices: C"))
    srcs = [{"host": "pi", "glob": str(tmp_path / "src" / "*.jsonl")}]
    c = shim_review.compliance([_hev("cfg-sid", "cfg q", "pi")], projects_dir=tmp_path / "none", sources=srcs)
    assert (c["checked_turns"], c["compliant_turns"]) == (1, 1)


def test_malformed_numeric_telemetry_fields_do_not_crash(cfg, tmp_path, monkeypatch):
    # Non-numeric tokens/ts in the injection log (hand edits, schema drift) must be coerced, not raise.
    log = shim_review.inject_log_path(cfg)
    log.parent.mkdir(parents=True, exist_ok=True)
    good = {"ts": 2000.0, "host": "claude", "session_id": "s1", "turn_sha": "a", "source": "yaml",
            "intents": ["fix_bug"], "practices": ["repro_first"], "tokens": 120}
    bad = {"ts": "abc", "host": "claude", "session_id": "s2", "turn_sha": "b", "source": "yaml",
           "intents": ["fix_bug"], "practices": ["repro_first"], "tokens": "abc"}
    log.write_text(json.dumps(good) + "\n" + json.dumps(bad) + "\n")
    rows = shim_review.read_injections(cfg, since_ts=0.0)
    assert len(rows) == 2
    assert [r["session_id"] for r in shim_review.read_injections(cfg, since_ts=1000.0)] == ["s1"]
    # a bad token count is treated as zero: the turn is not counted as injected
    events = [{"session_id": "s2", "tokens": "abc"}, {"session_id": "s1", "tokens": "7"}]
    c = shim_review.compliance(events, assistant_replies={"s1": ["Active practices: X\nok"], "s2": ["Active practices: X"]})
    assert (c["checked_turns"], c["compliant_turns"]) == (1, 1)
    util = shim_review.element_utilization_and_adherence(cfg, rows, prompt_shim.load_rules(), projects_dir=tmp_path / "none", sources=[])
    assert util["prompts"] == 2 and util["adherence"] == {}


def test_ponytail_default_adherence_requires_explicit_skips_line():
    probe = shim_review._probe_adherence
    assert probe("ponytail_default", "Active practices: Ponytail\nDone.", []) is True
    assert probe("ponytail_default", "Done.\nSkips: lint (no config present).", []) is True
    assert probe("ponytail_default", "Done.\n- Skipped: browser check", []) is True
    # a passing mention of "skip" in the body is not an end-of-reply skips line
    assert probe("ponytail_default", "I did not skip the tests, they pass.", []) is False
    assert probe("ponytail_default", "We could skip this in future.\nAll green.", []) is False
    assert probe("ponytail_default", "Fixed it.", []) is False
