"""Deterministic prompt-shim review (0 LLM tokens): budget lint, corpus replay, injection log stats, per-practice effect.

Feeds `wsl-t3 shim review` and the SHIM block of `wsl-t3 audit --prepare`. Reads only local state; never logs or emits prompt text.
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from . import prompt_shim, tokens

PRACTICE_MAX_TOKENS = 40
MIN_SESSIONS = 5           # per side, before an effect delta is reported
MIN_TURNS_COVERAGE = 30    # logged prompts before coverage/never-fires findings
MIN_PRECISION = 0.9
MIN_POS = 5
SUPPRESS_RATE = 0.25
EFFECT_DELTA = 2.0         # friction/100 or win/100 points
DEFAULT_CORPUS = prompt_shim.ROOT / "fixtures" / "shim_corpus" / "shim_corpus.jsonl"


def inject_log_path(cfg: dict) -> Path:
    return Path(cfg["paths"]["state_dir"]) / "shim_inject.jsonl"


def budget(rules: dict[str, Any]) -> dict[str, Any]:
    """Static budget lint. `cap` is the injection budget. Untrimmed figures render every enabled practice with no cap;
    rendered figures use the real priority-packed render at `cap`, which never cuts a practice mid-sentence."""
    prac, cap = rules["practices"], rules["max_injected_tokens"]
    intents = list(rules["intents"])
    per = {k: tokens.count(p["instruction"]) for k, p in prac.items()}
    enabled = [dict(p, id=k) for k, p in prac.items() if p.get("enabled", True)]
    untrimmed = tokens.count(prompt_shim.render_injection(intents, enabled, 10**6)) if enabled else 0
    rendered = prompt_shim.render_injection(intents, enabled, cap) if enabled else ""
    packed = {p["id"] for p in prompt_shim.pack_practices(intents, enabled, cap)}
    dropped = [p["id"] for p in enabled if p["id"] not in packed]
    per_intent = {}
    for iid, intent in rules["intents"].items():
        if not intent.get("enabled", True):
            continue
        ps = [dict(prac[k], id=k) for k in intent["practices"] if k in prac and prac[k].get("enabled", True)]
        per_intent[iid] = tokens.count(prompt_shim.render_injection([iid], ps, 10**6)) if ps else 0
    over = sorted(k for k, n in per.items() if n > PRACTICE_MAX_TOKENS)
    # Verifier: every rendered practice must appear verbatim as a whole line (never cut mid-sentence).
    truncated = [p["id"] for p in enabled if p["id"] in packed
                 and f"- {p['title']}: {p['instruction']}" not in rendered]
    return {
        "practice_tokens": per,
        "over": over,
        "over_40_practices": over,
        "cap": cap,
        "untrimmed_worst_case_tokens": untrimmed,
        "worst_case_tokens": untrimmed,
        "rendered_worst_case_tokens": tokens.count(rendered) if rendered else 0,
        "dropped_worst_case": dropped,
        "per_intent_tokens": per_intent,
        "over_cap_intents": sorted(i for i, n in per_intent.items() if n > cap),
        "truncated": truncated,
    }


def load_corpus(path: Path | None = None) -> list[dict[str, Any]]:
    p = Path(path) if path else DEFAULT_CORPUS
    if not p.exists():
        return []
    return [json.loads(line) for line in p.read_text().splitlines() if line.strip()]


def replay(rules: dict[str, Any], rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Offline Layer-1 replay. Rows for intents absent from `rules` are skipped (dormant fixtures)."""
    per: dict[str, dict[str, int]] = {}
    skipped = 0
    negated_fired = 0
    for r in rows:
        iid = str(r.get("intent", "")).split(":")[0]
        if iid not in rules["intents"]:
            skipped += 1
            continue
        res = prompt_shim.evaluate(r["text"], rules=rules, offline=True, mode_override="off")
        hit = iid in res["l1_intents"]
        c = per.setdefault(iid, {"tp": 0, "fp": 0, "fn": 0, "tn": 0})
        if r["label"] == "pos":
            c["tp" if hit else "fn"] += 1
        else:
            c["fp" if hit else "tn"] += 1
            if r["label"] == "negated" and hit:
                negated_fired += 1
    out = {}
    for iid, c in per.items():
        p = c["tp"] / (c["tp"] + c["fp"]) if (c["tp"] + c["fp"]) else None
        rc = c["tp"] / (c["tp"] + c["fn"]) if (c["tp"] + c["fn"]) else None
        out[iid] = {**c, "n_pos": c["tp"] + c["fn"], "precision": None if p is None else round(p, 2),
                    "recall": None if rc is None else round(rc, 2)}
    return {"intents": out, "false_positives": sum(c["fp"] for c in per.values()),
            "negated_fired": negated_fired, "skipped_rows": skipped}


