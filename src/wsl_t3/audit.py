"""Tier 3 weekly harness audit: prepare <=4k-token packet, validate/stage proposals, evaluate merged patches."""
import datetime
import json
import logging
import re
import shutil
import time

from . import judge, manifest, notion, stage, tokens
from .store import Store
from .telemetry import _cmd_segments

log = logging.getLogger(__name__)

SLUG = re.compile(r"^[a-z0-9][a-z0-9-]*$")
LEVERS = ("hook", "skill", "instruction")
ESCALATION = {"instruction": "skill", "skill": "hook", "hook": "hook"}
_LEVER_RANK = {"instruction": 0, "skill": 1, "hook": 2}
_BAD_VERDICTS = ("DEGRADED", "ROLLED_BACK")
HOOK_EVENTS = frozenset({
    "PreToolUse", "PostToolUse", "PostToolUseFailure", "UserPromptSubmit", "Stop", "SubagentStop",
    "SessionStart", "SessionEnd", "PreCompact", "Notification",
})
# Hook commands come from an LLM that read untrusted transcript text: refuse anything that can exfiltrate,
# fetch/execute remote code, or write outside a deliberate target. Commands are probed per _cmd_segments
# segment (quoted strings masked), so prose in quotes (echo "...source...") never trips the word rules.
# Deliberately absent: bare ~/$HOME arguments and absolute system paths (/usr/bin/env, ~/.local/bin) —
# the repo's own committed hooks use those; the genuinely dangerous shapes (redirects to /, ~, $HOME, ../,
# rm -, sudo, curl|sh, interpreters with -c/-e, $( ), backticks) stay blocked below.
_DANGEROUS_CMD = [
    re.compile(p, re.I) for p in (
        r"\b(?:curl|wget|nc|ncat|netcat|socat|telnet|ssh|scp|sftp|ftp|rsync)\b",
        r"https?://|ftp://",
        r"\|\s*(?:sudo\s+)?(?:ba|z|da|k|c|fi)?sh\b",
        r"\bbase64\b|\beval\b|\bsource\b|\bexec\b",
        r"\b(?:ba|z|da|k)?sh\s+-c\b|\b(?:python3?|perl|ruby|node|php)\s+-[ce]\b",
        r"\brm\s+-|\bsudo\b|\bchmod\b|\bchown\b|\bmkfs\b|\bdd\s+if=",
        r"\$\(|`|<\(",
        r">>?\s*(?:/|~|\$HOME|\.\./)",
        r"\.\./",
    )
]

AUDIT_SYSTEM = (
    "You audit an AI-agent harness from weekly telemetry and propose surgical fixes. "
    "Use the lever hierarchy (first that works): "
    "(1) hook: 0 tokens, Claude settings JSON {\"hooks\":{...}}; "
    "(2) skill: on-demand SKILL.md <=400 tokens with YAML frontmatter name: and description:; "
    "(3) instruction: <=3 non-empty lines, <=150 tokens, MUST name prune_target (stale line/rule to remove). "
    "Do not regress WIN anchors. Check PATCH HISTORY: if a fingerprint was DEGRADED or ROLLED_BACK, "
    "escalate lever (instruction->skill->hook) or skip. "
    "Reply ONLY with a JSON array: "
    '[{"cluster_id":1,"slug":"kebab-case","title":"...","lever":"hook|skill|instruction",'
    '"confidence":0,"summary":"...","rationale":"...","prune_target":"...","artifact":{}}]'
)


def _fmt_health(health: dict) -> str:
    raw_roi = health.get("skill_roi") or []
    roi_items = raw_roi if isinstance(raw_roi, list) else [{"skill": k, **v} for k, v in raw_roi.items()]
    roi = ", ".join(
        f"{r['skill']}:{r.get('sessions', 0)}s/h={r.get('health_with', 0):.0f}"
        for r in roi_items[:8]
    ) or "none"
    return (
        f"score={health.get('health_score', 0):.1f} turns={health.get('turns', 0)} "
        f"sessions={health.get('sessions', 0)} err_rate={health.get('tool_error_rate', 0):.3f} "
        f"friction/100={health.get('friction_per_100', 0):.2f} win/100={health.get('win_per_100', 0):.2f}\n"
        f"skill_roi: {roi}"
    )


def _fmt_candidates(cands: list[dict], max_cands: int, max_ex: int, ex_chars: int) -> str:
    rows = []
    for c in cands[:max_cands]:
        ex = c.get("exemplar") or {}
        tags = ",".join((ex.get("top_tags") or [])[:5])
        projs = ",".join((ex.get("projects") or [])[:3])
        line = (
            f"id={c['id']} fp={c['fingerprint'][:10]} impact={c.get('impact_score', 0):.1f} "
            f"cnt={c.get('count', 0)} sess={c.get('session_count', 0)} "
            f"lever={ex.get('recommended_lever', 'skill')} title={ex.get('title', '')[:60]}"
        )
        if tags:
            line += f" tags=[{tags}]"
        if projs:
            line += f" proj=[{projs}]"
        if max_ex > 0 and ex_chars > 0:
            snippets = [str(s).replace("\n", " ")[:ex_chars] for s in (ex.get("exemplars") or [])[:max_ex]]
            if snippets:
                line += "\n  ex: " + " | ".join(snippets)
        rows.append(line)
    return "\n".join(rows) or "(none)"


