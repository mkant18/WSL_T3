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


def _prf(tp: int, fp: int, fn: int) -> tuple[float | None, float | None]:
    p = tp / (tp + fp) if (tp + fp) else None
    rc = tp / (tp + fn) if (tp + fn) else None
    return (None if p is None else round(p, 2)), (None if rc is None else round(rc, 2))


def replay(rules: dict[str, Any], rows: list[dict[str, Any]] | None = None, *, corpus_path: Path | None = None) -> dict[str, Any]:
    """Offline Layer-1 replay. Rows for intents absent from `rules` are skipped (dormant fixtures).

    Disabled intents (shadow) are evaluated as if enabled, reported with `shadow: True`, and never produce failing
    findings or count toward `negated_fired`/`false_positives`; their negated fires go to `shadow_negated_fired`."""
    if rows is None:
        rows = load_corpus(corpus_path)
    shadow_ids = {i for i, v in rules["intents"].items() if not v.get("enabled", True)}
    all_on = {**rules, "intents": {i: {**v, "enabled": True} for i, v in rules["intents"].items()}}
    per: dict[str, dict[str, int]] = {}
    skipped = 0
    negated_fired = shadow_negated = 0
    for r in rows:
        iid = str(r.get("intent", "")).split(":")[0]
        if iid not in rules["intents"]:
            skipped += 1
            continue
        shadow = iid in shadow_ids
        res = prompt_shim.evaluate(r["text"], rules=all_on if shadow else rules, offline=True, mode_override="off")
        hit = iid in res["l1_intents"]
        held = r.get("split") == "held"
        c = per.setdefault(iid, {"tp": 0, "fp": 0, "fn": 0, "tn": 0, "htp": 0, "hfp": 0, "hfn": 0, "htn": 0})
        pos = r["label"] == "pos"
        key = ("tp" if hit else "fn") if pos else ("fp" if hit else "tn")
        c[key] += 1
        if held:
            c["h" + key] += 1
        if not pos and r["label"] == "negated" and hit:
            if shadow:
                shadow_negated += 1
            else:
                negated_fired += 1
    out = {}
    for iid, c in per.items():
        p, rc = _prf(c["tp"], c["fp"], c["fn"])
        hp, hr = _prf(c["htp"], c["hfp"], c["hfn"])
        out[iid] = {**c, "n_pos": c["tp"] + c["fn"], "precision": p, "recall": rc,
                    "held_pos": c["htp"] + c["hfn"], "held_precision": hp, "held_recall": hr,
                    "shadow": iid in shadow_ids}
    live = [c for i, c in per.items() if i not in shadow_ids]
    return {"intents": out, "false_positives": sum(c["fp"] for c in live),
            "negated_fired": negated_fired, "shadow_negated_fired": shadow_negated, "skipped_rows": skipped}


def _is_assistant_reply_compliant(text: str) -> bool:
    return (text or "").lstrip().lower().startswith("active practices:")


def compliance(events: list[dict[str, Any]], *, assistant_replies: dict[str, list[str]] | None = None,
               db_path: Path | None = None, projects_dir: Path | None = None) -> dict[str, Any]:
    """Share of injected turns whose post-injection assistant reply opens with `Active practices:`.

    Replies come from `assistant_replies` (session_id -> replies aligned with that session's injected turns), else a
    `shim_assistant_replies(session_id, turn_sha, text)` table in `db_path`, else local Claude session transcripts.
    Unavailable data yields checked_turns=0 (fail-open)."""
    injected: dict[str, list[dict[str, Any]]] = {}
    for e in events:
        sid = str(e.get("session_id") or "")
        if sid and int(e.get("tokens") or 0) > 0:
            injected.setdefault(sid, []).append(e)
    replies = assistant_replies
    if replies is None:
        try:
            replies = _replies_from_db(db_path, injected) if db_path else None
            if replies is None:
                replies = _replies_from_transcripts(injected, projects_dir)
        except Exception:  # noqa: BLE001 - metric must never fail the review
            replies = {}
    checked = compliant = 0
    for sid, evs in injected.items():
        for text in (replies or {}).get(sid, [])[:len(evs)]:
            if not text:
                continue  # no reply found for this turn: not checked
            checked += 1
            compliant += _is_assistant_reply_compliant(text)
    return {"checked_turns": checked, "compliant_turns": compliant,
            "rate": round(compliant / checked, 2) if checked else None}


def _replies_from_db(db_path: Path | None, injected: dict[str, list[dict[str, Any]]]) -> dict[str, list[str]] | None:
    import sqlite3
    if not db_path or not Path(db_path).is_file():
        return None
    conn = sqlite3.connect(str(db_path), timeout=1.0)
    try:
        out: dict[str, list[str]] = {}
        for sid, evs in injected.items():
            rows = dict(conn.execute("SELECT turn_sha, text FROM shim_assistant_replies WHERE session_id = ?", (sid,)).fetchall())
            out[sid] = [rows.get(str(e.get("turn_sha")), "") for e in evs]
        return out
    except sqlite3.Error:
        return None
    finally:
        conn.close()


