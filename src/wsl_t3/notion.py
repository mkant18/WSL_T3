"""NSB adapter. One note per item + one parent note per reel. Writes go through the nsb CLI (token from Doppler); --dry-run touches nothing."""
import json
import re
import subprocess

from .judge import LABELS

REQUIRED = ["title", "source_url", "tool_url", "category", "fit_score", "target", "summary", "status"]


def ref_url(ref):
    """notion_ref is stored as nsb's JSON ({"url":..}) or a bare string."""
    try:
        j = json.loads(ref)
        return j.get("url") or j.get("saved") or ""
    except Exception:
        return ref or ""


def item_payload(cfg, reel, it, v, meta=None, parent_ref=None, seen_in=()):
    n = cfg["notion"]
    return {"key": it["key"], "parent_key": "reel:" + reel["shortcode"], "item_type": it["type"],
            "title": f"{it['name']}: {LABELS[v['verdict']]}"[:100], "source_url": reel["url"],
            "tool_url": it.get("url") or reel["url"], "category": v["category"], "fit_score": v["fit"],
            "target": ", ".join(v["targets"]) or "-", "repos": v.get("repos", []), "summary": v["summary"][:400], "note": v.get("note", "")[:600],
            "status": n["statuses"][v["verdict"]], "verdict": v["verdict"], "parent_ref": ref_url(parent_ref) if parent_ref else "",
            "seen_in": list(seen_in), "stars": (meta or {}).get("stars")}


def parent_payload(cfg, reel, children):
    """children: [{item fields + verdict (or None) + notion_ref + seen}]"""
    n = cfg["notion"]
    judged = [c for c in children if c.get("verdict")]
    best = max(judged, key=lambda c: c["verdict"]["fit"]) if judged else None
    head = re.sub(r"\s+", " ", re.sub(r"#\w+", "", reel["caption"])).strip()[:55] or reel["shortcode"]
    lines = []
    for c in children:
        v = c.get("verdict")
        tag = (f"{LABELS[v['verdict']]} fit={v['fit']}" if v else c["status"].replace("_", " "))
        lines.append(f"- [{c['type']}] {c['name']}: {tag}" + (" (seen in an earlier reel)" if c.get("seen") else "") +
                     (f" -> {ref_url(c['notion_ref'])}" if c.get("notion_ref") else "") + (f" | {v['summary'][:90]}" if v else ""))
    return {"key": "reel:" + reel["shortcode"], "parent_key": "", "item_type": "reel", "title": f"Reel: {head} ({len(children)} items)"[:100],
            "source_url": reel["url"], "tool_url": reel["url"], "category": "Other", "fit_score": best["verdict"]["fit"] if best else 0,
            "target": "-", "summary": (f"{len(children)} items; best: {best['name']} ({LABELS[best['verdict']['verdict']]})" if best else f"{len(children)} items"),
            "note": "", "status": n["parent_status"], "verdict": best["verdict"]["verdict"] if best else "park", "parent_ref": "",
            "seen_in": [], "children": lines}


def validate_payload(cfg, p):
    errs = []
    for k in REQUIRED:
        if k not in p or p[k] in (None, ""):
            errs.append(f"missing {k}")
    if not errs:
        if not (isinstance(p["fit_score"], int) and 0 <= p["fit_score"] <= 100):
            errs.append("fit_score must be int 0-100")
        if not all(isinstance(r, dict) and r.get("repo") and isinstance(r.get("fit"), int) and 0 <= r["fit"] <= 100 for r in p.get("repos", [])):
            errs.append("repos must be [{repo, fit 0-100, how}]")
        if p["category"] not in cfg["notion"]["categories"]:
            errs.append(f"category not in {cfg['notion']['categories']}")
        if p["status"] not in cfg["notion"]["statuses"].values():
            errs.append("status not in config statuses")
        schemes = ("http://", "https://", "fixture://") + (("audit://",) if p.get("item_type") == "audit" else ())
        for k in ("source_url", "tool_url"):
            if not str(p[k]).startswith(schemes):
                errs.append(f"{k} must be a URL")
        if len(p["title"]) > 100:
            errs.append("title too long")
        if p.get("item_type") == "practice" and not p.get("note"):
            errs.append("practice note missing (Why / How to integrate)")
    if errs:
        raise ValueError("invalid NSB payload: " + "; ".join(errs))
    return True


