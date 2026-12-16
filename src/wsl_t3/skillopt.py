"""SkillOpt core optimizer (Pillar 3): bounded text-space skill optimization with strict ratchet gating.

Adapts Microsoft's SkillOpt (arXiv:2605.23904) + SkillOpt-Sleep + darwin-skill ratchet to wsl_t3:
- Bounded edits (L_t textual learning-rate budget, default 3 add/replace/delete ops per step)
- Protected slow/meta guidance fence (<!-- skillopt:slow -->...<!-- /skillopt:slow -->)
- Persistent rejected-edit buffer (SQLite rejected_edits table) fed into subsequent proposals
- Deterministic validation gate on fixtures/skill_corpus/skill_corpus.jsonl (strict improvement,
  shorter-wins tie-breaker, and gate_no_regression on held-out cases)
- Feedback boundary (proposer sees semantic failure projections, never raw held-out corpus checks)
- Optimizer-side meta_skill.md (never shipped into skills/)
"""
from __future__ import annotations

import datetime
import hashlib
import json
import re
import time
from pathlib import Path
from typing import Any

from . import config, stage, telemetry, tokens
from .store import Store

SLUG = re.compile(r"^[a-z0-9][a-z0-9-]*$")
SLOW_START = "<!-- skillopt:slow -->"
SLOW_END = "<!-- /skillopt:slow -->"
_SLOW_RE = re.compile(r"<!--\s*skillopt:slow\s*-->.*?<!--\s*/skillopt:slow\s*-->", re.S)
_WORD_RE = re.compile(r"[a-z0-9][a-z0-9_-]{2,}")
_STOPWORDS = frozenset({
    "the", "and", "for", "with", "that", "this", "from", "into", "your", "when", "then",
    "only", "must", "should", "have", "will", "about", "before", "after", "every", "each",
    "help", "make", "need", "want", "using", "used", "use", "our", "all", "are", "not",
    "you", "can", "how", "what", "why", "where", "which", "does", "right", "now", "here",
})
SKILL_TOKEN_CAPS = {"wayfinder": 800, "independent-code-review": 800}
DEFAULT_CORPUS = config.ROOT / "fixtures" / "skill_corpus" / "skill_corpus.jsonl"

SKILLOPT_SYSTEM = (
    "You optimize an AI-agent SKILL.md using bounded SkillOpt text-space edits. "
    "Propose at most L structured edits (add/replace/delete) that address recurring FRICTION "
    "and trigger/coverage gaps without regressing WIN anchors or exceeding the token cap. "
    "Never edit inside <!-- skillopt:slow --> fences. Avoid repeating REJECTED EDITS. "
    "Reply ONLY with a JSON array of edit objects: "
    '[{"op":"replace|add|delete","target":"exact substring (for replace/delete)",'
    '"section":"optional ## Heading (for add)","content":"new text (for replace/add)"}]'
)


def skill_path(cfg: dict, skill_name: str) -> Path:
    return Path(cfg["root"]) / "skills" / skill_name / "SKILL.md"


def skill_token_cap(cfg: dict, skill_name: str) -> int:
    if skill_name in SKILL_TOKEN_CAPS:
        return SKILL_TOKEN_CAPS[skill_name]
    return int((cfg.get("skillopt") or {}).get("max_skill_tokens", 400))


def _meta_skill_path(cfg: dict) -> Path:
    raw = (cfg.get("skillopt") or {}).get("meta_skill_path") or "state/skillopt/meta_skill.md"
    p = Path(raw)
    if p.is_absolute():
        return p
    if str(raw).startswith("state/"):
        return Path(cfg["paths"]["state_dir"]) / Path(*p.parts[1:])
    return Path(cfg["root"]) / p


def load_corpus(skill_name: str | None = None, corpus_path: Path | None = None) -> list[dict[str, Any]]:
    p = Path(corpus_path) if corpus_path else DEFAULT_CORPUS
    if not p.is_file():
        return []
    rows = [json.loads(line) for line in p.read_text().splitlines() if line.strip()]
    if skill_name is not None:
        rows = [r for r in rows if r.get("skill") == skill_name]
    return rows


