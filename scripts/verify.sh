#!/usr/bin/env bash
# Objective verification gate. Uses fixtures (no network, no Notion writes). Exit != 0 on any failure.
set -euo pipefail
cd "$(dirname "$0")/.."
export WSL_T3_STATE_DIR="$(mktemp -d)" WSL_T3_STAGED_DIR="$(mktemp -d)"
W="uv run --quiet wsl-t3"
hr() { printf '\n=== %s ===\n' "$1"; }

hr "0. unit/integration tests"; uv run --quiet pytest -q

hr "1. TOKEN BUDGET (prompt = system + manifest + digest + repo metadata), limit 3000"
$W refresh-index --force >/dev/null 2>"$WSL_T3_STATE_DIR/m.log"; cat "$WSL_T3_STATE_DIR/m.log"
for f in markitdown changelog_skill; do
  $W ingest fixture://$f --prepare 2>/dev/null | python3 -c "
import sys,json; d=json.load(sys.stdin); t=d['total']
print('fixture=$f total_tokens=%d (limit 3000) breakdown=%s' % (t, d['tokens']))
assert t<=3000 and d['tokens']['manifest']<=800, 'BUDGET FAIL'"
done
echo "tokenizer: $(uv run --quiet python -c 'from wsl_t3 import tokens; print(tokens.method())')"
[ -n "${ANTHROPIC_API_KEY:-}" ] && echo "(exact count_tokens available: set)" || echo "(ANTHROPIC_API_KEY unset: counts are tiktoken estimates, not Claude-exact)"

hr "2. DUPLICATE PROOF (wall-clock incl. interpreter start)"
for f in markitdown changelog_skill; do
  $W ingest fixture://$f --dry-run --backend mock --json 2>&1 | grep 'wsl-t3:' || true
  s=$(date +%s%N); $W ingest fixture://$f --dry-run --backend mock --json 2>"$WSL_T3_STATE_DIR/e.log" >/dev/null; e=$(date +%s%N)
  ms=$(( (e-s)/1000000 )); cat "$WSL_T3_STATE_DIR/e.log"; echo "  -> 2nd ingest wall=${ms}ms"
  grep -q 'llm_tokens=0' "$WSL_T3_STATE_DIR/e.log" && [ "$ms" -lt 500 ] || { echo "DUPLICATE FAIL"; exit 1; }
done

hr "3. END-TO-END DRY RUN (fixture -> extract -> manifest match -> NSB payload -> staged)"
rm -rf "$WSL_T3_STATE_DIR"/wsl_t3.db "$WSL_T3_STAGED_DIR"/*
for f in markitdown changelog_skill; do
  $W ingest fixture://$f --dry-run --backend heuristic --json 2>/dev/null | python3 -c "
import sys,json; d=json.load(sys.stdin)
print('candidates:', d['candidates']); print('verdict:', d['verdict']['verdict'], d['verdict']['fit'], d['verdict']['targets'])
print('notion:', d['notion']['mode'] if d['notion'] else 'skipped (skip verdict)'); print('payload:', json.dumps(d['payload']))
print('staged:', d['staged'])"
done
find "$WSL_T3_STAGED_DIR" -type f | sort
python3 - <<'EOF'
import os,glob
fs=glob.glob(os.environ['WSL_T3_STAGED_DIR']+'/*/proposal.md'); assert fs, 'no staged proposal'
print('staged proposals:', len(fs))
EOF

hr "4. FOOTPRINT"
git -C . ls-files >/dev/null 2>&1 || true
find . -path ./.venv -prune -o -path ./.git -prune -o -path ./.pytest_cache -prune -o -name __pycache__ -prune -o -type f -print | sort
echo "python LOC: $(cat src/wsl_t3/*.py | wc -l) src, $(cat tests/*.py | wc -l) tests"
echo "README lines: $(wc -l < README.md)"
$W doctor || true
echo; echo "ALL GATES PASSED"
