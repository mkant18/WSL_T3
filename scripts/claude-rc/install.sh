#!/usr/bin/env bash
# Idempotent installer. Does not enable or start anything.
set -euo pipefail
SRC="$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")"
CONFIG="${XDG_CONFIG_HOME:-$HOME/.config}"

mkdir -p "$HOME/.local/bin" "$HOME/.local/libexec/claude-rc" "$CONFIG/systemd/user" \
  "$CONFIG/claude-rc/env" "${XDG_STATE_HOME:-$HOME/.local/state}/claude-rc"
ln -sfn "$SRC/claude-rc" "$HOME/.local/bin/claude-rc"
ln -sfn "$SRC/claude-rc-run.sh" "$HOME/.local/libexec/claude-rc/claude-rc-run.sh"
# Copied, not linked: `systemctl disable` removes a symlinked unit file. Re-run after editing the unit.
rm -f "$CONFIG/systemd/user/claude-rc@.service"
install -m 644 "$SRC/claude-rc@.service" "$CONFIG/systemd/user/claude-rc@.service"

if [[ ! -e $CONFIG/claude-rc/env/wsl_t3.env ]]; then
  cat > "$CONFIG/claude-rc/env/wsl_t3.env" <<'ENV'
# Per-repo Remote Control overrides for wsl_t3.
# Do NOT set UV_PROJECT_ENVIRONMENT to the main checkout's .venv: `uv run` in an
# editable-install worktree repoints the shared .venv at the worktree's src/ and
# breaks live hooks/MCPs when the worktree is removed. Let uv build per-worktree
# hardlinked venvs from its cache instead.
# WSL_T3_STATE_DIR is also left unset so parallel worktrees do not contend on state/wsl_t3.db.
ENV
fi

systemctl --user daemon-reload
echo "Installed. Next: claude-rc doctor && claude-rc enable <name>"