def lint_skill(skill_name: str, text: str, max_tokens: int = 400) -> dict[str, Any]:
    """Zero-cost static skill lint (frontmatter, slug match, token budget, secret safety, fence balance)."""
    errors: list[str] = []
    name = ""
    desc = ""
    fm = re.match(r"^---\s*\n(.*?)\n---\s*\n", text or "", re.S)
    if not fm:
        errors.append("missing YAML frontmatter")
    else:
        hdr = fm.group(1)
        nm = re.search(r"^name:\s*(\S+)", hdr, re.M)
        if not nm:
            errors.append("frontmatter missing name:")
        else:
            name = nm.group(1).strip()
            if not SLUG.match(name):
                errors.append(f"invalid skill name {name!r}")
            elif skill_name and name != skill_name:
                errors.append(f"frontmatter name {name!r} != target skill {skill_name!r}")
        dm = re.search(r"^description:\s*(.+)", hdr, re.M)
        if not dm or not dm.group(1).strip():
            errors.append("frontmatter missing description:")
        else:
            desc = dm.group(1).strip().strip("'\"")

    tok = tokens.count(text or "")
    if tok > max_tokens:
        errors.append(f"exceeds token cap ({tok} > {max_tokens})")

    if telemetry.redact_secrets(text or "") != (text or ""):
        errors.append("secret pattern detected in skill text")

    starts = (text or "").count(SLOW_START)
    ends = (text or "").count(SLOW_END)
    if starts != ends or starts > 1:
        errors.append("unbalanced or duplicate <!-- skillopt:slow --> fence")

    return {"ok": not errors, "errors": errors, "tokens": tok, "name": name, "description": desc}


def _extract_keywords(text: str) -> set[str]:
    words = {w.lower() for w in _WORD_RE.findall(text or "")}
    return {w for w in words if w not in _STOPWORDS and not w.isdigit()}


def _stem_match(a: str, b: str) -> bool:
    if a == b:
        return True
    if len(a) >= 5 and len(b) >= 5 and (a.startswith(b[:5]) or b.startswith(a[:5])):
        return True
    return False


def _trigger_matches(skill_name: str, desc: str, body: str, prompt: str) -> bool:
    pl = (prompt or "").lower()
    if skill_name and (skill_name.lower() in pl or skill_name.lower().replace("-", " ") in pl):
        return True
    p_kw = _extract_keywords(prompt)
    if not p_kw:
        return False
    # Description carries primary trigger signal; headings/first 400 chars provide secondary routing signal.
    header_text = f"{skill_name.replace('-', ' ')} {desc} {(body or '')[:400]}"
    s_kw = _extract_keywords(header_text)
    if not s_kw:
        return False
    hits = sum(1 for w in p_kw if any(_stem_match(w, sw) for sw in s_kw))
    # Require >= 2 keyword hits (or >= 1 hit when prompt has <= 4 keywords) to avoid spurious triggers.
    min_hits = 1 if len(p_kw) <= 4 else 2
    return hits >= min_hits and (hits / len(p_kw)) >= 0.2