def _confidence(v, default=50):
    """Proposal confidence -> int 0-100. Accepts 0-1 floats, 0-100 numbers, '85%', and high/medium/low; else default (medium)."""
    if isinstance(v, str):
        s = v.strip().lower()
        if s in ("high", "medium", "med", "low"):
            return {"high": 85, "medium": 55, "med": 55, "low": 25}[s]
        try:
            v = float(s.rstrip("%"))
        except ValueError:
            return default
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v:
        return default
    return max(0, min(100, round(v * 100 if 0 <= v <= 1 else v)))


def audit_payload(cfg, proposal, cluster, health) -> dict:
    n = cfg["notion"]
    lever = proposal["lever"]
    category = {"hook": "Workflow Pattern", "skill": "Skill", "instruction": "Workflow Pattern"}.get(lever, "Workflow Pattern")
    parts = [
        f"Lever: {lever}",
        f"Impact: {cluster.get('impact_score', 0)} ({cluster.get('session_count', 0)} sessions, {cluster.get('count', 0)} signals)",
    ]
    if proposal.get("prune_target"):
        parts.append(f"Prune target: {proposal['prune_target']}")
    if proposal.get("rationale"):
        parts.append(f"Rationale: {proposal['rationale']}")
    return {
        "key": f"audit:{cluster['fingerprint']}",
        "parent_key": "",
        "item_type": "audit",
        "title": f"Audit [{lever}]: {proposal['title']}"[:100],
        "source_url": f"audit://{cluster['fingerprint']}",
        "tool_url": f"audit://cluster/{cluster['id']}",
        "category": category,
        "fit_score": _confidence(proposal.get("confidence")),
        "target": f"harness ({lever})",
        "repos": [],
        "summary": str(proposal.get("summary") or proposal["title"])[:400],
        "note": " | ".join(parts)[:600],
        "status": n["statuses"]["upgrade_harness"],
        "verdict": "upgrade_harness",
        "parent_ref": "",
        "seen_in": [],
        "audit_meta": {
            "health_score": health.get("health_score"),
            "lever": lever,
            "session_count": cluster.get("session_count"),
            "impact_score": cluster.get("impact_score"),
            "prune_target": proposal.get("prune_target", ""),
        },
    }


def body_full(p):
    if p.get("item_type") == "audit":
        meta = p.get("audit_meta") or {}
        lines = [
            p["summary"],
            "",
            f"Audit: {p['source_url']}",
            f"Cluster: {p['tool_url']} | Lever: {meta.get('lever', '-')} | Sessions: {meta.get('session_count', '-')} | Impact: {meta.get('impact_score', '-')}",
            f"Health: {meta.get('health_score', '-')} | Category: {p['category']} | Fit: {p['fit_score']} | Target: {p['target']}",
        ]
        if meta.get("prune_target"):
            lines.append(f"Prune target: {meta['prune_target']}")
        if p.get("note"):
            lines += ["", "## Rationale", p["note"]]
        lines += ["", "wsl-t3-key: " + p["key"]]
        return "\n".join(lines)
    lines = [p["summary"], "", f"Reel: {p['source_url']}"] + ([f"Parent reel note: {p['parent_ref']}"] if p.get("parent_ref") else [])
    if p["item_type"] != "reel":
        lines += [f"Item: {p['item_type']} {p['tool_url']}",
                  f"Category: {p['category']} | Fit: {p['fit_score']} | Verdict: {p['verdict']} | Target: {p['target']}"]
        if p.get("repos"):
            lines += ["", "## Per-repo fit"] + [f"- {r['repo']}: fit {r['fit']}" + (f" - {r['how']}" if r.get("how") else "") for r in p["repos"]]
        if p.get("note"):
            lines += ["", "## Why / How to integrate" if p["item_type"] == "practice" else "## Rationale", p["note"]]
    else:
        lines += ["", "## Items"] + p.get("children", [])
    if p.get("seen_in"):
        lines += ["", "Also seen in: " + ", ".join(p["seen_in"])]
    lines += ["", "wsl-t3-key: " + p["key"]]
    return "\n".join(lines)