def _fmt_anchors(anchors: list[dict], max_anchors: int) -> str:
    rows = []
    for a in anchors[:max_anchors]:
        ex = a.get("exemplar") or {}
        rows.append(
            f"id={a['id']} sess={a.get('session_count', 0)} cnt={a.get('count', 0)} "
            f"title={ex.get('title', '')[:60]}"
        )
    return "\n".join(rows) or "(none)"


def _fmt_history(history: list[dict], max_items: int = 12) -> str:
    # Failed patches first (they drive escalation); always keep room for some dismissals.
    evals = sorted(
        (h for h in history if h["type"] == "patch_eval"),
        key=lambda h: h.get("verdict") not in _BAD_VERDICTS,
    )
    dism = [h for h in history if h["type"] != "patch_eval"]
    n_e = min(len(evals), max_items - min(len(dism), 4))
    n_d = min(len(dism), max_items - n_e)
    rows = []
    for h in evals[:n_e] + dism[:n_d]:
        if h["type"] == "patch_eval":
            rows.append(
                f"eval {h['slug']} fp={str(h.get('fingerprint') or '')[:10]} "
                f"lever={h.get('lever')} verdict={h.get('verdict')}"
            )
        else:
            rows.append(
                f"dismissed id={h.get('cluster_id')} fp={str(h.get('fingerprint') or '')[:10]} "
                f"reason={str(h.get('reason') or '')[:50]}"
            )
    return "\n".join(rows) or "(none)"


def _candidate_clusters(st, evals: list[dict]) -> list[dict]:
    """Open FRICTION candidates, plus 'open' clusters whose patch was rolled back / degraded (re-proposable)."""
    bad = [e for e in evals if e.get("verdict") in _BAD_VERDICTS]
    bad_fps = {e["fingerprint"] for e in bad if e.get("fingerprint")}
    bad_ids = {e["cluster_id"] for e in bad if e.get("cluster_id") is not None}
    rows = st.clusters(polarity="FRICTION", status="candidate") + [
        c for c in st.clusters(polarity="FRICTION", status="open")
        if c["fingerprint"] in bad_fps or c["id"] in bad_ids
    ]
    return sorted(rows, key=lambda c: (-float(c.get("impact_score") or 0.0), int(c.get("id") or 0)))


def prepare(cfg, days=7, embedder=None, run_sync=True) -> dict:
    from . import cluster, telemetry

    st = Store(cfg)
    if run_sync:
        telemetry.sync(cfg, quiet=True)
        cluster.cluster_signals(cfg, st, embedder=embedder)

    man, _ = manifest.ensure(cfg)
    health = telemetry.health_summary(cfg, st, days=days)
    evals = st.patch_evals()
    cands = _candidate_clusters(st, evals)
    anchors = sorted(
        st.clusters(polarity="WIN", status="anchor"),
        key=lambda a: (-int(a.get("session_count") or 0), -float(a.get("impact_score") or 0.0)),
    )
    dismissed = st.clusters(status="dismissed")
    rej_edits = st.rejected_edits(pillar="harness", limit=8)
    patch_history = [
        {
            "type": "patch_eval",
            "slug": e["slug"],
            "fingerprint": e.get("fingerprint"),
            "lever": e.get("lever"),
            "verdict": e.get("verdict"),
            "pre_health": e.get("pre_health"),
            "post_health": e.get("post_health"),
        }
        for e in evals
    ] + [
        {
            "type": "dismissed",
            "cluster_id": d["id"],
            "fingerprint": d.get("fingerprint"),
            "title": (d.get("exemplar") or {}).get("title", ""),
            "reason": (d.get("exemplar") or {}).get("status_reason", ""),
        }
        for d in dismissed
    ] + [
        {
            "type": "rejected_edit",
            "cluster_id": r.get("target"),
            "fingerprint": r.get("target"),
            "reason": f"rejected({r.get('score_delta', 0):+.2f}): {r.get('gate_reason')}",
        }
        for r in rej_edits
    ]

    limit = min(4000, int(cfg["telemetry"].get("audit_max_input_tokens", 4000)))
    sys_t = tokens.count(AUDIT_SYSTEM)
    health_blk = _fmt_health(health)
    hist_blk = tokens.trim(_fmt_history(patch_history), 500)  # reserved budget; candidates shrink instead
    from . import shim_review
    shim_blk = shim_review.audit_block(cfg, days=max(days, 14), max_tokens=200)  # reserved like hist_blk

    def _build(man_cap, max_cands, max_ex, ex_chars, max_anc):
        m_txt = tokens.trim(man, man_cap)
        c_txt = _fmt_candidates(cands, max_cands, max_ex, ex_chars)
        a_txt = _fmt_anchors(anchors, max_anc)
        u = (
            f"MANIFEST\n{m_txt}\n\n"
            f"HEALTH & SKILL ROI\n{health_blk}\n\n"
            f"PATCH HISTORY\n{hist_blk}\n\n"
            f"SHIM REVIEW (deterministic; yaml changes need a PR, not audit-finalize)\n{shim_blk}\n\n"
            f"FRICTION CANDIDATES\n{c_txt}\n\n"
            f"WIN ANCHORS\n{a_txt}"
        )
        return u, m_txt, c_txt, a_txt

    man_cap, max_cands, max_ex, ex_chars, max_anc = 800, 10, 2, 220, 5
    user, m_txt, c_txt, a_txt = _build(man_cap, max_cands, max_ex, ex_chars, max_anc)

    steps = [
        (800, 10, 1, 120, 5),
        (800, 10, 0, 0, 5),
        (800, 5, 0, 0, 3),
        (800, 3, 0, 0, 3),
        (800, 1, 0, 0, 1),
        (500, 1, 0, 0, 1),
        (300, 1, 0, 0, 1),
        (150, 1, 0, 0, 1),
    ]
    for step in steps:
        if sys_t + tokens.count(user) + 8 <= limit:
            break
        man_cap, max_cands, max_ex, ex_chars, max_anc = step
        user, m_txt, c_txt, a_txt = _build(man_cap, max_cands, max_ex, ex_chars, max_anc)

    if sys_t + tokens.count(user) + 8 > limit:
        user = tokens.trim(user, max(0, limit - sys_t - 8))

    user_t = tokens.count(user)
    total = sys_t + user_t + 8
    breakdown = {
        "system": sys_t,
        "manifest": tokens.count(m_txt),
        "health": tokens.count(health_blk),
        "candidates": tokens.count(c_txt),
        "anchors": tokens.count(a_txt),
        "patch_history": tokens.count(hist_blk),
        "shim": tokens.count(shim_blk),
        "framing": 8,
    }
    cands_summary = [
        {
            "id": c["id"],
            "fingerprint": c["fingerprint"],
            "count": c["count"],
            "session_count": c["session_count"],
            "impact_score": c["impact_score"],
            "title": (c.get("exemplar") or {}).get("title", ""),
            "recommended_lever": (c.get("exemplar") or {}).get("recommended_lever", "skill"),
        }
        for c in cands
    ]
    anchors_summary = [
        {
            "id": a["id"],
            "fingerprint": a["fingerprint"],
            "count": a["count"],
            "session_count": a["session_count"],
            "title": (a.get("exemplar") or {}).get("title", ""),
        }
        for a in anchors
    ]
    return {
        "prepare": True,
        "system": AUDIT_SYSTEM,
        "user": user,
        "total": total,
        "tokens": breakdown,
        "method": tokens.method(),
        "days": days,
        "health": health,
        "candidates": cands_summary,
        "anchors": anchors_summary,
        "patch_history": patch_history,
        "llm_tokens": 0,
    }


