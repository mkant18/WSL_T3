# WSL_T3: Reel-to-Harness Intelligence Engine

Drop an Instagram Reel URL. Download, transcription, repo/skill/MCP extraction, GitHub metadata and dedupe run in plain code (0 LLM tokens). One reel yields many items (3-10): repos, skills, MCPs, CLIs, and **practices** (conventions/workflows with no named tool). Each item gets its own dedupe key, GitHub enrichment, verdict and Notion note linked to a parent reel note. One batched judging prompt per reel (<= 3,000 input tokens total: system + <=800-token manifest + digest + item rows) returns a JSON array of verdicts: **Upgrade Harness / Apply to Project / Park in NSB / Skip** (a skip always carries a written reason). Items already judged cost 0 tokens and only get a "seen again in <reel>" link; unresolved items are kept as `needs_resolution`.

Practices get a short **Why / How to integrate** note (why NOT, citing the manifest, or HOW: CLAUDE.md rule, hook, skill, command, workflow, config) and a draft in `staged/<date>-<slug>/`. Records go to your Notion Second Brain via `nsb`.

## Setup (WSL, 3 steps)
```bash
cd ~/dev/wsl_t3 && uv sync --extra gpu        # yt-dlp, faster-whisper (CUDA), tiktoken
uv run wsl-t3 doctor --install-skill          # checks deps; symlinks the T3 skill into ~/.agents/skills
uv run wsl-t3 ingest https://www.instagram.com/reel/XXXX/ --dry-run
```
Edit `config.yaml` (cookies browser, Notion property names, paths). Secrets: Notion token comes from Doppler (`notion-second-brain`); an API key in `.env` enables the LLM judge (`auto` picks `OPENROUTER_API_KEY`, then `ANTHROPIC_API_KEY`; or set `llm.backend`/`base_url`/`model`/`api_key_env` for OpenAI or any OpenAI-compatible server such as Ollama), otherwise a free heuristic judge is used.

## How Changes Take Effect
1. `wsl-t3 install` symlinks `skills/*` + `harness/instructions/*.md` into every agent host (backing up what was there) and adds the `wsl-t3` shim + pre-push hook.
2. `wsl-t3 ingest <reel>` (or an agent) stages a proposal in `staged/<date>-<slug>/`.
3. `wsl-t3 apply <slug>` builds `upgrade/<slug>` in a git worktree (your `main` checkout is never touched), runs `scripts/verify.sh`, opens a PR.
4. You merge the PR (CI `verify` must pass), then `wsl-t3 sync` fast-forwards `main`, relinks and checks symlinks.
5. `main` is the live harness: symlinks already point at it. Undo with `wsl-t3 rollback <slug|commit>`.

North star and Phase 2 plan: [docs/ROADMAP.md](docs/ROADMAP.md).

## Commands
| | |
|---|---|
| `wsl-t3 refresh-index` | rebuilds the manifest + repo profiles (`profiles:` in config.yaml): recently active repos with domain/stack/goal. `apply_project` verdicts name target repos with a per-repo fit; `doctor` reports profile count and freshness |
| `wsl-t3 ingest <url> [--dry-run] [--force] [--backend auto\|openrouter\|anthropic\|openai\|openai_compat\|heuristic]` | full pipeline; re-ingest = cache hit, 0 tokens |
| `wsl-t3 ingest <url> --prepare` then `wsl-t3 finalize <reel> <json-array\|-> [--ids k1,k2] [--billed N]` | let the calling T3/Claude thread be the judge; verdict is a JSON array, one entry per item row |
| `wsl-t3 refresh-index [--force]` | rebuild `state/context_manifest.md` (stat/HEAD fingerprint; no-op if unchanged) |
| `wsl-t3 install [--dry-run]` / `sync` | link managed assets into agent hosts / pull main + relink + verify |
| `wsl-t3 apply <slug> [--local-only]` / `rollback <slug\|commit>` | staged proposal -> branch + verify + PR; drop or revert it |
| `wsl-t3 doctor [--offline]` | verify yt-dlp, ffmpeg, gh, whisper/GPU, cookies, Doppler/nsb/Notion, skill path |

T3 usage: paste a Reel link in a thread; the `wsl-t3-ingest` skill (`skills/wsl-t3-ingest/SKILL.md`) runs the CLI.

## Safety
Ingest is read-only on `~/dev/*`, `~/.agents`, `~/.claude`; it writes `state/`, `staged/` (path-guarded) and Notion via `nsb`. Only `install` touches agent hosts: it creates symlinks, appends `@import` lines to `~/.claude/CLAUDE.md`, writes `~/.local/bin/wsl-t3`, and moves anything pre-existing to `~/.local/state/wsl_t3/backups/<ts>/` first. Hooks are tracked in `harness/hooks/` but never auto-merged into settings.json. Codex/Pi/Hermes get the instruction file linked, not auto-imported (no import syntax).

### Protect main (one-time)
`scripts/protect_main.sh --dry-run` prints the GitHub Ruleset; `--apply` creates it: PR + passing `verify` check required, 0 approvals, no direct/force pushes or deletion. Locally, `.githooks/pre-push` blocks pushes to main.

## Verify
`scripts/verify.sh` (also CI: `.github/workflows/verify.yml`) runs tests plus the token gates (self block <=150, amplifier skill <=400), CI/ruleset dry-run checks, sandboxed install/apply/rollback tests, and the token-budget, duplicate (<500 ms, 0 tokens), end-to-end dry-run and footprint gates on fixture Reels.

## Instagram login (optional, for gated content)
Public Reels and carousels work anonymously. For login-gated posts: `wsl-t3 cookies --login` (opens a dedicated Chrome profile on your desktop; log in once, close it), then `wsl-t3 cookies` exports a Netscape cookies.txt to `~/.config/wsl_t3/cookies.txt`. Your normal Chrome is never read.
Carousels/images are OCR'd (rapidocr); other URLs are fetched as video or page text.
Notion writes use `nsb` (NSB_TRUST=full, set in config.yaml); skips are not written.
