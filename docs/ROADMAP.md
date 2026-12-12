# WSL_T3 Roadmap

## North Star: Delusional-by-Default Self-Improving Harness
Every agent knows WSL_T3 manages its harness, and every change to that harness is small, verified and reversible.

**Lever hierarchy** (use the first that works):
1. **Deterministic hook**: code that runs every time, 0 tokens, cannot be forgotten.
2. **On-demand skill**: loaded only when triggered; costs tokens only when used.
3. **Surgical instruction edit**: <= 3 lines in an always-loaded file; each line taxes every session.

**Why `main` = live harness.** `install` symlinks agent hosts into this checkout, so whatever `main` contains is what every agent runs. Hence: `main` is protected (PR + passing `verify`, 0 approvals so solo merges stay 1 click), `wsl-t3 apply` works in a git worktree (the live checkout never changes mid-session), and `wsl-t3 sync` is the only thing that moves the live harness forward. `rollback` reverts via PR.

**How `delusional-amplifier` raises quality.** On any plan/build/optimize request it finds the one timid axis, restates the 10x-100x version, locks 1-3 invariants and an automated gate, and only then executes (or asks "go" if blast radius is high). Phase 2 measures whether it actually helps.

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
