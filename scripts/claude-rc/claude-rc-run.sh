#!/usr/bin/env bash
# Foreground launcher for claude-rc@<instance>.service: `claude remote-control` needs a TTY, so it runs in tmux.
# Usage: claude-rc-run.sh [--print-cmd|--print-dir|--print-socket] <instance>
set -euo pipefail
export PATH="${PATH:+$PATH:}$HOME/.npm-global/bin:$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin"

die() { echo "claude-rc: $*" >&2; exit 1; }

MODE=run
case "${1:-}" in --print-cmd|--print-dir|--print-socket) MODE=${1#--print-}; shift ;; esac
INSTANCE=${1:-}
[[ $INSTANCE =~ ^[A-Za-z0-9_][A-Za-z0-9_-]*$ ]] || die "invalid instance name '$INSTANCE' (letters, digits, _ and -)"

CONFIG="${XDG_CONFIG_HOME:-$HOME/.config}/claude-rc"
set -a
for f in "$CONFIG/env/default.env" "$CONFIG/env/$INSTANCE.env"; do
  # shellcheck disable=SC1090
  [[ -f $f ]] && . "$f"
done
set +a

# One tmux server per instance: a shared server would live in one unit's cgroup (stopping that unit would
# kill every instance) and would hand the first instance's environment to all the others.
SOCKET="${CLAUDE_RC_TMUX_SOCKET:-claude-rc}-$INSTANCE"
[[ $MODE == socket ]] && { echo "$SOCKET"; exit 0; }

REPO_DIR=""
if [[ -f $CONFIG/repos.conf ]]; then
  while IFS='=' read -r key value || [[ -n $key ]]; do
    [[ $key == "$INSTANCE" ]] && REPO_DIR=$value
  done < "$CONFIG/repos.conf"
fi
REPO_DIR=${REPO_DIR:-$HOME/dev/$INSTANCE}
[[ -d $REPO_DIR ]] || die "directory for '$INSTANCE' does not exist: $REPO_DIR (set it in $CONFIG/repos.conf)"
[[ $MODE == dir ]] && { echo "$REPO_DIR"; exit 0; }

if git -C "$REPO_DIR" rev-parse --is-inside-work-tree >/dev/null 2>&1; then spawn=worktree; else spawn=same-dir; fi
argv=(claude remote-control
  --spawn "${CLAUDE_RC_SPAWN:-$spawn}"
  --capacity "${CLAUDE_RC_CAPACITY:-8}"
  --name "${CLAUDE_RC_NAME:-wsl-$INSTANCE}"
  --remote-control-session-name-prefix "${CLAUDE_RC_PREFIX:-wsl-$INSTANCE}")
# Chrome is single-instance: parallel worktrees would fight over its lock.
if [[ ${CLAUDE_RC_CHROME:-0} == 1 ]]; then argv+=(--chrome); else argv+=(--no-chrome); fi
[[ ${CLAUDE_RC_CREATE_SESSION_IN_DIR:-1} == 0 ]] && argv+=(--no-create-session-in-dir)
[[ -n ${CLAUDE_RC_PERMISSION_MODE:-} ]] && argv+=(--permission-mode "$CLAUDE_RC_PERMISSION_MODE")
[[ -n ${CLAUDE_RC_SETTINGS_FILE:-} ]] && argv+=(--settings "$CLAUDE_RC_SETTINGS_FILE")
read -ra extra <<< "${CLAUDE_RC_EXTRA_ARGS:-}"
argv+=("${extra[@]}")
[[ $MODE == cmd ]] && { printf '%s\n' "${argv[@]}"; exit 0; }

STATE="${XDG_STATE_HOME:-$HOME/.local/state}/claude-rc"
mkdir -p "$STATE"
LOG="$STATE/$INSTANCE.log"
RCFILE="$STATE/$INSTANCE.exit"
# shortcut: one rotation at start only; add logrotate if a long-running gateway's log grows too big.
[[ -f $LOG && $(stat -c %s "$LOG") -gt 10485760 ]] && mv "$LOG" "$LOG.1"
rm -f "$RCFILE"

t() { tmux -L "$SOCKET" "$@"; }
# Lets the pane finish and pipe-pane drain before the server goes away.
drain() {
  for _ in $(seq "$1"); do t has-session -t "=$INSTANCE" 2>/dev/null || break; sleep 0.1; done
  sleep 0.2
  t kill-server 2>/dev/null || true
}
stop() {
  trap '' TERM INT
  t send-keys -t "=$INSTANCE:" C-c 2>/dev/null || true
  drain 50
  exit 0
}

t kill-server 2>/dev/null || true  # stale session from an earlier run
trap stop TERM INT
# The pane waits for "go" so pipe-pane is attached before claude prints anything.
# exit-empty off keeps the server (and the "done" signal) alive if claude exits at once.
# tmux moves each pane into its own systemd scope, outside this unit's MemoryLow/OOMPolicy/KillMode.
# Hiding the user bus from the server prevents that; the pane gets the variables back.
bus=()
for v in XDG_RUNTIME_DIR DBUS_SESSION_BUS_ADDRESS; do [[ -n ${!v:-} ]] && bus+=("$v=${!v}"); done
# shellcheck disable=SC2016
env -u XDG_RUNTIME_DIR -u DBUS_SESSION_BUS_ADDRESS \
  tmux -L "$SOCKET" -f /dev/null new-session -d -s "$INSTANCE" -c "$REPO_DIR" -x 200 -y 50 \
  env "${bus[@]}" bash -c 'trap : INT; rc=$1 ch=$2; shift 2; tmux wait-for "go-$ch"; "$@"; echo $? > "$rc"; tmux wait-for -S "done-$ch"' \
  claude-rc "$RCFILE" "$INSTANCE" "${argv[@]}" \; set-option -s exit-empty off
t pipe-pane -o -t "=$INSTANCE:" "cat >> $(printf %q "$LOG")"
t wait-for -S "go-$INSTANCE"
# Backgrounded: bash runs traps during `wait`, not while a foreground command blocks.
t wait-for "done-$INSTANCE" &
wait $! || true
drain 20
[[ -f $RCFILE ]] || die "tmux session ended without an exit status"
exit "$(cat "$RCFILE")"