def read_injections(cfg: dict, since_ts: float = 0.0) -> list[dict[str, Any]]:
    p = inject_log_path(cfg)
    if not p.exists():
        return []
    rows = []
    for line in p.read_text(errors="replace").splitlines():
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if isinstance(r, dict) and float(r.get("ts") or 0) >= since_ts:
            rows.append(r)
    return rows


def injection_stats(rows: list[dict[str, Any]], rules: dict[str, Any]) -> dict[str, Any]:
    rows = [r for r in rows if r.get("source") != "trivial"]
    fired: dict[str, int] = {}
    supp: dict[str, int] = {}
    matched = 0
    for r in rows:
        if r.get("practices"):
            matched += 1
        for k in r.get("practices") or []:
            fired[k] = fired.get(k, 0) + 1
        for k in r.get("suppressed") or []:
            supp[k] = supp.get(k, 0) + 1
    enabled = [k for k, p in rules["practices"].items() if p.get("enabled", True)]
    return {"prompts": len(rows), "matched": matched, "fired": fired, "suppressed": supp,
            "never_fired": sorted(k for k in enabled if not fired.get(k)),
            "rules_hashes": len({r.get("rules_hash") for r in rows if r.get("rules_hash")})}


def effect(cfg: dict, st, rows: list[dict[str, Any]], since_ts: float) -> dict[str, Any]:
    """Session-level friction/win per 100 turns, practice present vs absent. Confounded by session length/project: advisory only."""
    from . import telemetry
    cursors = telemetry._prorate_cursors(st.cursors(since_ts=since_ts), since_ts)
    signals = st.signals(since_ts=since_ts)
    by_practice: dict[str, set[str]] = {}
    for r in rows:
        sid = str(r.get("session_id") or "")
        for k in r.get("practices") or []:
            if sid:
                by_practice.setdefault(k, set()).add(sid)
    out = {}
    for k, sids in by_practice.items():
        withp = [c for c in cursors if any(s in c["path"] for s in sids)]
        wo = [c for c in cursors if c not in withp]
        if len(withp) < MIN_SESSIONS or len(wo) < MIN_SESSIONS:
            out[k] = {"sessions_with": len(withp), "sessions_without": len(wo), "verdict": "insufficient"}
            continue
        wp, wop = {c["path"] for c in withp}, {c["path"] for c in wo}
        a = telemetry._compute_bucket_stats(withp, [s for s in signals if s.get("session_path") in wp])
        b = telemetry._compute_bucket_stats(wo, [s for s in signals if s.get("session_path") in wop])
        out[k] = {"sessions_with": len(withp), "sessions_without": len(wo),
                  "friction_delta": round(a["friction_per_100"] - b["friction_per_100"], 2),
                  "win_delta": round(a["win_per_100"] - b["win_per_100"], 2), "verdict": "measured"}
    return out


