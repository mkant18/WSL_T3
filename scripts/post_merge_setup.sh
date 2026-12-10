#!/usr/bin/env bash
# Run ONCE after the PR is merged: wsl-t3 sync, then everything the agent could not do itself.
#   bash scripts/post_merge_setup.sh [--dry-run] [--with-search] [--reboot-wsl]
# Idempotent. Default registers ONLY the token-lean native fetch MCP (~95 schema tokens/session).
#   --with-search  also registers the Docker sharp-search MCP (search+fetch, ~250 more schema tokens/session)
#   --reboot-wsl   runs 'wsl --shutdown' at the end so the docker group takes effect in every shell (kills this terminal)
set -uo pipefail
cd "$(dirname "$0")/.."
ROOT="$PWD"; DRY=0; SEARCH=0; REBOOT=0; FAIL=0
for a in "$@"; do case "$a" in --dry-run) DRY=1;; --with-search) SEARCH=1;; --reboot-wsl) REBOOT=1;; *) echo "unknown flag $a"; exit 2;; esac; done
IMG="${SHARP_SEARCH_IMAGE:-ghcr.io/belluxx/sharp-search-mcp:1.2.1}"
step() { printf '\n== %s\n' "$*"; }
run() { if [ "$DRY" = 1 ]; then echo "   [dry-run] $*"; else echo "   + $*"; "$@" || { echo "   !! failed: $*"; FAIL=1; }; fi; }
dk() { sudo -n -u "$USER" -g docker "$@"; }   # docker group active without re-login (no 'sg' on this distro)

step "0. preconditions"
[ -x scripts/sharp-fetch-mcp ] || { echo "scripts/sharp-fetch-mcp missing: is the PR merged and is this the main checkout?"; exit 1; }
[ "$(git branch --show-current)" = main ] || echo "   warn: not on main ($(git branch --show-current)); the registered path will point at this checkout"
command -v claude >/dev/null || { echo "claude CLI not found"; exit 1; }
sudo -n true 2>/dev/null || echo "   warn: sudo needs a password; you will be prompted"

step "1. sync harness (pull main, relink, verify symlinks)"
run uv run --quiet wsl-t3 sync

step "2. docker: group + start on boot (daemon comes up with WSL, which the 'Boot WSL2 T3Code' task already starts at boot)"
command -v docker >/dev/null || run bash -c 'curl -fsSL https://get.docker.com | sudo sh'
run sudo usermod -aG docker "$USER"
run sudo systemctl enable --now docker.service containerd.service
id -nG "$USER" | grep -qw docker && echo "   docker group: member (new shells get it; this shell needs 'wsl --shutdown' once or --reboot-wsl)"

step "3. pre-pull pinned sharp-search image (so the first MCP start never times out)"
run dk docker pull -q "$IMG"

step "4. Windows Task Scheduler: 'WSL_T3 Docker Boot' (UAC prompt; same scheduler as Boot WSL2 T3Code)"
PS1="$(wslpath -w "$ROOT/scripts/windows/register_docker_boot.ps1")"
run powershell.exe -NoProfile -ExecutionPolicy Bypass -File "$PS1"

step "5. register MCP servers (user scope; remove-then-add keeps it idempotent)"
[ "$DRY" = 1 ] || claude mcp remove -s user sharp-fetch >/dev/null 2>&1
run claude mcp add -s user sharp-fetch -- "$ROOT/scripts/sharp-fetch-mcp"
if [ "$SEARCH" = 1 ]; then
  [ "$DRY" = 1 ] || claude mcp remove -s user sharp-search >/dev/null 2>&1
  run claude mcp add -s user sharp-search -- "$ROOT/scripts/sharp-search-mcp"
fi

step "6. gates (printed output is the proof)"
run uv run --quiet python -m wsl_t3.fetchbench fixtures/blocked_urls.txt --mcp "$ROOT/scripts/sharp-fetch-mcp"
[ "$SEARCH" = 1 ] && run dk uv run --quiet python -m wsl_t3.fetchbench fixtures/blocked_urls.txt --mcp "$ROOT/scripts/sharp-search-mcp" --max-schema-tokens 300
[ "$DRY" = 0 ] && claude mcp list 2>&1 | grep -E 'sharp-' || true

step "result"
if [ "$FAIL" = 0 ]; then echo "ALL STEPS OK"; else echo "SOME STEPS FAILED (see '!!' lines)"; fi
if [ "$REBOOT" = 1 ] && [ "$DRY" = 0 ]; then echo "shutting down WSL in 3s (task 'Boot WSL2 T3Code' restarts it at next boot; reopen your terminal)"; sleep 3; wsl.exe --shutdown; fi
[ "$REBOOT" = 0 ] && echo "next: run 'wsl --shutdown' from Windows once (or re-run with --reboot-wsl) to activate the docker group everywhere"
exit "$FAIL"