def evaluate_skill(
    skill_name: str,
    text: str,
    rows: list[dict[str, Any]] | None = None,
    *,
    corpus_path: Path | None = None,
    max_tokens: int = 400,
) -> dict[str, Any]:
    """Deterministic offline evaluation of a SKILL.md candidate on dev + held-out corpus splits."""
    lint = lint_skill(skill_name, text, max_tokens=max_tokens)
    if rows is None:
        rows = load_corpus(skill_name, corpus_path=corpus_path)

    fm_end = 0
    fm = re.match(r"^---\s*\n.*?\n---\s*\n", text or "", re.S)
    if fm:
        fm_end = fm.end()
    body = (text or "")[fm_end:]
    body_low = (text or "").lower()

    tp = fp = fn = tn = 0
    dev_pass = dev_tot = held_pass = held_tot = 0
    case_results: dict[str, bool] = {}

    for idx, r in enumerate(rows):
        cid = f"{r.get('split', 'dev')}:{idx}"
        exp = bool(r.get("expected_trigger", True))
        hit = _trigger_matches(skill_name, lint["description"], body, str(r.get("prompt") or ""))
        if exp and hit:
            tp += 1
        elif exp and not hit:
            fn += 1
        elif not exp and hit:
            fp += 1
        else:
            tn += 1

        req_terms = [str(t).lower() for t in (r.get("required_terms") or []) if str(t).strip()]
        terms_ok = all(t in body_low for t in req_terms) if exp else True
        passed = (hit == exp) and terms_ok
        case_results[cid] = passed
        if r.get("split") == "held":
            held_tot += 1
            held_pass += int(passed)
        else:
            dev_tot += 1
            dev_pass += int(passed)

    precision = round(tp / (tp + fp), 4) if (tp + fp) else 1.0
    recall = round(tp / (tp + fn), 4) if (tp + fn) else 1.0
    dev_score = round(dev_pass / dev_tot, 4) if dev_tot else 1.0
    held_score = round(held_pass / held_tot, 4) if held_tot else dev_score
    total = dev_tot + held_tot
    overall = round((dev_pass + held_pass) / total, 4) if total else 1.0

    return {
        "skill": skill_name,
        "lint": lint,
        "tokens": lint["tokens"],
        "dev_score": dev_score,
        "held_score": held_score,
        "overall_score": overall,
        "trigger_precision": precision,
        "trigger_recall": recall,
        "tp": tp,
        "fp": fp,
        "fn": fn,
        "tn": tn,
        "total_cases": total,
        "held_cases": held_tot,
        "case_results": case_results,
    }


def _slow_span(text: str) -> tuple[int, int] | None:
    m = _SLOW_RE.search(text or "")
    return (m.start(), m.end()) if m else None


def apply_bounded_edits(
    text: str,
    edits: list[dict[str, Any]],
    *,
    budget: int = 3,
    allow_slow_region: bool = False,
) -> tuple[str, list[dict[str, Any]]]:
    """Apply at most `budget` structured add/replace/delete edits while protecting <!-- skillopt:slow -->."""
    cur = text
    report: list[dict[str, Any]] = []
    applied = 0

    for raw in edits:
        if not isinstance(raw, dict):
            report.append({"edit": raw, "status": "skipped", "reason": "edit must be an object"})
            continue
        if applied >= budget:
            report.append({"edit": raw, "status": "skipped", "reason": f"exceeded edit budget L={budget}"})
            continue

        op = str(raw.get("op") or "").strip().lower()
        target = str(raw.get("target") or "")
        content = str(raw.get("content") or "")
        section = str(raw.get("section") or "").strip()

        if op in ("replace", "delete"):
            if not target:
                report.append({"edit": raw, "status": "skipped", "reason": f"{op} requires non-empty target"})
                continue
            pos = cur.find(target)
            if pos < 0:
                report.append({"edit": raw, "status": "skipped", "reason": "target not found"})
                continue
            span = _slow_span(cur)
            if span and not allow_slow_region and not (pos + len(target) <= span[0] or pos >= span[1]):
                report.append({"edit": raw, "status": "skipped", "reason": "protected slow-update region"})
                continue
            repl = content if op == "replace" else ""
            cur = cur[:pos] + repl + cur[pos + len(target):]
            applied += 1
            report.append({"edit": raw, "status": "applied", "reason": "ok"})
        elif op == "add":
            if not content.strip():
                report.append({"edit": raw, "status": "skipped", "reason": "add requires non-empty content"})
                continue
            if not allow_slow_region and (SLOW_START in content or SLOW_END in content):
                report.append({"edit": raw, "status": "skipped", "reason": "cannot inject slow-update fence"})
                continue
            if section:
                m = re.search(rf"(?m)^{re.escape(section)}\s*$", cur)
                if m:
                    nxt = re.search(r"(?m)^##\s+", cur[m.end():])
                    ins = m.end() + nxt.start() if nxt else len(cur)
                    span = _slow_span(cur)
                    if span and not allow_slow_region and ins > span[0]:
                        ins = span[0]
                    prefix = cur[:ins].rstrip("\n")
                    suffix = cur[ins:].lstrip("\n")
                    cur = f"{prefix}\n{content.rstrip()}\n\n{suffix}" if suffix else f"{prefix}\n{content.rstrip()}\n"
                    applied += 1
                    report.append({"edit": raw, "status": "applied", "reason": "ok"})
                    continue
            span = _slow_span(cur)
            if span and not allow_slow_region:
                prefix = cur[:span[0]].rstrip("\n")
                suffix = cur[span[0]:]
                cur = f"{prefix}\n\n{content.rstrip()}\n\n{suffix}"
            else:
                cur = cur.rstrip("\n") + "\n\n" + content.rstrip() + "\n"
            applied += 1
            report.append({"edit": raw, "status": "applied", "reason": "ok"})
        else:
            report.append({"edit": raw, "status": "skipped", "reason": f"unsupported op {op!r}"})

    return cur, report


