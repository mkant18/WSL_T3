# Phase 2 Execution Plan: Zero-Model Telemetry, Local Clustering & Closed-Loop Harness Audit

Branch: `feat/telemetry-logging-layer` (never commit directly to `main`).
Module budget: **<= 3 new Python files** (`src/wsl_t3/telemetry.py`, `src/wsl_t3/cluster.py`, `src/wsl_t3/audit.py`), plus targeted edits to `store.py`, `cli.py`, `apply.py`, `harness.py`, `notion.py`, `config.py`, `doctor.py`, and `scripts/merge_hook.py`.

## Goal
Make every coding session across Claude Code, Codex, and T3 Code continuously train and harden the harness at **$0.00 logging cost and $0.00 extra API cost**:
1. **0-Model Logging:** Incrementally tail and score transcripts at byte-offset granularity (`< 100ms` in-process unchanged sync, `< 500ms` CLI wall-clock) with **zero LLM calls**.
2. **Periodic Local Embeddings:** Cluster extracted `FRICTION` and `WIN` micro-windows locally on CPU (`fastembed` / ONNX, plus zero-dependency deterministic `tfidf` fallback for offline CI) so recurring failure modes surface while one-off noise disappears.
3. **Weekly Subscription-Model Audit (`<= 4,000` input tokens):** Compress a week of sessions into one `--prepare` packet judged in-thread by the Claude Code / Codex subscription model via `/wsl-t3-audit`, staging lever-ranked upgrades into `staged/<date>-audit-<slug>/` for `wsl-t3 apply`, with an objective pre/post **Harness Health Score** + **Skill ROI** + **WIN-anchor regression guard**.

---

## Architecture & Hard Invariants

### 1. Storage & Invariants (`src/wsl_t3/store.py`)
- Enable `PRAGMA journal_mode=WAL; PRAGMA busy_timeout=5000;` in `Store.__init__` so concurrent SessionEnd hooks and CLI invocations never fail with `database is locked`.
- Add additive telemetry tables to `state/wsl_t3.db`:
  - `session_cursors(path primary key, host, project, model, inode int, file_size int, byte_offset int, mtime real, turn_count int default 0, tool_calls int default 0, tool_errors int default 0, skills_json text default '[]', tail_state_json text default '{}', first_ts real, last_ts real, updated_ts real)`
  - `signals(id integer primary key, session_path, host, project, model, ts real, polarity, trigger_type, severity int, confidence real, turn_idx int, struct_tags text, window_text, window_hash unique, cluster_id integer)`
  - `clusters(id integer primary key, polarity, embedder, fingerprint unique, count int, session_count int, impact_score real, first_ts real, last_ts real, centroid_blob blob, exemplar_json text, status text default 'open')`
  - `audits(id integer primary key, ts real, window_days int, prompt_tokens int, health_score real, proposals_json text, notion_ref text)`
  - `patch_evals(slug primary key, applied_ts real, effective_ts real, cluster_id integer, fingerprint text, lever text, pre_health real, pre_cluster_rate real, pre_win_rate real, post_health real, post_cluster_rate real, post_win_rate real, verdict text)`
- **Tamper-resistance invariant:** `wsl-t3 apply` remains strictly restricted to `skills/`, `harness/instructions/`, and `harness/hooks/`. Telemetry tables and `scripts/verify.sh` are outside any auto-applicable surface.

### 2. Tier 1 — Zero-Model Incremental Transcript Logger (`src/wsl_t3/telemetry.py`)
Commands: `wsl-t3 log sync [--quiet]`, `wsl-t3 log status [--days 7]`
- **Sources & exclusions (`config.yaml` under `telemetry:`):**
  - Default globs: `~/.claude/projects/**/*.jsonl` (`host="claude"`) and `~/.codex/sessions/**/*.jsonl` (`host="codex"`), structured via a pluggable parser registry so additional T3 providers can be added cleanly.
  - Default `exclude_globs` filter `/tmp/*`, `*scratch*`, `*subagents*`, `*verification*`, and `manifest.project_exclude`.
- **Safe incremental tailing:**
  - Never mutate or lock source transcripts.
  - Fast-skip unchanged files via `stat()` only (`inode`, `file_size`, `mtime` match -> `0` `open()` calls).
  - Handle log rotation/truncation (`inode` change or `file_size < byte_offset` -> reset cursor to `0`).
  - Handle partial EOF writes cleanly: only advance `byte_offset` to the byte immediately after the last complete `\n`-terminated valid JSON line.
  - Persist compact `tail_state_json` (~200 bytes: last assistant action summary + rolling tool-error ring buffer) so turn-pairs spanning two incremental syncs are never dropped.