def _parse_proposals(raw) -> list:
    if raw is None:
        return []
    if isinstance(raw, list):
        return raw
    if isinstance(raw, dict):
        return [raw]
    if not isinstance(raw, str):
        raise ValueError("proposals must be a JSON array or list")
    txt = raw.strip()
    if not txt:
        return []
    try:
        data = json.loads(txt)
    except json.JSONDecodeError:
        data = None
        dec = json.JSONDecoder()
        for m in re.finditer(r"[\[{]", txt):
            try:
                obj, _ = dec.raw_decode(txt, m.start())
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict) or (isinstance(obj, list) and any(isinstance(x, dict) for x in obj)):
                data = obj
                break
        if data is None:
            raise ValueError("proposals: no valid JSON array/object found in input")
    if isinstance(data, dict):
        data = [data]
    if not isinstance(data, list):
        raise ValueError("proposals JSON must be an array")
    return data


def _sanitize_slug(raw_slug: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", str(raw_slug or "").lower()).strip("-")
    if s.startswith("audit-"):
        s = s[len("audit-"):].strip("-")
    return s[:50].strip("-")


def _check_hook_artifact(art: dict) -> None:
    if set(art) != {"hooks"}:
        raise ValueError("hook artifact may only contain the top-level key 'hooks'")
    for event, groups in art["hooks"].items():
        if event not in HOOK_EVENTS:
            raise ValueError(f"hook event {event!r} not allowed (allowed: {', '.join(sorted(HOOK_EVENTS))})")
        if not isinstance(groups, list) or not groups:
            raise ValueError(f"hooks.{event} must be a non-empty list")
        for g in groups:
            if not isinstance(g, dict) or not isinstance(g.get("hooks"), list) or not g["hooks"]:
                raise ValueError(f"hooks.{event} entries need a non-empty 'hooks' list")
            if "matcher" in g and not isinstance(g["matcher"], str):
                raise ValueError("hook matcher must be a string")
            for h in g["hooks"]:
                cmd = h.get("command") if isinstance(h, dict) else None
                if not isinstance(h, dict) or h.get("type") != "command" or not isinstance(cmd, str) or not cmd.strip():
                    raise ValueError("each hook must be {type: 'command', command: <non-empty string>}")
                if len(cmd) > 500:
                    raise ValueError("hook command longer than 500 chars")
                for seg in _cmd_segments(cmd):  # quoted text (echo messages) is masked, not a command
                    for pat in _DANGEROUS_CMD:
                        if pat.search(seg):
                            raise ValueError(f"hook command rejected as unsafe (matches {pat.pattern!r})")


def _validate_artifact(lever: str, art, prop: dict, slug: str | None = None) -> tuple[str, str]:
    if lever == "hook":
        if isinstance(art, str):
            try:
                art = json.loads(art)
            except Exception as e:
                raise ValueError(f"hook artifact invalid JSON: {e}")
        if not isinstance(art, dict) or not isinstance(art.get("hooks"), dict) or not art["hooks"]:
            raise ValueError("hook artifact must be a JSON object with non-empty 'hooks' dict")
        _check_hook_artifact(art)
        return "hook.settings.snippet.json", json.dumps(art, indent=2) + "\n"

    if lever == "skill":
        if not isinstance(art, str):
            raise ValueError("skill artifact must be markdown string")
        fm = re.match(r"^---\s*\n(.*?)\n---\s*\n", art, re.S)
        if not fm:
            raise ValueError("skill artifact missing YAML frontmatter")
        hdr = fm.group(1)
        nm = re.search(r"^name:\s*(\S+)", hdr, re.M)
        if not nm or not SLUG.match(nm.group(1)):
            raise ValueError("skill frontmatter name: must match ^[a-z0-9][a-z0-9-]*$")
        if slug is not None and nm.group(1) != slug:
            raise ValueError(f"skill frontmatter name {nm.group(1)!r} must equal the proposal slug {slug!r}")
        if not re.search(r"^description:\s*\S+", hdr, re.M):
            raise ValueError("skill frontmatter missing description:")
        if tokens.count(art) > 400:
            raise ValueError(f"skill artifact exceeds 400 tokens ({tokens.count(art)})")
        return "SKILL.draft.md", art.rstrip() + "\n"

    if lever == "instruction":
        if not isinstance(art, str):
            raise ValueError("instruction artifact must be string")
        lines = [l for l in art.splitlines() if l.strip()]
        if not (1 <= len(lines) <= 3):
            raise ValueError(f"instruction artifact must have 1-3 non-empty lines (got {len(lines)})")
        if tokens.count(art) > 150:
            raise ValueError(f"instruction artifact exceeds 150 tokens ({tokens.count(art)})")
        if not str(prop.get("prune_target") or "").strip():
            raise ValueError("instruction proposal must specify a non-empty prune_target")
        return "CLAUDE.md.snippet", art.rstrip() + "\n"

    raise ValueError(f"unsupported lever {lever!r}")


def _new_staged_dir(cfg, today: str, slug: str):
    """Create a fresh staged dir; never reuse (or overwrite) an existing proposal for the same slug on any date."""
    base = cfg["paths"]["staged_dir"]
    existing = [p.name for p in base.iterdir()] if base.is_dir() else []
    n = 1
    while True:
        tag = f"audit-{slug}" + ("" if n == 1 else f"-{n}")
        if not any(name == tag or name.endswith("-" + tag) for name in existing):
            d = stage.safe_path(cfg, f"{today}-{tag}")
            try:
                d.mkdir(parents=True, exist_ok=False)
                return d, tag
            except FileExistsError:
                pass
        n += 1


def _stage_proposal(cfg, st, health, today, prop, lever, slug, art_filename, art_text, dry_run, no_notion):
    cid = prop.get("cluster_id")
    fp = prop.get("fingerprint")
    try:
        cid_int = int(cid) if cid is not None else None
    except (TypeError, ValueError):
        cid_int = None  # model returned a non-numeric id; fall back to the fingerprint
    cl = st.cluster(cid_int) if cid_int is not None else None
    if cl is None and fp:
        cl = st.cluster_by_fp(fp)
    in_db = cl is not None
    if cl is None:
        cl = {
            "id": cid_int if cid_int is not None else 0,
            "fingerprint": fp or f"manual-{slug}",
            "count": 0,
            "session_count": 0,
            "impact_score": 0.0,
            "exemplar": {"title": str(prop.get("title") or slug)},
        }

    prop_norm = dict(prop, slug=slug, lever=lever, title=str(prop.get("title") or slug))
    d, tag = _new_staged_dir(cfg, today, slug)
    try:
        stage.safe_path(cfg, d.name, art_filename).write_text(art_text)

        # same unit as the post-merge rate: cluster signals inside the audit window / turns inside the window
        win_hits = len(st.signals(cluster_id=cl["id"], since_ts=health.get("since_ts"))) if in_db else 0
        pre_cluster_rate = round(100.0 * win_hits / max(1, health["turns"]), 2) if win_hits else 0.0
        meta = {
            "slug": slug,
            "staged_name": d.name,
            "cluster_id": cl.get("id"),
            "fingerprint": cl.get("fingerprint"),
            "lever": lever,
            "prune_target": str(prop.get("prune_target") or ""),
            "pre_health": health.get("health_score"),
            "pre_cluster_rate": pre_cluster_rate,
            "pre_win_rate": health.get("win_per_100"),
            "created_ts": time.time(),
        }
        stage.safe_path(cfg, d.name, "audit_meta.json").write_text(json.dumps(meta, indent=2) + "\n")

        payload = notion.audit_payload(cfg, prop_norm, cl, health)
        notion.validate_payload(cfg, payload)
        stage.safe_path(cfg, d.name, "payload.json").write_text(json.dumps(payload, indent=2) + "\n")

        prune_line = f"- Prune target: `{meta['prune_target']}`\n" if meta["prune_target"] else ""
        proposal_md = (
            f"# Audit [{lever}]: {prop_norm['title']}\n\n"
            f"- Health score: {health.get('health_score', 0):.1f}\n"
            f"- Cluster: `{cl.get('id')}` (`{cl.get('fingerprint')}`)\n"
            f"- Impact: {cl.get('impact_score', 0)} ({cl.get('session_count', 0)} sessions, {cl.get('count', 0)} signals)\n"
            f"- Lever: `{lever}` (artifact: `{art_filename}`)\n"
            f"{prune_line}\n"
            f"## Rationale\n\n{prop.get('rationale') or prop.get('summary') or prop_norm['title']}\n\n"
            f"## Apply\n\n```bash\nwsl-t3 apply {tag}\n```\n"
        )
        stage.safe_path(cfg, d.name, "proposal.md").write_text(proposal_md)

        nres = {"mode": "skipped"} if no_notion else notion.write(cfg, payload, dry_run=dry_run)
        if in_db:
            st.set_cluster_status(cl["id"], "staged")
    except BaseException:
        shutil.rmtree(d, ignore_errors=True)  # never leave an orphan half-staged proposal
        raise
    return d, nres, art_filename, cl, prop_norm


def finalize(cfg, raw_proposals, billed=0, days=7, dry_run=False, no_notion=False) -> dict:
    from . import telemetry

    st = Store(cfg)
    health = telemetry.health_summary(cfg, st, days=days)
    proposals = _parse_proposals(raw_proposals)
    today = datetime.date.today().isoformat()

    staged_out, rejected, notion_out = [], [], []
    accepted_summary = []
    first_ref = None

    for prop in proposals:
        if not isinstance(prop, dict):
            rejected.append({"proposal": prop, "reason": "proposal must be an object"})
            continue
        lever = str(prop.get("lever") or "").strip().lower()
        if lever not in LEVERS:
            rejected.append({"proposal": prop, "reason": f"invalid lever {lever!r}"})
            continue
        slug = _sanitize_slug(prop.get("slug") or prop.get("title") or "")
        if not slug or not SLUG.match(slug):
            rejected.append({"proposal": prop, "reason": "invalid or empty slug"})
            continue

        try:
            art_filename, art_text = _validate_artifact(lever, prop.get("artifact"), prop, slug=slug)
        except ValueError as e:
            rejected.append({"proposal": prop, "reason": str(e)})
            continue

        try:
            d, nres, art_filename, cl, prop_norm = _stage_proposal(
                cfg, st, health, today, prop, lever, slug, art_filename, art_text, dry_run, no_notion
            )
        except Exception as e:  # one bad proposal (payload/notion/file write) must not sink the whole audit
            rejected.append({"proposal": prop, "reason": f"staging failed: {type(e).__name__}: {e}"})
            continue

        notion_out.append(nres)
        if first_ref is None and nres.get("ref"):
            first_ref = nres["ref"]
        staged_out.append({
            "slug": slug,
            "staged_dir": str(d),
            "artifact": art_filename,
            "lever": lever,
            "cluster_id": cl.get("id"),
            "fingerprint": cl.get("fingerprint"),
        })
        accepted_summary.append({
            "slug": slug,
            "title": prop_norm["title"],
            "lever": lever,
            "cluster_id": cl.get("id"),
            "fingerprint": cl.get("fingerprint"),
        })

    aid = st.put_audit(days, billed, health["health_score"], accepted_summary, notion_ref=first_ref)
    return {
        "audit_id": aid,
        "staged": staged_out,
        "rejected": rejected,
        "notion": notion_out,
        "health_score": health["health_score"],
        "prompt_tokens": billed,
    }


def _heuristic_proposals(cfg, st, patch_history: list[dict]) -> list[dict]:
    cands = _candidate_clusters(st, st.patch_evals())[:3]
    worst: dict = {}  # fingerprint -> highest lever rank that already failed
    for h in patch_history:
        if h.get("type") == "patch_eval" and h.get("verdict") in _BAD_VERDICTS:
            r = _LEVER_RANK.get(str(h.get("lever") or "").lower(), 0)
            worst[h.get("fingerprint")] = max(worst.get(h.get("fingerprint"), -1), r)
    proposals = []
    for c in cands:
        ex = c.get("exemplar") or {}
        lever = str(ex.get("recommended_lever") or "skill").lower()
        if lever not in LEVERS:
            lever = "skill"
        failed = c["fingerprint"] in worst
        if failed:
            failed_lever = next(k for k, v in _LEVER_RANK.items() if v == worst[c["fingerprint"]])
            esc = ESCALATION[failed_lever]
            if _LEVER_RANK[esc] > _LEVER_RANK[lever]:
                lever = esc
        if lever == "hook":
            # Hooks execute commands, so the zero-model path never writes one; a failed skill/hook has nowhere to go.
            if failed:
                continue
            lever = "skill"

        raw_title = ex.get("title") or f"fix-cluster-{c['id']}"
        slug = _sanitize_slug(raw_title) or f"cluster-{c['id']}"
        tags = ", ".join((ex.get("top_tags") or [])[:4]) or "friction"
        sample = str((ex.get("exemplars") or [""])[0]).replace("\n", " ")[:120]
        prune_target = ""

        if lever == "skill":
            skill_slug = slug
            desc = f"Use when handling {tags} to avoid recurring friction."[:180]
            body = (
                f"---\nname: {skill_slug}\ndescription: {desc}\n---\n\n"
                f"# {raw_title[:60]}\n\n"
                f"Addresses recurring `{tags}` friction ({c.get('session_count', 1)} sessions).\n\n"
                f"1. Verify preconditions before running edits or commands.\n"
                f"2. Check recent errors ({sample or 'see cluster exemplars'}) before retrying.\n"
            )
            artifact = tokens.trim(body, 390)
        else:
            prune_target = "stale rule in CLAUDE.md"
            artifact = f"- Guard `{tags}`: verify preconditions before retrying ({raw_title[:50]})."

        proposals.append({
            "cluster_id": c["id"],
            "fingerprint": c["fingerprint"],
            "slug": slug,
            "title": raw_title[:80],
            "lever": lever,
            "confidence": min(95, max(55, int(50 + float(c.get("impact_score") or 0.0) * 5))),
            "summary": f"Address {raw_title[:60]} via {lever}.",
            "rationale": f"Cluster {c['id']} ({c['session_count']} sessions, {c['count']} signals; tags: {tags}).",
            "prune_target": prune_target,
            "artifact": artifact,
        })
    return proposals


def run_audit(cfg, days=7, backend="auto", embedder=None, dry_run=False, no_notion=False) -> dict:
    pkt = prepare(cfg, days=days, embedder=embedder)
    st = Store(cfg)
    try:
        b = judge.resolve(cfg, backend)
    except ValueError:
        b = {"name": "heuristic"}
    name = b["name"]
    used = name
    billed = 0
    raw_proposals = None

    if name == "replay":
        try:
            raw_proposals, billed = judge.call_replay(cfg, pkt)
        except Exception as e:
            used = f"heuristic (replay failed: {type(e).__name__})"
    elif name not in ("heuristic", "mock"):
        try:
            if b.get("key_env") and not b.get("key"):
                raise KeyError(b["key_env"] + " unset")
            raw_proposals, billed = judge.CALLS[b["proto"]](
                b, cfg, {"system": pkt["system"], "user": pkt["user"], "total": pkt["total"]}
            )
            used = f"{name}:{b['model']}"
        except Exception as e:
            used = f"heuristic ({name} failed: {type(e).__name__})"

    if raw_proposals is None:
        raw_proposals = _heuristic_proposals(cfg, st, pkt["patch_history"])
        billed = pkt["total"] if name == "mock" else 0

    res = finalize(cfg, raw_proposals, billed=billed, days=days, dry_run=dry_run, no_notion=no_notion)
    res["prepare_tokens"] = pkt["total"]
    res["llm_tokens"] = billed
    res["backend"] = used
    return res


def dismiss(cfg, cluster_id, reason="") -> dict:
    st = Store(cfg)
    c = st.cluster(int(cluster_id))
    if not c:
        raise SystemExit(f"cluster {cluster_id} not found")
    st.set_cluster_status(c["id"], "dismissed", reason=reason or "dismissed by user")
    return st.cluster(c["id"])


def _parse_since(since) -> float:
    if isinstance(since, (int, float)):
        return float(since)
    s = str(since).strip()
    try:
        return float(s)
    except ValueError:
        pass
    try:
        dt = datetime.datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        raise SystemExit(f"invalid --since {since!r}: use epoch seconds or ISO-8601 (e.g. 2026-01-31T12:00:00Z)")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)  # naive timestamps are UTC, never machine-local
    return dt.timestamp()