def gate_candidate(
    cfg: dict,
    skill_name: str,
    baseline_text: str,
    candidate_text: str,
    *,
    rows: list[dict[str, Any]] | None = None,
    corpus_path: Path | None = None,
) -> dict[str, Any]:
    """Strict validation ratchet + gate_no_regression + shorter-wins tie-breaker."""
    cap = skill_token_cap(cfg, skill_name)
    so = cfg.get("skillopt") or {}
    tie_breaker = str(so.get("tie_breaker") or "shorter")
    req_no_reg = bool(so.get("require_no_regression", True))

    base = evaluate_skill(skill_name, baseline_text, rows=rows, corpus_path=corpus_path, max_tokens=cap)
    cand = evaluate_skill(skill_name, candidate_text, rows=rows, corpus_path=corpus_path, max_tokens=cap)

    regressed_cases = [
        cid for cid, ok in base["case_results"].items()
        if ok and cid.startswith("held:") and not cand["case_results"].get(cid, False)
    ]
    no_regression = len(regressed_cases) == 0
    delta = round(cand["held_score"] - base["held_score"], 4)

    if not cand["lint"]["ok"]:
        accepted = False
        reason = "lint failed: " + "; ".join(cand["lint"]["errors"])
    elif req_no_reg and not no_regression:
        accepted = False
        reason = f"held-out regression on {', '.join(regressed_cases)}"
    elif cand["held_score"] > base["held_score"]:
        accepted = True
        reason = f"strict held-out improvement (+{delta:.4f})"
    elif cand["held_score"] == base["held_score"] and cand["overall_score"] > base["overall_score"]:
        accepted = True
        reason = f"overall score improved ({base['overall_score']:.4f} -> {cand['overall_score']:.4f}) with held-out preserved"
    elif (
        cand["held_score"] == base["held_score"]
        and cand["overall_score"] >= base["overall_score"]
        and tie_breaker == "shorter"
        and cand["tokens"] < base["tokens"]
    ):
        accepted = True
        reason = f"tie-breaker shorter ({base['tokens']} -> {cand['tokens']} tokens)"
    else:
        accepted = False
        reason = f"no strict improvement (held {base['held_score']:.4f} -> {cand['held_score']:.4f}, tokens {base['tokens']} -> {cand['tokens']})"

    return {
        "accepted": accepted,
        "reason": reason,
        "baseline_score": base["held_score"],
        "candidate_score": cand["held_score"],
        "score_delta": delta,
        "tokens_before": base["tokens"],
        "tokens_after": cand["tokens"],
        "no_regression": no_regression,
        "regressed_cases": regressed_cases,
        "baseline": base,
        "candidate": cand,
    }


def _feedback_projection(eval_res: dict[str, Any]) -> str:
    """SkillOpt-Sleep feedback boundary: semantic summary only, never raw held-out prompt text or regexes."""
    held_failed = sum(1 for cid, ok in eval_res["case_results"].items() if cid.startswith("held:") and not ok)
    dev_failed = sum(1 for cid, ok in eval_res["case_results"].items() if cid.startswith("dev:") and not ok)
    return (
        f"tokens={eval_res['tokens']} dev_score={eval_res['dev_score']:.2f} "
        f"held_score={eval_res['held_score']:.2f} trigger_P={eval_res['trigger_precision']:.2f} "
        f"trigger_R={eval_res['trigger_recall']:.2f} "
        f"missed_triggers={eval_res['fn']} false_triggers={eval_res['fp']} "
        f"dev_failed={dev_failed} held_failed={held_failed}"
    )


