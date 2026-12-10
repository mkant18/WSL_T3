#!/usr/bin/env bash
# GitHub Ruleset protecting main: PR + passing "verify" check required, 0 approvals (solo 1-click merge),
# no direct pushes / force-pushes / deletion (no bypass actors). Default: --dry-run (prints JSON). --apply creates/updates it.
set -euo pipefail
mode="${1:---dry-run}"
NAME=protect-main
RULESET=$(cat <<JSON
{
  "name": "$NAME",
  "target": "branch",
  "enforcement": "active",
  "bypass_actors": [],
  "conditions": {"ref_name": {"include": ["~DEFAULT_BRANCH"], "exclude": []}},
  "rules": [
    {"type": "deletion"},
    {"type": "non_fast_forward"},
    {"type": "pull_request", "parameters": {
      "required_approving_review_count": 0, "dismiss_stale_reviews_on_push": false,
      "require_code_owner_review": false, "require_last_push_approval": false,
      "required_review_thread_resolution": false}},
    {"type": "required_status_checks", "parameters": {
      "strict_required_status_checks_policy": false,
      "required_status_checks": [{"context": "verify"}]}}
  ]
}
JSON
)
case "$mode" in
  --dry-run)
    printf '%s\n' "$RULESET" | python3 -m json.tool
    echo "dry-run: nothing changed. Run: scripts/protect_main.sh --apply" >&2 ;;
  --apply)
    repo=$(gh repo view --json nameWithOwner -q .nameWithOwner)
    id=$(gh api "repos/$repo/rulesets" -q ".[] | select(.name==\"$NAME\") | .id")
    if [ -n "$id" ]; then method=PUT; path="repos/$repo/rulesets/$id"; else method=POST; path="repos/$repo/rulesets"; fi
    printf '%s' "$RULESET" | gh api -X "$method" "$path" --input - >/dev/null
    echo "ruleset '$NAME' ($method) applied to $repo" ;;
  *) echo "usage: $0 [--dry-run|--apply]" >&2; exit 2 ;;
esac
