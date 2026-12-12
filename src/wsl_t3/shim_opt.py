"""Closed-loop prompt-shim optimizer (SkillOpt-Sleep style). Zero LLM tokens spent here.

`prepare`   -> <=4k-token packet of failure-mode *summaries* (never raw held-out prompt text).
`apply_bounded_edits` -> structured, budgeted (L_t) edits to prompt_practices.yaml, comment-preserving where possible.
`gate_candidate`      -> deterministic ratchet: hard invariants + strict macro held-out-F1 improvement (ties need fewer tokens).
`finalize`  -> parse edits, apply, gate, record opt_run / rejected_edits, stage only an ACCEPTED candidate.

The LLM (the host agent) only proposes edits; everything that decides acceptance is deterministic and local."""
from __future__ import annotations

import copy
import json
import re
import tempfile
import textwrap
import time
from pathlib import Path
from typing import Any

import yaml

from . import prompt_shim, shim_review, stage, tokens

PACKET_MAX_TOKENS = 4000
PILLAR = "shim"
TARGET = "prompt_practices"
OPS = ("update_instruction", "add_opt_out", "tune_priority", "toggle_enabled", "add_pattern")
_SECTION_CAPS = {"findings": 600, "intents": 800, "signals": 500, "rejected": 600, "practices": 1200}

SYSTEM = (
    "You optimize the WSL_T3 prompt-shim rules (harness/prompt_practices.yaml). Propose AT MOST {budget} edits as a JSON "
    "list. Allowed ops (exact keys):\n"
    '{{"op":"update_instruction","practice":"<id>","instruction":"<new text, <= 40 tokens, no \'...\'>"}}\n'
    '{{"op":"add_opt_out","practice":"<id>","pattern":"<regex>"}}\n'
    '{{"op":"tune_priority","practice":"<id>","priority":<0-100>}}\n'
    '{{"op":"toggle_enabled","practice":"<id>","enabled":<true|false>}}\n'
    '{{"op":"add_pattern","intent":"<id>","pattern":"<regex>"}}\n'
    "Rules: change only what the failure summary justifies; never repeat a rejected edit; shorter is better on ties; "
    "regexes must not match the empty string. Held-out prompts are hidden: you only see aggregate counts. "
    "Reply with the JSON list only."
)


# ---------------------------------------------------------------- scoring helpers
def _f1(tp: int, fp: int, fn: int) -> float:
    d = 2 * tp + fp + fn
    return 1.0 if d == 0 else 2 * tp / d


def score(review: dict[str, Any]) -> float:
    """Macro held-out F1 across live intents (shadow excluded); overall F1 if no held rows exist."""
    live = [c for c in review["replay"]["intents"].values() if not c.get("shadow")]
    held = [c for c in live if c["htp"] + c["hfp"] + c["hfn"] + c["htn"] > 0]
    if held:
        return round(sum(_f1(c["htp"], c["hfp"], c["hfn"]) for c in held) / len(held), 6)
    return round(_f1(sum(c["tp"] for c in live), sum(c["fp"] for c in live), sum(c["fn"] for c in live)), 6)


def total_tokens(review: dict[str, Any]) -> int:
    return int(sum(review["budget"]["practice_tokens"].values()))


def _invariant_failures(base: dict[str, Any], cand: dict[str, Any]) -> list[str]:
    b, rp = cand["budget"], cand["replay"]
    out = []
    if b["over"]:
        out.append(f"practices over {shim_review.PRACTICE_MAX_TOKENS} tokens: {', '.join(b['over'])}")
    if b["over_cap_intents"]:
        out.append(f"intents over injection cap: {', '.join(b['over_cap_intents'])}")
    if b["over_cap_pairs"]:
        out.append(f"intent pairs over injection cap: {', '.join(b['over_cap_pairs'])}")
    if b["ellipsis"]:
        out.append(f"ellipsis in rendered injection: {', '.join(b['ellipsis'])}")
    if b["dropped_worst_case"]:
        out.append(f"practices priority-dropped: {', '.join(b['dropped_worst_case'])}")
    if rp["negated_fired"]:
        out.append(f"{rp['negated_fired']} negated prompts fire")
    if rp["false_positives"] > base["replay"]["false_positives"]:
        out.append(f"false positives {base['replay']['false_positives']} -> {rp['false_positives']}")
    return out


