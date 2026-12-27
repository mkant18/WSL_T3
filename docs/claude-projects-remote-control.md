# Claude Projects → WSL Remote Control on `mkspc`

Amended & implemented version of `claude_projects_remote_ssh_proposal.md`, tailored to Michael's WSL2 Ubuntu host (`mkspc`, accessed from MacBook Air `michaels-macbook-air-2` via Tailscale/SSH).

All checks and live service tests below were verified on `mkspc` on 2026-12-24.

---

## 1. Verdict

Use **Projects Coordinator + WSL Remote Control** as an **always-on alternate gateway alongside T3 Code** (`mkspc:3773`).

| | Projects Coordinator + WSL Remote Control | Desktop SSH Sessions | T3 Code (`mkspc:3773`) |
|---|---|---|---|
| Runs on | WSL2 `mkspc` (40 GB RAM, full local toolchain) | WSL2 via SSH | WSL2 `mkspc` |
| UX | Claude Desktop Projects Overview + parallel coordinator threads | Single Claude Desktop session | T3 web UI |
| Survives reboots | Yes (`claude-rc@.service` + `Linger=yes` + Windows boot task) | Only while SSH session lives | Yes (`t3code.service` user unit) |
| Auto-restart on crash | Yes (`Restart=always`, `RestartSec=10`) | No | Yes (`Restart=always`) |
| Multi-repo | Any `~/dev/<name>` or custom path via `repos.conf` | Per session | Per project |
| Best for | Claude Desktop Projects Coordinator UX backed by WSL | Quick one-off SSH session | Default daily driver |

---

## 2. Verified Environment Audit (`mkspc`)

1. **CLI Version & Auth**
   - `/home/micha/.npm-global/bin/claude` version `2.1.358` (exceeds `>= 2.1.302` requirement).
   - Authenticated via `claude.ai` Max 5x (`storedClaudeAiLogin: true`, `apiProvider: "firstParty"`).
   - No `ANTHROPIC_BASE_URL`, Bedrock, Vertex, or Foundry overrides.
2. **Process & TTY Persistence**
   - `/etc/wsl.conf`: `[boot] systemd=true`, `[user] default=micha`.
   - Windows `.wslconfig`: `memory=40GB`, `vmIdleTimeout=-1`, `networkingMode=nat`, `autoMemoryReclaim=gradual`.
   - `loginctl show-user micha`: `Linger=yes`.
   - Windows Scheduled Task `Boot WSL2 T3Code` (`Running`, executes `wsl.exe -d Ubuntu --exec sleep infinity`) keeps WSL2 alive 24/7.
   - `tailscaled` and `ssh` system services + `t3code` user service enabled and running.
   - `tmux 3.6` at `/usr/bin/tmux`.
3. **Hooks, MCP Servers, and Permissions**
   - `~/.claude/settings.json`: `permissions.defaultMode = "dontAsk"` (empty `allow` list), `skipDangerousModePermissionPrompt = true`, `worktree.baseRef = "fresh"`.
   - Global MCPs (`~/.claude.json`): `skills-gateway`, `web`, `context7` (doppler), `wsl-t3-memory`, `rea`, `codemode` (doppler), plus `chrome-devtools-mcp` plugin (`claudeInChromeDefaultEnabled: true`).
   - Hooks: `SessionStart`, `UserPromptSubmit` (`prompt_shim`), `PreToolUse` (`guard_destructive.py`), `PostToolUse`/`PostToolUseFailure` (`web_fallback.py`), `Stop` (`stop_verify.py`, 90s timeout, per-worktree via `git -C cwd`; escape hatch `WSL_T3_STOP_VERIFY_CMD=off`), `SessionEnd`.
   - Single-instance risk: Chrome / `chrome-devtools-mcp` -> mitigated by `--no-chrome` by default; avoid browser tools in parallel worktree threads.
   - Folder trust: `/home/micha/dev/wsl_t3` has `hasTrustDialogAccepted: true`. `claude-rc enable` and `claude-rc doctor` check trust for any new repo so headless startup never hangs on a trust dialog.

---

## 3. Amended Architecture (Implemented)

The original proposal's manual `tmux new -s claude-rc` over SSH does not survive WSL/Windows reboots, does not auto-restart on crash, and only covers one repo. On `mkspc`, it is replaced with a templated `systemd --user` gateway:

```
systemd --user
 └─ claude-rc@<repo>.service            (Restart=always, RestartSec=10, OOMPolicy=continue)
     └─ ~/.local/libexec/claude-rc/claude-rc-run.sh <repo>
         └─ tmux -L claude-rc-<repo>    (per-instance socket, cgroup-contained PTY)
             └─ claude remote-control --spawn worktree|same-dir --capacity 8 \
                  --name "wsl-<repo>" --remote-control-session-name-prefix "wsl-<repo>" \
                  --no-chrome [...]
```