def prepare(
    cfg: dict,
    skill_name: str,
    *,
    days: int = 14,
    epoch: int = 1,
    corpus_path: Path | None = None,
) -> dict[str, Any]:
    """Build <=4,000-token SkillOpt optimization packet for one skill (0 LLM tokens)."""
    sp = skill_path(cfg, skill_name)
    if not sp.is_file():
        raise SystemExit(f"skill not found: {sp}")
    current_text = sp.read_text()
    cap = skill_token_cap(cfg, skill_name)
    budget = int((cfg.get("skillopt") or {}).get("edit_budget_skill", 3))
    limit = min(4000, int((cfg.get("skillopt") or {}).get("sleep_max_input_tokens", 4000)))

    st = Store(cfg)
    since_ts = time.time() - days * 86400
    sigs = st.signals(since_ts=since_ts)
    tag = f"skill:{skill_name.lower()}"
    sk_friction = [s for s in sigs if s.get("polarity") == "FRICTION" and tag in (s.get("struct_tags") or "").split()]
    sk_wins = [s for s in sigs if s.get("polarity") == "WIN" and tag in (s.get("struct_tags") or "").split()]

    base_eval = evaluate_skill(skill_name, current_text, corpus_path=corpus_path, max_tokens=cap)
    rejected = st.rejected_edits(pillar="skill", target=skill_name, epoch=epoch, limit=10)
    mp = _meta_skill_path(cfg)
    meta_txt = mp.read_text().strip() if mp.is_file() else ""

    fric_lines = "\n".join(
        f"- [{s.get('trigger_type')}] {str(s.get('window_text') or '').replace(chr(10), ' ')[:140]}"
        for s in sk_friction[:6]
    ) or "(none)"
    win_lines = "\n".join(
        f"- [{s.get('trigger_type')}] {str(s.get('window_text') or '').replace(chr(10), ' ')[:100]}"
        for s in sk_wins[:4]
    ) or "(none)"
    rej_lines = "\n".join(
        f"- delta={r.get('score_delta', 0):+.3f} reason={r.get('gate_reason')} edit={json.dumps(r.get('edit'))[:120]}"
        for r in rejected[:8]
    ) or "(none)"

    sys_t = tokens.count(SKILLOPT_SYSTEM)
    user = (
        f"PROVENANCE: {(cfg.get('skillopt') or {}).get('provenance_marker', '[wsl-t3:opt:v1]')}\n"
        f"TARGET SKILL: {skill_name} (edit_budget L={budget}, max_tokens={cap})\n\n"
        f"OPTIMIZER FEEDBACK (semantic projection)\n{_feedback_projection(base_eval)}\n\n"
        f"META SKILL (optimizer-only guidance)\n{tokens.trim(meta_txt or '(none)', 300)}\n\n"
        f"REJECTED EDITS (epoch {epoch}; do not repeat)\n{tokens.trim(rej_lines, 400)}\n\n"
        f"SKILL FRICTION SIGNALS ({len(sk_friction)})\n{tokens.trim(fric_lines, 500)}\n\n"
        f"SKILL WIN ANCHORS ({len(sk_wins)})\n{tokens.trim(win_lines, 250)}\n\n"
        f"CURRENT SKILL.md\n{tokens.trim(current_text, cap + 50)}"
    )
    if sys_t + tokens.count(user) + 8 > limit:
        user = tokens.trim(user, max(0, limit - sys_t - 8))
    total = sys_t + tokens.count(user) + 8

    return {
        "prepare": True,
        "pillar": "skill",
        "skill": skill_name,
        "epoch": epoch,
        "edit_budget": budget,
        "system": SKILLOPT_SYSTEM,
        "user": user,
        "total": total,
        "baseline": {k: v for k, v in base_eval.items() if k != "case_results"},
        "friction_count": len(sk_friction),
        "win_count": len(sk_wins),
        "rejected_count": len(rejected),
        "llm_tokens": 0,
    }