def _replies_from_transcripts(injected: dict[str, list[dict[str, Any]]], projects_dir: Path | None) -> dict[str, list[str]]:
    """First assistant text after each user prompt, keyed by the same turn_sha the injection log records."""
    import hashlib
    root = Path(projects_dir) if projects_dir else Path.home() / ".claude" / "projects"
    out: dict[str, list[str]] = {}
    if not root.is_dir():
        return out
    for sid, evs in injected.items():
        files = list(root.glob(f"*/{sid}.jsonl"))
        if not files:
            continue
        by_sha: dict[str, str] = {}
        pending: str | None = None
        for line in files[0].read_text(errors="replace").splitlines():
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            msg = entry.get("message") if isinstance(entry.get("message"), dict) else {}
            content = msg.get("content")
            if entry.get("type") == "user" and isinstance(content, str):
                pending = hashlib.sha1(content.encode("utf-8", "replace")).hexdigest()[:12]
            elif entry.get("type") == "assistant" and pending is not None:
                texts = [b.get("text", "") for b in (content or []) if isinstance(b, dict) and b.get("type") == "text"] \
                    if isinstance(content, list) else [str(content or "")]
                reply = "".join(texts)
                if reply:  # thinking / tool_use-only entries keep the prompt pending until the text block arrives
                    by_sha.setdefault(pending, reply)
                    pending = None
        out[sid] = [by_sha.get(str(e.get("turn_sha")), "") for e in evs]
    return out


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


COMPLIANCE_MIN_TURNS = 10
COMPLIANCE_MIN_RATE = 0.60


def findings(b: dict, rp: dict | None, inj: dict | None, eff: dict | None, rules: dict[str, Any],
             comp: dict | None = None) -> list[dict[str, str]]:
    """Ranked, one-line improvement candidates. lever follows ROADMAP: hook > skill > instruction."""
    f: list[dict[str, str]] = []
    for k in b["over"]:
        f.append({"kind": "budget", "target": k, "lever": "instruction",
                  "msg": f"{k} is {b['practice_tokens'][k]} tokens (> {PRACTICE_MAX_TOKENS}); trim"})
    for iid in b["over_cap_intents"]:
        f.append({"kind": "budget", "target": iid, "lever": "instruction",
                  "msg": f"{iid} untrimmed worst-case {b['per_intent_tokens'][iid]} > cap {b['cap']}; trim or split its practices"})
    if b["dropped_worst_case"]:
        ids = b["dropped_worst_case"]
        f.append({"kind": "budget", "target": "dropped_practices", "lever": "instruction",
                  "msg": f"{len(ids)} enabled practice(s) priority-dropped from worst-case injection "
                         f"(untrimmed {b['untrimmed_worst_case_tokens']} > cap {b['cap']}): {', '.join(ids)}"})
    if b["rendered_worst_case_tokens"] > b["cap"]:
        f.append({"kind": "budget", "target": "injection", "lever": "instruction",
                  "msg": f"rendered worst-case injection {b['rendered_worst_case_tokens']} > cap {b['cap']}"})
    for k in b["truncated"]:
        f.append({"kind": "budget", "target": k, "lever": "instruction",
                  "msg": f"{k} is cut mid-sentence in the rendered injection"})
    if comp and comp["checked_turns"] >= COMPLIANCE_MIN_TURNS and comp["rate"] is not None \
            and comp["rate"] < COMPLIANCE_MIN_RATE:
        f.append({"kind": "compliance", "target": "active_practices_line", "lever": "instruction",
                  "msg": f"{comp['compliant_turns']}/{comp['checked_turns']} injected replies open with 'Active practices:' "
                         f"(< {COMPLIANCE_MIN_RATE:.0%}); tighten the injected instruction wording"})
    if rp:
        for iid, c in rp["intents"].items():
            if c.get("shadow"):
                continue  # shadow intents are dormant: report, never fail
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
    rank = {"effect": 0, "compliance": 1, "replay": 2, "suppression": 3, "budget": 4, "dead": 5, "data": 6}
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
    comp = compliance(rows, db_path=prompt_shim.cache_path()) if rows else compliance([])
    return {"days": days, "budget": b, "replay": rp, "injection": inj, "effect": eff, "compliance": comp,
            "findings": findings(b, rp, inj, eff, rules, comp)}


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
        tag = " [shadow]" if c.get("shadow") else ""
        out.append(f"  {iid}{tag}: P={c['precision']} R={c['recall']} (pos={c['n_pos']}) "
                   f"held=P{c['held_precision']}/R{c['held_recall']} (pos={c['held_pos']})")
    comp = r.get("compliance") or {}
    rate = "n/a" if comp.get("rate") is None else f"{comp['rate']:.0%}"
    out.append(f"compliance: {rate} ({comp.get('compliant_turns', 0)}/{comp.get('checked_turns', 0)} checked turns)")
    out.append("injections: " + (f"{inj['prompts']} prompts, {inj['matched']} matched, fired={inj['fired']}" if inj else "no log"))
    out.append("findings:" if r["findings"] else "findings: none")
    out += [f"  [{x['kind']}/{x['lever']}] {x['msg']}" for x in r["findings"]]
    return "\n".join(out)