# ---------------------------------------------------------------- prepare
def _scrub(text: str, held: list[str]) -> str:
    """Defense in depth for the feedback boundary: held-out prompt text never leaves this module."""
    for h in held:
        if h in text:
            text = text.replace(h, "[held-out]")
    return text


def _edit_line(e: dict[str, Any]) -> str:
    edit = e.get("edit") or {}
    detail = {k: v for k, v in edit.items() if k not in ("op", "practice", "intent")}
    return f"- {edit.get('op', '?')} {e.get('target', '')} {json.dumps(detail, ensure_ascii=False)[:160]} -> " \
           f"{e.get('gate_reason', '')} (delta {float(e.get('score_delta') or 0):+.3f})"


def prepare(cfg: dict, days: int = 14, corpus_path: Path | None = None) -> dict[str, Any]:
    """Build the optimizer packet (<= 4,000 tokens, 0 LLM tokens). Aggregates only: no held-out prompt text."""
    from .store import Store
    rv = shim_review.review(cfg, days=days, corpus=corpus_path)
    rejected = Store(cfg).rejected_edits(pillar=PILLAR, limit=15)
    rules = prompt_shim.load_rules(prompt_shim.rules_path(cfg))
    budget = int(cfg["skillopt"]["edit_budget_shim"])
    b, rp, comp = rv["budget"], rv["replay"], rv["compliance"] or {}
    base_score = score(rv)

    head = (f"SHIM STATE window={days}d held_macro_F1={base_score} fp_on_negatives={rp['false_positives']} "
            f"negated_fired={rp['negated_fired']} tokens_total={total_tokens(rv)} cap={b['cap']} edit_budget={budget}")
    viol = [f"over-{shim_review.PRACTICE_MAX_TOKENS}tok: {', '.join(b['over']) or 'none'}",
            f"over-cap intents: {', '.join(b['over_cap_intents']) or 'none'}; pairs: {', '.join(b['over_cap_pairs']) or 'none'}",
            f"priority-dropped: {', '.join(b['dropped_worst_case']) or 'none'}; ellipsis: {', '.join(b['ellipsis']) or 'none'}"]
    findings = "\n".join(["FAILURE MODES", *viol,
                          *(f"- [{f['kind']}] {f['msg']}" for f in rv["findings"][:12])])

    ilines = ["PER-INTENT (fp/fn counts; held-out is aggregate only)"]
    for iid, c in sorted(rp["intents"].items()):
        if c.get("shadow"):
            continue
        ilines.append(f"- {iid}: fp={c['fp']} fn={c['fn']} P={c['precision']} R={c['recall']} "
                      f"held fp={c['hfp']} fn={c['hfn']} (pos={c['held_pos']})")

    slines = ["SIGNALS",
              f"compliance: {comp.get('compliant_turns', 0)}/{comp.get('checked_turns', 0)} (rate={comp.get('rate')})"]
    for k, e in (rv["effect"] or {}).items():
        if e.get("verdict") == "measured":
            slines.append(f"- effect {k}: friction {e['friction_delta']:+}/100 win {e['win_delta']:+}/100 "
                          f"(n={e['sessions_with']}/{e['sessions_without']})")
    inj = rv["injection"] or {}
    for k, n in (inj.get("suppressed") or {}).items():
        slines.append(f"- suppressed {k}: {n} (fired {inj['fired'].get(k, 0)})")
    if inj.get("prompts"):
        slines.append(f"never_fired: {', '.join(inj['never_fired']) or 'none'}")

    rlines = ["REJECTED EDITS (do not repeat)", *(_edit_line(e) for e in rejected)] if rejected \
        else ["REJECTED EDITS: none"]

    plines = ["PRACTICES (id priority enabled tokens: instruction)"]
    for pid, p in rules["practices"].items():
        plines.append(f"- {pid} p={p.get('priority')} {'on' if p.get('enabled', True) else 'off'} "
                      f"{b['practice_tokens'].get(pid)}t: {' '.join(str(p['instruction']).split())}")
    plines.append("INTENTS: " + ", ".join(f"{i}{'' if v.get('enabled', True) else '(off)'}"
                                          for i, v in rules["intents"].items()))

    parts = {"findings": findings, "intents": "\n".join(ilines), "signals": "\n".join(slines),
             "rejected": "\n".join(rlines), "practices": "\n".join(plines)}
    held = [str(r.get("text")) for r in shim_review.load_corpus(corpus_path)
            if r.get("split") == "held" and len(str(r.get("text") or "")) >= 8]
    held.sort(key=len, reverse=True)
    body = [head] + [tokens.trim(parts[k], _SECTION_CAPS[k]) for k in _SECTION_CAPS]
    system = SYSTEM.format(budget=budget)
    user = _scrub("\n\n".join(body), held)
    user = tokens.trim(user, max(0, PACKET_MAX_TOKENS - tokens.count(system)))
    return {"prepare": True, "system": system, "user": user,
            "total": tokens.count(system) + tokens.count(user),
            "review": {"baseline_score": base_score, "findings": len(rv["findings"]),
                       "false_positives": rp["false_positives"], "negated_fired": rp["negated_fired"],
                       "tokens_total": total_tokens(rv)},
            "rejected_edits": len(rejected), "llm_tokens": 0}


