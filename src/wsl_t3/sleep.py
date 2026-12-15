"""Unified SkillOpt-Sleep orchestrator across all 4 self-improvement pillars (0 extra runtime deps).

Orchestrates:
1. Harvest (telemetry.sync skipping [wsl-t3:opt:v1] replay sessions) + local clustering
2. Post-merge patch evaluation (filing a deduplicated GitHub issue if any merged patch is DEGRADED)
3. Per-pillar bounded optimization packets (harness, shim, skill, telemetry) within <= 4,000 tokens
4. Fast SessionStart 1-line notice surface (wsl-t3 log notice)
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from . import audit, cluster, resources, shim_opt, skillopt, telemetry, telemetry_opt, tokens
from .store import Store

SLEEP_SYSTEM = (
    "You run the unified wsl_t3 SkillOpt-Sleep self-improvement cycle across 4 pillars: "
    "harness, shim, skill, and telemetry. Use bounded edits (L<=3 for skills, L<=2 for shim/telemetry), "
    "never repeat REJECTED EDITS, and never regress WIN anchors or held-out corpora. "
    "Route outputs to: wsl-t3 skillopt finalize <skill>, wsl-t3 shim opt finalize, "
    "wsl-t3 telemetry-opt finalize, or wsl-t3 audit-finalize."
)


def _installed_skills(cfg: dict) -> list[str]:
    root = Path(cfg["root"]) / "skills"
    if not root.is_dir():
        return []
    return sorted(p.name for p in root.iterdir() if p.is_dir() and (p / "SKILL.md").is_file())


def _pick_target_skill(cfg: dict, skill_name: str | None = None) -> str | None:
    if skill_name:
        return skill_name
    skills = _installed_skills(cfg)
    if not skills:
        return None
    # Pick lowest held-out score skill first (deterministic tie-break by name)
    scored = []
    for name in skills:
        sp = skillopt.skill_path(cfg, name)
        ev = skillopt.evaluate_skill(name, sp.read_text(), max_tokens=skillopt.skill_token_cap(cfg, name))
        scored.append((ev["held_score"], -ev["tokens"], name))
    scored.sort()
    return scored[0][2]


def prepare_sleep(
    cfg: dict,
    *,
    pillar: str = "all",
    skill_name: str | None = None,
    days: int = 14,
    epoch: int = 1,
    dry_run: bool = False,
    file_issues: bool = True,
    run_sync: bool = True,
) -> dict[str, Any]:
    """Run harvest -> cluster -> evaluate -> build <=4,000-token combined sleep packet (0 LLM tokens)."""
    st = Store(cfg)
    sync_res = telemetry.sync(cfg, quiet=True) if run_sync else None
    cluster_res = cluster.cluster_signals(cfg, st) if run_sync else None
    degraded = audit.check_degraded_patches(cfg, st, file_issues=file_issues, dry_run=dry_run)

    pillars = ["harness", "shim", "skill", "telemetry"] if pillar == "all" else [pillar]
    sections: dict[str, str] = {}
    meta: dict[str, Any] = {}

    if "harness" in pillars:
        hp = audit.prepare(cfg, days=days, run_sync=False)
        sections["HARNESS AUDIT"] = tokens.trim(hp["user"], 900)
        meta["harness"] = {"candidates": len(hp["candidates"]), "anchors": len(hp["anchors"])}

    if "shim" in pillars:
        sp = shim_opt.prepare(cfg, days=days)
        sections["SHIM OPT"] = tokens.trim(sp["user"], 750)
        meta["shim"] = {"rejected_count": len(sp.get("rejected_edits") or [])}

    if "skill" in pillars:
        target = _pick_target_skill(cfg, skill_name)
        if target:
            kp = skillopt.prepare(cfg, target, days=days, epoch=epoch)
            sections[f"SKILL OPT ({target})"] = tokens.trim(kp["user"], 900)
            meta["skill"] = {"target": target, "baseline": kp["baseline"], "rejected_count": kp["rejected_count"]}
        else:
            sections["SKILL OPT"] = "(no installed skills)"
            meta["skill"] = {"target": None}

    if "telemetry" in pillars:
        tp = telemetry_opt.prepare(cfg, days=days)
        sections["TELEMETRY OPT"] = tokens.trim(tp["user"], 700)
        meta["telemetry"] = {"metrics": tp.get("metrics")}

    slow_days = int((cfg.get("skillopt") or {}).get("slow_update_interval_days", 7))
    last_slow = float(st.kv_get("last_slow_update_ts") or 0.0)
    slow_due = (time.time() - last_slow) >= slow_days * 86400

    limit = min(4000, int((cfg.get("skillopt") or {}).get("sleep_max_input_tokens", 4000)))
    sys_t = tokens.count(SLEEP_SYSTEM)
    header = (
        f"PROVENANCE: {(cfg.get('skillopt') or {}).get('provenance_marker', '[wsl-t3:opt:v1]')}\n"
        f"PILLARS: {', '.join(pillars)} | EPOCH: {epoch} | SLOW_UPDATE_DUE: {slow_due}\n"
        f"DEGRADED_PATCHES: {len(degraded)}"
    )
    body = header + "\n\n" + "\n\n".join(f"=== {k} ===\n{v}" for k, v in sections.items())
    if sys_t + tokens.count(body) + 8 > limit:
        body = tokens.trim(body, max(0, limit - sys_t - 8))
    total = sys_t + tokens.count(body) + 8

    return {
        "prepare": True,
        "pillar": pillar,
        "pillars": pillars,
        "epoch": epoch,
        "slow_update_due": slow_due,
        "degraded": degraded,
        "system": SLEEP_SYSTEM,
        "user": body,
        "total": total,
        "meta": meta,
        "sync": sync_res,
        "cluster": cluster_res,
        "llm_tokens": 0,
    }


def session_notice(cfg: dict) -> str:
    """Fast 1-line notice for SessionStart hook (0 LLM tokens, fail-open)."""
    try:
        st = Store(cfg)
        for row in st.patch_evals():
            if row.get("verdict") == "DEGRADED":
                slug = row["slug"]
                issue_url = st.kv_get(f"degraded_issue:{slug}")
                issue_part = f" ({issue_url})" if issue_url else ""
                return f"wsl-t3: DEGRADED patch '{slug}'{issue_part} — run: wsl-t3 rollback {slug}"
        queued = resources.notice(cfg)
        if queued:
            return queued
        notices = telemetry.check_notices(cfg, st, cheap=True)
        if notices:
            return notices[0]
        staged = Path(cfg["paths"]["staged_dir"])
        if staged.is_dir():
            pending = [p.name for p in sorted(staged.iterdir()) if p.is_dir() and (p / "proposal.md").is_file()]
            if pending:
                return f"wsl-t3: {len(pending)} staged proposal(s) ready (e.g. wsl-t3 apply {pending[0]})"
    except Exception:
        return ""
    return ""
