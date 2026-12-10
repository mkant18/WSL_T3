"""Tier 3 weekly harness audit: prepare <=4k-token packet, validate/stage proposals, evaluate merged patches."""
import datetime
import json
import re
import time

from . import judge, manifest, notion, stage, tokens
from .store import Store

SLUG = re.compile(r"^[a-z0-9][a-z0-9-]*$")
LEVERS = ("hook", "skill", "instruction")
ESCALATION = {"instruction": "skill", "skill": "hook", "hook": "hook"}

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
    rows = []
    for h in history[:max_items]:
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


def prepare(cfg, days=7, embedder=None, run_sync=True) -> dict:
    from . import cluster, telemetry

    st = Store(cfg)
    if run_sync:
        telemetry.sync(cfg, quiet=True)
        cluster.cluster_signals(cfg, st, embedder=embedder)

    man, _ = manifest.ensure(cfg)
    health = telemetry.health_summary(cfg, st, days=days)
    cands = sorted(
        st.clusters(polarity="FRICTION", status="candidate"),
        key=lambda c: (-float(c.get("impact_score") or 0.0), int(c.get("id") or 0)),
    )
    anchors = sorted(
        st.clusters(polarity="WIN", status="anchor"),
        key=lambda a: (-int(a.get("session_count") or 0), -float(a.get("impact_score") or 0.0)),
    )
    evals = st.patch_evals()
    dismissed = st.clusters(status="dismissed")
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
    ]

    limit = min(4000, int(cfg["telemetry"].get("audit_max_input_tokens", 4000)))
    sys_t = tokens.count(AUDIT_SYSTEM)
    health_blk = _fmt_health(health)
    hist_blk = _fmt_history(patch_history)

    def _build(man_cap, max_cands, max_ex, ex_chars, max_anc):
        m_txt = tokens.trim(man, man_cap)
        c_txt = _fmt_candidates(cands, max_cands, max_ex, ex_chars)
        a_txt = _fmt_anchors(anchors, max_anc)
        u = (
            f"MANIFEST\n{m_txt}\n\n"
            f"HEALTH & SKILL ROI\n{health_blk}\n\n"
            f"FRICTION CANDIDATES\n{c_txt}\n\n"
            f"WIN ANCHORS\n{a_txt}\n\n"
            f"PATCH HISTORY\n{hist_blk}"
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
    if not isinstance(raw, str):
        raise ValueError("proposals must be a JSON array or list")
    txt = raw.strip()
    if not txt:
        return []
    fence = re.search(r"```(?:json)?\s*(.*?)```", txt, re.S)
    if fence:
        txt = fence.group(1).strip()
    m = re.search(r"\[.*\]", txt, re.S)
    if m:
        txt = m.group(0)
    data = json.loads(txt)
    if not isinstance(data, list):
        raise ValueError("proposals JSON must be an array")
    return data


def _sanitize_slug(raw_slug: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", str(raw_slug or "").lower()).strip("-")
    if s.startswith("audit-"):
        s = s[len("audit-"):].strip("-")
    return s[:50].strip("-")


def _validate_artifact(lever: str, art, prop: dict) -> tuple[str, str]:
    if lever == "hook":
        if isinstance(art, str):
            try:
                art = json.loads(art)
            except Exception as e:
                raise ValueError(f"hook artifact invalid JSON: {e}")
        if not isinstance(art, dict) or not isinstance(art.get("hooks"), dict) or not art["hooks"]:
            raise ValueError("hook artifact must be a JSON object with non-empty 'hooks' dict")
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
            art_filename, art_text = _validate_artifact(lever, prop.get("artifact"), prop)
        except ValueError as e:
            rejected.append({"proposal": prop, "reason": str(e)})
            continue

        cid = prop.get("cluster_id")
        fp = prop.get("fingerprint")
        cl = st.cluster(int(cid)) if cid is not None else None
        if cl is None and fp:
            cl = st.cluster_by_fp(fp)
        in_db = cl is not None
        if cl is None:
            cl = {
                "id": cid if cid is not None else 0,
                "fingerprint": fp or f"manual-{slug}",
                "count": 0,
                "session_count": 0,
                "impact_score": 0.0,
                "exemplar": {"title": str(prop.get("title") or slug)},
            }

        prop_norm = dict(prop, slug=slug, lever=lever, title=str(prop.get("title") or slug))
        d = stage.safe_path(cfg, f"{today}-audit-{slug}")
        d.mkdir(parents=True, exist_ok=True)
        stage.safe_path(cfg, d.name, art_filename).write_text(art_text)

        pre_cluster_rate = round(100.0 * cl["count"] / max(1, health["turns"]), 2) if cl.get("count") else 0.0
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
            f"## Apply\n\n```bash\nwsl-t3 apply audit-{slug}\n```\n"
        )
        stage.safe_path(cfg, d.name, "proposal.md").write_text(proposal_md)

        if no_notion:
            nres = {"mode": "skipped"}
        else:
            nres = notion.write(cfg, payload, dry_run=dry_run)
        notion_out.append(nres)
        if first_ref is None and nres.get("ref"):
            first_ref = nres["ref"]

        if in_db:
            st.set_cluster_status(cl["id"], "staged")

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
    cands = sorted(
        st.clusters(polarity="FRICTION", status="candidate"),
        key=lambda c: (-float(c.get("impact_score") or 0.0), int(c.get("id") or 0)),
    )[:3]
    bad_fps = {
        h.get("fingerprint"): h.get("lever")
        for h in patch_history
        if h.get("type") == "patch_eval" and h.get("verdict") in ("DEGRADED", "ROLLED_BACK")
    }
    proposals = []
    for c in cands:
        ex = c.get("exemplar") or {}
        lever = str(ex.get("recommended_lever") or "skill").lower()
        if lever not in LEVERS:
            lever = "skill"
        if c["fingerprint"] in bad_fps:
            prev = bad_fps[c["fingerprint"]]
            lever = ESCALATION.get(prev or lever, "hook")

        raw_title = ex.get("title") or f"fix-cluster-{c['id']}"
        slug = _sanitize_slug(raw_title) or f"cluster-{c['id']}"
        tags = ", ".join((ex.get("top_tags") or [])[:4]) or "friction"
        sample = str((ex.get("exemplars") or [""])[0]).replace("\n", " ")[:120]
        prune_target = ""

        if lever == "hook":
            matcher = ex.get("hook_matcher") or ("Bash" if "bash" in tags.lower() else "Edit|Write")
            artifact = {
                "hooks": {
                    "PreToolUse": [
                        {
                            "matcher": matcher,
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": "echo 'WSL_T3 hook guard: check command/edit pattern' >&2",
                                }
                            ],
                        }
                    ]
                }
            }
        elif lever == "skill":
            skill_slug = slug[:40]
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
        return datetime.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


