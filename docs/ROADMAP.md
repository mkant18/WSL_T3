# WSL_T3 Roadmap

## North Star: Delusional-by-Default Self-Improving Harness
Every agent knows WSL_T3 manages its harness, and every change to that harness is small, verified and reversible.

**Lever hierarchy** (use the first that works):
1. **Deterministic hook**: code that runs every time, 0 tokens, cannot be forgotten.
2. **On-demand skill**: loaded only when triggered; costs tokens only when used.
3. **Surgical instruction edit**: <= 3 lines in an always-loaded file; each line taxes every session.

**Why `main` = live harness.** `install` symlinks agent hosts into this checkout, so whatever `main` contains is what every agent runs. Hence: `main` is protected (PR + passing `verify`, 0 approvals so solo merges stay 1 click), `wsl-t3 apply` works in a git worktree (the live checkout never changes mid-session), and `wsl-t3 sync` is the only thing that moves the live harness forward. `rollback` reverts via PR.

**How `delusional-amplifier` raises quality.** On any plan/build/optimize request it finds the one timid axis, restates the 10x-100x version, locks 1-3 invariants and an automated gate, and only then executes (or asks "go" if blast radius is high). Phase 2 measures whether it actually helps.

## Priority focus: Memory management that preserves useful work

**Goal:** Keep WSL responsive during agent work and local model use without
blocking important tasks, silently reducing model quality, or terminating active
work to satisfy an arbitrary memory target. The first cooperative runtime
controls are implemented; see [Resource management](RESOURCE_MANAGEMENT.md).

**Incident baseline:** [2026-12-15 investigation](MEMORY_INCIDENT_2026-12-15.md).
An interrupted diagnostic left an 18.3 GiB file in RAM-backed `/tmp`, greatly
worsening pressure. Earlier kernel allocation failures predate that file and
remain an open investigation. GPU execution does not eliminate system-memory
use, and low `MemFree` alone is not a sufficient trigger for intervention.

Delivery order:

1. **Observe cheaply.** Extend existing diagnostics with bounded reads of
   available memory, memory PSI, swap activity, tmpfs usage, and recent kernel
   allocation failures. Timestamp findings and distinguish cache occupancy from
   sustained stalls. Avoid inference, model loads, broad filesystem scans, or
   stress tests during diagnosis. Bound sample frequency, output, and retention.
2. **Prevent temporary-storage incidents.** Put large generated artifacts on
   verified disk-backed storage. Check filesystem type, space and an explicit
   size budget before writing. Clean up owned temporary files on normal exit
   and handled signals; account for forced termination with bounded, scoped
   stale-artifact cleanup that preserves active jobs and user files. Never
   fill memory to reproduce a production incident.
3. **Adapt optional work first.** Under sustained pressure, defer optional
   audits, clustering and background maintenance; reduce their concurrency and
   resume with backoff once pressure clears. Preserve queued work and report
   deferrals visibly. Unload only demonstrably idle, managed models when safe;
   do not interrupt shared or active inference. Keep user-requested foreground
   work usable and provide an explicit way to proceed with deferred work.
4. **Measure before enforcing limits.** Establish normal and peak footprints
   for representative tasks before choosing thresholds. Prefer per-workload
   soft controls; consider hard ceilings only as a documented last resort,
   with recovery behavior, visible failures and an explicit override. Do not
   silently shrink context, substitute models, kill sessions, or apply blanket
   limits across WSL. Configuration changes must be reversible and must not
   assume all GPU memory is isolated from host memory.

Implemented: bounded `resources status`, pressure-aware `--background` admission
for telemetry/clustering/audits/sleep, retained queue with backoff and visible
resume/override, and budgeted disk scratch artifacts for shim candidate review
and explicit kernel diagnostics. Foreground work is unchanged. Idle-model
unloading, media-download storage guards and measured per-workload limits remain
future work; the original allocation failure investigation stays open.

