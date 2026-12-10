# WSL_T3: Reel-to-Harness Intelligence Engine

Drop an Instagram Reel URL. Download, transcription, repo/skill/MCP extraction, GitHub metadata and dedupe run in plain code (0 LLM tokens). One reel yields many items (3-10): repos, skills, MCPs, CLIs, and **practices** (conventions/workflows with no named tool). Each item gets its own dedupe key, GitHub enrichment, verdict and Notion note linked to a parent reel note. One batched judging prompt per reel (<= 3,000 input tokens total: system + <=800-token manifest + digest + item rows) returns a JSON array of verdicts: **Upgrade Harness / Apply to Project / Park in NSB / Skip** (a skip always carries a written reason). Items already judged cost 0 tokens and only get a "seen again in <reel>" link; unresolved items are kept as `needs_resolution`.

Practices get a short **Why / How to integrate** note (why NOT, citing the manifest, or HOW: CLAUDE.md rule, hook, skill, command, workflow, config) and a draft in `staged/<date>-<slug>/`. Records go to your Notion Second Brain via `nsb`.

## Setup (WSL, 3 steps)
```bash
cd ~/dev/wsl_t3 && uv sync --extra gpu        # yt-dlp, faster-whisper (CUDA), tiktoken
uv run wsl-t3 doctor --install-skill          # checks deps; symlinks the T3 skill into ~/.agents/skills
uv run wsl-t3 ingest https://www.instagram.com/reel/XXXX/ --dry-run
```
Edit `config.yaml` (cookies browser, Notion property names, paths). Secrets: Notion token comes from Doppler (`notion-second-brain`); optional `ANTHROPIC_API_KEY` in `.env` enables the LLM judge, otherwise a free heuristic judge is used.

## Commands
| | |
|---|---|
| `wsl-t3 ingest <url> [--dry-run] [--force] [--backend auto\|anthropic\|heuristic]` | full pipeline; re-ingest = cache hit, 0 tokens |
| `wsl-t3 ingest <url> --prepare` then `wsl-t3 finalize <reel> <json-array\|-> [--ids k1,k2] [--billed N]` | let the calling T3/Claude thread be the judge; verdict is a JSON array, one entry per item row |
| `wsl-t3 refresh-index [--force]` | rebuild `state/context_manifest.md` (stat/HEAD fingerprint; no-op if unchanged) |
| `wsl-t3 doctor [--offline]` | verify yt-dlp, ffmpeg, gh, whisper/GPU, cookies, Doppler/nsb/Notion, skill path |

T3 usage: paste a Reel link in a thread; the `wsl-t3-ingest` skill (`skills/wsl-t3-ingest/SKILL.md`) runs the CLI.

## Safety
Read-only on `~/dev/*`, `~/.agents`, `~/.claude`. Only writes: `state/`, `staged/` (path-guarded, tested), Notion via `nsb` (skipped on `--dry-run`), and the opt-in skill symlink.

## Verify
`scripts/verify.sh` runs tests plus the token-budget, duplicate (<500 ms, 0 tokens), end-to-end dry-run and footprint gates on fixture Reels.

## Instagram login (optional, for gated content)
Public Reels and carousels work anonymously. For login-gated posts: `wsl-t3 cookies --login` (opens a dedicated Chrome profile on your desktop; log in once, close it), then `wsl-t3 cookies` exports a Netscape cookies.txt to `~/.config/wsl_t3/cookies.txt`. Your normal Chrome is never read.
Carousels/images are OCR'd (rapidocr); other URLs are fetched as video or page text.
Notion writes use `nsb` (NSB_TRUST=full, set in config.yaml); skips are not written.
