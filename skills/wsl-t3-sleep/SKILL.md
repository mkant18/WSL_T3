---
name: wsl-t3-sleep
description: Run the unified SkillOpt-Sleep self-improvement loop across skills, prompt shim, main harness, and telemetry using local transcripts at zero extra API cost.
---

# WSL_T3 Sleep Loop

Run closed-loop self-improvement across all four pillars (skills, prompt shim, main harness, telemetry) using subscription tokens.

## Workflow
1. **Harvest & Prepare (0 LLM tokens):**
   ```bash
   wsl-t3 sleep --prepare --json
   ```
   Syncs transcripts (skipping `[wsl-t3:opt:v1]` sessions), clusters `FRICTION`/`WIN` signals, evaluates pending merged patches (filing a deduplicated GitHub issue if any flipped to `DEGRADED`), and builds a `<= 4,000`-token packet with rejected-edit history.
2. **Propose Bounded Edits:**
   - **Skills** (`L <= 3`): `wsl-t3 skillopt finalize <skill> -`
   - **Shim** (`L <= 2`): `wsl-t3 shim opt finalize -`
   - **Telemetry** (`L <= 2`): `wsl-t3 telemetry-opt finalize -`
   - **Harness**: `wsl-t3 audit-finalize -`
3. **Ratchet Gate & Apply:**
   Every finalize runs an offline strict ratchet (held-out improvement or shorter-wins tie-breaker, zero regressions). Rejections log to `rejected_edits`; acceptances stage for `wsl-t3 apply <slug>` (PR + `verify.sh`). Undo with `wsl-t3 rollback <slug>`.