- **Clean turn extraction & secret redaction:**
  - Parse **human text blocks only** (exclude `tool_result` blocks, `<system-reminder>`, `<t3_code_instructions>`, and non-turn telemetry records such as `api-request-blob`, `attachment`, `cost-state`, `atis-latch`).
  - Strip bulky file dumps and noisy tool stdout into `<= 150`-token turn-pair micro-windows (`assistant action + tool/exit summary -> next human turn + subsequent git/shell outcome`).
  - Run a deterministic **zero-token secret redactor** (API keys `sk-...`/`ghp_...`/`AKIA...`, Bearer tokens, private keys, `.env` `KEY=...` assignments) *before* hashing or persisting `window_text`.
- **Denominators & Skill ROI tracking:**
  - Increment `turn_count`, `tool_calls`, `tool_errors` per session so `FRICTION / 100 turns`, `WIN / 100 turns`, and `tool_error_rate` have true denominators (including quiet clean sessions).
  - Detect invoked skills per session (`skills_json`) at 0 tokens to compute **Skill ROI** (Health Score with vs. without each skill, starting with `delusional-amplifier` per `docs/ROADMAP.md`).
- **Deterministic signal classifier (`0` LLM calls) with severity weights:**
  - `FRICTION`:
    - Severity `3`: Post-edit `git reset` / `git checkout --` / `git restore` / `git stash`, or explicit user interrupt / tool rejection.
    - Severity `2`: `>= 3` repeated normalized `(tool, error_sig)` loops or same-file edit-thrash loops (`>= 3` edits to the same file with failing commands between).
    - Severity `1`: Anchored human displeasure/correction cues (`"no,"`, `"wrong"`, `"stop"`, `"why did you"`, `"revert"`, `"don't"`, `"broken"`) with benign-phrase exclusions (`"no problem"`, `"no worries"`, `"no need"`, `"don't worry"`, `"not a problem"`).
  - `WIN`:
    - Approval cues (`"perfect"`, `"looks good"`, `"lgtm"`, `"great"`, `"ship it"`) correlated with `git commit` / `git push` / `gh pr create` or clean completion with zero follow-up corrections.
  - Deduplicate signals by `window_hash`.
- **Non-blocking SessionEnd hook & `harness.py` integration:**
  - Add a fail-open `SessionEnd` hook in `harness/hooks/` invoking `.venv/bin/python` directly (`timeout: 5`) to run `log sync --quiet` without `uv run` startup tax.
  - Fix `scripts/merge_hook.py` to initialize `{}` when `settings.json` does not exist yet.
  - Integrate `harness/hooks/*.json` into `harness.py` (`install`/`status`/`sync`) so `wsl-t3 install` and `wsl-t3 sync` idempotently register both the telemetry hook and any future applied hook proposals.
  - Compute a 1-line notice only when an audit is due (`>= 7` days since last audit or `>= 3` new `candidate` clusters) **or** a merged patch in `patch_evals` has flipped to `DEGRADED`. Note: Claude Code does not display SessionEnd hook stdout, so the notice is not shown at session end; it surfaces via `wsl-t3 log status` / `wsl-t3 log sync` (non-quiet) and `wsl-t3 doctor`. A visible surface (e.g. SessionStart) is future work.

### 3. Tier 2 — Local Embeddings & Clustering (`src/wsl_t3/cluster.py`)
Command: `wsl-t3 log cluster [--embedder auto|fastembed|tfidf]`
- Add optional dependency `telemetry = ["fastembed>=0.5"]` in `pyproject.toml` (default quantized CPU model `BAAI/bge-small-en-v1.5`), plus a zero-dependency deterministic `tfidf` embedder combining **char 3–5 n-grams + word 1–2 n-grams + `struct_tags`** (`tool:*`, `trigger:*`, `cmd:*`) so offline CI clusters paraphrased mistakes reliably.
- Embed *only* unclustered `FRICTION` and `WIN` micro-windows (`0` LLM tokens).
- Store `embedder` on `clusters` and rebuild centroids cleanly if the embedder changes.
- Cluster by configurable cosine similarity threshold (`config.yaml` under `telemetry:`):
  - Promote `FRICTION` clusters to `candidate` only when `session_count >= 2` (dropping one-off flukes).
  - Rank by `impact_score = session_count * avg_severity`.
  - Preserve `WIN` clusters as regression anchors.

### 4. Tier 3 — Weekly Subscription-Model Audit (`src/wsl_t3/audit.py`)
Commands: `wsl-t3 audit --prepare [--days 7] [--embedder auto|fastembed|tfidf]`, `wsl-t3 audit-finalize <json-array|-> [--dry-run] [--no-notion]`, `wsl-t3 audit-dismiss <cluster_id> [--reason TEXT]`
- `wsl-t3 audit --prepare` automatically runs incremental `log sync` + `log cluster` first so the packet is always fresh. Also supports `--backend auto|heuristic|mock` for automated/test runs.
- Builds a single JSON audit packet strictly **`<= 4,000` input tokens** (verified with `tokens.py`):
  - System instructions + `state/context_manifest.md` (`<= 800` tokens) + rolling Harness Health Score (overall + by project/host) + Skill ROI table + top impact-ranked `FRICTION` candidate clusters + top `WIN` anchors + compact `patch_history` (`slug | fingerprint | status: applied/rolled_back/degraded/dismissed`, instructing lever escalation when a prior patch failed).