### Key Engineering Amendments
- **Per-instance tmux socket (`claude-rc-<repo>`):** Isolates each gateway's tmux server so stopping one repo never kills another repo's server or leaks env vars across repos.
- **tmux 3.6 cgroup containment:** Hides `DBUS_SESSION_BUS_ADDRESS` from the tmux server (restoring it inside the pane) so tmux 3.6 does not move `claude` out of the `claude-rc@<repo>.service` systemd cgroup.
- **Copied unit file:** `install.sh` copies `claude-rc@.service` into `~/.config/systemd/user/` (instead of symlinking) because `systemctl --user disable` deletes symlinked unit files. Re-run `./scripts/claude-rc/install.sh` after editing the unit.
- **Automatic `--spawn` selection:** Uses `--spawn worktree` for git repos and automatically falls back to `--spawn same-dir` for non-git directories.
- **Permissions (`--settings` opt-in, not forced):** `claude remote-control --help` notes that passing `--settings` disables Projects' automatic `auto` mode and `auto-compact`. Because `~/.claude/settings.json` uses `dontAsk` with an empty `allow` list, forcing `--settings` would block unattended tool calls. Leaving `--settings` unset by default lets Projects threads run in `auto` mode with `auto-compact`.
- **Safe concurrency & Chrome isolation:** Defaults to `--capacity 8` (instead of 32) and `--no-chrome`.
- **Multi-repo memory tip:** `CLAUDE_RC_CREATE_SESSION_IN_DIR=1` (default) pre-warms one session (~1 GB RAM with global MCPs loaded) so the folder appears immediately in `claude.ai/code` and mobile while Projects Coordinator spawns isolated worktrees on demand. If enabling many repos simultaneously, set `CLAUDE_RC_CREATE_SESSION_IN_DIR=0` in `~/.config/claude-rc/env/default.env`.

### Files Installed
- Repo scripts:
  - `scripts/claude-rc/claude-rc` -> symlinked to `~/.local/bin/claude-rc`
  - `scripts/claude-rc/claude-rc-run.sh` -> symlinked to `~/.local/libexec/claude-rc/claude-rc-run.sh`
  - `scripts/claude-rc/claude-rc@.service` -> copied to `~/.config/systemd/user/claude-rc@.service`
  - `scripts/claude-rc/install.sh` -> idempotent installer
- Config & logs:
  - `~/.config/claude-rc/repos.conf` — optional `name=/abs/path` mappings for repos outside `/home/micha/dev/<name>`
  - `~/.config/claude-rc/env/default.env` and `~/.config/claude-rc/env/<repo>.env` — optional per-repo env overrides
  - `~/.local/state/claude-rc/<repo>.log` — live pane output log

### Configuration Variables (`env/default.env` or `env/<repo>.env`)

| Variable | Default | Purpose |
|---|---|---|
| `CLAUDE_RC_SPAWN` | `worktree` (git) / `same-dir` (non-git) | `--spawn` mode |
| `CLAUDE_RC_CAPACITY` | `8` | `--capacity` max concurrent sessions |
| `CLAUDE_RC_NAME` | `wsl-<repo>` | `--name` displayed in Claude Desktop |
| `CLAUDE_RC_PREFIX` | `wsl-<repo>` | `--remote-control-session-name-prefix` |
| `CLAUDE_RC_CHROME` | `0` (`--no-chrome`) | Set `1` to pass `--chrome` |
| `CLAUDE_RC_CREATE_SESSION_IN_DIR` | `1` | Set `0` to pass `--no-create-session-in-dir` |
| `CLAUDE_RC_PERMISSION_MODE` | unset | Opt-in `--permission-mode` (`auto`, `bypassPermissions`, `dontAsk`, etc.) |
| `CLAUDE_RC_SETTINGS_FILE` | unset | Opt-in `--settings <file>` (keep `chmod 0444`) |
| `CLAUDE_RC_EXTRA_ARGS` | unset | Extra flags passed to `claude remote-control` |

---

## 4. Git Worktree Audit & Per-Repo Notes