# ---------------------------------------------------------------- bounded edits
def _load(text: str) -> dict[str, Any]:
    data = yaml.safe_load(text)
    if not isinstance(data, dict) or not isinstance(data.get("practices"), dict):
        raise ValueError("rules YAML must be a mapping with a 'practices' mapping")
    return data


def _regex_problem(pattern: Any) -> str | None:
    if not isinstance(pattern, str) or not pattern.strip():
        return "pattern must be a non-empty string"
    if "\n" in pattern or "\r" in pattern:
        return "pattern must be a single line"
    try:
        rx = re.compile(pattern, re.I)
    except re.error as e:
        return f"invalid regex: {e}"
    return "pattern matches the empty string" if rx.search("") else None


def _mutate(data: dict[str, Any], e: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
    """Validate one edit against `data` and apply it in place. Returns (normalized edit, "") or (None, reason)."""
    op = e.get("op")
    if op not in OPS:
        return None, f"unknown op {op!r}"
    if op == "add_pattern":
        iid = e.get("intent")
        intent = (data.get("intents") or {}).get(iid)
        if not isinstance(intent, dict):
            return None, f"unknown intent {iid!r}"
        if (bad := _regex_problem(e.get("pattern"))):
            return None, bad
        pats = intent.setdefault("match_patterns", [])
        if e["pattern"] in pats:
            return None, "no-op: pattern already present"
        pats.append(e["pattern"])
        return {"op": op, "intent": iid, "pattern": e["pattern"]}, ""
    pid = e.get("practice")
    prac = data["practices"].get(pid)
    if not isinstance(prac, dict):
        return None, f"unknown practice {pid!r}"
    if op == "update_instruction":
        text = " ".join(str(e.get("instruction") or "").split())
        if not text:
            return None, "instruction is empty"
        if "..." in text:
            return None, "instruction contains '...'"
        if (n := tokens.count(text)) > shim_review.PRACTICE_MAX_TOKENS:
            return None, f"instruction is {n} tokens (> {shim_review.PRACTICE_MAX_TOKENS})"
        if " ".join(str(prac.get("instruction") or "").split()) == text:
            return None, "no-op: instruction unchanged"
        prac["instruction"] = text
        return {"op": op, "practice": pid, "instruction": text}, ""
    if op == "add_opt_out":
        if (bad := _regex_problem(e.get("pattern"))):
            return None, bad
        pats = prac.setdefault("opt_out_patterns", [])
        if e["pattern"] in pats:
            return None, "no-op: pattern already present"
        pats.append(e["pattern"])
        return {"op": op, "practice": pid, "pattern": e["pattern"]}, ""
    if op == "tune_priority":
        pr = e.get("priority")
        if isinstance(pr, bool) or not isinstance(pr, int) or not 0 <= pr <= 100:
            return None, "priority must be an int in 0..100"
        if prac.get("priority") == pr:
            return None, "no-op: priority unchanged"
        prac["priority"] = pr
        return {"op": op, "practice": pid, "priority": pr}, ""
    en = e.get("enabled")  # toggle_enabled
    if not isinstance(en, bool):
        return None, "enabled must be a bool"
    if prac.get("enabled", True) == en:
        return None, "no-op: enabled unchanged"
    prac["enabled"] = en
    return {"op": op, "practice": pid, "enabled": en}, ""


def _ind(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _skippable(line: str) -> bool:
    s = line.strip()
    return not s or s.startswith("#")


def _find_entry(lines: list[str], section: str, eid: str) -> tuple[int, int, int] | None:
    """(start, end, body_indent) of `section.eid`. `end` excludes trailing blank/comment lines."""
    sec = next((i for i, ln in enumerate(lines) if re.match(rf"^{re.escape(section)}:\s*(#.*)?$", ln)), None)
    if sec is None:
        return None
    sec_end = next((i for i in range(sec + 1, len(lines)) if not _skippable(lines[i]) and _ind(lines[i]) == 0), len(lines))
    child = next((_ind(lines[i]) for i in range(sec + 1, sec_end) if not _skippable(lines[i])), None)
    if child is None:
        return None
    start = next((i for i in range(sec + 1, sec_end)
                  if _ind(lines[i]) == child and re.match(rf"^\s*{re.escape(eid)}:\s*(#.*)?$", lines[i])), None)
    if start is None:
        return None
    end = next((i for i in range(start + 1, sec_end) if not _skippable(lines[i]) and _ind(lines[i]) <= child), sec_end)
    while end > start + 1 and _skippable(lines[end - 1]):
        end -= 1
    body = next((_ind(lines[i]) for i in range(start + 1, end) if not _skippable(lines[i])), child + 2)
    return start, end, body


def _find_field(lines: list[str], s: int, e: int, key: str, ind: int) -> tuple[int, int] | None:
    i = next((i for i in range(s + 1, e) if _ind(lines[i]) == ind and re.match(rf"^\s*{re.escape(key)}:", lines[i])), None)
    if i is None:
        return None
    end = next((j for j in range(i + 1, e) if not _skippable(lines[j])
                and (_ind(lines[j]) < ind or (_ind(lines[j]) == ind and not lines[j].lstrip().startswith("- ")))), e)
    while end > i + 1 and _skippable(lines[end - 1]):
        end -= 1
    return i, end


def _fold(ind: int, key: str, text: str) -> list[str]:
    pad = " " * ind
    wrapped = textwrap.wrap(text, width=max(30, 88 - ind), break_long_words=False, break_on_hyphens=False) or [text]
    return [f"{pad}{key}: >-", *(f"{pad}  {w}" for w in wrapped)]


def _surgical(text: str, e: dict[str, Any]) -> str | None:
    """Line-anchored single-field edit preserving comments/format. None => cannot anchor safely (caller falls back)."""
    lines = text.split("\n")
    op = e["op"]
    section, eid = ("intents", e["intent"]) if op == "add_pattern" else ("practices", e["practice"])
    ent = _find_entry(lines, section, eid)
    if ent is None:
        return None
    s, end, ind = ent
    pad = " " * ind
    if op in ("update_instruction", "tune_priority", "toggle_enabled"):
        key = {"update_instruction": "instruction", "tune_priority": "priority", "toggle_enabled": "enabled"}[op]
        f = _find_field(lines, s, end, key, ind)
        if op == "update_instruction":
            new = _fold(ind, key, e["instruction"])
            if f is None:
                lines[s + 1:s + 1] = new
            else:
                lines[f[0]:f[1]] = new
            return "\n".join(lines)
        val = str(e["priority"]) if op == "tune_priority" else ("true" if e["enabled"] else "false")
        if f is None:
            lines.insert(s + 1, f"{pad}{key}: {val}")
        else:
            if f[1] != f[0] + 1:
                return None
            m = re.match(r"^(\s*[\w-]+:\s*)([^#]*?)(\s*#.*)?$", lines[f[0]])
            if not m:
                return None
            lines[f[0]] = f"{m.group(1)}{val}{m.group(3) or ''}"
        return "\n".join(lines)
    key = "match_patterns" if op == "add_pattern" else "opt_out_patterns"
    item = "'" + e["pattern"].replace("'", "''") + "'"
    f = _find_field(lines, s, end, key, ind)
    if f is None:
        lines[end:end] = [f"{pad}{key}:", f"{pad}  - {item}"]
        return "\n".join(lines)
    i, fe = f
    if lines[i].split(":", 1)[1].split("#")[0].strip():
        return None  # inline/flow list: needs a structural rewrite
    items = [j for j in range(i + 1, fe) if lines[j].lstrip().startswith("- ")]
    if not items:
        lines.insert(i + 1, f"{pad}  - {item}")
    else:
        lines.insert(fe, f"{' ' * _ind(lines[items[-1]])}- {item}")
    return "\n".join(lines)


def _dump(data: dict[str, Any]) -> str:
    return yaml.safe_dump(data, sort_keys=False, allow_unicode=True, width=100, default_flow_style=False)


def apply_bounded_edits(yaml_text: str, edits: list[dict], budget: int = 2) -> tuple[str, list[dict]]:
    """Apply up to `budget` valid edits (L_t). Invalid / no-op edits are skipped and do not consume budget; valid edits
    past the budget are skipped as over-budget. Every result is re-parsed and must equal the intended data, otherwise the
    edit falls back to a safe YAML dump (comments lost) or is skipped."""
    data = _load(yaml_text)
    text, report, applied = yaml_text, [], 0
    for raw in edits:
        rec: dict[str, Any] = {"edit": raw, "status": "skipped", "reason": ""}
        report.append(rec)
        if not isinstance(raw, dict):
            rec["reason"] = "edit must be an object"
            continue
        nxt = copy.deepcopy(data)
        norm, why = _mutate(nxt, raw)
        if norm is None:
            rec["reason"] = why
            continue
        if applied >= max(0, int(budget)):
            rec["reason"] = f"over edit budget (L_t={budget})"
            continue
        new_text, mode = None, "surgical"
        try:
            cand = _surgical(text, norm)
            if cand is not None and yaml.safe_load(cand) == nxt:
                new_text = cand
        except Exception:  # noqa: BLE001 - any anchoring surprise falls through to the dump path
            new_text = None
        if new_text is None:
            mode = "dump"
            try:
                cand = _dump(nxt)
                if yaml.safe_load(cand) == nxt:
                    new_text = cand
            except yaml.YAMLError:
                new_text = None
        if new_text is None:
            rec["reason"] = "could not produce valid YAML"
            continue
        text, data, applied = new_text, nxt, applied + 1
        rec.update(edit=norm, status="applied", reason=mode)
    return text, report


# ---------------------------------------------------------------- gate
def gate_candidate(cfg: dict, candidate_yaml_text: str, corpus_path: Path | None = None, days: int = 1) -> dict[str, Any]:
    """Deterministic ratchet: hard invariants AND (strictly higher macro held-out F1, or equal + tie-breaker `shorter`
    with strictly fewer practice tokens). `days` only sizes the (irrelevant to the gate) injection-log window."""
    base = shim_review.review(cfg, days=days, corpus=corpus_path)
    bs, bt = score(base), total_tokens(base)
    out: dict[str, Any] = {"accepted": False, "reason": "", "baseline_score": bs, "candidate_score": bs,
                           "score_delta": 0.0, "tokens_before": bt, "tokens_after": bt, "candidate_review": {}}
    with tempfile.TemporaryDirectory(prefix="shimopt-") as td:
        cp = Path(td) / "prompt_practices.yaml"
        cp.write_text(candidate_yaml_text, encoding="utf-8")
        try:
            cand = shim_review.review(cfg, days=days, rules_path=cp, corpus=corpus_path)
        except Exception as e:  # noqa: BLE001 - an unloadable candidate is a rejection, not a crash
            out["reason"] = f"candidate failed to load: {type(e).__name__}: {e}"
            return out
    cs, ct = score(cand), total_tokens(cand)
    out.update(candidate_score=cs, score_delta=round(cs - bs, 6), tokens_after=ct, candidate_review=cand)
    if (fails := _invariant_failures(base, cand)):
        out["reason"] = "hard invariant failed: " + "; ".join(fails)
        return out
    tie = str((cfg.get("skillopt") or {}).get("tie_breaker", "shorter"))
    if cs > bs:
        out.update(accepted=True, reason=f"held-out F1 {bs} -> {cs}")
    elif cs == bs and tie == "shorter" and ct < bt:
        out.update(accepted=True, reason=f"tie at F1 {cs}; shorter ({bt} -> {ct} tokens)")
    else:
        out["reason"] = f"no improvement: F1 {bs} -> {cs}, tokens {bt} -> {ct}"
    return out


# ---------------------------------------------------------------- finalize
def parse_edits(raw: Any) -> list[dict]:
    """list | {"edits": [...]} | single edit dict | JSON string (optionally fenced) -> list of edit dicts."""
    if raw is None:
        return []
    if isinstance(raw, (str, bytes)):
        s = raw.decode() if isinstance(raw, bytes) else raw
        s = re.sub(r"^\s*```(?:json)?\s*|\s*```\s*$", "", s.strip())
        if not s:
            return []
        raw = json.loads(s)
    if isinstance(raw, dict):
        raw = raw["edits"] if isinstance(raw.get("edits"), list) else [raw]
    if not isinstance(raw, list):
        raise ValueError("edits must be a list, an object, or a JSON string of either")
    return raw


def _target(edit: dict) -> str:
    return str(edit.get("practice") or edit.get("intent") or TARGET)


def _new_staged_dir(cfg: dict, today: str, slug: str) -> tuple[Path, str]:
    base = cfg["paths"]["staged_dir"]
    existing = [p.name for p in base.iterdir()] if base.is_dir() else []
    n = 1
    while True:
        tag = f"shimopt-{slug}" + ("" if n == 1 else f"-{n}")
        if not any(name == tag or name.endswith("-" + tag) for name in existing):
            d = stage.safe_path(cfg, f"{today}-{tag}")
            try:
                d.mkdir(parents=True, exist_ok=False)
                return d, tag
            except FileExistsError:
                pass
        n += 1


def _pre_health(cfg: dict, days: int) -> tuple[float | None, float | None]:
    try:
        from . import telemetry
        from .store import Store
        h = telemetry.health_summary(cfg, Store(cfg), days=days)
        o = h.get("overall", h)
        return o.get("health_score"), o.get("win_per_100")
    except Exception:  # noqa: BLE001 - metadata only; never block staging
        return None, None


def finalize(cfg: dict, raw_edits: Any, days: int = 14, epoch: int = 1, slug: str | None = None,
             corpus_path: Path | None = None, dry_run: bool = False) -> dict[str, Any]:
    """Apply -> gate -> record. `dry_run` does everything except write to the DB or staged/."""
    from .store import Store
    res: dict[str, Any] = {"accepted": False, "staged": None, "dry_run": dry_run, "edits_applied": 0, "report": [],
                           "reason": "", "baseline_score": None, "candidate_score": None, "score_delta": None,
                           "tokens_before": None, "tokens_after": None, "slug": None, "llm_tokens": 0}
    try:
        edits = parse_edits(raw_edits)
    except (ValueError, KeyError) as e:
        res["reason"] = f"invalid edits: {e}"
        return res
    st = Store(cfg)
    budget = int(cfg["skillopt"]["edit_budget_shim"])
    base_text = prompt_shim.rules_path(cfg).read_text(encoding="utf-8")
    cand_text, report = apply_bounded_edits(base_text, edits, budget=budget)
    applied = [r["edit"] for r in report if r["status"] == "applied"]
    res.update(report=report, edits_applied=len(applied))

    def record(accepted: bool, g: dict[str, Any] | None) -> None:
        if dry_run:
            return
        res["opt_run_id"] = st.put_opt_run({
            "pillar": PILLAR, "target": TARGET, "epoch": epoch, "accepted": accepted, "edits_applied": len(applied),
            "baseline_score": res["baseline_score"], "candidate_score": res["candidate_score"],
            "tokens_before": res["tokens_before"], "tokens_after": res["tokens_after"],
            "report": {"reason": res["reason"], "edits": report, "days": days,
                       "gate": None if g is None else {k: v for k, v in g.items() if k != "candidate_review"}}})

    if not applied:
        res["reason"] = "no edits applied: " + ("; ".join(sorted({r["reason"] for r in report})) or "empty edit list")
        record(False, None)
        return res
    g = gate_candidate(cfg, cand_text, corpus_path=corpus_path)
    res.update({k: g[k] for k in ("baseline_score", "candidate_score", "score_delta", "tokens_before", "tokens_after")})
    res.update(accepted=g["accepted"], reason=g["reason"])
    if not g["accepted"]:
        if not dry_run:
            for edit in applied:
                st.put_rejected_edit(PILLAR, _target(edit), edit, g["score_delta"], g["reason"], epoch=epoch)
        record(False, g)
        return res
    tag_slug = stage._slug(slug or f"{_target(applied[0])}-{applied[0]['op']}")
    res["slug"] = f"shimopt-{tag_slug}"
    if dry_run:
        return res
    d, tag = _new_staged_dir(cfg, time.strftime("%Y-%m-%d"), tag_slug)
    try:
        pre_health, pre_win = _pre_health(cfg, days)
        meta = {"slug": tag, "staged_name": d.name, "pillar": PILLAR, "lever": "shim", "pre_health": pre_health,
                "pre_win_rate": pre_win, "baseline_score": g["baseline_score"], "candidate_score": g["candidate_score"],
                "created_ts": time.time()}
        stage.safe_path(cfg, d.name, "prompt_practices.yaml").write_text(cand_text, encoding="utf-8")
        stage.safe_path(cfg, d.name, "edit_apply_report.json").write_text(json.dumps(report, indent=2) + "\n")
        stage.safe_path(cfg, d.name, "audit_meta.json").write_text(json.dumps(meta, indent=2) + "\n")
        lines = "\n".join(f"- `{r['edit'].get('op')}` {_target(r['edit'])}" for r in report if r["status"] == "applied")
        stage.safe_path(cfg, d.name, "proposal.md").write_text(
            f"# Shim optimizer [{PILLAR}]: {tag}\n\n"
            f"- Held-out macro F1: {g['baseline_score']} -> {g['candidate_score']} (delta {g['score_delta']:+})\n"
            f"- Practice tokens: {g['tokens_before']} -> {g['tokens_after']}\n- Gate: {g['reason']}\n\n"
            f"## Edits ({len(applied)}, L_t budget {budget})\n\n{lines}\n\n"
            f"Artifact: `prompt_practices.yaml` (full validated candidate; staged only, nothing applied).\n\n"
            f"## Apply\n\n```bash\nwsl-t3 apply {tag}\n```\n")
    except BaseException:
        import shutil
        shutil.rmtree(d, ignore_errors=True)  # never leave an orphan half-staged proposal
        raise
    res.update(staged=str(d), slug=tag)
    record(True, g)
    return res
