# Pinned Pilot Plan: `context-mode` v2.2.14 (`714a05e`) in WSL_T3

> **Mode:** Plan only — no implementation, no installs, no commits to `main`.  
> **Date:** 2026-12-11 (finalized 2026-12-12) | **Target:** `https://github.com/mksglu/context-mode` @ `714a05e5e48a8fc6c13c787ecfe908f9f4a0bbd8` (`v2.2.14`, `Elastic-2.0`)  
> **Plan Path:** `docs/CONTEXT_MODE_PILOT_PLAN.md` (mirror: `staged/2026-12-11-context-mode-pilot/PLAN.md`) | **Apply Slug (once implemented):** `wsl-t3 apply context-mode-pilot`  
> **Locked Decisions (All 5 Approved):** `uvx` for `skillspector`/`semgrep` = **Approved**; Pilot projects = **`~/dev/quantify` + `~/dev/jev-charging-support-germany`** (control: `~/dev/ai_ap_outcomes`); `Read >16 KB` PreToolUse deny = **Keep active in pilot repos** (with `Edit`-before-`Read` telemetry watch + 1-word disable lever); `/tmp` source rebuild = **Approved**; Delivery = **2 PRs**.

---

## 0. Delusional Amplifier (`skills/delusional-amplifier/SKILL.md`)

1. **Axis:** **Reliability & Reproducibility** — treating a third-party plugin as a one-off global install is too timid and unsafe; it leaves security, hook conflicts, and ROI unmeasured.
2. **10x–100x:** Collapse plugin installation, vetting, scoping, secret hygiene, and A/B evaluation into a **pinned, `wsl-t3`-managed, project-scoped pilot pipeline** with a 1-env-var kill-switch, automated `context.db` secret scrubbing, `wsl-t3 evaluate` regression tracking, and a follow-on `wsl-t3 ingest` auto-vetting path using `skill-inspector` — using `context-mode` v2.2.14 on `~/dev/quantify` as Pilot #1.
3. **Invariants:** (a) Existing `scripts/verify.sh` gates (0–4, `wsl_t3_self.md <= 150` tokens, skills `<= 400` tokens, 0-token telemetry sync) stay green with 0 new Python runtime deps; (b) 0 unredacted secrets persist in `CONTEXT_MODE_DATA_DIR` after session end, and `web-fallback.json` + `mcp__web__fetch` + `telemetry-sync.json` remain unbroken; (c) `main` is never touched directly, `ctx_upgrade` is hard-blocked, and rollback is 1 command (`CONTEXT_MODE_DISABLED=1` or `wsl-t3 rollback context-mode-pilot`).
4. **Gate:** `bash scripts/verify_context_mode_pilot.sh && bash scripts/verify.sh` — exits 0 only when all 7 numeric checks pass (37/37 `SHA256SUMS`, bundle-vs-source rebuild diff = 0 semantic diffs, Semgrep 0 ERROR/WARNING, SkillSpector != `REJECT`, 5/5 hook coexistence assertions, 0 secret-canary/env leaks, and telemetry/stats baseline wiring).
5. **Go:** **HIGH BLAST RADIUS** (agent hooks, MCP server execution, `~/.agents` skill router, `uvx` scanner runs) — **stop here and wait for user "go" + Open Question decisions.**

---

## Verified Baseline & Evidence Ledger

Every fact below was verified directly from files or commands in this session (anything not yet run is marked **UNVERIFIED**):

