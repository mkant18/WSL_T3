"""NSB adapter. Writes go through the existing nsb CLI (token from Doppler); --dry-run touches nothing."""
import json
import subprocess

from .judge import LABELS

REQUIRED = ["title", "source_url", "tool_url", "category", "fit_score", "target", "summary", "status"]


def items(cands, metas):
    out = []
    for c in cands:
        if c["type"] in ("repo", "skill", "mcp", "tool", "cli"):
            m = (metas or {}).get(c["name"].lower(), {})
            out.append({"name": c["name"], "url": c.get("url") or "", "stars": m.get("stars"), "desc": (m.get("description") or "")[:100]})
    return out[:12]


def body(p):
    lines = [p["summary"]]
    if len(p.get("items", [])) > 1:
        lines += ["", "Also in this item:"] + [f"- {i['name']} {i['url']} ({i['stars']}*) {i['desc']}".strip() for i in p["items"]]
    return "\n".join(lines)


def build_payload(cfg, reel, verdict, cands, metas=None):
    prim = next((c for c in cands if c["name"] == verdict.get("primary")), None) or (cands[0] if cands else {})
    tool_url = prim.get("url") or (reel["url"] if not prim else "")
    tool_url = tool_url or reel["url"]
    n = cfg["notion"]
    return {"title": f"{verdict.get('primary') or 'Reel'}: {LABELS[verdict['verdict']]}"[:100],
            "source_url": reel["url"], "tool_url": tool_url, "category": verdict["category"],
            "fit_score": verdict["fit"], "target": ", ".join(verdict["targets"]) or "-",
            "summary": verdict["summary"][:400], "status": n["statuses"][verdict["verdict"]],
            "verdict": verdict["verdict"], "items": items(cands, metas)}


def validate_payload(cfg, p):
    errs = []
    for k in REQUIRED:
        if k not in p or p[k] in (None, ""):
            errs.append(f"missing {k}")
    if not errs:
        if not (isinstance(p["fit_score"], int) and 0 <= p["fit_score"] <= 100):
            errs.append("fit_score must be int 0-100")
        if p["category"] not in cfg["notion"]["categories"]:
            errs.append(f"category not in {cfg['notion']['categories']}")
        if p["status"] not in cfg["notion"]["statuses"].values():
            errs.append("status not in config statuses")
        for k in ("source_url", "tool_url"):
            if not str(p[k]).startswith(("http://", "https://", "fixture://")):
                errs.append(f"{k} must be a URL")
        if len(p["title"]) > 100:
            errs.append("title too long")
    if errs:
        raise ValueError("invalid NSB payload: " + "; ".join(errs))
    return True


def body_full(p):
    lines = [p["summary"], "", f"Reel: {p['source_url']}", f"Repo/Tool: {p['tool_url']}",
             f"Category: {p['category']} | Fit: {p['fit_score']} | Verdict: {p['verdict']} | Target: {p['target']}"]
    if len(p.get("items", [])) > 1:
        lines += ["", "Also in this item:"] + [f"- {i['name']} {i['url']} ({i['stars']}*) {i['desc']}".strip() for i in p["items"]]
    return "\n".join(lines)


def command(cfg, p, dry_run=False):
    n = cfg["notion"]
    envp = ["env"] + [f"{k}={v}" for k, v in n.get("env", {}).items()]
    kind = n["pattern_kind"] if p["category"] == "Workflow Pattern" else n["kind"]
    conf = "high" if p["fit_score"] >= n["confidence"]["high"] else "medium" if p["fit_score"] >= n["confidence"]["medium"] else "low"
    cmd = list(n["wrapper"]) + envp + ["nsb", "save", p["title"], "--content", body_full(p), "--json",
           "--kind", kind, "--status", p["status"], "--confidence", conf, "--source", p["source_url"],
           "--tag", n["tag"], "--tag", p["verdict"].replace("_", "-")]
    if p["verdict"] == "apply_project" and p["target"] not in ("", "-"):
        cmd += ["--tag", "project-" + p["target"].split(",")[0].strip().lower().replace(" ", "-")]  # Project is a relation (needs a Notion id)
    if dry_run:
        cmd.append("--dry-run")
    return cmd


def _run(cmd, timeout=60):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def find_existing(cfg, urls):
    """Dedup by Reel/Repo URL via nsb search (read-only). Returns page ref or None."""
    for u in urls:
        r = _run(list(cfg["notion"]["wrapper"]) + ["nsb", "search", "--json", "--limit", "3", u], 30)
        if r.returncode == 0 and u in r.stdout:
            try:
                hits = json.loads(r.stdout)
                hits = hits.get("results", hits) if isinstance(hits, dict) else hits
                for h in hits:
                    if u in json.dumps(h):
                        return h.get("path") or h.get("id") or h.get("url") or "existing"
            except Exception:
                return "existing"
    return None


def write(cfg, p, dry_run=True):
    validate_payload(cfg, p)
    cmd = command(cfg, p, dry_run)
    if dry_run:
        return {"mode": "dry-run", "payload": p, "command": cmd, "ref": None}
    ex = find_existing(cfg, [p["source_url"], p["tool_url"]])
    if ex:
        return {"mode": "duplicate", "payload": p, "ref": ex}
    r = _run(cmd)
    if r.returncode:
        raise RuntimeError("nsb save failed: " + (r.stderr or r.stdout)[-300:])
    return {"mode": "written", "payload": p, "ref": (r.stdout.strip()[:200] or "ok")}
