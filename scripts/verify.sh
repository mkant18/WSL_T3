#!/usr/bin/env bash
# Objective verification gate. Uses fixtures (no network, no Notion writes). Exit != 0 on any failure.
set -euo pipefail
cd "$(dirname "$0")/.."
export WSL_T3_STATE_DIR="$(mktemp -d)" WSL_T3_STAGED_DIR="$(mktemp -d)"
W="uv run --quiet wsl-t3"
hr() { printf '\n=== %s ===\n' "$1"; }

hr "0. unit/integration tests"; uv run --quiet pytest -q

hr "1. TOKEN BUDGET (ONE batched prompt per reel = system + manifest + digest + all item rows), limit 3000 TOTAL"
$W refresh-index --force >/dev/null 2>"$WSL_T3_STATE_DIR/m.log"; cat "$WSL_T3_STATE_DIR/m.log"
for f in markitdown changelog_skill multi_items practice_only ten_items; do
  $W ingest fixture://$f --prepare 2>/dev/null | python3 -c "
import sys,json; d=json.load(sys.stdin); t=d['total']
print('fixture=$f rows=%d total_tokens=%d (limit 3000) breakdown=%s' % (d['tokens']['rows'], t, d['tokens']))
assert t<=3000 and d['tokens']['manifest']<=800, 'BUDGET FAIL'
if '$f'=='ten_items': assert d['tokens']['rows']==10, '10-item reel must be ONE prompt with 10 rows'"
done
echo "tokenizer: $(uv run --quiet python -c 'from wsl_t3 import tokens; print(tokens.method())')"
[ -n "${ANTHROPIC_API_KEY:-}" ] && echo "(exact count_tokens available: set)" || echo "(ANTHROPIC_API_KEY unset: counts are tiktoken estimates, not Claude-exact; heuristic judge in use)"

hr "2. DUPLICATE PROOF (wall-clock incl. interpreter start)"
for f in markitdown changelog_skill multi_items ten_items; do
  $W ingest fixture://$f --dry-run --backend mock --json 2>&1 | grep 'wsl-t3:' || true
  s=$(date +%s%N); $W ingest fixture://$f --dry-run --backend mock --json 2>"$WSL_T3_STATE_DIR/e.log" >/dev/null; e=$(date +%s%N)
  ms=$(( (e-s)/1000000 )); cat "$WSL_T3_STATE_DIR/e.log"; echo "  -> 2nd ingest wall=${ms}ms"
  grep -q 'llm_tokens=0' "$WSL_T3_STATE_DIR/e.log" && [ "$ms" -lt 500 ] || { echo "DUPLICATE FAIL"; exit 1; }
done

hr "3. END-TO-END DRY RUN (fixture -> items -> manifest match -> per-item NSB payloads -> staged)"
rm -rf "$WSL_T3_STATE_DIR"/wsl_t3.db "$WSL_T3_STAGED_DIR"/*
for f in markitdown changelog_skill; do
  $W ingest fixture://$f --dry-run --backend heuristic --json 2>/dev/null | python3 -c "
import sys,json; d=json.load(sys.stdin)
print('items:', [(i['type'],i['name'],i['verdict'],i['fit']) for i in d['items']])
print('parent notion:', d['notion']['mode'] if d['notion'] else 'skipped'); print('staged:', d['staged'])"
done
find "$WSL_T3_STAGED_DIR" -type f | sort
python3 - <<'EOF'
import os,glob
fs=glob.glob(os.environ['WSL_T3_STAGED_DIR']+'/*/proposal.md'); assert fs, 'no staged proposal'
print('staged proposals:', len(fs))
EOF