def findings(b: dict, rp: dict | None, inj: dict | None, eff: dict | None, rules: dict[str, Any]) -> list[dict[str, str]]:
    """Ranked, one-line improvement candidates. lever follows ROADMAP: hook > skill > instruction."""
    f: list[dict[str, str]] = []
    for k in b["over"]:
        f.append({"kind": "budget", "target": k, "lever": "instruction",
                  "msg": f"{k} is {b['practice_tokens'][k]} tokens (> {PRACTICE_MAX_TOKENS}); trim"})
    for iid in b["over_cap_intents"]:
        f.append({"kind": "budget", "target": iid, "lever": "instruction",
                  "msg": f"{iid} untrimmed worst-case {b['per_intent_tokens'][iid]} > cap {b['cap']}; trim or split its practices"})
    if b["rendered_worst_case_tokens"] > b["cap"]:
        f.append({"kind": "budget", "target": "injection", "lever": "instruction",
                  "msg": f"rendered worst-case injection {b['rendered_worst_case_tokens']} > cap {b['cap']}"})
    for k in b["truncated"]:
        f.append({"kind": "budget", "target": k, "lever": "instruction",
                  "msg": f"{k} is cut mid-sentence in the rendered injection"})
    if rp:
        for iid, c in rp["intents"].items():
            if c["precision"] is not None and c["precision"] < MIN_PRECISION:
                f.append({"kind": "replay", "target": iid, "lever": "instruction",
                          "msg": f"{iid} precision {c['precision']} < {MIN_PRECISION} ({c['fp']} FP); tighten patterns"})
        if rp["negated_fired"]:
            f.append({"kind": "replay", "target": "negation", "lever": "instruction",
                      "msg": f"{rp['negated_fired']} negated prompts still fire; add exclude patterns"})
    if inj is None or not inj["prompts"]:
        f.append({"kind": "data", "target": "shim_inject.jsonl", "lever": "hook",
                  "msg": "no injection log in window; effect and coverage cannot be measured"})
    else:
        for k, n in inj["suppressed"].items():
            tot = n + inj["fired"].get(k, 0)
            if tot >= 10 and n / tot > SUPPRESS_RATE:
                f.append({"kind": "suppression", "target": k, "lever": "instruction",
                          "msg": f"{k} suppressed on {n}/{tot} matches; practice often unwanted or opt-out too broad"})
        if inj["prompts"] >= MIN_TURNS_COVERAGE:
            for k in inj["never_fired"]:
                f.append({"kind": "dead", "target": k, "lever": "instruction",
                          "msg": f"{k} never fired in {inj['prompts']} prompts; widen intent or prune"})
    for k, e in (eff or {}).items():
        if e["verdict"] != "measured":
            continue
        if e["friction_delta"] >= EFFECT_DELTA or e["win_delta"] <= -EFFECT_DELTA:
            f.append({"kind": "effect", "target": k, "lever": "instruction",
                      "msg": f"{k}: friction {e['friction_delta']:+}/100, win {e['win_delta']:+}/100 vs sessions without "
                             f"(n={e['sessions_with']}/{e['sessions_without']}); rollback candidate"})
    rank = {"effect": 0, "replay": 1, "suppression": 2, "budget": 3, "dead": 4, "data": 5}
    return sorted(f, key=lambda x: rank.get(x["kind"], 9))


def review(cfg: dict, days: int = 14, rules_path: Path | None = None, corpus: Path | None = None) -> dict[str, Any]:
    """`rules_path` may be a staged candidate YAML: the same checks then gate it before it is proposed."""
    from .store import Store
    rules = prompt_shim.load_rules(rules_path or prompt_shim.rules_path(cfg))
    since = 0.0 if days <= 0 else time.time() - days * 86400
    b = budget(rules)
    rp = replay(rules, load_corpus(corpus))
    rows = read_injections(cfg, since)
    inj = injection_stats(rows, rules) if rows else None
    eff = effect(cfg, Store(cfg), rows, since) if rows else None
    return {"days": days, "budget": b, "replay": rp, "injection": inj, "effect": eff,
            "findings": findings(b, rp, inj, eff, rules)}


def audit_block(cfg: dict, days: int = 14, max_tokens: int = 200) -> str:
    """Compact SHIM REVIEW text for the audit packet (fail-soft)."""
    try:
        r = review(cfg, days=days)
    except Exception as e:  # noqa: BLE001 - audit must never fail on the shim review
        return f"unavailable ({type(e).__name__})"
    inj = r["injection"] or {}
    head = f"prompts={inj.get('prompts', 0)} matched={inj.get('matched', 0)} fp_neg={r['replay']['false_positives']}"
    lines = [head] + [f"- [{x['kind']}/{x['lever']}] {x['msg']}" for x in r["findings"][:5]]
    return tokens.trim("\n".join(lines), max_tokens)


def render_text(r: dict[str, Any]) -> str:
    b, rp, inj = r["budget"], r["replay"], r["injection"]
    out = [f"shim review ({r['days']}d)",
           f"budget: rendered worst-case {b['rendered_worst_case_tokens']}/{b['cap']} tokens "
           f"(untrimmed {b['untrimmed_worst_case_tokens']}); priority-dropped: {', '.join(b['dropped_worst_case']) or 'none'}; "
           f"over-40: {', '.join(b['over']) or 'none'}",
           f"replay: FP on negatives={rp['false_positives']} negated_fired={rp['negated_fired']} skipped_rows={rp['skipped_rows']}"]
    for iid, c in rp["intents"].items():
        out.append(f"  {iid}: P={c['precision']} R={c['recall']} (pos={c['n_pos']})")
    out.append("injections: " + (f"{inj['prompts']} prompts, {inj['matched']} matched, fired={inj['fired']}" if inj else "no log"))
    out.append("findings:" if r["findings"] else "findings: none")
    out += [f"  [{x['kind']}/{x['lever']}] {x['msg']}" for x in r["findings"]]
    return "\n".join(out)
