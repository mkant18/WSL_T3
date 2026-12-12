"""Deterministic prompt-shim review (0 LLM tokens): budget lint, corpus replay, injection log stats, per-practice effect.

Feeds `wsl-t3 shim review` and the SHIM block of `wsl-t3 audit --prepare`. Reads only local state; never logs or emits prompt text.
"""
from __future__ import annotations

import json
import math
import re
import time
from pathlib import Path
from typing import Any

from . import prompt_shim, tokens

# End-of-reply skips line the ponytail instruction asks for (e.g. "Skips: ...", "- Skipped: ...").
_SKIPS_LINE = re.compile(r"^\s*(?:[-*]\s+)?\**skip(?:s|ped)?\**\s*:", re.IGNORECASE)


def _num(v: Any) -> float:
    """Telemetry numbers are untrusted: anything that is not a finite number counts as zero."""
    try:
        f = float(v or 0)
    except (TypeError, ValueError):
        return 0.0
    return f if math.isfinite(f) else 0.0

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


def _variants(p: dict[str, Any]) -> list[str]:
    """Every instruction wording a practice can render (base plus any ponytail level variants)."""
    return [p["instruction"], *(v for v in (p.get("levels") or {}).values())]


def _scenario(rules: dict[str, Any], intent_ids: list[str]) -> dict[str, Any]:
    """Worst-case injection for these intents: their practices + every always_on + every cwd-scoped practice
    (cwd assumed to match, no opt-outs, longest ponytail wording), rendered untrimmed and at the real cap."""
    prac, cap = rules["practices"], rules["max_injected_tokens"]
    ids: list[str] = []
    for iid in intent_ids:
        ids += [k for k in rules["intents"][iid]["practices"] if k in prac]
    ids += [k for k, p in prac.items() if p.get("always_on") or p.get("cwd_re")]
    ids = [k for k in dict.fromkeys(ids) if prac[k].get("enabled", True)]
    cands = [dict(prac[k], id=k, instruction=max(_variants(prac[k]), key=tokens.count)) for k in ids]
    hints = prompt_shim.dedupe_hints(h for iid in intent_ids for h in rules["intents"][iid].get("skill_hints", []))
    full = prompt_shim.render_injection(intent_ids, cands, 10**6, hints)
    packed = prompt_shim.pack_practices(intent_ids, cands, cap, hints)
    rendered = prompt_shim._render_block(intent_ids, packed, hints) if packed else ""
    kept = {p["id"] for p in packed}
    return {
        "untrimmed": tokens.count(full) if cands else 0,
        "rendered": tokens.count(rendered) if rendered else 0,
        "dropped": [p["id"] for p in cands if p["id"] not in kept],
        "truncated": [p["id"] for p in packed if f"- {p['title']}: {p['instruction']}" not in rendered],
        "ellipsis": "..." in full or "..." in rendered,
    }