hr "3b. MULTI-ITEM GATE (one reel -> N items, own key/verdict/note each, parent lists children, seen-again is free)"
rm -rf "$WSL_T3_STATE_DIR"/wsl_t3.db "$WSL_T3_STAGED_DIR"/*
$W ingest fixture://markitdown --dry-run --backend mock --json >/dev/null 2>&1
$W ingest fixture://multi_items --dry-run --backend mock --json 2>/dev/null | python3 -c "
import sys,json; d=json.load(sys.stdin); its=d['items']
types={i['type'] for i in its}
print('items=%d types=%s prompt_tokens=%d billed=%d' % (len(its), sorted(types), d['prompt_tokens'], d['llm_tokens']))
assert len(its)>=6 and {'repo','skill','mcp','cli','practice'}<=types, 'expected >=6 items across kinds'
assert len({i['key'] for i in its})==len(its), 'dedupe keys not distinct'
assert all(i['verdict'] for i in its), 'every item needs its own verdict'
assert len(d['notion_items'])==len(its), 'one Notion note per item'
assert len({w['payload']['title'] for w in d['notion_items'].values()})==len(its), 'titles not distinct'
assert all(w['payload']['parent_key']=='reel:fx_multi_items' for w in d['notion_items'].values()), 'children must link to parent'
assert len(d['payload']['children'])==len(its) and d['payload']['item_type']=='reel', 'parent must list children'
assert d['prompt_tokens']<=3000 and d['token_breakdown']['rows']==len(its)-1, 'ONE batched prompt; known item (markitdown) excluded'
mk=[i for i in its if i['name']=='microsoft/markitdown'][0]; assert mk['seen'], 'markitdown must be a seen-again link (0 tokens)'
print('multi-item gate OK')"

hr "3c. PRACTICE-NOTE GATE (no named tool -> signal; Why-not/How note + staged draft; skips carry a reason)"
$W ingest fixture://practice_only --dry-run --backend heuristic --json 2>/dev/null | python3 -c "
import sys,json,os; d=json.load(sys.stdin)
pr=[i for i in d['items'] if i['type']=='practice']
print('practices:', [(i['name'][:40], i['verdict']) for i in pr])
assert len(pr)>=2, 'practices must be first-class items'
for i in pr:
    assert i['note'] and i['note'].startswith(('HOW','WHY NOT')), 'practice needs a Why-not/How note: %r' % i
    assert i['summary'], 'every verdict needs a written reason'
    w=d['notion_items'][i['key']]['payload']; assert w['item_type']=='practice' and w['note'], 'practice note missing in Notion payload'
st=[i for i in pr if i['staged']]; assert st, 'no staged draft for a plausible practice'
base=os.path.realpath(os.environ['WSL_T3_STAGED_DIR'])
for i in st:
    fs=os.listdir(i['staged']); assert set(fs)&{'CLAUDE.md.snippet','SKILL.draft.md','hook.settings.snippet.json','command.draft.md','workflow.md'}, fs
    assert os.path.realpath(i['staged']).startswith(base+os.sep), 'staged outside staged/'
print('practice gate OK; staged drafts:', len(st))"

hr "3d. TOKEN GATES (always-on self block <=150, on-demand skills <=400/400/800)"
uv run --quiet python - <<'EOF'
from wsl_t3 import tokens
for f, lim in [("harness/instructions/wsl_t3_self.md", 150), ("skills/delusional-amplifier/SKILL.md", 400), ("skills/grill-me/SKILL.md", 400), ("skills/wayfinder/SKILL.md", 800)]:
    n = tokens.count(open(f).read()); print(f"{f}: {n} tokens (limit {lim})"); assert n <= lim, "TOKEN GATE FAIL"
EOF

hr "3e. CI + BRANCH PROTECTION (syntax + dry-run; no network)"
python3 -c "import yaml; w=yaml.safe_load(open('.github/workflows/verify.yml')); print('workflow jobs:', list(w['jobs']))"
bash -n scripts/protect_main.sh .githooks/pre-push && bash scripts/protect_main.sh --dry-run | python3 -c "import sys,json; r=json.load(sys.stdin); print('ruleset rules:', [x['type'] for x in r['rules']])"

hr "3f. INSTALL PLAN against a sandboxed HOME (dry-run; apply/rollback/backup lifecycle is in pytest tests/test_harness.py)"
H=$(mktemp -d); mkdir -p "$H/.agents/skills" "$H/.claude/skills" "$H/.codex/skills" "$H/.pi/agent/skills" "$H/.hermes/skills/productivity"
HOME="$H" $W install --dry-run | sed "s|$H|\$HOME|g" | head -30

hr "4. FOOTPRINT"
git -C . ls-files >/dev/null 2>&1 || true
find . -path ./.venv -prune -o -path ./.git -prune -o -path ./.pytest_cache -prune -o -name __pycache__ -prune -o -type f -print | sort
echo "python LOC: $(cat src/wsl_t3/*.py | wc -l) src, $(cat tests/*.py | wc -l) tests"
echo "README lines: $(wc -l < README.md)"
$W doctor || true
echo; echo "ALL GATES PASSED"