### `wsl_t3`
- **`scripts/verify.sh` is worktree-safe:** It runs inside a `mktemp -d` sandbox for `WSL_T3_STATE_DIR`, `WSL_T3_STAGED_DIR`, and `WSL_T3_PROJECTS_ROOT`.
- **Do NOT set `UV_PROJECT_ENVIRONMENT=/home/micha/dev/wsl_t3/.venv`:** Verified via test that `uv run` in an editable-install worktree repoints the shared `.venv` at the worktree's `src/`, which would break the main checkout's live hooks and `wsl-t3-memory` MCP when the worktree is removed. Leaving `UV_PROJECT_ENVIRONMENT` unset lets `uv` build fast hardlinked per-worktree venvs from its cache safely.
- **State isolation:** `WSL_T3_STATE_DIR` is left unset so parallel worktrees do not contend on `/home/micha/dev/wsl_t3/state/wsl_t3.db`.
- **`scripts/verify_context_mode_pilot.sh`:** Reads ignored `staged/...` unless `CONTEXT_MODE_SNIPPET` is set.

### Other `~/dev` Repos
- For Node/Python apps that need untracked `.env` files, isolated SQLite DBs, or non-conflicting dev server ports across parallel worktrees, configure per-repo overrides in `~/.config/claude-rc/env/<repo>.env` and/or add a Claude Code `WorktreeCreate` hook in that repo's `.claude/settings.json`.

---

## 5. Ready-to-Paste Claude Desktop Project Instructions

### For `wsl_t3`

```text
Route all implementation, debugging, and repository work to the Remote Control
folder `/home/micha/dev/wsl_t3` (shown as `wsl-wsl_t3` on `mkspc`). Do not use
Anthropic Cloud or local Mac folders for this repository.

Remote Control threads do NOT automatically load Project memory files. Whenever
you start a new thread, summarize all relevant Project memory and decisions in
the initial task handoff.

Repository conventions:
- Run `./scripts/verify.sh` before claiming work is done and report its result.
- Never push directly to `main`; use feature branches and PRs.
- Follow durable repository rules in `CLAUDE.md`.
```

### Template for Any `~/dev/<repo>`

```text
Route all implementation, debugging, and repository work for `<repo>` to the
Remote Control folder `/home/micha/dev/<repo>` (shown as `wsl-<repo>` on
`mkspc`). Do not use Anthropic Cloud or local Mac folders for this repository.

Remote Control threads do NOT automatically load Project memory files. Whenever
you start a new thread, summarize all relevant Project memory and decisions in
the initial task handoff.

Repository conventions:
- Follow `CLAUDE.md` in the repository.
- Run `<test command>` before claiming work is done.
- Use feature branches and PRs; do not push directly to `<default branch>`.
```

---

## 6. MacBook Air Setup & Daily Cheatsheet

### MacBook Air (Claude Desktop)
1. Open your Project in **Claude Code Desktop** on your MacBook Air.
2. Go to **Project settings → Environment → Folders Claude can use without asking** and add the WSL Remote Control folder (`wsl-wsl_t3` / `/home/micha/dev/wsl_t3`) to skip per-thread approval cards.
3. Paste the Project Instructions from §5 into **Project instructions**.
4. Dispatch work via **+** → **Work in a local folder** (or let the coordinator route automatically). Each parallel thread receives its own isolated Git worktree on `mkspc`.

### `mkspc` CLI Cheatsheet

| Command | Action |
|---|---|
| `./scripts/claude-rc/install.sh` | Install/update CLI, runner, and systemd unit |
| `claude-rc doctor` | Verify CLI version, auth, tmux, systemd/linger, trust |
| `claude-rc enable <repo>` | Enable at boot and start `claude-rc@<repo>.service` |
| `claude-rc enable <name> --path /abs/dir` | Register & enable a repo outside `~/dev` |
| `claude-rc disable <repo>` | Stop and disable at boot |
| `claude-rc start \| stop \| restart <repo>` | Control a running gateway |
| `claude-rc status [repo]` | Show systemd state, tmux status, and live URL/log |
| `claude-rc attach <repo>` | Attach to live TUI (`w` toggles spawn mode; `Ctrl+b d` detaches) |
| `claude-rc logs <repo> [-f]` | View or follow the pane log |
| `claude-rc list` | List enabled/active gateways and directories |

---

## 7. Live Verification Results (2026-12-24)

- `claude-rc doctor`: all 10 checks passed (`claude 2.1.358`, `claude.ai` first-party auth, no API overrides, `tmux 3.6`, `systemd --user`, `Linger=yes`, unit & runner installed, `wsl_t3` git + trusted).
- `claude-rc enable wsl_t3`: started `claude-rc@wsl_t3.service`, accepted one-time `Enable Remote Control? (y/n)` consent, connected to `claude.ai/code` (`Capacity: 1/8 · New sessions will be created in an isolated worktree · wsl-wsl_t3`).
- `claude-rc restart wsl_t3`: graceful stop + headless reconnect in `1.61s` with zero prompts and all processes contained in the systemd unit cgroup.
