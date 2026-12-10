"""Staging: the ONLY place proposals are written. Guard refuses any path outside staged/."""
import json
import re
from pathlib import Path

from .judge import LABELS


def safe_path(cfg, *parts) -> Path:
    base = cfg["paths"]["staged_dir"].resolve()
    p = base.joinpath(*parts).resolve()
    if base != p and base not in p.parents:
        raise PermissionError(f"blast-radius guard: {p} is outside {base}")
    return p


def _slug(s):
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")[:40] or "item"


def _artifact(v, reel, cands, metas):
    a = v.get("artifact") or {}
    prim = next((c for c in cands if c["name"] == v["primary"]), {"type": "pattern", "name": v["primary"], "url": None})
    m = metas.get(prim["name"].lower(), {})
    desc = (m.get("description") or prim.get("evidence") or v["summary"])[:200].replace("\n", " ")
    if prim["type"] == "skill" or a.get("kind") == "skill":
        name = _slug(prim["name"])
        body = a.get("body") or f"# {prim['name']}\n\nDRAFT from Reel {reel['url']}. Review before use.\n\n- Trigger: {desc}\n- Steps: (fill in from source)\n"
        return "SKILL.draft.md", f"---\nname: {name}\ndescription: {desc}\n---\n\n{body}\n"
    if prim["type"] == "mcp" or a.get("kind") == "config":
        body = a.get("body") or f"claude mcp add {prim['name']} -- npx -y {prim['name']}   # verify package name first"
        return "config.snippet.md", f"# Config snippet (NOT applied)\n\n```bash\n{body}\n```\n"
    steps = a.get("body") or "1. Read the repo README. 2. Prototype on a branch in the target project. 3. Compare vs current approach."
    return "patch-plan.md", f"# Patch plan (NOT applied) -> {', '.join(v['targets']) or 'n/a'}\n\n{steps}\n"


def stage(cfg, reel, v, cands, metas, payload, date):
    """Only for upgrade_harness / apply_project. Returns staged dir (str) or None."""
    if v["verdict"] not in ("upgrade_harness", "apply_project"):
        return None
    d = safe_path(cfg, f"{date}-{_slug(v['primary'] or reel['shortcode'])}")
    d.mkdir(parents=True, exist_ok=True)
    name, art = _artifact(v, reel, cands, metas)
    safe_path(cfg, d.name, name).write_text(art)
    safe_path(cfg, d.name, "payload.json").write_text(json.dumps(payload, indent=2))
    safe_path(cfg, d.name, "proposal.md").write_text(
        f"# {LABELS[v['verdict']]}: {v['primary']}  (fit {v['fit']})\n\n"
        f"- Reel: {reel['url']}\n- Tool: {payload['tool_url']}\n- Target: {payload['target']}\n"
        f"- Category: {v['category']}\n\n{v['summary']}\n\n" + "\n".join(f"- {i['name']} {i['url']}" for i in payload.get("items", [])) + f"\n\nArtifact: `{name}` (staged only; nothing applied to live projects/harness).\n"
        f"Approve by copying it manually.\n")
    return str(d)