def _turns_since(cursors: list[dict], ts: float) -> int:
    """Turns after ts. Sessions straddling ts only count the post-ts share (turn_count is cumulative)."""
    total = 0
    for c in cursors:
        n = int(c.get("turn_count") or 0)
        first, last = c.get("first_ts"), c.get("last_ts")
        if first is not None and last is not None and first < ts:
            span = last - first
            n = round(n * max(0.0, last - ts) / span) if span > 0 else 0
        total += n
    return total


def evaluate(cfg, slug, since=None, min_turns=None, recluster=True) -> dict:
    from . import apply as apply_mod, cluster, telemetry

    st = Store(cfg)
    candidates = [slug, f"audit-{slug}"]
    if slug.startswith("audit-"):
        candidates.append(slug.removeprefix("audit-"))
    row = next((st.patch_eval(c) for c in candidates if st.patch_eval(c)), None)
    if not row:
        raise SystemExit(f"no patch_eval record for '{slug}'")
    if row.get("verdict") == "ROLLED_BACK":
        return {
            "slug": row["slug"],
            "verdict": "ROLLED_BACK",
            "display": "ROLLED_BACK (patch was rolled back; not re-evaluated)",
            "pre_health": row.get("pre_health"),
        }

    if since is not None:
        effective_ts = _parse_since(since)
    elif row.get("effective_ts") is not None:
        effective_ts = float(row["effective_ts"])
    else:
        rf = apply_mod._rec(cfg, row["slug"])
        rec = json.loads(rf.read_text()) if rf.exists() else None
        sha = apply_mod._merged_commit(cfg["root"], rec, row["slug"])
        if not sha:
            st.update_patch_eval(row["slug"], verdict="PENDING_MERGE")
            return {
                "slug": row["slug"],
                "verdict": "PENDING_MERGE",
                "display": "PENDING_MERGE (PR not merged yet)",
                "pre_health": row.get("pre_health"),
            }
        ts_str = apply_mod.git(cfg["root"], "log", "-1", "--format=%ct", sha)
        effective_ts = float(ts_str.strip())

    if recluster:
        cluster.cluster_signals(cfg, st)
        # cluster_signals may rewrite this patch's cluster_id/fingerprint (embedder reset + carry_over
        # remap): re-read the row so the checks below use the post-recluster values, not a stale copy.
        fresh = st.patch_eval(row["slug"])
        if fresh:
            row = fresh

    cid = row.get("cluster_id")
    if cid is not None and st.cluster(cid) is None:
        # embedder reset / re-cluster left a dangling id: re-link by fingerprint or give up honestly
        relinked = st.cluster_by_fp(row["fingerprint"]) if row.get("fingerprint") else None
        if relinked is None:
            st.update_patch_eval(row["slug"], effective_ts=effective_ts, verdict="INSUFFICIENT_DATA")
            return {
                "slug": row["slug"],
                "verdict": "INSUFFICIENT_DATA",
                "display": "INSUFFICIENT_DATA (cluster no longer exists after re-clustering)",
                "cluster_missing": True,
                "pre_health": row.get("pre_health"),
            }
        cid = relinked["id"]
        st.update_patch_eval(row["slug"], cluster_id=cid)

    post_turns = _turns_since(st.cursors(since_ts=effective_ts), effective_ts)
    min_t = int(min_turns) if min_turns is not None else int(cfg["telemetry"].get("eval_min_turns", 10))
    if post_turns < min_t:
        st.update_patch_eval(row["slug"], effective_ts=effective_ts, verdict="INSUFFICIENT_DATA")
        return {
            "slug": row["slug"],
            "verdict": "INSUFFICIENT_DATA",
            "display": f"INSUFFICIENT_DATA ({post_turns}/{min_t} turns)",
            "post_turns": post_turns,
            "min_turns": min_t,
            "pre_health": row.get("pre_health"),
        }

    post_summary = telemetry.health_summary(cfg, st, since_ts=effective_ts)
    post_health = float(post_summary["health_score"])
    post_win_rate = float(post_summary["win_per_100"])

    cluster_cache = {}
    post_cluster_hits = 0
    for sig in st.signals(polarity="FRICTION", since_ts=effective_ts):
        scid = sig.get("cluster_id")
        if cid is not None and scid == cid:
            post_cluster_hits += 1
            continue
        if scid is not None and row.get("fingerprint"):
            if scid not in cluster_cache:
                cluster_cache[scid] = st.cluster(scid)
            cl = cluster_cache[scid]
            if cl and cl.get("fingerprint") == row["fingerprint"]:
                post_cluster_hits += 1

    post_cluster_rate = round(100.0 * post_cluster_hits / post_turns, 2)
    pre_health = float(row.get("pre_health") if row.get("pre_health") is not None else 80.0)
    pre_cluster = float(row.get("pre_cluster_rate") or 0.0)
    pre_win = float(row.get("pre_win_rate") or 0.0)

    health_drop_thr = float(cfg["telemetry"].get("eval_health_drop", 5.0))
    win_drop_ratio = float(cfg["telemetry"].get("eval_win_drop_ratio", 0.6))
    win_regressed = (pre_win >= 2.0) and (post_win_rate <= pre_win * win_drop_ratio) and ((pre_win - post_win_rate) >= 2.0)
    health_regressed = post_health <= pre_health - health_drop_thr
    cluster_worsened = (post_cluster_rate > pre_cluster * 1.15) and ((post_cluster_rate - pre_cluster) >= 1.0)
    cluster_improved = (pre_cluster > 0 and post_cluster_rate <= pre_cluster * 0.5) or (
        post_health >= pre_health + health_drop_thr and post_cluster_rate <= pre_cluster
    )

    if health_regressed or cluster_worsened or win_regressed:
        verdict = "DEGRADED"
        display = f"DEGRADED (run: wsl-t3 rollback {row['slug']})"
    elif cluster_improved:
        verdict = "IMPROVED"
        display = "IMPROVED"
    else:
        verdict = "NO CHANGE"
        display = "NO CHANGE"

    st.update_patch_eval(
        row["slug"],
        effective_ts=effective_ts,
        post_health=post_health,
        post_cluster_rate=post_cluster_rate,
        post_win_rate=post_win_rate,
        verdict=verdict,
    )
    return {
        "slug": row["slug"],
        "verdict": verdict,
        "display": display,
        "effective_ts": effective_ts,
        "post_turns": post_turns,
        "pre_health": pre_health,
        "post_health": post_health,
        "pre_cluster_rate": pre_cluster,
        "post_cluster_rate": post_cluster_rate,
        "pre_win_rate": pre_win,
        "post_win_rate": post_win_rate,
        "win_regressed": win_regressed,
        "health_regressed": health_regressed,
        "cluster_worsened": cluster_worsened,
    }