Acceptance criteria:

- Important foreground tasks and active inference complete under normal load;
  optional work resumes after pressure clears without loss or endless retry.
- Diagnostics add bounded overhead and never load a model or allocate bulk
  memory. Tests use recorded counters and small fixtures rather than exhausting
  the live machine.
- Temporary-file handling covers tmpfs destinations, insufficient space,
  interruption and stale owned artifacts without deleting active/user data.
- Validate controls with failure logs, sustained PSI and swap activity, plus
  task completion and latency; a reduction in memory usage alone is not success.
- Keep the original intermittent allocation failures open until lightweight
  observations after cleanup establish their cause and validate a mitigation.

## Phase 2: Passive Transcript Logging and Closed-Loop Harness Evaluator
1. **Zero-token reader.** Byte-offset incremental tail of `~/.claude/projects/**/*.jsonl` (T3 Code / Claude Code) and `~/.codex/sessions/**/*.jsonl`. Offsets in `state/`; no LLM, re-runs read only new bytes.
2. **Deterministic implicit feedback.**
   - `FRICTION`: displeasure phrases, user corrections, reverts/`git checkout`/`git restore` after an edit, repeated identical tool errors.
   - `WIN`: approval ("perfect", "ship it") followed by `git push` / `gh pr create` with zero follow-up edits.
3. **Local clustering.** CPU embeddings (`fastembed`/ONNX) cluster recurring FRICTION episodes; one-off noise is dropped (min cluster size). WIN clusters are kept as regression anchors.
4. **Batch audit.** One prompt (<= 4,000 input tokens: top friction clusters + win anchors + manifest) proposes surgical diffs, written to `staged/` and effectuated through `wsl-t3 apply` (branch + verify + PR). Results sync to Notion NSB.
5. **Closed loop.** A rolling **Harness Health Score** (friction rate per 100 turns, win rate, tool-error rate) is computed before and after each merged change by `wsl-t3 evaluate`; a change that regresses the score or any WIN anchor is flagged DEGRADED and should be reverted with `wsl-t3 rollback` (manual today; see "Not yet").

**Phase 2: Implemented**
- CLI: `wsl-t3 log sync` / `status` / `cluster`, `wsl-t3 audit [--prepare]`, `wsl-t3 audit-finalize`, `wsl-t3 audit-dismiss`, and `wsl-t3 evaluate`.
- Skill & hook: `skills/wsl-t3-audit/SKILL.md` (`/wsl-t3-audit`) and non-blocking `SessionEnd` hook `harness/hooks/telemetry-sync.json`.
- Shim review: `wsl-t3 shim review [--days N] [--candidate YAML] [--corpus JSONL]` (0 LLM tokens) lints practice token budgets, replays a labeled corpus (precision/recall, FP on negatives), summarises `$STATE/shim_inject.jsonl` (metadata-only, written by the shim hook; `WSL_T3_SHIM_NO_LOG=1` disables) and compares friction/win for sessions with vs without each practice. A <=200-token SHIM REVIEW block rides in the `audit --prepare` packet. YAML changes ship as PRs, gated by `--candidate`.
- Notices ("audit due", "patch DEGRADED") are computed on every sync and shown by `wsl-t3 log status` and non-quiet `wsl-t3 log sync`.
- `wsl-t3 evaluate` computes the verdict (IMPROVED / DEGRADED / INSUFFICIENT_DATA) and recommends the rollback command.

**Phase 2: Not yet**
- Automatic rollback on regression: `evaluate` only recommends `wsl-t3 rollback <slug>`; a human runs it.
- Proactive notice surfacing: the `SessionEnd` hook runs `log sync --quiet`, but Claude Code does not display SessionEnd stdout, so notices are pull-only (`log status`, `doctor`) until a visible surface (e.g. a SessionStart hook) is added.
- Scheduled evaluation of merged patches (it is run on demand).