- `wsl-t3 audit-finalize`:
  - Enforces the `docs/ROADMAP.md` **lever hierarchy**: (1) Deterministic Hook (`0` tokens), (2) On-Demand Skill (`SKILL.md`), (3) Surgical `<= 3`-line instruction edit (must propose pruning stale lines if touching always-loaded instructions).
  - Writes each accepted proposal into `staged/<date>-audit-<slug>/` with `proposal.md`, the auto-applicable artifact (`hook.settings.snippet.json` / `SKILL.draft.md` / `CLAUDE.md.snippet`), and `audit_meta.json` (`cluster_id`, `fingerprint`, `lever`, `prune_target`, pre-patch snapshot).
  - Syncs high-signal findings to Notion NSB via a new `notion.audit_payload()` in `src/wsl_t3/notion.py` (supporting `item_type="audit"` and `audit://` source URLs, deduplicated by `wsl-t3-key: audit:<fingerprint>`, skipped on `--dry-run` / `--no-notion`).
- Add `skills/wsl-t3-audit/SKILL.md` (`<= 400` tokens, auto-symlinked by `wsl-t3 install`). Keep `harness/instructions/wsl_t3_self.md` strictly `<= 150` tokens (at most 1 concise line referencing `/wsl-t3-audit`), and update `docs/ROADMAP.md` + `README.md`.

### 5. Closed-Loop Pre/Post Evaluator (`wsl-t3 evaluate <slug> [--since TS] [--min-turns N]`)
- `apply.py` reads `audit_meta.json` when applying a staged audit proposal and records `patch_evals(slug, applied_ts, cluster_id, fingerprint, lever, pre_health, pre_cluster_rate, pre_win_rate)`.
- `wsl-t3 evaluate <slug>` resolves `effective_ts` from the merge commit timestamp on `main` (via `apply._merged_commit()`, overridable with `--since` for testing), checks `min_post_turns` (`INSUFFICIENT_DATA` if below threshold), and compares pre vs. post `health`, `cluster_rate`, and `win_rate`:
  - `IMPROVED`: target cluster rate drops and neither Health Score nor `WIN` anchors regress.
  - `NO CHANGE`: within noise band.
  - `DEGRADED (run: wsl-t3 rollback <slug>)`: Health Score drops beyond threshold, target cluster worsens, or `WIN` anchors regress.

---

## Objective Verification Gate (`scripts/verify.sh` + `tests/` + `fixtures/`)

Extend `fixtures/`, `tests/`, and `scripts/verify.sh` (100% hermetic, offline, GPU-free) with synthetic Claude Code + Codex JSONL transcripts covering:
- 3 separate sessions with the same underlying mistake in different wording + displeasure / git revert,
- 1 unrelated one-off mistake (noise),
- 3 clean sessions with approval + `git push` / `gh pr create`,
- Realistic distractors: `tool_result` error output containing `"no"`/`"wrong"`/`"broken"`, benign human replies (`"no problem"`, `"don't worry"`), an injected dummy API key to verify redaction, a partial EOF JSONL line, and a cross-sync turn-pair.

All gates must pass in real `scripts/verify.sh` output:
1. **Phase 1 Regression Gate:** All existing gates (0 through 3g) pass untouched.
2. **Incremental Zero-Model Sync Gate:** First `wsl-t3 log sync` extracts fixture signals (`0` LLM tokens) and redacts the dummy secret; second sync processes `0` new bytes in `< 100ms` in-process (`< 500ms` CLI wall-clock) and cleanly handles partial EOF + cross-sync turn-pair.
3. **Signal Precision/Recall Gate:** Deterministic detector hits `>= 90%` precision and recall on labeled `FRICTION` vs. `WIN` fixture turns without false positives on `tool_result` noise or benign replies (`0` LLM tokens).
4. **Clustering Gate:** `wsl-t3 log cluster --embedder tfidf` merges the 3 paraphrased mistakes into `1` `candidate` cluster, drops the 1 one-off noise turn, and preserves the `WIN` regression anchor cluster (`0` LLM tokens).
5. **Weekly Audit Token & Staging Gate:** `wsl-t3 audit --prepare <= 4,000` input tokens; `wsl-t3 audit-finalize` stages a valid lever-ranked patch with `audit_meta.json` + schema-valid `notion.audit_payload()`; `skills/wsl-t3-audit/SKILL.md <= 400` tokens; `harness/instructions/wsl_t3_self.md <= 150` tokens; `wsl-t3 install --dry-run` plans hook merge cleanly on an empty `HOME`.
6. **Closed-Loop Eval Gate:** Simulated post-patch sessions return `INSUFFICIENT_DATA` below `min_turns`, `IMPROVED` when the cluster disappears, and `DEGRADED` when friction spikes or `WIN` anchors drop.
