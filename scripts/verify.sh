#!/usr/bin/env bash
# Objective verification gate. Uses fixtures (no network, no Notion writes). Exit != 0 on any failure.
set -euo pipefail
cd "$(dirname "$0")/.."
# One sandbox root; the EXIT trap removes it (and unsets scoped env) even when set -e aborts mid-run.
SANDBOX="$(mktemp -d)"
cleanup() { rm -rf "$SANDBOX"; unset WSL_T3_TELEMETRY_CLAUDE_GLOB WSL_T3_TELEMETRY_CODEX_GLOB WSL_T3_TELEMETRY_EXCLUDE_GLOBS; }
trap cleanup EXIT
export WSL_T3_STATE_DIR="$SANDBOX/state" WSL_T3_STAGED_DIR="$SANDBOX/staged"
export WSL_T3_PROJECTS_ROOT="$SANDBOX/projects"   # hermetic fixture repos: no dependence on ~/dev
mkdir -p "$WSL_T3_STATE_DIR" "$WSL_T3_STAGED_DIR"
uv run --quiet python tests/fixture_projects.py "$WSL_T3_PROJECTS_ROOT"
W="uv run --quiet wsl-t3"
hr() { printf '\n=== %s ===\n' "$1"; }
# bestof N OUT ERR cmd...: run cmd N times, print the fastest wall-clock ms (python perf_counter, portable).
# stdout/stderr of the last run are left in OUT/ERR. Best-of-N keeps wall-clock gates robust on a loaded box.
bestof() {
  python3 - "$@" <<'PY'
import subprocess, sys, time
n, out, err, cmd = int(sys.argv[1]), sys.argv[2], sys.argv[3], sys.argv[4:]
best = None
for _ in range(n):
    t = time.perf_counter()
    with open(out, "w") as o, open(err, "w") as e:
        subprocess.run(cmd, stdout=o, stderr=e, check=True)
    ms = (time.perf_counter() - t) * 1000
    best = ms if best is None else min(best, ms)
print(int(best))
PY
}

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
echo "judge backend: $(uv run --quiet python -c 'from wsl_t3 import config, judge; b=judge.resolve(config.load()); print(b["name"], b.get("model",""))') (counts are tiktoken estimates, not model-exact)"