def _parse_edits(raw) -> list[dict[str, Any]]:
    if raw is None:
        return []
    if isinstance(raw, list):
        return raw
    if isinstance(raw, dict):
        return raw.get("edits") if isinstance(raw.get("edits"), list) else [raw]
    txt = str(raw).strip()
    if not txt:
        return []
    try:
        data = json.loads(txt)
    except ValueError:
        dec = json.JSONDecoder()
        data = None
        for m in re.finditer(r"[\[{]", txt):
            try:
                obj, _ = dec.raw_decode(txt, m.start())
                data = obj
                break
            except ValueError:
                continue
        if data is None:
            raise ValueError("edits: no valid JSON found")
    return _parse_edits(data)


def _new_staged_dir(cfg: dict, prefix: str, slug: str) -> tuple[Path, str]:
    today = datetime.date.today().isoformat()
    base = Path(cfg["paths"]["staged_dir"])
    existing = [p.name for p in base.iterdir()] if base.is_dir() else []
    n = 1
    while True:
        tag = f"{prefix}-{slug}" + ("" if n == 1 else f"-{n}")
        if not any(name == tag or name.endswith("-" + tag) for name in existing):
            d = stage.safe_path(cfg, f"{today}-{tag}")
            try:
                d.mkdir(parents=True, exist_ok=False)
                return d, tag
            except FileExistsError:
                pass
        n += 1


def finalize(
    cfg: dict,
    skill_name: str,
    raw_edits,
    *,
    epoch: int = 1,
    dry_run: bool = False,
    corpus_path: Path | None = None,
) -> dict[str, Any]:
    """Apply bounded edits to SKILL.md, run strict gate, update rejected buffer, and stage on accept."""
    sp = skill_path(cfg, skill_name)
    if not sp.is_file():
        raise SystemExit(f"skill not found: {sp}")
    baseline_text = sp.read_text()
    budget = int((cfg.get("skillopt") or {}).get("edit_budget_skill", 3))
    edits = _parse_edits(raw_edits)

    candidate_text, edit_report = apply_bounded_edits(baseline_text, edits, budget=budget)
    applied_entries = [e for e in edit_report if e["status"] == "applied"]
    gate = gate_candidate(cfg, skill_name, baseline_text, candidate_text, corpus_path=corpus_path)

    st = Store(cfg)
    ver_sha = hashlib.sha256(candidate_text.encode("utf-8")).hexdigest()[:12]
    st.put_skill_eval({
        "skill": skill_name,
        "version_sha": ver_sha,
        "dev_score": gate["candidate"]["dev_score"],
        "held_score": gate["candidate"]["held_score"],
        "token_count": gate["tokens_after"],
        "trigger_precision": gate["candidate"]["trigger_precision"],
        "trigger_recall": gate["candidate"]["trigger_recall"],
        "no_regression": gate["no_regression"],
    })
    st.put_opt_run({
        "pillar": "skill",
        "target": skill_name,
        "epoch": epoch,
        "baseline_score": gate["baseline_score"],
        "candidate_score": gate["candidate_score"],
        "accepted": gate["accepted"],
        "edits_applied": len(applied_entries),
        "tokens_before": gate["tokens_before"],
        "tokens_after": gate["tokens_after"],
        "report": {"reason": gate["reason"], "edits": edit_report},
    })

    staged_dir = None
    tag = None
    if not gate["accepted"]:
        for entry in applied_entries or edit_report[:budget]:
            st.put_rejected_edit(
                "skill", skill_name, entry.get("edit"), gate["score_delta"], gate["reason"], epoch=epoch
            )
    elif not dry_run:
        health = telemetry.health_summary(cfg, st, days=7)
        d, tag = _new_staged_dir(cfg, "skillopt", skill_name)
        stage.safe_path(cfg, d.name, "SKILL.draft.md").write_text(candidate_text)
        stage.safe_path(cfg, d.name, "edit_apply_report.json").write_text(
            json.dumps({"skill": skill_name, "epoch": epoch, "gate": gate["reason"], "edits": edit_report}, indent=2) + "\n"
        )
        meta = {
            "slug": tag,
            "staged_name": d.name,
            "pillar": "skill",
            "lever": "skill",
            "skill": skill_name,
            "pre_health": health.get("health_score"),
            "pre_cluster_rate": 0.0,
            "pre_win_rate": health.get("win_per_100"),
            "baseline_score": gate["baseline_score"],
            "candidate_score": gate["candidate_score"],
            "created_ts": time.time(),
        }
        stage.safe_path(cfg, d.name, "audit_meta.json").write_text(json.dumps(meta, indent=2) + "\n")
        stage.safe_path(cfg, d.name, "proposal.md").write_text(
            f"# SkillOpt: {skill_name}\n\n"
            f"- Gate: `{gate['reason']}`\n"
            f"- Held score: {gate['baseline_score']:.4f} -> {gate['candidate_score']:.4f}\n"
            f"- Tokens: {gate['tokens_before']} -> {gate['tokens_after']}\n"
            f"- Applied edits: {len(applied_entries)} (budget L={budget})\n\n"
            f"## Apply\n\n```bash\nwsl-t3 apply {tag}\n```\n"
        )
        staged_dir = str(d)

    return {
        "skill": skill_name,
        "accepted": gate["accepted"],
        "reason": gate["reason"],
        "baseline_score": gate["baseline_score"],
        "candidate_score": gate["candidate_score"],
        "score_delta": gate["score_delta"],
        "tokens_before": gate["tokens_before"],
        "tokens_after": gate["tokens_after"],
        "edits_applied": len(applied_entries),
        "edit_report": edit_report,
        "staged_dir": staged_dir,
        "tag": tag,
    }