def archive_candidate(cfg, slug: str, diff_text: str, scores: dict, trace_excerpt: str = ""):
    """Meta-Harness candidate archive: persist candidate source diff, scores, and raw trace excerpt."""
    from pathlib import Path
    raw = (cfg.get("skillopt") or {}).get("candidates_dir") or "state/candidates"
    p = Path(raw)
    if p.is_absolute():
        base = p
    elif str(raw).startswith("state/"):
        base = Path(cfg["paths"]["state_dir"]) / Path(*p.parts[1:])
    else:
        base = Path(cfg["root"]) / p
    d = base / slug
    d.mkdir(parents=True, exist_ok=True)
    (d / "source.diff").write_text(diff_text or "")
    (d / "scores.json").write_text(json.dumps(scores or {}, indent=2) + "\n")
    if trace_excerpt:
        (d / "trace_excerpt.txt").write_text(trace_excerpt)
    return d


def file_degraded_issue(cfg, st, eval_res: dict, dry_run: bool = False) -> dict:
    """File a deduplicated GitHub issue when a merged patch flips to DEGRADED (before SessionStart warning)."""
    import subprocess
    slug = str(eval_res.get("slug") or "")
    if not slug:
        return {"filed": False, "reason": "missing slug"}
    kv_key = f"degraded_issue:{slug}"
    existing = st.kv_get(kv_key)
    if existing:
        return {"filed": False, "already_filed": True, "url": existing}
    if not (cfg.get("skillopt") or {}).get("file_degraded_issue", True):
        return {"filed": False, "reason": "disabled in config"}

    title = f"[wsl-t3] DEGRADED patch: {slug}"
    body = (
        f"Automated telemetry evaluation flagged merged patch `{slug}` as **DEGRADED**.\n\n"
        f"- **Health score**: {eval_res.get('pre_health')} -> {eval_res.get('post_health')}\n"
        f"- **Cluster rate**: {eval_res.get('pre_cluster_rate')} -> {eval_res.get('post_cluster_rate')}\n"
        f"- **WIN rate**: {eval_res.get('pre_win_rate')} -> {eval_res.get('post_win_rate')}\n"
        f"- **Post-merge turns**: {eval_res.get('post_turns')}\n\n"
        f"### Recommended Action\n\n```bash\nwsl-t3 rollback {slug}\n```\n"
    )
    if dry_run:
        return {"filed": False, "dry_run": True, "title": title, "body": body}
    try:
        r = subprocess.run(
            ["gh", "issue", "create", "--title", title, "--body", body],
            cwd=cfg["root"], capture_output=True, text=True, timeout=15,
        )
        if r.returncode == 0:
            url = r.stdout.strip().splitlines()[-1].strip() if r.stdout.strip() else "filed"
            st.kv_set(kv_key, url)
            return {"filed": True, "url": url}
        return {"filed": False, "reason": (r.stderr or r.stdout or f"gh exit {r.returncode}").strip()[:200]}
    except Exception as e:
        return {"filed": False, "reason": f"{type(e).__name__}: {e}"}