def command(cfg, p, dry_run=False):
    n = cfg["notion"]
    envp = ["env"] + [f"{k}={v}" for k, v in n.get("env", {}).items()]
    practice = p["item_type"] in ("practice", "audit") or p["category"] == "Workflow Pattern"
    conf = "high" if p["fit_score"] >= n["confidence"]["high"] else "medium" if p["fit_score"] >= n["confidence"]["medium"] else "low"
    cmd = list(n["wrapper"]) + envp + ["nsb", "save", p["title"], "--content", body_full(p), "--json",
           "--kind", n["pattern_kind"] if practice else n["kind"], "--status", p["status"], "--confidence", conf, "--source", p["source_url"],
           "--tag", n["tag"], "--tag", p["verdict"].replace("_", "-"), "--tag", {"reel": "reel-parent", "practice": "practice", "audit": "audit"}.get(p["item_type"], "item")]
    if p["verdict"] == "apply_project":  # Project is a relation (needs a Notion id): one tag per target repo instead
        for t in ([r["repo"] for r in p.get("repos", [])] or ([] if p["target"] in ("", "-") else p["target"].split(",")))[:3]:
            cmd += ["--tag", "project-" + t.strip().lower().replace(" ", "-")]
    if dry_run:
        cmd.append("--dry-run")
    return cmd


def _run(cmd, timeout=60):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def find_existing(cfg, key):
    """Dedup by the wsl-t3-key marker via nsb search (read-only). Returns page ref or None."""
    marker = "wsl-t3-key: " + key
    r = _run(list(cfg["notion"]["wrapper"]) + ["nsb", "search", "--json", "--limit", "3", marker], 30)
    if r.returncode == 0 and marker in r.stdout:
        try:
            hits = json.loads(r.stdout)
            hits = hits.get("results", hits) if isinstance(hits, dict) else hits
            for h in hits:
                if marker in json.dumps(h):
                    return json.dumps({"url": h.get("url") or h.get("path") or h.get("id") or "existing"})
        except Exception:
            return "existing"
    return None


def append_seen(cfg, ref, text, dry_run=True):
    """0-token 'seen again' link on an existing item note (best effort; nsb update --append)."""
    try:
        path = json.loads(ref).get("id") or ref_url(ref)
    except Exception:
        path = ref_url(ref)
    cmd = list(cfg["notion"]["wrapper"]) + ["env"] + [f"{k}={v}" for k, v in cfg["notion"].get("env", {}).items()] + ["nsb", "update", path, "--append", text, "--json"]
    if dry_run:
        return {"mode": "dry-run", "command": cmd}
    try:
        r = _run(cmd)
        return {"mode": "appended" if r.returncode == 0 else "append-failed", "detail": (r.stderr or "")[-120:]}
    except Exception as e:
        return {"mode": "append-failed", "detail": str(e)[:120]}


def write(cfg, p, dry_run=True):
    validate_payload(cfg, p)
    cmd = command(cfg, p, dry_run)
    if dry_run:
        return {"mode": "dry-run", "payload": p, "command": cmd, "ref": None}
    ex = find_existing(cfg, p["key"])
    if ex:
        return {"mode": "duplicate", "payload": p, "ref": ex}
    r = _run(cmd)
    if r.returncode and "old_fingerprint" in (r.stderr + r.stdout):  # nsb refused to overwrite an existing same-title page (e.g. a legacy v1 note): adopt it, never clobber
        m = re.search(r'"id": "([^"]+)", "url": "([^"]+)"', r.stderr + r.stdout) or re.search(r'"url": "([^"]+)"', r.stderr + r.stdout)
        if m:
            g = m.groups()
            return {"mode": "existing", "payload": p, "ref": json.dumps({"id": g[0], "url": g[1]} if len(g) == 2 else {"url": g[0]})}
    if r.returncode:
        raise RuntimeError("nsb save failed: " + (r.stderr or r.stdout)[-300:])
    try:
        j = json.loads(r.stdout)
        ref = json.dumps({"id": j.get("id"), "url": j.get("url")})
    except Exception:
        ref = r.stdout.strip()[:200] or "ok"
    return {"mode": "written", "payload": p, "ref": ref}
