#!/usr/bin/env bash
# Opt-in: chain from a repository's existing pre-commit hook. Never installs itself.
set -euo pipefail
exec wsl-t3 security check --repo "$(git rev-parse --show-toplevel)" --staged --tier tier0
