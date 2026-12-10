#!/usr/bin/env bash
# Run ONCE after the PR is merged: wsl-t3 sync, then everything the agent could not do itself.
#   bash scripts/post_merge_setup.sh [--dry-run] [--skip-sync] [--reboot-wsl]
# Idempotent. Default registers ONLY the token-lean native fetch MCP (~95 schema tokens/session).
#   --skip-sync    pre-merge use (main lacks these files yet)
#   --reboot-wsl   runs 'wsl --shutdown' at the end so the docker group takes effect in every shell (kills this terminal)
set -uo pipefail
cd "$(dirname "$0")/.."
ROOT="$PWD"; DRY=0; REBOOT=0; SKIP=0; FAIL=0
[ "$(git branch --show-current)" != main ] && SKIP=1   # pre-merge: main lacks these files, so syncing would be pointless
for a in "$@"; do case "$a" in --dry-run) DRY=1;; --reboot-wsl) REBOOT=1;; --skip-sync) SKIP=1;; *) echo "unknown flag $a"; exit 2;; esac; done
IMG="${SHARP_SEARCH_IMAGE:-ghcr.io/belluxx/sharp-search-mcp:1.2.1}"
step() { printf '\n== %s\n' "$*"; }
run() { if [ "$DRY" = 1 ]; then echo "   [dry-run] $*"; else echo "   + $*"; "$@" || { echo "   !! failed: $*"; FAIL=1; }; fi; }
# docker group may not be active in this shell yet (no 'sg' here): fall back to sudo -g, keeping PATH so uv is found
dk() { if docker info >/dev/null 2>&1; then "$@"; else sudo -n -u "$USER" -g docker env PATH="$PATH" HOME="$HOME" "$@"; fi; }
STABLE="$HOME/.local/bin/web-gateway-mcp"   # stable path registered with Claude; re-pointed at whichever checkout runs this script

step "0. preconditions"
[ -x scripts/web-gateway-mcp ] || { echo "scripts/web-gateway-mcp missing: is the PR merged and is this the main checkout?"; exit 1; }
[ "$(git branch --show-current)" = main ] || echo "   warn: not on main ($(git branch --show-current)); the registered path will point at this checkout"
command -v claude >/dev/null || { echo "claude CLI not found"; exit 1; }
sudo -n true 2>/dev/null || echo "   warn: sudo needs a password: steps 2-3 need it and will fail non-interactively"
[ "$REBOOT" = 1 ] && [ -n "${CLAUDECODE:-}" ] && { echo "refusing --reboot-wsl inside a Claude session (it would kill this session); run it from a plain terminal"; exit 1; }

step "1. sync harness (pull main, relink, verify symlinks)"
if [ "$SKIP" = 1 ]; then echo "   skipped (--skip-sync)"; else run uv run --quiet wsl-t3 sync; fi

step "2. docker: group + start on boot (daemon comes up with WSL, which the 'Boot WSL2 T3Code' task already starts at boot)"
command -v docker >/dev/null || run bash -c 'curl -fsSL https://get.docker.com | sudo sh'
run sudo usermod -aG docker "$USER"
run sudo systemctl enable --now docker.service containerd.service
id -nG "$USER" | grep -qw docker && echo "   docker group: member (new shells get it; this shell needs 'wsl --shutdown' once or --reboot-wsl)"

step "3. pre-pull pinned sharp-search image (so the first MCP start never times out)"
run dk docker pull -q "$IMG"

step "4. Windows Task Scheduler: 'WSL_T3 Docker Boot' (UAC prompt; same scheduler as Boot WSL2 T3Code)"
PS1="$(wslpath -w "$ROOT/scripts/windows/register_docker_boot.ps1")"
run timeout 180 powershell.exe -NoProfile -ExecutionPolicy Bypass -File "$PS1" -Distro "${WSL_DISTRO_NAME:-Ubuntu}"

step "5. warm deps, then GATE the stable launcher (nothing is registered unless this passes)"
run mkdir -p "$HOME/.local/bin"
run ln -sfn "$ROOT/scripts/web-gateway-mcp" "$STABLE"
run "$STABLE" --warm
GATE_OK=1
run uv run --quiet python -m wsl_t3.fetchbench fixtures/blocked_urls.txt --mcp "$STABLE" --max-schema-tokens 180 || GATE_OK=0
echo "   search path (cold Docker): expect a result, not an error"
if [ "$DRY" = 1 ]; then echo "   [dry-run] search smoke test"; else
  out=$( { printf '%s\n' '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}' '{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"search","arguments":{"query":"model context protocol","limit":1}}}'; sleep 20; } | timeout 40 "$STABLE" | tail -1)
  case "$out" in *'"isError"'*|"") echo "   search FAILED: ${out:0:200}"; GATE_OK=0;; *) echo "   search ok";; esac
fi

step "6. register MCP servers (only if gates passed; user scope; remove-then-add is idempotent)"
if [ "$GATE_OK" = 1 ] || [ "$DRY" = 1 ]; then
  [ "$DRY" = 1 ] || for old in sharp-fetch sharp-search web; do claude mcp remove -s user "$old" >/dev/null 2>&1; done
  run claude mcp add -s user web -- "$STABLE"
  [ "$DRY" = 1 ] || { echo "   (a nested session does not hot-load MCPs: check in a fresh process)"; claude mcp list 2>&1 | grep -E '^web:' || true; }
else
  echo "   gate FAILED: not registering"; FAIL=1
fi

step "7. WebFetch/WebSearch fallback hook (stable symlink + idempotent merge into ~/.claude/settings.json, backed up)"
run ln -sfn "$ROOT/harness/hooks/web_fallback.py" "$HOME/.local/bin/web_fallback.py"
run python3 scripts/merge_hook.py harness/hooks/web-fallback.json

step "result"
if [ "$FAIL" = 0 ]; then echo "ALL STEPS OK"; else echo "SOME STEPS FAILED (see '!!' lines)"; fi
if [ "$REBOOT" = 1 ] && [ "$DRY" = 0 ]; then echo "shutting down WSL in 3s (task 'Boot WSL2 T3Code' restarts it at next boot; reopen your terminal)"; sleep 3; wsl.exe --shutdown; fi
[ "$REBOOT" = 0 ] && echo "next: run 'wsl --shutdown' from Windows once (or re-run with --reboot-wsl) to activate the docker group everywhere"
exit "$FAIL"