| Claim | Source / Command | Verified Result |
|---|---|---|
| Target commit, version, license, deps | `git clone` -> `/tmp/ctx-mode-714a05e`, `git rev-parse HEAD`, `package.json` | `714a05e5e48a8fc6c13c787ecfe908f9f4a0bbd8`, `v2.2.14`, `Elastic-2.0`, `dependencies: None` |
| Bundle integrity (`SHA256SUMS`) | `(cd /tmp/ctx-mode-714a05e/plugins/claude-code && sha256sum -c SHA256SUMS)` | **37/37 files OK** (`server.mjs` 2,209,942 B, `hook.mjs` 174,156 B, `cli.mjs` 464,421 B, `run.mjs` & `search.mjs` 222,786 B) |
| Build script & target runtime | `/tmp/ctx-mode-714a05e/build/build.mjs:23,88-97`, `node -v` | `node build/build.mjs --out <dir> --sha <40-hex> --version 2.2.14`, pinned `esbuild@0.24.0`, `target: "node24"`; local Node is `v24.19.0` |
| Bundle-to-source equivalence | Not yet rebuilt (requires `npm ci` devDeps) | **UNVERIFIED** — settled by Gate #2 below |
| Plugin hooks & matchers | `/tmp/ctx-mode-714a05e/plugins/claude-code/hooks/claude-code.json` | Hooks `PreToolUse`, `PostToolUse`, `PostToolUseFailure`, `SessionStart`, `UserPromptSubmit`; `PostToolUse` matches `mcp__.*`; `PreToolUse` matches `WebFetch` and `Read` |
| Unconditional `WebFetch` & `Read >16 KB` deny | `/tmp/ctx-mode-714a05e/src/core/policy/decide.ts:89-91,233-246`, `constants.ts:15,378` | `OUTPUT_CAP = 16384`; `webFetch()` denies all hosts except `claude.ai`, `claude.site`, `claudeusercontent.com`; no env flag to disable |
| Env knobs in `context-mode` | `/tmp/ctx-mode-714a05e/src/core/contracts/constants.ts:241,243`, `config-dir.ts:231` | `CONTEXT_MODE_DATA_DIR`, `CONTEXT_MODE_REQUIRE_SECURITY`, `CTX_MCP_HINT_EVERY`, `CLAUDE_PROJECT_DIR` |
| Local scanner binaries | `command -v node npm uv uvx semgrep skillspector` | `node`, `npm`, `uv`, `uvx` present; `semgrep` **MISSING**, `skillspector` **MISSING** |
| Live Claude settings & MCPs | `~/.claude/settings.json`, `~/.claude.json` | Hooks: `SessionStart:3`, `PostToolUse:1`, `PostToolUseFailure:1`, `SessionEnd:1`; global MCPs: `['skills-gateway', 'web']` |
| Live Harness Health baseline (14d) | `uv run --quiet wsl-t3 log status --days 14 --json` | Overall: `health_score=45.0` (57 sessions, 101 turns, 3,593 tool calls, `tool_error_rate=0.0214`, `friction/100=14.85`, `win/100=6.93`) |
| Top active projects (14d telemetry) | `uv run --quiet wsl-t3 log status --days 14 --json` | `quantify`: `health_score=16.7` (30 sess, 36 turns, **1,903 tool calls = 52.9/turn**, `err=0.020`); `ai_ap_outcomes`: `health_score=68.7` (12 sess, 57 turns, 1,316 tool calls) |
| `wsl-t3 apply` tamper-resistance boundary | `src/wsl_t3/apply.py:24-49`, `docs/PHASE2_TELEMETRY_PLAN.md:24` | `apply` only writes `skills/`, `harness/instructions/`, `harness/hooks/`; `scripts/`, `src/`, and `~/.agents/` require a feature-branch PR |
| Router gap & stale skill index | `skill_route` MCP calls + `~/.agents/skills/skill-inspector/SKILL.md` + `routing-eval.jsonl` | `skill-inspector` description omits plugins/MCPs/repos (`"is this GitHub repo safe to install as a plugin"` barely passed at `needs_skill_prob=0.51`); 0 rows in `routing-eval.jsonl`; `delusional-amplifier` is symlinked at `~/.agents/skills/delusional-amplifier/SKILL.md` but missing from `skills-gateway` index (`no indexed skill named 'delusional-amplifier'`) |

---

## 1. The 10x–100x Re-Aim

"Install the `context-mode` Claude Code plugin" is too timid on **reliability and reusability**:
- Running `claude plugin install` registers `plugins/claude-code/hooks/claude-code.json` globally, exposes `ctx_upgrade` (which runs host update commands and rewrites host configs per `src/core/tools/upgrade.ts:1-4`), collides with `harness/hooks/web-fallback.json`, dumps plaintext outputs into `~/.context-mode/context.db`, and produces zero comparative telemetry.

