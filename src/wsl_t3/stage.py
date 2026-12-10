"""Staging: the ONLY place proposals are written. Guard refuses any path outside staged/."""
import json
import re
from pathlib import Path

from .judge import LABELS

FILES = {"skill": "SKILL.draft.md", "claude_md": "CLAUDE.md.snippet", "hook": "hook.settings.snippet.json", "command": "command.draft.md",
         "workflow": "workflow.md", "config": "config.snippet.md", "patch": "patch-plan.md"}


def safe_path(cfg, *parts) -> Path:
    base = cfg["paths"]["staged_dir"].resolve()
    p = base.joinpath(*parts).resolve()
    if base != p and base not in p.parents:
        raise PermissionError(f"blast-radius guard: {p} is outside {base}")
    return p


def _slug(s):
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")[:40] or "item"


def _artifact(v, reel, it, meta):
    a = v.get("artifact") or {}
    kind = a.get("kind") if a.get("kind") in FILES else None
    if not kind:
        kind = {"skill": "skill", "mcp": "config"}.get(it["type"], "patch")
    desc = ((meta or {}).get("description") or it.get("desc") or it.get("evidence") or v["summary"])[:200].replace("\n", " ")
    body = a.get("body") or ""
    if kind == "skill":
        name = _slug(a.get("title") or it["name"])
        body = body or f"# {it['name']}\n\nDRAFT from Reel {reel['url']}. Review before use.\n\n- Trigger: {desc}\n- Steps: (fill in from source)\n"
        return kind, f"---\nname: {name}\ndescription: {desc}\n---\n\n{body}\n"
    if kind == "config":
        body = body or f"claude mcp add {it['name']} -- npx -y {it['name']}   # verify package name first"
        return kind, f"# Config snippet (NOT applied)\n\n```bash\n{body}\n```\n"
    if kind in ("claude_md", "hook", "command", "workflow"):
        return kind, body + "\n"
    steps = body or "1. Read the repo README. 2. Prototype on a branch in the target project. 3. Compare vs current approach."
    return "patch", f"# Patch plan (NOT applied) -> {', '.join(v['targets']) or 'n/a'}\n\n{steps}\n"


def stage(cfg, reel, it, v, meta, payload, date):
    """Only for upgrade_harness / apply_project. Returns staged dir (str) or None."""
    if v["verdict"] not in ("upgrade_harness", "apply_project"):
        return None
    d = safe_path(cfg, f"{date}-{_slug(it['name'] or reel['shortcode'])}")
    d.mkdir(parents=True, exist_ok=True)
    kind, art = _artifact(v, reel, it, meta)
    name = FILES[kind]
    safe_path(cfg, d.name, name).write_text(art)
    safe_path(cfg, d.name, "payload.json").write_text(json.dumps(payload, indent=2))
    safe_path(cfg, d.name, "proposal.md").write_text(
        f"# {LABELS[v['verdict']]}: {it['name']}  (fit {v['fit']})\n\n- Reel: {reel['url']}\n- Item: {it['type']} {payload['tool_url']}\n"
        f"- Target: {payload['target']}\n- Category: {v['category']}\n\n{v['summary']}\n\n"
        + ("## Per-repo fit\n" + "\n".join(f"- {r['repo']}: {r['fit']}" + (f" - {r['how']}" if r.get("how") else "") for r in v["repos"]) + "\n\n" if v.get("repos") else "")
        + (f"## Why / How to integrate\n{v['note']}\n\n" if v.get("note") else "")
        + f"Artifact: `{name}` (staged only; nothing applied to live projects/harness).\nApprove by copying it manually.\n")
    return str(d)