def slow_update(
    cfg: dict,
    skill_name: str,
    guidance: str,
    *,
    epoch: int = 1,
    dry_run: bool = False,
    corpus_path: Path | None = None,
) -> dict[str, Any]:
    """Epoch-end longitudinal slow update: writes protected <!-- skillopt:slow --> block & refreshes meta_skill.md."""
    sp = skill_path(cfg, skill_name)
    if not sp.is_file():
        raise SystemExit(f"skill not found: {sp}")
    baseline_text = sp.read_text()
    block = f"{SLOW_START}\n{guidance.strip()}\n{SLOW_END}"
    if _SLOW_RE.search(baseline_text):
        candidate_text = _SLOW_RE.sub(block, baseline_text, count=1)
    else:
        candidate_text = baseline_text.rstrip("\n") + "\n\n" + block + "\n"

    gate = gate_candidate(cfg, skill_name, baseline_text, candidate_text, corpus_path=corpus_path)
    st = Store(cfg)

    # Refresh optimizer-only meta_skill.md (never shipped into skills/)
    runs = st.opt_runs(pillar="skill", limit=20)
    rej = st.rejected_edits(pillar="skill", limit=10)
    accepted_n = sum(1 for r in runs if r.get("accepted"))
    mp = _meta_skill_path(cfg)
    if not dry_run:
        mp.parent.mkdir(parents=True, exist_ok=True)
        lines = [
            f"# SkillOpt Meta-Skill (optimizer-only, updated {datetime.date.today().isoformat()})",
            f"- Recent runs: {len(runs)} ({accepted_n} accepted, {len(runs) - accepted_n} rejected)",
            "- Prefer concise, high-signal wording (shorter wins on ties).",
            "- Never touch <!-- skillopt:slow --> during fast steps.",
        ]
        if rej:
            lines.append("- Recent rejected patterns to avoid:")
            for r in rej[:5]:
                lines.append(f"  - [{r.get('target')}] {r.get('gate_reason')}")
        mp.write_text("\n".join(lines) + "\n")

    staged_dir = None
    tag = None
    if gate["accepted"] and not dry_run:
        d, tag = _new_staged_dir(cfg, "skillopt-slow", skill_name)
        stage.safe_path(cfg, d.name, "SKILL.draft.md").write_text(candidate_text)
        stage.safe_path(cfg, d.name, "proposal.md").write_text(
            f"# SkillOpt Slow Update: {skill_name}\n\n- Gate: `{gate['reason']}`\n\n```bash\nwsl-t3 apply {tag}\n```\n"
        )
        staged_dir = str(d)

    return {
        "skill": skill_name,
        "accepted": gate["accepted"],
        "reason": gate["reason"],
        "meta_skill_path": str(mp),
        "staged_dir": staged_dir,
        "tag": tag,
    }