hr "2. DUPLICATE PROOF (wall-clock incl. interpreter start)"
for f in markitdown changelog_skill multi_items ten_items; do
  $W ingest fixture://$f --dry-run --backend mock --json 2>&1 | grep 'wsl-t3:' || true
  ms=$(bestof 3 /dev/null "$WSL_T3_STATE_DIR/e.log" $W ingest fixture://$f --dry-run --backend mock --json)
  cat "$WSL_T3_STATE_DIR/e.log"; echo "  -> 2nd ingest best-of-3 wall=${ms}ms"
  grep -q 'llm_tokens=0' "$WSL_T3_STATE_DIR/e.log" && [ "$ms" -lt 1500 ] || { echo "DUPLICATE FAIL"; exit 1; }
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
for f, lim in [("harness/instructions/wsl_t3_self.md", 150), ("harness/instructions/codemode.md", 150), ("skills/delusional-amplifier/SKILL.md", 400), ("skills/grill-me/SKILL.md", 400), ("skills/wayfinder/SKILL.md", 800), ("skills/independent-code-review/SKILL.md", 800)]:
    n = tokens.count(open(f).read()); print(f"{f}: {n} tokens (limit {lim})"); assert n <= lim, "TOKEN GATE FAIL"
EOF

hr "3e. CI + BRANCH PROTECTION (syntax + dry-run; no network)"
python3 -c "import yaml; w=yaml.safe_load(open('.github/workflows/verify.yml')); print('workflow jobs:', list(w['jobs']))"
bash -n scripts/protect_main.sh .githooks/pre-push && bash scripts/protect_main.sh --dry-run | python3 -c "import sys,json; r=json.load(sys.stdin); print('ruleset rules:', [x['type'] for x in r['rules']])"

hr "3f. INSTALL PLAN against a sandboxed HOME (dry-run; apply/rollback/backup lifecycle is in pytest tests/test_harness.py)"
H="$SANDBOX/home_install"; mkdir -p "$H/.agents/skills" "$H/.claude/skills" "$H/.codex/skills" "$H/.pi/agent/skills" "$H/.hermes/skills/productivity"
HOME="$H" $W install --dry-run | sed "s|$H|\$HOME|g" | sed -n '1,30p'

hr "3g. REPO-AWARE FIT GATE (legal tool vs 3 legal + 2 unrelated repos; local selection, validated LLM repos, doctor freshness)"
rm -rf "$WSL_T3_STATE_DIR"/wsl_t3.db "$WSL_T3_STAGED_DIR"/*
$W ingest fixture://legal_tool --dry-run --backend heuristic --json 2>/dev/null | python3 -c "
import sys,json; d=json.load(sys.stdin)
it=[i for i in d['items'] if i['name']=='acme/clause-diff'][0]; rs=it['repos']
print('heuristic:', it['verdict'], [(r['repo'], r['fit'], r['how'][:40]) for r in rs], 'prompt_tokens=%d' % d['prompt_tokens'])
assert it['verdict']=='apply_project' and len(rs)>=2 and all(r['fit']>0 and r['how'] for r in rs), 'legal tool must name >=2 repos with fit+how'
assert {r['repo'] for r in rs} <= {'contract-redliner','brief-assistant','nda-triage'}, 'unrelated repo offered'
assert d['prompt_tokens']<=3000, 'BUDGET FAIL'
body=list(d['notion_items'].values())[0]['payload']; assert body['repos']==rs, 'Notion payload must carry per-repo fit'"
printf '[{"i":1,"v":"a","f":80,"c":"Repo","s":"diffs clauses","r":[{"n":"contract-redliner","f":90,"h":"same diff problem"},{"n":"ghost","f":99,"h":"made up"}]}]' > "$WSL_T3_STATE_DIR/replay.json"
WSL_T3_REPLAY="$WSL_T3_STATE_DIR/replay.json" $W ingest fixture://legal_tool --dry-run --force --backend replay --json 2>/dev/null | python3 -c "
import sys,json; d=json.load(sys.stdin); rs=d['items'][0]['repos']; print('replay (LLM path):', rs)
assert [r['repo'] for r in rs]==['contract-redliner'], 'hallucinated repo must be dropped'"
$W ingest fixture://legal_tool --dry-run --backend heuristic --json 2>"$WSL_T3_STATE_DIR/e.log" >/dev/null; grep -q 'llm_tokens=0' "$WSL_T3_STATE_DIR/e.log" && echo "repeat ingest: llm_tokens=0"
uv run --quiet python - <<'EOF'
import time
from wsl_t3 import config, profiles
cfg = config.load(); ps = profiles.ensure(cfg)
t = time.perf_counter(); profiles.select(cfg, "clause diff contract drafts legal review", ps); ms = (time.perf_counter() - t) * 1000
t = time.perf_counter(); profiles.ensure(cfg); warm = (time.perf_counter() - t) * 1000
print(f"profiles={len(ps)} select={ms:.2f}ms warm-ensure={warm:.0f}ms"); assert ms < 50, "selection too slow"
EOF
{ $W doctor --offline || true; } | grep 'repo profiles' | tee "$WSL_T3_STATE_DIR/d.log"; grep -q '^  ok  repo profiles' "$WSL_T3_STATE_DIR/d.log" || { echo "PROFILE FRESHNESS FAIL"; exit 1; }

hr "3h. PHASE 2 INCREMENTAL ZERO-MODEL SYNC GATE"
rm -rf "$WSL_T3_STATE_DIR"/wsl_t3.db "$WSL_T3_STAGED_DIR"/*
TELEMETRY_FX="$SANDBOX/telemetry_fx"; mkdir -p "$TELEMETRY_FX"
cp -r fixtures/telemetry/. "$TELEMETRY_FX/"
uv run --quiet python - "$TELEMETRY_FX" <<'EOF'
import datetime, json, sys, time
from pathlib import Path
base = time.time() - 3600
off = 0
for p in sorted(Path(sys.argv[1]).rglob("*.jsonl")):
    out = []
    for line in p.read_text().splitlines():
        if not line.strip():
            continue
        rec = json.loads(line)
        rec["timestamp"] = datetime.datetime.fromtimestamp(base + off, tz=datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        off += 1
        out.append(json.dumps(rec))
    p.write_text("\n".join(out) + "\n")
EOF
export WSL_T3_TELEMETRY_CLAUDE_GLOB="$TELEMETRY_FX/claude/**/*.jsonl"
export WSL_T3_TELEMETRY_CODEX_GLOB="$TELEMETRY_FX/codex/**/*.jsonl"
export WSL_T3_TELEMETRY_EXCLUDE_GLOBS=""
$W log sync --json | python3 -c "
import os, sqlite3, sys, json
d = json.load(sys.stdin)
print('1st sync:', d)
assert d['llm_tokens'] == 0 and d['signals_added'] >= 7, d
db = sqlite3.connect(os.environ['WSL_T3_STATE_DIR'] + '/wsl_t3.db')
rows = db.execute('select window_text, struct_tags from signals').fetchall()
assert len(rows) >= 7
for wt, tags in rows:
    assert 'FAKEKEY' not in (wt or '') and 'FAKEKEY' not in (tags or ''), 'secret leaked'
    assert 'ghp_' not in (wt or '') and 'ghp_' not in (tags or ''), 'ghp_ leaked'
"
uv run --quiet python - <<'EOF'
from wsl_t3 import config, telemetry
cfg = config.load()
r = telemetry.sync(cfg)
print('2nd sync (in-proc):', r)
assert r['bytes_read'] == 0 and r['files_read'] == 0 and r['llm_tokens'] == 0, r
EOF
ms=$(bestof 3 "$WSL_T3_STATE_DIR/sync3.json" /dev/null $W log sync --quiet --json)
python3 -c "
import json, sys
d = json.load(open('$WSL_T3_STATE_DIR/sync3.json'))
print('3rd sync (CLI best-of-3 wall=${ms}ms):', d)
assert d['bytes_read'] == 0 and d['llm_tokens'] == 0, d
"
[ "$ms" -lt 1500 ] || { echo "SYNC WALL-CLOCK FAIL: ${ms}ms"; exit 1; }

hr "3i. PHASE 2 SIGNAL PRECISION/RECALL GATE"
uv run --quiet python - <<'EOF'
import json, os, sqlite3
from pathlib import Path
labels = json.loads(Path("fixtures/telemetry/labels.json").read_text())
expected = {(x["session"], x["turn_idx"], x["polarity"], x["trigger_type"]) for x in labels["signals"]}
db = sqlite3.connect(os.environ["WSL_T3_STATE_DIR"] + "/wsl_t3.db")
actual = {(Path(p).name, ti, pol, trig) for p, ti, pol, trig in db.execute("select session_path, turn_idx, polarity, trigger_type from signals")}
tp = len(expected & actual)
prec = tp / len(actual) if actual else 0.0
rec = tp / len(expected) if expected else 0.0
print(f"signals={len(actual)} tp={tp} precision={prec:.3f} recall={rec:.3f} llm_tokens=0")
assert prec >= 0.90 and rec >= 0.90, f"extra={actual-expected} missing={expected-actual}"
assert len(actual) == labels["expected_counts"]["total"]
EOF

hr "3j. PHASE 2 LOCAL CLUSTERING GATE"
$W log cluster --embedder tfidf --json | python3 -c "
import json, os, sqlite3, sys
d = json.load(sys.stdin)
print('cluster:', d)
assert d['candidates'] == 1 and d['noise'] == 1 and d['anchors'] >= 1 and d['llm_tokens'] == 0, d
db = sqlite3.connect(os.environ['WSL_T3_STATE_DIR'] + '/wsl_t3.db')
row = db.execute(\"select session_count, exemplar_json from clusters where status='candidate'\").fetchone()
assert row and row[0] == 3, row
ex = json.loads(row[1])
assert set(ex.get('hosts', [])) == {'claude', 'codex'}, ex
"

hr "3k. PHASE 2 WEEKLY AUDIT TOKEN, STAGING & SKILL BUDGET GATE"
$W audit --prepare --embedder tfidf 2>/dev/null > "$WSL_T3_STATE_DIR/audit_prep.json"   # stdout must be pure JSON
python3 -c "
import json, os
d = json.load(open(os.environ['WSL_T3_STATE_DIR'] + '/audit_prep.json'))
print('audit prepare tokens:', d['total'], d['tokens'])
assert d['total'] <= 4000, f'BUDGET FAIL: {d[\"total\"]}'
assert 'FAKEKEY' not in d['user'] and 'ghp_' not in d['user']
"
uv run --quiet python - <<'EOF'
import json, os, subprocess, sys
from pathlib import Path
from wsl_t3 import config, notion
prep = json.loads((Path(os.environ["WSL_T3_STATE_DIR"]) / "audit_prep.json").read_text())
cid = prep["candidates"][0]["id"]
fp = prep["candidates"][0]["fingerprint"]
prop = [{
    "cluster_id": cid, "fingerprint": fp, "slug": "guard-pip-uv",
    "title": "Guard pip install in uv repos", "lever": "hook", "confidence": 90,
    "summary": "Enforce uv instead of pip.", "rationale": "Cross-host pip friction.",
    "prune_target": "",
    "artifact": {"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "echo guard"}]}]}},
}]
r = subprocess.run([sys.executable, "-m", "wsl_t3.cli", "audit-finalize", "-", "--dry-run", "--no-notion"],
                   input=json.dumps(prop), capture_output=True, text=True, check=True)
fin = json.loads(r.stdout)
print("audit-finalize:", fin["staged"])
assert len(fin["staged"]) == 1
sd = Path(fin["staged"][0]["staged_dir"])
for fn in ("audit_meta.json", "hook.settings.snippet.json", "proposal.md", "payload.json"):
    assert (sd / fn).is_file(), f"missing {fn}"
cfg = config.load()
assert notion.validate_payload(cfg, json.loads((sd / "payload.json").read_text()))
EOF
uv run --quiet python - <<'EOF'
from wsl_t3 import tokens
for f, lim in [("skills/wsl-t3-audit/SKILL.md", 400), ("harness/instructions/wsl_t3_self.md", 150)]:
    n = tokens.count(open(f).read()); print(f"{f}: {n} tokens (limit {lim})"); assert n <= lim, "TOKEN GATE FAIL"
EOF
H2="$SANDBOX/home_hooks"; mkdir -p "$H2/.claude"
HOME="$H2" $W install --dry-run | grep -q "merge hooks .*telemetry-sync\.json" || { echo "HOOK INSTALL PLAN FAIL"; exit 1; }

hr "3l. PHASE 2 CLOSED-LOOP EVAL GATE"
uv run --quiet python - <<'EOF'
import glob, json, os, time
from pathlib import Path
from wsl_t3 import config, store
cfg = config.load()
st = store.Store(cfg)
meta_files = sorted(glob.glob(os.environ["WSL_T3_STAGED_DIR"] + "/*-audit-*/audit_meta.json"))
assert meta_files, "missing audit_meta.json"
meta = json.loads(Path(meta_files[0]).read_text())
st.put_patch_eval({
    "slug": meta["slug"], "applied_ts": time.time(), "effective_ts": None,
    "cluster_id": meta["cluster_id"], "fingerprint": meta["fingerprint"], "lever": meta["lever"],
    "pre_health": meta["pre_health"], "pre_cluster_rate": meta["pre_cluster_rate"], "pre_win_rate": meta["pre_win_rate"],
    "verdict": "PENDING_MERGE",
})
print("seeded patch_eval:", meta["slug"])
EOF
# Fixtures are stamped in the past (now-3600..); post-patch windows sit between them and now.
BASE_TS=$(( $(date +%s) - 900 ))
$W evaluate guard-pip-uv --since "$BASE_TS" --min-turns 10 --json | python3 -c "
import json, sys; d = json.load(sys.stdin); print('eval1:', d['verdict'])
assert d['verdict'] == 'INSUFFICIENT_DATA', d"
uv run --quiet python - "$TELEMETRY_FX" "$BASE_TS" <<'EOF'
import datetime, json, sys
from pathlib import Path
fx, t0 = Path(sys.argv[1]), float(sys.argv[2]) + 10
iso = lambda t: datetime.datetime.fromtimestamp(t, tz=datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
lines = [json.dumps({"type": "user", "timestamp": iso(t0), "cwd": "/tmp/proj_alpha", "message": {"role": "user", "content": "Start clean"}})]
for i in range(1, 11):
    lines.append(json.dumps({"type": "assistant", "timestamp": iso(t0 + i * 2), "message": {"role": "assistant", "model": "claude-sonnet-4-5", "content": [{"type": "tool_use", "id": f"c{i}", "name": "Edit", "input": {"file_path": "src/ok.py"}}]}}))
    lines.append(json.dumps({"type": "user", "timestamp": iso(t0 + i * 2 + 1), "message": {"role": "user", "content": f"Step {i}"}}))
lines.append(json.dumps({"type": "user", "timestamp": iso(t0 + 30), "message": {"role": "user", "content": "looks good, ship it"}}))
lines.append(json.dumps({"type": "user", "timestamp": iso(t0 + 31), "message": {"role": "user", "content": "perfect, ship it"}}))
(fx / "claude/proj_alpha/post_clean.jsonl").write_text("\n".join(lines) + "\n")
EOF
$W log sync --quiet >/dev/null
$W evaluate guard-pip-uv --since "$BASE_TS" --min-turns 10 --json | python3 -c "
import json, sys; d = json.load(sys.stdin); print('eval2:', d['verdict'])
assert d['verdict'] == 'IMPROVED', d"
SPIKE_TS=$(( BASE_TS + 200 ))
uv run --quiet python - "$TELEMETRY_FX" "$SPIKE_TS" <<'EOF'
import datetime, json, sys
from pathlib import Path
fx, t0 = Path(sys.argv[1]), float(sys.argv[2]) + 10
iso = lambda t: datetime.datetime.fromtimestamp(t, tz=datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
lines = [json.dumps({"type": "user", "timestamp": iso(t0), "cwd": "/tmp/proj_alpha", "message": {"role": "user", "content": "Spike start"}})]
for i in range(1, 11):
    lines.append(json.dumps({"type": "assistant", "timestamp": iso(t0 + i * 3), "message": {"role": "assistant", "model": "claude-sonnet-4-5", "content": [{"type": "tool_use", "id": f"s{i}", "name": "Edit", "input": {"file_path": "pyproject.toml"}}]}}))
    lines.append(json.dumps({"type": "user", "timestamp": iso(t0 + i * 3 + 1), "message": {"role": "user", "content": "No, stop — why did you run pip install? Revert that"}}))
    lines.append(json.dumps({"type": "assistant", "timestamp": iso(t0 + i * 3 + 2), "message": {"role": "assistant", "model": "claude-sonnet-4-5", "content": [{"type": "tool_use", "id": f"r{i}", "name": "Bash", "input": {"command": "git restore pyproject.toml"}}]}}))
(fx / "claude/proj_alpha/post_spike.jsonl").write_text("\n".join(lines) + "\n")
EOF
$W log sync --quiet >/dev/null
$W evaluate guard-pip-uv --since "$SPIKE_TS" --min-turns 10 --json | python3 -c "
import json, sys; d = json.load(sys.stdin); print('eval3:', d['display'])
assert d['verdict'] == 'DEGRADED' and 'wsl-t3 rollback guard-pip-uv' in d['display'], d"
DROP_TS=$(( BASE_TS + 500 ))
uv run --quiet python - "$TELEMETRY_FX" "$DROP_TS" <<'EOF'
import datetime, json, sys
from pathlib import Path
fx, t0 = Path(sys.argv[1]), float(sys.argv[2]) + 10
iso = lambda t: datetime.datetime.fromtimestamp(t, tz=datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
lines = [json.dumps({"type": "user", "timestamp": iso(t0 + i), "cwd": "/tmp/proj_alpha", "message": {"role": "user", "content": f"Neutral turn {i}"}}) for i in range(12)]
(fx / "claude/proj_alpha/post_windrop.jsonl").write_text("\n".join(lines) + "\n")
EOF
$W log sync --quiet >/dev/null
$W evaluate guard-pip-uv --since "$DROP_TS" --min-turns 10 --json | python3 -c "
import json, sys; d = json.load(sys.stdin); print('eval4:', d['display'], 'win_regressed=', d['win_regressed'])
assert d['verdict'] == 'DEGRADED' and d['win_regressed'], d"
unset WSL_T3_TELEMETRY_CLAUDE_GLOB WSL_T3_TELEMETRY_CODEX_GLOB WSL_T3_TELEMETRY_EXCLUDE_GLOBS

hr "3m. CONTEXT-MODE PILOT HOOK & LOCKFILE GATE (offline: no bundle, no network, no ~/.local/share)"
uv run --quiet python - <<'PY'
import json, os, re, subprocess
from pathlib import Path
from wsl_t3 import audit
root = Path(".").resolve()
PIN = "714a05e5e48a8fc6c13c787ecfe908f9f4a0bbd8"
# lockfile: schema, pin, license
lock = json.loads((root / "harness/plugins/context-mode.lock.json").read_text())
assert lock.get("repo", "").startswith("https://github.com/"), "lock.repo"
assert lock.get("commit") == PIN and lock.get("version") == "2.2.14" and lock.get("license") == "Elastic-2.0", lock
assert re.fullmatch(r"[0-9a-f]{64}", lock.get("sha256sums_sha256", "")), "lock.sha256sums_sha256"
bh = lock.get("bundle_hashes") or {}
assert set(bh) == {"server.mjs", "hook.mjs", "cli.mjs", "run.mjs", "search.mjs"}, sorted(bh)
assert all(re.fullmatch(r"[0-9a-f]{64}", v) for v in bh.values()), "lock.bundle_hashes"
print("lockfile: schema ok, commit/version/license pinned")
# wrapper: kill switch, out-of-scope silence, ctx_upgrade deny (none of these touch the bundle)
wrapper = root / "scripts/context-mode-hook-wrapper.sh"
assert wrapper.is_file(), "missing scripts/context-mode-hook-wrapper.sh"
home = os.path.expanduser("~")
def run(tool, cwd, extra=None):
    env = {k: v for k, v in os.environ.items() if k != "CONTEXT_MODE_DISABLED"}
    env.update(extra or {}); env["CLAUDE_PROJECT_DIR"] = cwd
    payload = {"hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": {}, "cwd": cwd, "session_id": "gate-3i"}
    r = subprocess.run(["bash", str(wrapper)], input=json.dumps(payload), capture_output=True, text=True, env=env, timeout=30)
    return r.returncode, r.stdout.strip()
def denied(out):
    try:
        j = json.loads(out)
    except ValueError:
        return False
    return (j.get("hookSpecificOutput") or {}).get("permissionDecision") == "deny" or j.get("permissionDecision") == "deny"
rc, out = run("Bash", f"{home}/dev/quantify", {"CONTEXT_MODE_DISABLED": "1"}); assert rc == 0 and out == "", ("kill switch", rc, out)
rc, out = run("Bash", f"{home}/dev/ai_ap_outcomes"); assert rc == 0 and out == "", ("outside scope", rc, out)
rc, out = run("mcp__context-mode__ctx_upgrade", f"{home}/dev/quantify"); assert rc == 0 and denied(out), ("ctx_upgrade not denied", rc, out)
rc, out = run("WebFetch", f"{home}/dev/quantify"); assert rc == 0 and not denied(out), ("WebFetch denied", rc, out)
print("wrapper: kill switch silent, outside scope silent, ctx_upgrade denied, WebFetch not denied")
# coexistence: existing hook artifacts pass the audit validator; web-fallback keeps its WebFetch matcher; the
# pilot PreToolUse matcher (PLAN.md 2.3) must not capture WebFetch
for f in ["harness/hooks/telemetry-sync.json", "harness/hooks/web-fallback.json"]:
    audit._check_hook_artifact(json.loads((root / f).read_text()))
wf = json.loads((root / "harness/hooks/web-fallback.json").read_text())
assert any("WebFetch" in g["matcher"] for e in wf["hooks"].values() for g in e), "web-fallback WebFetch matcher"
assert (root / "harness/hooks/web_fallback.py").is_file(), "web_fallback.py missing"
pilot_pre = r"^(Bash|PowerShell|Read|Grep|Write|Edit|NotebookEdit|mcp__context-mode__ctx_.*)$"
assert re.fullmatch(pilot_pre, "WebFetch") is None and re.fullmatch(pilot_pre, "mcp__context-mode__ctx_upgrade"), "pilot PreToolUse matcher"
print("coexistence: hook artifacts valid, WebFetch owned by web-fallback, pilot matcher excludes it")
PY

hr "3n. PROMPT SHIM GATE (deterministic YAML + contradiction opt-out + token/latency budget + 5-host install plan)"
$W shim test "Create a prompt for triaging PRs" --offline --json | python3 -c "
import json, sys; d = json.load(sys.stdin)
print('shim create_prompt:', d['source'], d['intents'], d['active_practices'], 'tokens=%d' % d['tokens'], 'ms=%s' % d['elapsed_ms'])
assert d['matched'] and d['active_practices'] == ['delusional_amplifier', 'lauren_tan_verification', 'ponytail_default'], d
assert d['tokens'] <= 350, d"
$W shim test "Design a prompt for PRs, don't make it delusional" --offline --json | python3 -c "
import json, sys; d = json.load(sys.stdin)
print('shim opt_out:', d['active_practices'], 'suppressed=', d['suppressed_practices'])
assert d['active_practices'] == ['lauren_tan_verification', 'ponytail_default'] and d['suppressed_practices'] == ['delusional_amplifier'], d"
$W shim test "Please now check that the shim is working and the improvements are actually working as expected" --offline --json | python3 -c "
import json, sys; d = json.load(sys.stdin)
print('shim ship_claim:', d['source'], d['intents'], d['active_practices'], 'tokens=%d' % d['tokens'])
assert d['matched'] and 'ship_claim' in d['intents'] and 'ponytail_default' in d['active_practices'] and d['tokens'] <= 350, d"
H_SHIM="$SANDBOX/home_shim"; mkdir -p "$H_SHIM/.agents/skills" "$H_SHIM/.claude/skills" "$H_SHIM/.codex/skills" "$H_SHIM/.gemini/config" "$H_SHIM/.pi/agent/skills" "$H_SHIM/.hermes/skills/productivity"
HOME="$H_SHIM" $W install --dry-run > "$WSL_T3_STATE_DIR/shim_install.log"
grep -q "prompt-shim\.json.*settings\.json" "$WSL_T3_STATE_DIR/shim_install.log" || { echo "CLAUDE SHIM INSTALL PLAN FAIL"; exit 1; }
grep -q "codex/hooks\.json" "$WSL_T3_STATE_DIR/shim_install.log" || { echo "CODEX SHIM INSTALL PLAN FAIL"; exit 1; }
grep -q "gemini/config/hooks\.json" "$WSL_T3_STATE_DIR/shim_install.log" || { echo "ANTIGRAVITY SHIM INSTALL PLAN FAIL"; exit 1; }
grep -q "wsl-t3-prompt-shim\.mjs" "$WSL_T3_STATE_DIR/shim_install.log" || { echo "PI SHIM INSTALL PLAN FAIL"; exit 1; }
grep -q "hermes/config\.yaml" "$WSL_T3_STATE_DIR/shim_install.log" || { echo "HERMES SHIM INSTALL PLAN FAIL"; exit 1; }
grep -q "merge mcp .*context7.*claude\.json" "$WSL_T3_STATE_DIR/shim_install.log" || { echo "CLAUDE MCP INSTALL PLAN FAIL"; exit 1; }
grep -q "merge mcp .*context7.*config\.toml" "$WSL_T3_STATE_DIR/shim_install.log" || { echo "CODEX MCP INSTALL PLAN FAIL"; exit 1; }
grep -q "merge mcp .*context7.*mcp_config\.json" "$WSL_T3_STATE_DIR/shim_install.log" || { echo "ANTIGRAVITY MCP INSTALL PLAN FAIL"; exit 1; }
grep -q "merge mcp .*context7.*mcp\.json" "$WSL_T3_STATE_DIR/shim_install.log" || { echo "PI MCP INSTALL PLAN FAIL"; exit 1; }
grep -q "merge mcp .*context7.*config\.yaml" "$WSL_T3_STATE_DIR/shim_install.log" || { echo "HERMES MCP INSTALL PLAN FAIL"; exit 1; }
echo "prompt shim + 5-host MCP install plan OK"

hr "3o. SHIM ELEMENT COVERAGE, 5-HOST LIVE-WIRE & SHARED MEMORY MCP GATE (offline)"
$W shim verify --json | python3 -c "
import json, sys; d = json.load(sys.stdin)
print('shim verify:', d)
assert d['ok'], d"
WSL_T3_MEMORY_DB="$SANDBOX/memory.db" uv run --quiet python - <<'PY'
import json, os, subprocess, sys, uuid
from pathlib import Path
# 1. Verify enriched telemetry logging across all 5 host adapters
state_dir = Path(os.environ["WSL_T3_STATE_DIR"])
log_file = state_dir / "shim_inject.jsonl"
if log_file.exists():
    log_file.unlink()
# Session ids must be unique per run: the shim's session-dedup DB lives outside the sandbox and would
# otherwise suppress output for ids it remembers from a previous run.
run_tag = uuid.uuid4().hex[:12]
sid = {h: f"g3o-{h}-{run_tag}" for h in ("claude", "codex", "antigravity", "hermes", "pi")}
payloads = {
    "claude": {"prompt": "Create a plan for auth", "session_id": sid["claude"], "cwd": "/tmp/wsl_t3"},
    "codex": {"prompt": "Create a plan for auth", "session_id": sid["codex"], "cwd": "/tmp/wsl_t3"},
    "antigravity": {"lastUserInput": "Create a plan for auth", "invocationNum": 0, "session_id": sid["antigravity"], "cwd": "/tmp/wsl_t3"},
    "hermes": {"extra": {"user_message": "Create a plan for auth"}, "session_id": sid["hermes"], "cwd": "/tmp/wsl_t3"},
    "pi": {"prompt": "Create a plan for auth", "session_id": sid["pi"], "cwd": "/tmp/wsl_t3"},
}
for host, pl in payloads.items():
    r = subprocess.run([sys.executable, "-m", "wsl_t3.prompt_shim", "--host", host, "--offline"],
                       input=json.dumps(pl), capture_output=True, text=True, check=True)
    assert r.stdout.strip(), f"empty output for {host}"
rows = [json.loads(l) for l in log_file.read_text().splitlines() if l.strip()]
assert {r["host"] for r in rows} == set(payloads), rows
assert all("skill_hints" in r and "ponytail_level" in r and "l1_intents" in r for r in rows), rows
print("5-host shim live-wire + enriched telemetry OK")
# 2. Verify shared memory MCP stdio server roundtrip + L0/L1/L2 + secret guard
reqs = [
    {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
    {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "memory_upsert_entity", "arguments": {"name": "wsl_t3", "entity_type": "project", "summary": "Harness engine"}}},
    {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "memory_search", "arguments": {"query": "Harness"}}},
    {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "memory_upsert_entity", "arguments": {"name": "bad", "summary": "sk-proj-" + "1234567890abcdefghijklmnop"}}},
]
r = subprocess.run([sys.executable, "-m", "wsl_t3.memory_mcp"],
                   input="\n".join(json.dumps(x) for x in reqs) + "\n", capture_output=True, text=True, check=True)
resps = [json.loads(l) for l in r.stdout.splitlines() if l.strip()]
assert len(resps) == 4 and resps[3]["result"]["isError"] is True
hits = json.loads(resps[2]["result"]["content"][0]["text"])
assert len(hits) == 1 and hits[0]["level"] == "L0"
print("shared memory MCP (L0/L1/L2 + secret guard) OK")
PY

hr "3p. SKILLOPT & CLOSED-LOOP SELF-IMPROVEMENT GATE (4-pillar sleep <=4k tokens, skill lint, telemetry-opt eval, SessionStart hook)"
uv run --quiet python - <<'PY'
import json
from pathlib import Path
from wsl_t3 import audit, tokens
n = tokens.count(Path("skills/wsl-t3-sleep/SKILL.md").read_text())
print(f"skills/wsl-t3-sleep/SKILL.md: {n} tokens (limit 400)")
assert n <= 400, f"wsl-t3-sleep token gate failed: {n}"
audit._check_hook_artifact(json.loads(Path("harness/hooks/session-notice.json").read_text()))
PY
$W skillopt lint delusional-amplifier | python3 -c "import json,sys; d=json.load(sys.stdin); assert d['ok'], d; print('skillopt lint OK:', d['tokens'], 'tokens')"
$W telemetry-opt eval | python3 -c "import json,sys; d=json.load(sys.stdin); print('telemetry-opt eval:', d); assert d['secret_redaction_ok'] and d['precision'] >= 0.9 and d['recall'] >= 0.9, d; assert d['held_cases'] > 0 and d['held_precision'] >= 0.9 and d['held_recall'] >= 0.9, d"
$W sleep --prepare --no-issues --dry-run --json | python3 -c "import json,sys; d=json.load(sys.stdin); print('sleep prepare:', d['pillars'], 'total=%d' % d['total'], 'llm_tokens=%d' % d['llm_tokens']); assert d['llm_tokens']==0 and d['total']<=4000 and set(d['pillars'])=={'harness','shim','skill','telemetry'}, d"

hr "3q. SECURITY EVIDENCE GATE (offline gateway + real git blobs, no model calls)"
uv run --quiet wsl-t3 security --help >/dev/null
uv run --quiet python - <<'PY'
from pathlib import Path
from wsl_t3 import security_review, tokens
assert not security_review.lifecycle('tier0 scratch local-only calculator')['full_review_required']
assert security_review.lifecycle('Deploy production public API')['full_review_required']
assert tokens.count(Path('skills/musketeer-security-review/SKILL.md').read_text()) <= 750
print('security lifecycle + skill budget OK')
PY

hr "4. FOOTPRINT"
find . -path ./.venv -prune -o -path ./.git -prune -o -path ./.pytest_cache -prune -o -name __pycache__ -prune -o -type f -print | sort
echo "python LOC: $(cat src/wsl_t3/*.py | wc -l) src, $(cat tests/*.py | wc -l) tests"
echo "README lines: $(wc -l < README.md)"
$W doctor || true
echo; echo "ALL GATES PASSED"