**Re-aimed architecture (4-in-1):**
1. **Measured A/B Pilot (not blind rollout):** Enable `context-mode` **only** on `~/dev/quantify` (52.9 tool calls/turn, Health Score `16.7`) while `~/dev/ai_ap_outcomes` (23.1 tool calls/turn, Health Score `68.7`) runs unmodified as the control cohort. Compare `context.db` byte savings against `wsl-t3 evaluate context-mode-pilot`.
2. **Zero-Blast-Radius Control Plane:** Manage hooks and MCP launch through `wsl-t3` (`harness/hooks/context-mode-pilot.json` + `scripts/context-mode-hook-wrapper.sh` + `scripts/context-mode-mcp`) instead of Claude's opaque plugin loader. This gives us (a) project-directory scoping, (b) `WebFetch` exclusion, (c) `ctx_upgrade` hard-deny, (d) env-scrubbed `ctx_execute`, and (e) an instant `CONTEXT_MODE_DISABLED=1` kill-switch + `wsl-t3 rollback context-mode-pilot`.
3. **Reusable Third-Party Plugin Pilot Pattern:** Track pinned metadata in `harness/plugins/<name>.lock.json` and verify bundle checksums offline in `wsl-t3 doctor` (`src/wsl_t3/doctor.py`), establishing a repeatable template for any future third-party plugin/MCP.
4. **Follow-On Ingest Auto-Vetting (PR #2):** Wire `wsl-t3 ingest` (`skills/wsl-t3-ingest/SKILL.md`) so any `repo`/`skill`/`mcp` item rated `upgrade_harness` or `apply_project` automatically runs `skill-inspector` (and `uvx skillspector` once approved) and attaches the `APPROVE|CAUTION|REJECT` verdict before staging.

---

## 2. Integration Design

### 2.1 Pinning & Checksum Verification
- **Lockfile:** `harness/plugins/context-mode.lock.json` (git-tracked in `wsl_t3`, ~2 KB; does **not** commit 3.3 MB of `.mjs` bundles to git). Records:
  - `repo`: `https://github.com/mksglu/context-mode`
  - `version`: `"2.2.14"`
  - `commit`: `"714a05e5e48a8fc6c13c787ecfe908f9f4a0bbd8"`
  - `license`: `"Elastic-2.0"`
  - `sha256sums_sha256`: SHA-256 of `plugins/claude-code/SHA256SUMS`
  - `bundle_hashes`: exact SHA-256 for `server.mjs`, `hook.mjs`, `cli.mjs`, `run.mjs`, `search.mjs`
- **Install location (`wsl-t3`-managed, NOT `claude plugin install`):**
  - Materialized into `~/.local/share/wsl_t3/plugins/context-mode/714a05e/` (read-only permissions `chmod -R a-w` after verification so nothing can self-mutate bundles).
  - Verified at install time (`sha256sum -c SHA256SUMS` + lockfile hash match) **and** on every `wsl-t3 doctor [--offline]` (`src/wsl_t3/doctor.py` adds a `plugin context-mode` check that fails if any hash drifts or if `~/.claude/plugins` has an unmanaged duplicate).

### 2.2 Pilot Projects & Scoping
- **Pilot Projects (2):** `~/dev/quantify` (highest tool-call volume and lowest Health Score in `wsl-t3 log status --days 14 --json`) and `~/dev/jev-charging-support-germany`.
- **Control Project:** `~/dev/ai_ap_outcomes` (unpiloted; tracked in `wsl-t3 log status`).
- **Scoping Mechanism (0 cost outside pilot repos; ~3 lines of bash in the existing wrapper):**
  - **MCP Server:** Registered **only** in `~/dev/quantify/.mcp.json` and `~/dev/jev-charging-support-germany/.mcp.json` (pointing at `~/dev/wsl_t3/scripts/context-mode-mcp`), NOT in global `~/.claude.json`. Non-pilot sessions load 0 `context-mode` tool schemas (0 token tax).
  - **Hooks:** Registered via `harness/hooks/context-mode-pilot.json` (merged idempotently into `~/.claude/settings.json` by `src/wsl_t3/harness.py:118-186` and tracked in `state/managed_hooks.json` so `wsl-t3 rollback` cleanly removes it). Every hook invokes `scripts/context-mode-hook-wrapper.sh`, which checks:
    1. `[ "${CONTEXT_MODE_DISABLED:-0}" = "1" ] && exit 0` (instant kill-switch)
    2. `case "${CLAUDE_PROJECT_DIR:-$PWD}" in "$HOME/dev/quantify"|"$HOME/dev/quantify/"*|"$HOME/dev/jev-charging-support-germany"|"$HOME/dev/jev-charging-support-germany/"*) ;; *) exit 0 ;; esac` (pure bash, `<5ms`, never spawns `node` outside pilot repos; promoting harness-wide later is deleting this 1 line).
    3. `export CONTEXT_MODE_DATA_DIR="$HOME/.local/state/wsl_t3/context-mode-pilot"` and `export CONTEXT_MODE_REQUIRE_SECURITY=1` before `exec node "$BUNDLE/hook.mjs" --agent claude-code`.

### 2.3 Hook Coexistence & Web MCP Decision
| Existing Component | Collision Analysis | Design Decision |
|---|---|---|
| `harness/hooks/telemetry-sync.json` (`SessionEnd`) | No event overlap (`context-mode` has no `SessionEnd` hook). | **Coexists cleanly.** Add a separate `SessionEnd` hygiene call in `context-mode-pilot.json` (scoped to `quantify`, `timeout: 5`, fail-open) to scrub `context.db`. |
| `harness/hooks/web-fallback.json` + `web_fallback.py` (`PostToolUse` / `PostToolUseFailure` on `WebFetch\|WebSearch`) | **Direct collision** if `context-mode`'s `PreToolUse` denies `WebFetch` (`decide.ts:243-246`). | **Omit `WebFetch` from `context-mode-pilot.json` `PreToolUse` matcher:** use `^(Bash|PowerShell|Read|Grep|Write|Edit|NotebookEdit|mcp__context-mode__ctx_.*)$`. `WebFetch` runs normally and falls back to `mcp__web__fetch`. |
| `PostToolUse` `mcp__.*` matcher (`plugins/claude-code/hooks/claude-code.json`) | Would index `skills-gateway` and `t3-code` internal payloads into `context.db`. | **Narrow `PostToolUse`/`PostToolUseFailure` matcher** to `^(Bash|PowerShell|Read|Grep|Write|Edit|NotebookEdit|mcp__web__.*|mcp__context-mode__ctx_.*)$`. |
| `scripts/web-gateway-mcp`, `sharp-fetch-mcp`, `sharp-search-mcp` | `web-gateway-mcp` uses `curl_cffi==0.17.1` TLS impersonation + lazy Docker `sharp-search-mcp:1.2.1` for bot-protected pages & multi-engine search. `context-mode` `ctx_index` uses plain Node fetch (cannot bypass Cloudflare/bot walls). | **COMPLEMENT, do NOT replace.** Keep global `web` MCP untouched for bot-protected fetches & search; use `context-mode` for local command/file output compression and FTS5 indexing. |

---

## 3. Risk Mitigations as Automated Checks (Not Prose)

| Risk | Mechanism | Automated Enforcement / Check |
|---|---|---|
| **1. Plaintext secrets in `context.db`** | `CONTEXT_MODE_DATA_DIR="$HOME/.local/state/wsl_t3/context-mode-pilot"` (`chmod 700` dir, `600` DB). `SessionEnd` hook runs `scripts/context-mode-hygiene.py`, which opens every `context.db` under `CONTEXT_MODE_DATA_DIR`, applies `wsl_t3.telemetry.redact_secrets()` (`src/wsl_t3/telemetry.py:53`) to all text columns (or deletes matching rows) + `PRAGMA wal_checkpoint(TRUNCATE); VACUUM;`, and prunes project DBs idle `> 7` days (also installable as a daily `cron` / systemd user timer). | **Secret-Leak Canary Test (Gate #6a):** Feed a simulated `PostToolUse(Bash)` containing `sk-proj-CANARY...`, `ghp_CANARY...`, `AKIAIOSFODNN7EXAMPLE` to `hook.mjs`, run `context-mode-hygiene.py`, then binary-grep `context.db`, `context.db-wal`, and `context.db-shm` and assert **0 matches**. |
| **2. `ctx_execute` not an isolated sandbox** | `scripts/context-mode-mcp` launches `server.mjs` with a scrubbed environment: `env -i PATH="$PATH" HOME="$HOME" USER="$USER" LANG="${LANG:-C.UTF-8}" CONTEXT_MODE_DATA_DIR="$CONTEXT_MODE_DATA_DIR" CONTEXT_MODE_REQUIRE_SECURITY=1 node "$BUNDLE/server.mjs" --agent claude-code`. Strips all API keys, Doppler tokens, and cloud creds before Node starts. | **Env-Strip Test (Gate #6b):** Launch `scripts/context-mode-mcp` with `ANTHROPIC_API_KEY=sk-ant-CANARY` and `OPENROUTER_API_KEY=sk-or-v1-CANARY` in parent env; invoke `ctx_execute` dumping `Object.keys(process.env)` and assert **0** secret keys present. |
| **3. `PreToolUse` denies `WebFetch` & `Read >16 KB`** | `WebFetch` removed from `PreToolUse` matcher; `Read >16 KB` **kept active inside pilot repos** (`quantify` + `jev-charging-support-germany`). `decide.ts:324-356` already exempts ranged `Read(offset, limit)`, skills/rules (`isOwnFile`), and images/PDFs (`isMediaRead`). Watch `wsl-t3` telemetry for `Edit`-before-ranged-`Read` friction; disabling later is a 1-word edit (remove `Read\|` from `PreToolUse` in `harness/hooks/context-mode-pilot.json`, 0 code changes). | **Coexistence Test (Gate #5a–b):** Assert `WebFetch` is never denied by wrapper, `web_fallback.py` emits `mcp__web__fetch` hint, `Read >16 KB` with `offset`/`limit` is allowed, and `Read >16 KB` outside pilot repos exits 0 with empty stdout in `< 20ms`. |
| **4. `ctx_upgrade` self-mutation / unpinned `npm i -g`** | (a) Do not install `skills/ctx-upgrade/SKILL.md`; (b) `scripts/context-mode-hook-wrapper.sh` intercepts `PreToolUse` for any tool matching `ctx_upgrade` and returns hard `permissionDecision: "deny"` before `hook.mjs` runs; (c) bundle dir is `chmod -R a-w`. | **Upgrade-Block Test (Gate #5c):** Feed `PreToolUse(mcp__context-mode__ctx_upgrade)` to wrapper -> assert JSON `permissionDecision == "deny"`. `wsl-t3 doctor` asserts `SHA256SUMS` intact. |
| **5. Elastic-2.0 license** | Internal WSL_T3 dev use only; never exposed as a managed/hosted service. | Lockfile gate asserts `license == "Elastic-2.0"` and `package.json` matches. |

---

## 4. Hard Verification Gate

Primary pilot gate: **`scripts/verify_context_mode_pilot.sh`** (plus a fast offline hook/lockfile/token check added to `scripts/verify.sh` so CI remains 100% offline and hermetic). **Every check below has a binary pass/fail threshold:**

| # | Check | Command / Mechanism | Pass Threshold |
|---|---|---|---|
| **1** | **Bundle Checksum & Pin** | `sha256sum -c SHA256SUMS` + lockfile check against `harness/plugins/context-mode.lock.json` | `37/37 OK`, `commit == 714a05e5e48a8fc6c13c787ecfe908f9f4a0bbd8`, `version == 2.2.14`, `license == Elastic-2.0` |
| **2** | **Bundle-vs-Source Rebuild Diff** | In `/tmp` scratch clone at `714a05e`: `npm ci --ignore-scripts && node build/build.mjs --out /tmp/rebuild --sha 714a05e5e48a8fc6c13c787ecfe908f9f4a0bbd8 --version 2.2.14`, then `diff -u` on `server.mjs`, `hook.mjs`, `cli.mjs`, `run.mjs`, `search.mjs` | **0 byte diffs** (or 0 semantic AST diffs if only non-deterministic metadata differs, inspected and explicitly signed off) |
| **3** | **Semgrep Rerun** | `uvx semgrep --config p/security-audit --config p/javascript --config p/typescript --error --severity ERROR --severity WARNING /tmp/ctx-mode-714a05e/src/` *(requires user OK for `uvx semgrep`)* | **0 ERROR, 0 WARNING** findings |
| **4** | **SkillSpector Scan** | `uvx --from skillspector skillspector scan /tmp/ctx-mode-714a05e/plugins/claude-code --no-llm --format json --output /tmp/ctx-skillspector.json` *(requires user OK for `uvx skillspector`)* | Exit 0, risk score `<= 50`, **0 unexplained HIGH/CRITICAL**, combined verdict `APPROVE` or `CAUTION` (never `REJECT`) |
| **5** | **Hook Coexistence & Scoping** | Offline test harness exercising `scripts/context-mode-hook-wrapper.sh`, `harness/hooks/web_fallback.py`, and `harness/hooks/telemetry-sync.json` | **5/5 pass:** (a) `WebFetch` not denied + `web_fallback.py` hint intact; (b) outside `quantify` exits 0 empty stdout in `< 20ms`; (c) `ctx_upgrade` returns `deny`; (d) `telemetry-sync.json` passes `audit._check_hook_artifact`; (e) `CONTEXT_MODE_DISABLED=1` exits 0 in `< 20ms` |
| **6** | **Secret Canary & Env Strip** | Plant 3 secrets in `PostToolUse(Bash)` -> `hook.mjs` -> `context-mode-hygiene.py` -> scan raw DB/WAL/SHM bytes; spawn `scripts/context-mode-mcp` with canary env vars | **0 raw secret matches** in `context.db*`; **0 leaked secret env vars** inside `ctx_execute` |
| **7** | **Baseline & Savings Telemetry** | Query `context.db` (`SUM(sandbox_bytes)`, `SUM(returned_bytes)` per `src/core/tools/stats.ts:92-95`) + `wsl-t3 log status --days 14 --json` + `wsl-t3 evaluate context-mode-pilot --json` | Pre-pilot: `scripts/verify.sh` passes (0 regressions, `wsl_t3_self.md <= 150` tokens). Post-pilot: meets Section 5 promotion thresholds |

---

## 5. Success and Kill Criteria

- **Pilot Window:** **14 calendar days AND `>= 30` turns on `~/dev/quantify`** (minimum 7 days before any promotion decision).
- **Recorded Pre-Pilot Baseline (`2026-12-11`, `wsl-t3 log status --days 14 --json`):**
  - `quantify` (pilot): `health_score = 16.7`, `turns = 36`, `tool_calls = 1,903`, `tool_error_rate = 0.020`, `friction_per_100 = 22.22`, `win_per_100 = 2.78`.
  - `ai_ap_outcomes` (control): `health_score = 68.7`, `turns = 57`, `tool_calls = 1,316`, `tool_error_rate = 0.0198`.

### Promote to Harness-Wide (ALL must hold)
1. **Token / Byte Savings:** `ctx_stats` / `context.db` shows net output reduction **`>= 40%`** (`(sandbox_bytes - returned_bytes) / sandbox_bytes >= 0.40`) over `>= 100` intercepted tool calls in `quantify`.
2. **Health Score & Anchors:** `wsl-t3 evaluate context-mode-pilot --min-turns 30` returns **`IMPROVED`** or **`NO CHANGE`** (never `DEGRADED`), `quantify` Health Score delta `>= 0.0` (target `>= +10.0`), `tool_error_rate <= 0.030`, and `WIN` anchor rate `>= 0.6x` baseline (`config.yaml:94-95`).
3. **Zero Security/Hygiene Incidents:** `0` unredacted secret hits in `CONTEXT_MODE_DATA_DIR`, `0` `SHA256SUMS` drift warnings in `wsl-t3 doctor`, `0` broken `web_fallback.py` / `mcp__web__fetch` runs.

### Immediate Kill / Rollback Triggers (ANY single trigger -> kill)
1. **Instant stop:** `export CONTEXT_MODE_DISABLED=1` (takes effect on next tool call, 0 restart).
2. **Formal rollback:** `wsl-t3 rollback context-mode-pilot` + `wsl-t3 sync` (automatically removes managed hooks from `~/.claude/settings.json` via `state/managed_hooks.json` in `src/wsl_t3/harness.py:148-165`) + remove `~/dev/quantify/.mcp.json` entry + `rm -rf ~/.local/state/wsl_t3/context-mode-pilot`.
3. **Triggers:**
   - Any unredacted secret found in `context.db*` after `SessionEnd` hygiene.
   - `wsl-t3 evaluate context-mode-pilot` returns **`DEGRADED`** (Health Score drop `>= 5.0` or WIN anchor drop `> 40%`) after `>= 15` turns.
   - `quantify` `tool_error_rate > 0.060` (3x baseline) or `Read >16 KB` denials produce a recurring `FRICTION` cluster (`session_count >= 2`).
   - Any `SHA256SUMS` mismatch or attempted `ctx_upgrade` execution.

---

## 6. Router Gap Fix (`skills-gateway` + `skill-inspector`)

### Root Cause (Verified)
1. `~/.agents/skills/skill-inspector/SKILL.md` frontmatter `description` only mentions `"AI agent skills"` and `"downloaded skill folder"` — it omits **plugins, MCP servers, hooks, and third-party GitHub repos**. Live `skill_route` test on `"is this GitHub repo safe to install as a plugin"` barely cleared the `0.50` floor (`needs_skill_prob=0.51`, `prob=0.70`).
2. `~/.agents/tools/routing-eval.jsonl` has **0** test cases for `skill-inspector` (verified via `grep -n skill-inspector ~/.agents/tools/routing-eval.jsonl`).
3. **Bonus gap found:** `skill_load("delusional-amplifier")` returned `"no indexed skill named 'delusional-amplifier'"` even though `~/.agents/skills/delusional-amplifier/SKILL.md` is symlinked — `~/.agents/skill-index.json` has not been rebuilt since `wsl-t3 install` added it.

### Proposed Staged Fix (applied only after user approval)
1. **Expand `skill-inspector` description** (staged diff at `staged/2026-12-11-context-mode-pilot/router-fix/skill-inspector.SKILL.md.patch` targeting `~/.agents/skills/skill-inspector/SKILL.md`):
   > `description: Review third-party AI agent skills, Claude Code plugins, MCP servers, hooks, or GitHub repos before installation using NVIDIA SkillSpector and source-aware semantic review. Use when asked to scan, vet, audit, or check whether a skill, plugin, MCP, or repo is safe, trustworthy, installable, over-permissioned, or malicious.`
2. **Add 3 eval rows to `~/.agents/tools/routing-eval.jsonl`** (appended after the 22 frozen baseline rows defined by `ORIGINAL_ROWS = 22` in `~/.agents/tools/skillroute.py:131`):
   ```jsonl
   {"turn": "scan or vet a third-party skill, plugin, MCP or repo", "expect": "skill-inspector"}
   {"turn": "is this GitHub repo safe to install as a Claude Code plugin", "expect": "skill-inspector"}
   {"turn": "audit this MCP server before I add it to my harness", "expect": "skill-inspector"}
   ```
3. **Rebuild index & verify:** run `python3 ~/.agents/tools/skillindex.py` (fixes both `skill-inspector` description and missing `delusional-amplifier` index entry), then run `python3 ~/.agents/tools/test_gateway.py` and `python3 ~/.agents/tools/skillroute.py --eval` — assert `3/3` new rows route to `skill-inspector` with `prob >= 0.80` and `0` regressions on the 22 frozen baseline rows.

---

## 7. Staging Layout & `wsl-t3 apply` Plan

Because `src/wsl_t3/apply.py:24-49` and `docs/PHASE2_TELEMETRY_PLAN.md:24` strictly restrict `wsl-t3 apply` to `skills/`, `harness/instructions/`, and `harness/hooks/`, the implementation splits cleanly into **(A) staged harness hook proposal** + **(B) feature-branch PR (`feat/context-mode-pilot`)** for scripts/lockfile/doctor:

### Staged Directory (`staged/2026-12-11-context-mode-pilot/`)
- `PLAN.md` *(this document — the ONLY file written today)*
- *(After user approval, before `wsl-t3 apply context-mode-pilot`):*
  - `proposal.md` — human summary, risk table, rollback command
  - `hook.settings.snippet.json` — auto-applied by `wsl-t3 apply context-mode-pilot` -> `harness/hooks/context-mode-pilot.json` (passes `audit._check_hook_artifact` in `src/wsl_t3/audit.py:312-335`)
  - `audit_meta.json` — seeds `patch_evals` in `state/wsl_t3.db` with pre-pilot `quantify` Health Score (`16.7`), `win_rate`, and `slug: "context-mode-pilot"` so `wsl-t3 evaluate context-mode-pilot` works out of the box
  - `router-fix/skill-inspector.SKILL.md.patch` & `router-fix/routing-eval.append.jsonl` — explicit patch artifacts for `~/.agents/` (applied manually/by script after approval)

### Companion Feature Branch (`feat/context-mode-pilot`, PR to `main`)
- `harness/plugins/context-mode.lock.json` — commit/version/license/`SHA256SUMS` pin
- `scripts/context-mode-mcp` — env-scrubbed (`env -i`) stdio launcher for `server.mjs`
- `scripts/context-mode-hook-wrapper.sh` — kill-switch + `quantify` scoping + `ctx_upgrade` deny + `CONTEXT_MODE_DATA_DIR` export
- `scripts/context-mode-hygiene.py` — `SessionEnd` secret scrubber (reusing `wsl_t3.telemetry.redact_secrets`) + 7-day retention pruner
- `scripts/verify_context_mode_pilot.sh` — 7-check hard verification gate (Section 4)
- `src/wsl_t3/doctor.py` — offline `plugin context-mode` checksum + duplicate-plugin check
- `~/dev/quantify/.mcp.json` — project-scoped MCP registration (not in `wsl_t3` repo)

**Apply command (once implemented & verified):**
```bash
wsl-t3 apply context-mode-pilot
```

---

## 8. Locked Decisions (5/5 Approved)

1. **Ephemeral `uvx` runs for `skillspector` and `semgrep`:** **APPROVED** (`uvx semgrep`, `uvx --from skillspector skillspector` inside pilot gate only; no global installs).
2. **Pilot projects:** **APPROVED** — `~/dev/quantify` + `~/dev/jev-charging-support-germany` (control: `~/dev/ai_ap_outcomes`).
3. **`Read >16 KB` PreToolUse deny inside pilot repos:** **APPROVED (Keep active)** — `decide.ts:324-356` already exempts ranged `Read(offset, limit)`, skills/rules (`isOwnFile`), and images/PDFs (`isMediaRead`); only unbounded whole-file reads >16 KB are denied. Monitor `wsl-t3` telemetry for `Edit`-before-`Read` friction (`session_count >= 2` cluster); if noisy, disable via a 1-word edit (remove `Read|` from `PreToolUse` in `harness/hooks/context-mode-pilot.json`).
4. **One-time `/tmp` source rebuild (`npm ci --ignore-scripts && node build/build.mjs`):** **APPROVED** — run once in `/tmp` before enabling the pilot; block rollout on any unexplained diff.
5. **Delivery split:** **APPROVED — 2 PRs** (PR 1 = `context-mode` pinned pilot + 7-check gate + `skill-inspector` router fix; PR 2 = `wsl-t3 ingest` auto-vetting after the 14-day pilot verdict).