def budget(rules: dict[str, Any]) -> dict[str, Any]:
    """Static budget lint over the injections that can actually co-occur (never the whole catalog at once):
    (a) every practice wording is <= PRACTICE_MAX_TOKENS;
    (b) each enabled intent alone, plus always_on and cwd-scoped practices, fits `cap` with no priority drop or "...";
    (c) the worst pair of enabled intents, plus always_on and cwd-scoped practices, fits `cap` the same way.
    The no-intent case (`(always_on)`: always_on + cwd-scoped only) is checked with the singles."""
    prac, cap = rules["practices"], rules["max_injected_tokens"]
    per = {k: max(tokens.count(t) for t in _variants(p)) for k, p in prac.items()}
    over = sorted(k for k, n in per.items() if n > PRACTICE_MAX_TOKENS)
    live = [i for i, v in rules["intents"].items() if v.get("enabled", True)]
    singles = {"(always_on)": _scenario(rules, [])}
    singles.update({i: _scenario(rules, [i]) for i in live})
    pairs = {f"{a}+{b}": _scenario(rules, [a, b]) for n, a in enumerate(live) for b in live[n + 1:]}
    every = {**singles, **pairs}
    worst_pair = max(pairs, key=lambda k: pairs[k]["untrimmed"], default=None)
    dropped = sorted({d for sc in every.values() for d in sc["dropped"]})
    return {
        "practice_tokens": per,
        "over": over,
        "over_40_practices": over,
        "cap": cap,
        "per_intent_tokens": {k: sc["untrimmed"] for k, sc in singles.items()},
        "over_cap_intents": sorted(k for k, sc in singles.items() if sc["untrimmed"] > cap),
        "per_intent_dropped": {k: sc["dropped"] for k, sc in singles.items() if sc["dropped"]},
        "worst_single": max(singles, key=lambda k: singles[k]["untrimmed"]),
        "worst_single_tokens": max(sc["untrimmed"] for sc in singles.values()),
        "worst_pair": worst_pair,
        "worst_pair_tokens": pairs[worst_pair]["untrimmed"] if worst_pair else 0,
        "per_pair_tokens": {k: sc["untrimmed"] for k, sc in pairs.items()},
        "over_cap_pairs": sorted(k for k, sc in pairs.items() if sc["untrimmed"] > cap),
        "dropped_pairs": {k: sc["dropped"] for k, sc in pairs.items() if sc["dropped"]},
        "untrimmed_worst_case_tokens": max(sc["untrimmed"] for sc in every.values()),
        "worst_case_tokens": max(sc["untrimmed"] for sc in every.values()),
        "rendered_worst_case_tokens": max(sc["rendered"] for sc in every.values()),
        "dropped_worst_case": dropped,
        "ellipsis": sorted(k for k, sc in every.items() if sc["ellipsis"]),
        "truncated": sorted({t for sc in every.values() for t in sc["truncated"]}),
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
               db_path: Path | None = None, projects_dir: Path | None = None,
               sources: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Share of injected turns whose post-injection assistant reply opens with `Active practices:`.

    Replies come from `assistant_replies` (session_id -> replies aligned with that session's injected turns), else a
    `shim_assistant_replies(session_id, turn_sha, text)` table in `db_path`, else local host transcripts
    (Claude, Codex, Pi, Antigravity/T3 via configured globs).
    Unavailable data yields checked_turns=0 (fail-open)."""
    injected: dict[str, list[dict[str, Any]]] = {}
    for e in events:
        sid = str(e.get("session_id") or "")
        if sid and _num(e.get("tokens")) > 0:
            injected.setdefault(sid, []).append(e)
    replies = assistant_replies
    if replies is None:
        try:
            replies = _replies_from_db(db_path, injected) if db_path else None
            if replies is None:
                replies = _replies_from_transcripts(injected, projects_dir, sources)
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


# Default transcript globs per host (claude is resolved via `projects_dir`/`*/<sid>.jsonl`). Overridable per host with
# WSL_T3_TELEMETRY_<HOST>_GLOB or telemetry.sources entries; hosts without a standard path (antigravity, t3) are env-only.
_HOST_DEFAULT_GLOBS = {"codex": "~/.codex/sessions/**/*.jsonl", "pi": "~/.pi/agent/sessions/**/*.jsonl"}
_HOST_ORDER = ("claude", "codex", "pi", "antigravity", "t3")


def _host_globs(sources: list[dict[str, Any]] | None) -> dict[str, str]:
    import os
    out = dict(_HOST_DEFAULT_GLOBS)
    for s in sources or []:
        if isinstance(s, dict) and s.get("host") and s.get("glob"):
            out[str(s["host"])] = str(s["glob"])
    for h in _HOST_ORDER[1:]:
        if os.environ.get(f"WSL_T3_TELEMETRY_{h.upper()}_GLOB"):
            out[h] = os.environ[f"WSL_T3_TELEMETRY_{h.upper()}_GLOB"]
    return out


def _find_by_name(pattern: str, sids: set[str]) -> dict[str, Path]:
    """One glob walk (no file opens); a session file is one whose name contains the session id."""
    import glob
    import os
    found: dict[str, Path] = {}
    for f in glob.iglob(os.path.expanduser(pattern), recursive=True):
        name = os.path.basename(f)
        for sid in sids:
            if sid in name and sid not in found:
                found[sid] = Path(f)
    return found


def _blocks_text(content: Any, kinds: tuple[str, ...]) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") in kinds
                       and isinstance(b.get("text"), str))
    return ""


def _turn_pair(entry: dict[str, Any]) -> tuple[str, str] | None:
    """(role, text) for one transcript record across hosts, else None. Claude `{type, message}`, Codex
    `{type: response_item, payload: {type: message, role, content}}`, Pi/Antigravity/T3 `{message: {role, content}}`
    or flat `{role, content}`. Tool-use / thinking-only entries yield empty assistant text (prompt stays pending)."""
    msg = entry.get("message") if isinstance(entry.get("message"), dict) else None
    if entry.get("type") == "response_item" and isinstance(entry.get("payload"), dict):
        pl = entry["payload"]
        if pl.get("type") != "message":
            return None
        msg = pl
    elif msg is None and isinstance(entry.get("role"), str):
        msg = entry
    if msg is None:
        return None
    role = msg.get("role") or entry.get("type")
    content = msg.get("content")
    if role == "user":
        # a user turn carrying only tool_result blocks is not a prompt
        return ("user", _blocks_text(content, ("text", "input_text"))) if content is not None else None
    if role == "assistant":
        if isinstance(content, list):
            return ("assistant", _blocks_text(content, ("text", "output_text")))
        return ("assistant", str(content or ""))
    return None


def _shas_from_transcript(path: Path) -> dict[str, str]:
    """turn_sha -> first assistant text after that user prompt. Unreadable file / malformed lines fail open."""
    import hashlib
    by_sha: dict[str, str] = {}
    pending: str | None = None
    try:
        lines = path.read_text(errors="replace").splitlines()
    except OSError:
        return by_sha
    for line in lines:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        pair = _turn_pair(entry) if isinstance(entry, dict) else None
        if not pair:
            continue
        role, text = pair
        if role == "user":
            if text:
                pending = hashlib.sha1(text.encode("utf-8", "replace")).hexdigest()[:12]
        elif pending is not None and text:  # thinking / tool_use-only entries keep the prompt pending
            by_sha.setdefault(pending, text)
            pending = None
    return by_sha


def _replies_from_transcripts(injected: dict[str, list[dict[str, Any]]], projects_dir: Path | None,
                              sources: list[dict[str, Any]] | None = None) -> dict[str, list[str]]:
    """First assistant text after each user prompt, keyed by the same turn_sha the injection log records.

    Claude: `<projects_dir>/*/<sid>.jsonl`. Other hosts (codex, pi, antigravity, t3): files whose name contains the
    session id under the host's glob (see `_host_globs`). An event's `host` narrows the search; unknown host tries all.
    Hosts without a configured glob, and sessions without a file, are skipped (fail-open)."""
    out: dict[str, list[str]] = {}
    if not injected:
        return out
    paths: dict[str, Path] = {}
    root = Path(projects_dir) if projects_dir else Path.home() / ".claude" / "projects"
    claude_ok = root.is_dir()
    globs = _host_globs(sources)
    for sid, evs in injected.items():
        hosts = {str(e.get("host") or "") for e in evs}
        if claude_ok and (hosts & {"", "claude"}):
            hit = next(iter(root.glob(f"*/{sid}.jsonl")), None)
            if hit:
                paths[sid] = hit
    for host in _HOST_ORDER[1:]:
        want = {sid for sid, evs in injected.items() if sid not in paths
                and ({str(e.get("host") or "") for e in evs} & {"", host})}
        if want and host in globs:
            paths.update(_find_by_name(globs[host], want))
    for sid, evs in injected.items():
        if sid in paths:
            by_sha = _shas_from_transcript(paths[sid])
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
        if isinstance(r, dict) and _num(r.get("ts")) >= since_ts:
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
ADHERENCE_MIN_TURNS = 5
ADHERENCE_MIN_RATE = 0.40
SILENT_GAP_MIN_EXPECTED = 3

# Behavioral adherence probes: check whether an injected element was ACTUALLY used in the turn,
# not just echoed in `Active practices:`. Each probe receives (reply_text, tool_names_in_order).
_SHELL_TOOLS = frozenset({"bash", "run_command", "exec_command", "shell", "terminal"})
_EDIT_TOOLS = frozenset({"edit", "write", "write_file", "edit_file", "notebookedit", "apply_patch"})
_SUBAGENT_TOOLS = frozenset({"agent", "task", "invoke_subagent", "spawn_agent", "delegate_task"})


def _tool_lc(name: str) -> str:
    return (name or "").strip().lower()


def _probe_adherence(element: str, reply_text: str, tools: list[str]) -> bool | None:
    """Return True/False when a deterministic behavioral signal applies to `element`, else None."""
    tl = [_tool_lc(t) for t in tools]
    if element == "docs_before_api":
        return any("context7" in t or "resolve-library-id" in t or "query-docs" in t for t in tl)
    if element in ("skill_router_discipline", "skill_hints"):
        called_route = [i for i, t in enumerate(tl) if "skill_route" in t]
        called_load = [i for i, t in enumerate(tl) if "skill_load" in t or t == "skill"]
        if element == "skill_router_discipline":
            if called_load and not called_route:
                return False
            return bool(called_route) and (not called_load or called_route[0] < called_load[0])
        return bool(called_route or called_load)
    if element == "prove_it_works":
        return any(t in _SHELL_TOOLS or t.endswith("_command") for t in tl)
    if element == "repro_first":
        first_edit = next((i for i, t in enumerate(tl) if t in _EDIT_TOOLS), None)
        first_shell = next((i for i, t in enumerate(tl) if t in _SHELL_TOOLS), None)
        if first_edit is None and first_shell is None:
            return False
        return first_shell is not None and (first_edit is None or first_shell < first_edit)
    if element == "fresh_context_review":
        return any(t in _SUBAGENT_TOOLS or "subagent" in t for t in tl)
    if element == "ui_real_browser":
        return any(any(k in t for k in ("browser", "preview_", "screenshot", "playwright")) for t in tl)
    if element == "ponytail_default":
        tail = [ln for ln in (reply_text or "").splitlines() if ln.strip()][-3:]
        return _is_assistant_reply_compliant(reply_text) or any(_SKIPS_LINE.match(ln) for ln in tail)
    return None


def _turn_tool_names(entry: dict[str, Any]) -> list[str]:
    """Extract ordered tool names from one assistant transcript record across hosts."""
    msg = entry.get("message") if isinstance(entry.get("message"), dict) else None
    if entry.get("type") == "response_item" and isinstance(entry.get("payload"), dict):
        pl = entry["payload"]
        if pl.get("type") in ("function_call", "custom_tool_call") and pl.get("name"):
            return [str(pl["name"])]
        if pl.get("type") == "message":
            msg = pl
    elif msg is None and isinstance(entry.get("role"), str):
        msg = entry
    if not isinstance(msg, dict):
        return []
    content = msg.get("content")
    out: list[str] = []
    if isinstance(content, list):
        for b in content:
            if isinstance(b, dict) and b.get("type") in ("tool_use", "toolCall", "function_call") and b.get("name"):
                out.append(str(b["name"]))
    return out


def _turn_traces_from_transcript(path: Path) -> dict[str, dict[str, Any]]:
    """turn_sha -> {'reply': first_assistant_text, 'tools': [ordered tool names in turn], 'prompt': user_text}."""
    import hashlib
    by_sha: dict[str, dict[str, Any]] = {}
    current_sha: str | None = None
    try:
        lines = path.read_text(errors="replace").splitlines()
    except OSError:
        return by_sha
    for line in lines:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict):
            continue
        tools = _turn_tool_names(entry)
        if tools and current_sha is not None and current_sha in by_sha:
            by_sha[current_sha]["tools"].extend(tools)
        pair = _turn_pair(entry)
        if not pair:
            continue
        role, text = pair
        if role == "user":
            if text:
                sha = hashlib.sha1(text.encode("utf-8", "replace")).hexdigest()[:12]
                current_sha = sha
                by_sha.setdefault(sha, {"reply": "", "tools": [], "prompt": text})
        elif role == "assistant" and current_sha is not None and current_sha in by_sha:
            if text and not by_sha[current_sha]["reply"]:
                by_sha[current_sha]["reply"] = text
    return by_sha


def _session_id_from_path(path: Path) -> str:
    stem = path.stem
    return stem


def _discover_transcripts(projects_dir: Path | None = None, sources: list[dict[str, Any]] | None = None,
                          since_ts: float = 0.0, max_files_per_host: int = 30) -> dict[str, list[Path]]:
    """Bounded discovery of recent local host transcripts (offline, fail-open)."""
    import glob
    import os
    found: dict[str, list[Path]] = {}
    root = Path(projects_dir) if projects_dir else Path.home() / ".claude" / "projects"
    if root.is_dir():
        cfiles = []
        for p in root.glob("*/*.jsonl"):
            try:
                mt = p.stat().st_mtime
                if mt >= since_ts:
                    cfiles.append((mt, p))
            except OSError:
                continue
        cfiles.sort(reverse=True)
        if cfiles:
            found["claude"] = [p for _, p in cfiles[:max_files_per_host]]
    globs = _host_globs(sources)
    for host in _HOST_ORDER[1:]:
        pat = globs.get(host)
        if not pat:
            continue
        hfiles = []
        for f in glob.iglob(os.path.expanduser(pat), recursive=True):
            p = Path(f)
            try:
                mt = p.stat().st_mtime
                if mt >= since_ts:
                    hfiles.append((mt, p))
            except OSError:
                continue
        hfiles.sort(reverse=True)
        if hfiles:
            found[host] = [p for _, p in hfiles[:max_files_per_host]]
    return found


def silent_hook_gaps(cfg: dict, rows: list[dict[str, Any]], rules: dict[str, Any], *,
                     since_ts: float = 0.0, projects_dir: Path | None = None,
                     sources: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Detect turns in synced transcripts where the shim SHOULD have fired (offline Layer-1 / always_on)
    but no matching (session_id, turn_sha) was logged in shim_inject.jsonl (silent hook gap)."""
    logged_pairs = {(str(r.get("session_id") or ""), str(r.get("turn_sha") or "")) for r in rows}
    logged_shas = {(str(r.get("host") or ""), str(r.get("turn_sha") or "")) for r in rows if r.get("turn_sha")}
    transcripts = _discover_transcripts(projects_dir, sources or (cfg.get("telemetry") or {}).get("sources"), since_ts=since_ts)
    per_host: dict[str, dict[str, Any]] = {}
    for host, paths in transcripts.items():
        expected = logged = 0
        for p in paths:
            sid = _session_id_from_path(p)
            traces = _turn_traces_from_transcript(p)
            for sha, tr in traces.items():
                prompt = tr.get("prompt") or ""
                if not prompt.strip():
                    continue
                ev = prompt_shim.evaluate(prompt, rules=rules, offline=True, mode_override="off")
                if not ev.get("matched"):
                    continue
                expected += 1
                if (sid, sha) in logged_pairs or (host, sha) in logged_shas:
                    logged += 1
        rate = round(logged / expected, 2) if expected else None
        per_host[host] = {
            "sessions_scanned": len(paths),
            "expected": expected,
            "logged": logged,
            "missing": max(0, expected - logged),
            "delivery_rate": rate,
        }
    return {"hosts": per_host}


def element_utilization_and_adherence(cfg: dict, rows: list[dict[str, Any]], rules: dict[str, Any], *,
                                      projects_dir: Path | None = None,
                                      sources: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Full element utilization (intents, practices, skill_hints, hosts, ponytail levels, budget drops, Jev)
    plus behavioral adherence probes joined against local transcripts."""
    non_triv = [r for r in rows if r.get("source") != "trivial"]
    by_host: dict[str, int] = {}
    by_intent: dict[str, int] = {}
    by_practice: dict[str, int] = {}
    by_hint: dict[str, int] = {}
    by_ponytail: dict[str, int] = {}
    by_dropped: dict[str, int] = {}
    jev_stats = {"called": 0, "cache_hit": 0, "degraded": 0}
    injected_by_sid: dict[str, list[dict[str, Any]]] = {}

    for r in non_triv:
        h = str(r.get("host") or "unknown")
        by_host[h] = by_host.get(h, 0) + 1
        pl = str(r.get("ponytail_level") or "full")
        by_ponytail[pl] = by_ponytail.get(pl, 0) + 1
        if r.get("jev_called"):
            jev_stats["called"] += 1
        if r.get("jev_cache") == "hit":
            jev_stats["cache_hit"] += 1
        if r.get("jev_degraded"):
            jev_stats["degraded"] += 1
        for iid in r.get("intents") or []:
            by_intent[iid] = by_intent.get(iid, 0) + 1
        for pid in r.get("practices") or []:
            by_practice[pid] = by_practice.get(pid, 0) + 1
        for sh in r.get("skill_hints") or []:
            by_hint[sh] = by_hint.get(sh, 0) + 1
        for dr in r.get("budget_dropped") or []:
            by_dropped[dr] = by_dropped.get(dr, 0) + 1
        sid = str(r.get("session_id") or "")
        if sid and _num(r.get("tokens")) > 0:
            injected_by_sid.setdefault(sid, []).append(r)

    # Locate transcripts for injected sessions and run behavioral adherence probes.
    adherence_counts: dict[str, dict[str, int]] = {}
    paths: dict[str, Path] = {}
    root = Path(projects_dir) if projects_dir else Path.home() / ".claude" / "projects"
    globs = _host_globs(sources or (cfg.get("telemetry") or {}).get("sources"))
    if root.is_dir():
        for sid, evs in injected_by_sid.items():
            hosts = {str(e.get("host") or "") for e in evs}
            if hosts & {"", "claude"}:
                hit = next(iter(root.glob(f"*/{sid}.jsonl")), None)
                if hit:
                    paths[sid] = hit
    for host in _HOST_ORDER[1:]:
        want = {sid for sid, evs in injected_by_sid.items() if sid not in paths
                and ({str(e.get("host") or "") for e in evs} & {"", host})}
        if want and host in globs:
            paths.update(_find_by_name(globs[host], want))

    for sid, evs in injected_by_sid.items():
        if sid not in paths:
            continue
        traces = _turn_traces_from_transcript(paths[sid])
        for e in evs:
            tr = traces.get(str(e.get("turn_sha") or ""))
            if not tr or (not tr.get("reply") and not tr.get("tools")):
                continue
            elems = list(e.get("practices") or [])
            if e.get("skill_hints"):
                elems.append("skill_hints")
            for el in dict.fromkeys(elems):
                verdict = _probe_adherence(el, tr.get("reply", ""), tr.get("tools", []))
                if verdict is None:
                    continue
                c = adherence_counts.setdefault(el, {"checked": 0, "adhered": 0})
                c["checked"] += 1
                if verdict:
                    c["adhered"] += 1

    adherence = {
        el: {**c, "rate": round(c["adhered"] / c["checked"], 2) if c["checked"] else None}
        for el, c in sorted(adherence_counts.items())
    }
    en_intents = [k for k, v in rules["intents"].items() if v.get("enabled", True)]
    en_practices = [k for k, v in rules["practices"].items() if v.get("enabled", True)]
    return {
        "prompts": len(non_triv),
        "by_host": by_host,
        "by_intent": by_intent,
        "by_practice": by_practice,
        "by_skill_hint": by_hint,
        "by_ponytail_level": by_ponytail,
        "budget_dropped": by_dropped,
        "jev": jev_stats,
        "never_fired_intents": sorted(k for k in en_intents if not by_intent.get(k)),
        "never_fired_practices": sorted(k for k in en_practices if not by_practice.get(k)),
        "adherence": adherence,
    }


def coverage_audit(rules: dict[str, Any], corpus_rows: list[dict[str, Any]] | None = None,
                   corpus_path: Path | None = None) -> dict[str, Any]:
    """Deterministic completeness gate: prove every enabled shim element is reachable, testable, and works."""
    rows = load_corpus(corpus_path) if corpus_rows is None else corpus_rows
    pos_by_intent: dict[str, int] = {}
    neg_by_intent: dict[str, int] = {}
    for r in rows:
        iid = str(r.get("intent", "")).split(":")[0]
        if r.get("label") == "pos":
            pos_by_intent[iid] = pos_by_intent.get(iid, 0) + 1
        else:
            neg_by_intent[iid] = neg_by_intent.get(iid, 0) + 1

    en_intents = [k for k, v in rules["intents"].items() if v.get("enabled", True)]
    en_practices = [k for k, v in rules["practices"].items() if v.get("enabled", True)]
    missing_pos = sorted(k for k in en_intents if pos_by_intent.get(k, 0) < 1)
    missing_neg = sorted(k for k in en_intents if neg_by_intent.get(k, 0) < 1)

    # Every enabled practice must be reachable via an enabled intent, always_on, or cwd_patterns.
    reachable = {
        pid
        for iid in en_intents
        for pid in rules["intents"][iid].get("practices", [])
    } | {
        pid
        for pid, p in rules["practices"].items()
        if p.get("enabled", True) and (p.get("always_on") or p.get("cwd_re"))
    }
    orphan_practices = sorted(pid for pid in en_practices if pid not in reachable)

    # Verify cwd_patterns practices trigger on matching cwd and stay silent on non-matching cwd.
    cwd_failures = []
    for pid, p in rules["practices"].items():
        if not (p.get("enabled", True) and p.get("cwd_re")):
            continue
        hit_yes = prompt_shim.evaluate("Create a plan to refactor auth", rules=rules, offline=True, mode_override="off", cwd="/home/dev/wsl_t3")
        hit_no = prompt_shim.evaluate("Create a plan to refactor auth", rules=rules, offline=True, mode_override="off", cwd="/tmp/unrelated_repo")
        if pid not in hit_yes["active_practices"] or pid in hit_no["active_practices"]:
            cwd_failures.append(pid)

    # Verify ponytail levels render distinct instructions and `off` suppresses ponytail_default.
    ponytail_failures = []
    if prompt_shim.PONYTAIL_ID in rules["practices"] and rules["practices"][prompt_shim.PONYTAIL_ID].get("enabled", True):
        for lvl in prompt_shim.PONYTAIL_LEVELS:
            ev = prompt_shim.evaluate("Build a login feature for the app", rules=rules, offline=True, mode_override="off", ponytail_level=lvl)
            has_p = prompt_shim.PONYTAIL_ID in ev["active_practices"]
            if lvl == "off" and has_p:
                ponytail_failures.append("off_not_suppressed")
            elif lvl != "off" and not has_p:
                ponytail_failures.append(f"{lvl}_missing")

    # Verify all 5 host adapters produce valid host-schema outputs without crashing.
    host_failures = []
    test_payloads = {
        "claude": json.dumps({"prompt": "Create a plan for auth", "session_id": "verify-c", "cwd": "/tmp"}),
        "codex": json.dumps({"prompt": "Create a plan for auth", "session_id": "verify-x", "cwd": "/tmp"}),
        "antigravity": json.dumps({"lastUserInput": "Create a plan for auth", "invocationNum": 0, "session_id": "verify-a", "cwd": "/tmp"}),
        "hermes": json.dumps({"extra": {"user_message": "Create a plan for auth"}, "session_id": "verify-h", "cwd": "/tmp"}),
        "pi": json.dumps({"prompt": "Create a plan for auth", "session_id": "verify-p", "cwd": "/tmp"}),
    }
    import os
    import tempfile
    old_nolog = os.environ.get("WSL_T3_SHIM_NO_LOG")
    os.environ["WSL_T3_SHIM_NO_LOG"] = "1"
    try:
        with tempfile.TemporaryDirectory() as td:
            sdb = Path(td) / "sess.sqlite3"
            for host, raw in test_payloads.items():
                out = prompt_shim.handle_host_payload(host, raw, rules=rules, offline=True, session_db_path=sdb)
                ok = (
                    (host in ("claude", "codex") and bool((out.get("hookSpecificOutput") or {}).get("additionalContext")))
                    or (host == "antigravity" and bool(out.get("injectSteps")))
                    or (host == "hermes" and bool(out.get("context")))
                    or (host == "pi" and bool(out.get("text")))
                )
                if not ok:
                    host_failures.append(host)
    finally:
        if old_nolog is None:
            os.environ.pop("WSL_T3_SHIM_NO_LOG", None)
        else:
            os.environ["WSL_T3_SHIM_NO_LOG"] = old_nolog

    ok = not (missing_pos or missing_neg or orphan_practices or cwd_failures or ponytail_failures or host_failures)
    return {
        "ok": ok,
        "enabled_intents": len(en_intents),
        "enabled_practices": len(en_practices),
        "missing_corpus_pos": missing_pos,
        "missing_corpus_neg": missing_neg,
        "orphan_practices": orphan_practices,
        "cwd_failures": cwd_failures,
        "ponytail_failures": ponytail_failures,
        "host_adapter_failures": host_failures,
    }


def findings(b: dict, rp: dict | None, inj: dict | None, eff: dict | None, rules: dict[str, Any],
             comp: dict | None = None, gaps: dict | None = None, util: dict | None = None) -> list[dict[str, str]]:
    """Ranked, one-line improvement candidates. lever follows ROADMAP: hook > skill > instruction."""
    f: list[dict[str, str]] = []
    for k in b["over"]:
        f.append({"kind": "budget", "target": k, "lever": "instruction",
                  "msg": f"{k} is {b['practice_tokens'][k]} tokens (> {PRACTICE_MAX_TOKENS}); trim"})
    for iid in b["over_cap_intents"]:
        f.append({"kind": "budget", "target": iid, "lever": "instruction",
                  "msg": f"{iid} + always_on/cwd practices render {b['per_intent_tokens'][iid]} > cap {b['cap']}; "
                         f"trim or split its practices"})
    for pair in b["over_cap_pairs"]:
        f.append({"kind": "budget", "target": pair, "lever": "instruction",
                  "msg": f"intent pair {pair} + always_on/cwd practices render {b['per_pair_tokens'][pair]} > cap {b['cap']}; "
                         f"trim practices or skill_hints"})
    if b["dropped_worst_case"]:
        ids = b["dropped_worst_case"]
        f.append({"kind": "budget", "target": "dropped_practices", "lever": "instruction",
                  "msg": f"{len(ids)} enabled practice(s) priority-dropped from a single-intent or pair injection "
                         f"(worst {b['untrimmed_worst_case_tokens']} > cap {b['cap']}): {', '.join(ids)}"})
    for k in b["ellipsis"]:
        f.append({"kind": "budget", "target": k, "lever": "instruction",
                  "msg": f"rendered injection for {k} contains '...' (truncation marker); reword the practice or hint"})
    for k in b["truncated"]:
        f.append({"kind": "budget", "target": k, "lever": "instruction",
                  "msg": f"{k} is cut mid-sentence in the rendered injection"})
    for host, hs in ((gaps or {}).get("hosts") or {}).items():
        if hs.get("expected", 0) >= SILENT_GAP_MIN_EXPECTED and (hs.get("delivery_rate") or 0.0) < 0.5:
            f.append({"kind": "silent_gap", "target": host, "lever": "hook",
                      "msg": f"host '{host}' logged {hs['logged']}/{hs['expected']} expected shim triggers "
                             f"({(hs['delivery_rate'] or 0):.0%}); check hook wiring via `wsl-t3 sync`"})
    for el, ad in ((util or {}).get("adherence") or {}).items():
        if ad.get("checked", 0) >= ADHERENCE_MIN_TURNS and ad.get("rate") is not None and ad["rate"] < ADHERENCE_MIN_RATE:
            f.append({"kind": "adherence", "target": el, "lever": "instruction",
                      "msg": f"{el} behavioral adherence {ad['adhered']}/{ad['checked']} ({ad['rate']:.0%} < {ADHERENCE_MIN_RATE:.0%}); "
                             f"tighten instruction or promote to a hook"})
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
    rank = {"silent_gap": 0, "effect": 1, "adherence": 2, "compliance": 3, "replay": 4, "suppression": 5, "budget": 6, "dead": 7, "data": 8}
    return sorted(f, key=lambda x: rank.get(x["kind"], 9))


def utilization(cfg: dict, days: int = 14, rules_path: Path | None = None,
                projects_dir: Path | None = None) -> dict[str, Any]:
    """Full shim element utilization, host silent-gap detection, and behavioral adherence report."""
    rules = prompt_shim.load_rules(rules_path or prompt_shim.rules_path(cfg))
    since = 0.0 if days <= 0 else time.time() - days * 86400
    rows = read_injections(cfg, since)
    sources = (cfg.get("telemetry") or {}).get("sources")
    util = element_utilization_and_adherence(cfg, rows, rules, projects_dir=projects_dir, sources=sources)
    gaps = silent_hook_gaps(cfg, rows, rules, since_ts=since, projects_dir=projects_dir, sources=sources)
    return {"days": days, "utilization": util, "silent_gaps": gaps}


def render_utilization(u: dict[str, Any]) -> str:
    ut = u["utilization"]
    gaps = (u.get("silent_gaps") or {}).get("hosts") or {}
    out = [
        f"shim utilization ({u['days']}d) — {ut['prompts']} non-trivial logged turns",
        f"hosts: {ut['by_host'] or 'none'}",
        f"ponytail levels: {ut['by_ponytail_level'] or 'none'} | jev: {ut['jev']} | budget_dropped: {ut['budget_dropped'] or 'none'}",
        "host delivery (silent-gap check):",
    ]
    if gaps:
        for h, hs in sorted(gaps.items()):
            rate = "n/a" if hs["delivery_rate"] is None else f"{hs['delivery_rate']:.0%}"
            out.append(f"  {h:<12} {hs['logged']}/{hs['expected']} ({rate}) missing={hs['missing']} sessions={hs['sessions_scanned']}")
    else:
        out.append("  no local transcripts in window")
    out.append(f"intents fired: {ut['by_intent'] or 'none'}")
    if ut["never_fired_intents"]:
        out.append(f"  never fired intents: {', '.join(ut['never_fired_intents'])}")
    out.append(f"practices fired: {ut['by_practice'] or 'none'}")
    if ut["never_fired_practices"]:
        out.append(f"  never fired practices: {', '.join(ut['never_fired_practices'])}")
    out.append(f"skill hints emitted: {ut['by_skill_hint'] or 'none'}")
    out.append("behavioral adherence (tool/reply probes):")
    if ut["adherence"]:
        for el, ad in ut["adherence"].items():
            rate = "n/a" if ad["rate"] is None else f"{ad['rate']:.0%}"
            out.append(f"  {el:<26} {ad['adhered']}/{ad['checked']} ({rate})")
    else:
        out.append("  no matched transcript turns checked yet")
    return "\n".join(out)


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
    sources = (cfg.get("telemetry") or {}).get("sources")
    comp = compliance(rows, db_path=prompt_shim.cache_path(), sources=sources) if rows else compliance([])
    util = element_utilization_and_adherence(cfg, rows, rules, sources=sources) if rows else None
    gaps = silent_hook_gaps(cfg, rows, rules, since_ts=since, sources=sources) if rows else {"hosts": {}}
    return {"days": days, "budget": b, "replay": rp, "injection": inj, "effect": eff, "compliance": comp,
            "utilization": util, "silent_gaps": gaps, "findings": findings(b, rp, inj, eff, rules, comp, gaps, util)}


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
           f"budget: per-practice <= {PRACTICE_MAX_TOKENS} tokens; over-40: {', '.join(b['over']) or 'none'}",
           f"budget: single-intent worst-case {b['worst_single_tokens']}/{b['cap']} tokens ({b['worst_single']}); "
           f"over-cap: {', '.join(b['over_cap_intents']) or 'none'}",
           f"budget: pair worst-case {b['worst_pair_tokens']}/{b['cap']} tokens ({b['worst_pair'] or 'n/a'}); "
           f"over-cap: {', '.join(b['over_cap_pairs']) or 'none'}; "
           f"priority-dropped: {', '.join(b['dropped_worst_case']) or 'none'}; "
           f"ellipsis: {', '.join(b['ellipsis']) or 'none'}",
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