def evaluate(cfg, slug, since=None, min_turns=None) -> dict:
    from . import apply as apply_mod, cluster, telemetry

    st = Store(cfg)
    candidates = [slug, f"audit-{slug}"]
    if slug.startswith("audit-"):
        candidates.append(slug.removeprefix("audit-"))
    row = next((st.patch_eval(c) for c in candidates if st.patch_eval(c)), None)
    if not row:
        raise SystemExit(f"no patch_eval record for '{slug}'")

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

    cluster.cluster_signals(cfg, st)

    cursors = st.cursors(since_ts=effective_ts)
    post_turns = sum(int(c.get("turn_count") or 0) for c in cursors)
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
        if row.get("cluster_id") is not None and scid == row["cluster_id"]:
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


def check_degraded_patches(cfg, st) -> list[dict]:
    from . import apply as apply_mod

    min_t = int(cfg["telemetry"].get("eval_min_turns", 10))
    degraded = []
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
            post_turns = sum(int(c.get("turn_count") or 0) for c in st.cursors(since_ts=float(eff_ts)))
            if post_turns < min_t:
                continue
            res = evaluate(cfg, row["slug"], since=float(eff_ts), min_turns=min_t)
            if res.get("verdict") == "DEGRADED":
                degraded.append(res)
        except Exception:
            continue
    return degraded