def check_degraded_patches(cfg, st, file_issues: bool = False, dry_run: bool = False) -> list[dict]:
    from . import apply as apply_mod, cluster

    min_t = int(cfg["telemetry"].get("eval_min_turns", 10))
    due = []
    for row in st.patch_evals():
        if row.get("verdict") in ("ROLLED_BACK", "IMPROVED"):
            continue
        try:
            eff_ts = row.get("effective_ts")
            if eff_ts is None:
                rf = apply_mod._rec(cfg, row["slug"])
                rec = json.loads(rf.read_text()) if rf.exists() else None
                sha = apply_mod._merged_commit(cfg["root"], rec, row["slug"])
                if not sha:
                    continue
                eff_ts = float(apply_mod.git(cfg["root"], "log", "-1", "--format=%ct", sha).strip())
            if _turns_since(st.cursors(since_ts=float(eff_ts)), float(eff_ts)) >= min_t:
                due.append((row["slug"], float(eff_ts)))
        except Exception as e:
            log.warning("check_degraded_patches: skipping %s: %s: %s", row.get("slug"), type(e).__name__, e)
    degraded = []
    if due:
        try:
            cluster.cluster_signals(cfg, st)  # once, not once per patch
        except Exception as e:
            log.warning("check_degraded_patches: clustering failed: %s: %s", type(e).__name__, e)
    for slug, eff_ts in due:
        try:
            res = evaluate(cfg, slug, since=eff_ts, min_turns=min_t, recluster=False)
            if res.get("verdict") == "DEGRADED":
                if file_issues:
                    res["issue"] = file_degraded_issue(cfg, st, res, dry_run=dry_run)
                degraded.append(res)
        except Exception as e:
            log.warning("check_degraded_patches: evaluating %s failed: %s: %s", slug, type(e).__name__, e)
    return degraded
