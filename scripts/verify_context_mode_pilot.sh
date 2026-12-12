#!/usr/bin/env bash
# Hard verification gate for the context-mode v2.2.14 pilot (PLAN.md section 4).
# Runs all 7 numeric checks, reports each, exits 0 only if every check passes.
# Network/uvx checks (3, 4) and the bundle checks (1, 2, 6) need the bundle at $CONTEXT_MODE_BUNDLE_DIR.
set -uo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

PIN_COMMIT=714a05e5e48a8fc6c13c787ecfe908f9f4a0bbd8
PIN_VERSION=2.2.14
BUNDLE_DIR="${CONTEXT_MODE_BUNDLE_DIR:-$HOME/.local/share/wsl_t3/plugins/context-mode/714a05e}"
BUNDLE_FILES=(server.mjs hook.mjs cli.mjs run.mjs search.mjs)
LOCK="$ROOT/harness/plugins/context-mode.lock.json"
WRAPPER="$ROOT/scripts/context-mode-hook-wrapper.sh"
MCP="$ROOT/scripts/context-mode-mcp"
HYGIENE="$ROOT/scripts/context-mode-hygiene.py"
SNIPPET="${CONTEXT_MODE_SNIPPET:-/home/micha/dev/wsl_t3/staged/2026-12-11-context-mode-pilot/hook.settings.snippet.json}"
SRC=/tmp/ctx-mode-714a05e
REBUILD=/tmp/ctx-rebuild
SCAN_JSON=/tmp/ctx-skillspector.json
QUANTIFY="$HOME/dev/quantify"
CONTROL="$HOME/dev/ai_ap_outcomes"
JEV="$HOME/dev/jev-charging-support-germany"
CANARIES=("sk-proj-CANARY1234567890abcdef" "ghp_CANARY1234567890abcdef1234567890ab" "AKIAIOSFODNN7EXAMPLE")

TMPD="$(mktemp -d)"
trap 'rm -rf "$TMPD"' EXIT

# ---- helper programs (written to a private tmp dir, never executed from the repo) ----
cat > "$TMPD/ctxrun.py" <<'PY'
# ctxrun.py WRAPPER PAYLOAD_JSON REPEAT [KEY=VAL ...]: run `bash WRAPPER` N times with payload on stdin.
# Prints JSON {rc, stdout, stderr, best_ms}. CONTEXT_MODE_DISABLED is unset unless passed explicitly.
import json, os, subprocess, sys, time
wrapper, payload, repeat = sys.argv[1], sys.argv[2], int(sys.argv[3])
env = {k: v for k, v in os.environ.items() if k != "CONTEXT_MODE_DISABLED"}
for kv in sys.argv[4:]:
    k, _, v = kv.partition("=")
    env[k] = v
data = json.loads(payload)
cwd = data.get("cwd") if os.path.isdir(data.get("cwd", "")) else None
env.setdefault("CLAUDE_PROJECT_DIR", data.get("cwd", os.getcwd()))
best, last = None, None
for _ in range(repeat):
    t = time.perf_counter()
    last = subprocess.run(["bash", wrapper], input=payload, capture_output=True, text=True, env=env, cwd=cwd, timeout=60)
    ms = (time.perf_counter() - t) * 1000
    best = ms if best is None else min(best, ms)
print(json.dumps({"rc": last.returncode, "stdout": last.stdout, "stderr": last.stderr[-500:], "best_ms": round(best, 2)}))
PY

cat > "$TMPD/judge.py" <<'PY'
# judge.py MODE [LIMIT_MS] < ctxrun-json. MODE: not-denied | deny | silent. Exit 0 = pass.
import json, sys
mode = sys.argv[1]
d = json.load(sys.stdin)
def denied(out):
    try:
        j = json.loads(out)
    except Exception:
        return False
    def walk(x):
        if isinstance(x, dict):
            return x.get("permissionDecision") == "deny" or any(walk(v) for v in x.values())
        if isinstance(x, list):
            return any(walk(v) for v in x)
        return False
    return walk(j)
if mode == "not-denied":
    ok = d["rc"] == 0 and not denied(d["stdout"])
elif mode == "deny":
    ok = d["rc"] == 0 and denied(d["stdout"])
elif mode == "silent":
    ok = d["rc"] == 0 and d["stdout"].strip() == "" and d["best_ms"] < float(sys.argv[2])
else:
    ok = False
print(json.dumps({"rc": d["rc"], "best_ms": d["best_ms"], "stdout": d["stdout"][:160], "stderr": d["stderr"][-160:]}))
sys.exit(0 if ok else 1)
PY

cat > "$TMPD/mcpprobe.py" <<'PY'
# mcpprobe.py MCP_CMD CANARY_ENV_JSON: MCP stdio initialize + tools/call ctx_execute dumping env keys.
# Prints JSON {ok, keys_leaked, canary_leaked, has_path, error}.
import json, os, re, select, subprocess, sys
cmd, canary_env = sys.argv[1], json.loads(sys.argv[2])
env = dict(os.environ, **canary_env)
p = subprocess.Popen([cmd], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
def send(msg):
    p.stdin.write(json.dumps(msg) + "\n"); p.stdin.flush()
def read_id(want, deadline=90.0):
    import time
    end = time.time() + deadline
    while time.time() < end:
        r, _, _ = select.select([p.stdout], [], [], 1.0)
        if not r:
            if p.poll() is not None:
                break
            continue
        line = p.stdout.readline()
        if not line:
            break
        try:
            m = json.loads(line)
        except ValueError:
            continue
        if m.get("id") == want:
            return m
    return None
out = {"ok": False, "keys_leaked": [], "canary_leaked": False, "has_path": False, "error": ""}
try:
    send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "verify-pilot", "version": "0"}}})
    if read_id(1) is None:
        raise RuntimeError("no initialize response")
    send({"jsonrpc": "2.0", "method": "notifications/initialized"})
    send({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "ctx_execute", "arguments": {"language": "javascript", "code": "console.log(JSON.stringify(Object.keys(process.env)))"}}})
    resp = read_id(2)
    if resp is None:
        raise RuntimeError("no tools/call response")
    text = json.dumps(resp)
    keys = []
    for item in resp.get("result", {}).get("content", []):
        t = item.get("text", "")
        m = re.search(r"\[.*\]", t, re.S)
        if m:
            try:
                keys = json.loads(m.group(0))
            except ValueError:
                pass
    secret_re = re.compile(r"(_API_KEY|_TOKEN|_SECRET|_PASSWORD|_PAT)$")
    out["keys_leaked"] = sorted(k for k in keys if k in canary_env or secret_re.search(k))
    out["canary_leaked"] = any(v in text for v in canary_env.values())
    out["has_path"] = "PATH" in keys
    out["ok"] = bool(keys) and out["has_path"]
    if not keys:
        out["error"] = "ctx_execute returned no key list: " + text[:200]
except Exception as e:
    out["error"] = str(e)
finally:
    p.kill()
print(json.dumps(out))
PY

cat > "$TMPD/lockcheck.py" <<'PY'
# lockcheck.py LOCK BUNDLE PIN: schema/commit/license/hash check of the lockfile against the bundle on disk.
import hashlib, json, re, sys
from pathlib import Path
lock_p, bundle, pin = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
lock = json.loads(lock_p.read_text())
errs = []
if lock.get("commit") != pin: errs.append(f"commit {lock.get('commit')!r} != {pin}")
if lock.get("version") != "2.2.14": errs.append(f"version {lock.get('version')!r}")
if lock.get("license") != "Elastic-2.0": errs.append(f"license {lock.get('license')!r}")
sha = lambda p: hashlib.sha256(p.read_bytes()).hexdigest()
if not re.fullmatch(r"[0-9a-f]{64}", str(lock.get("sha256sums_sha256", ""))):
    errs.append("sha256sums_sha256 missing/invalid")
elif (bundle / "SHA256SUMS").is_file() and sha(bundle / "SHA256SUMS") != lock["sha256sums_sha256"]:
    errs.append("SHA256SUMS sha256 differs from lockfile")
bh = lock.get("bundle_hashes") or {}
for f in ["server.mjs", "hook.mjs", "cli.mjs", "run.mjs", "search.mjs"]:
    if f not in bh:
        errs.append(f"bundle_hashes missing {f}")
    elif not (bundle / f).is_file():
        errs.append(f"bundle file missing: {bundle / f}")
    elif sha(bundle / f) != bh[f]:
        errs.append(f"{f} sha256 differs from lockfile")
print("\n".join(errs) if errs else "lockfile matches bundle")
sys.exit(1 if errs else 0)
PY

PASS_IDS=(); FAIL_IDS=(); FAILS_N=0
pass() { echo "  PASS: $*"; }
fail() { FAILS_N=$((FAILS_N + 1)); echo "  FAIL: $*"; }
run_check() {  # run_check ID TITLE FN
  local id="$1" title="$2" fn="$3" before="$FAILS_N"
  echo; echo "== Check $id: $title"
  "$fn"
  if [ "$FAILS_N" -eq "$before" ]; then PASS_IDS+=("$id"); else FAIL_IDS+=("$id"); fi
}

mkpayload() {  # mkpayload EVENT TOOL CWD TOOL_INPUT_JSON
  python3 -I -c 'import json,sys; ev,tool,cwd,ti=sys.argv[1:5]; print(json.dumps({"hook_event_name":ev,"tool_name":tool,"tool_input":json.loads(ti),"cwd":cwd,"session_id":"verify-pilot"}))' "$@"
}
wrap() {  # wrap PAYLOAD REPEAT [KEY=VAL...]
  python3 -I "$TMPD/ctxrun.py" "$WRAPPER" "$@"
}

# ---- Check 1 ----
check1() {
  if [ ! -f "$BUNDLE_DIR/SHA256SUMS" ]; then fail "no SHA256SUMS in $BUNDLE_DIR (set CONTEXT_MODE_BUNDLE_DIR)"; return; fi
  local out rc ok_n
  out="$(cd "$BUNDLE_DIR" && sha256sum -c SHA256SUMS 2>&1)"; rc=$?
  ok_n=$(grep -c ': OK$' <<<"$out" || true)
  if [ "$rc" -eq 0 ] && [ "$ok_n" -eq 37 ]; then pass "sha256sum -c: $ok_n/37 OK"; else fail "sha256sum -c rc=$rc, OK=$ok_n/37"; grep -v ': OK$' <<<"$out" | head -5; fi
  if out="$(python3 -I "$TMPD/lockcheck.py" "$LOCK" "$BUNDLE_DIR" "$PIN_COMMIT" 2>&1)"; then
    pass "lockfile: commit $PIN_COMMIT, v$PIN_VERSION, Elastic-2.0, bundle_hashes match"
  else
    fail "lockfile: $out"
  fi
}

# ---- Check 2 ----
check2() {
  if [ ! -d "$REBUILD" ]; then
    echo "  note: $REBUILD not found; rebuilding from $SRC"
    if [ ! -d "$SRC" ]; then fail "neither $REBUILD nor $SRC exists"; return; fi
    if ! (cd "$SRC" && npm ci --ignore-scripts >"$TMPD/npmci.log" 2>&1 && node build/build.mjs --out "$REBUILD" --sha "$PIN_COMMIT" --version "$PIN_VERSION" >"$TMPD/build.log" 2>&1); then
      fail "rebuild failed (see $TMPD/build.log)"; return
    fi
  fi
  local diffs=0 f meta_only=0
  for f in "${BUNDLE_FILES[@]}"; do
    if [ ! -f "$REBUILD/$f" ] || [ ! -f "$BUNDLE_DIR/$f" ]; then fail "$f missing in rebuild or bundle"; diffs=$((diffs + 1)); continue; fi
    if ! cmp -s "$REBUILD/$f" "$BUNDLE_DIR/$f"; then
      if [ "$f" = "server.mjs" ] && cmp -s \
          <(sed 's/var BUNDLE_SHA = true ? "[0-9a-f]\{40\}"/var BUNDLE_SHA = true ? "<SHA>"/' "$REBUILD/$f") \
          <(sed 's/var BUNDLE_SHA = true ? "[0-9a-f]\{40\}"/var BUNDLE_SHA = true ? "<SHA>"/' "$BUNDLE_DIR/$f"); then
        meta_only=1
      else
        fail "$f differs (rebuild vs bundle)"; diffs=$((diffs + 1))
      fi
    fi
  done
  if [ "$diffs" -eq 0 ] && [ "$meta_only" -eq 0 ]; then
    pass "5/5 bundle files byte-identical to rebuild (0 diffs)"
  elif [ "$diffs" -eq 0 ]; then
    pass "5/5 bundle files verified (4 byte-identical; server.mjs 0 semantic diffs, only BUNDLE_SHA metadata differs)"
  fi
}

# ---- Check 3 ----
check3() {
  if [ ! -d "$SRC/src" ]; then fail "missing $SRC/src"; return; fi
  if ! command -v uvx >/dev/null; then fail "uvx not installed"; return; fi
  local json="$TMPD/semgrep.json"
  uvx semgrep --config p/security-audit --config p/javascript --config p/typescript \
    --severity ERROR --severity WARNING --json -o "$json" --quiet "$SRC/src/" >"$TMPD/semgrep.err" 2>&1
  if [ ! -s "$json" ]; then fail "semgrep produced no JSON (see $TMPD/semgrep.err)"; return; fi
  # Guard against a silent pass: semgrep must have scanned files and reported no engine errors.
  local counts
  counts="$(python3 -I -c 'import json,sys,collections
d=json.load(open(sys.argv[1]))
hard=[e for e in d.get("errors",[]) if e.get("level")=="error"]  # PartialParsing (level warn) is benign
if hard: print("ERRORS", len(hard)); sys.exit(0)
if not d.get("paths",{}).get("scanned"): print("NOSCAN"); sys.exit(0)
c=collections.Counter(r.get("extra",{}).get("severity","?") for r in d.get("results",[]))
print(c.get("ERROR",0), c.get("WARNING",0))' "$json")"
  case "$counts" in
    ERRORS*|NOSCAN) fail "semgrep did not complete cleanly: $counts (see $TMPD/semgrep.err)"; return ;;
  esac
  set -- $counts
  if [ "$1" -eq 0 ] && [ "$2" -eq 0 ]; then pass "semgrep: 0 ERROR, 0 WARNING ($(python3 -I -c 'import json,sys; print(len(json.load(open(sys.argv[1]))["paths"]["scanned"]))' "$json") files scanned)"; else fail "semgrep: $1 ERROR, $2 WARNING"; fi
}

# ---- Check 4 ----
check4() {
  if ! command -v uvx >/dev/null; then fail "uvx not installed"; return; fi
  if [ ! -d "$BUNDLE_DIR" ]; then fail "missing bundle dir $BUNDLE_DIR"; return; fi
  uvx --from skillspector skillspector scan "$BUNDLE_DIR" --no-llm --format json --output "$SCAN_JSON" >"$TMPD/skillspector.log" 2>&1
  local rc=$?
  local verdict
  verdict="$(python3 -I -c '
import json,sys
def find(x,k):
    if isinstance(x,dict):
        if k in x: return x[k]
        for v in x.values():
            r=find(v,k)
            if r is not None: return r
    if isinstance(x,list):
        for v in x:
            r=find(v,k)
            if r is not None: return r
    return None
try: d=json.load(open(sys.argv[1]))
except Exception as e: print("ERR", e); sys.exit(0)
print(find(d,"risk_score"), find(d,"verdict"))' "$SCAN_JSON" 2>&1)"
  set -- $verdict
  local risk="${1:-}" vd="${2:-}"
  if [ "$rc" -ne 0 ]; then fail "skillspector exit $rc (see $TMPD/skillspector.log)"; return; fi
  if [ -z "$risk" ] || [ "$risk" = "None" ] || [ "$risk" = "ERR" ]; then fail "no risk_score in $SCAN_JSON"; return; fi
  if python3 -I -c 'import sys; sys.exit(0 if float(sys.argv[1]) <= 50 else 1)' "$risk" 2>/dev/null && [ "$vd" != "REJECT" ] && [ "$vd" != "None" ]; then
    pass "skillspector: exit 0, risk_score=$risk (<=50), verdict=$vd"
  else
    fail "skillspector: risk_score=$risk verdict=$vd"
  fi
}

# ---- Check 5 ----
check5() {
  [ -f "$WRAPPER" ] || { fail "missing $WRAPPER"; return; }
  # (a) WebFetch never denied by the wrapper inside quantify; web-fallback hint intact.
  local pl r
  pl=$(mkpayload PreToolUse WebFetch "$QUANTIFY" '{"url":"https://example.com"}')
  r=$(wrap "$pl" 1 CLAUDE_PROJECT_DIR="$QUANTIFY")
  if echo "$r" | python3 -I "$TMPD/judge.py" not-denied >/dev/null; then pass "5a WebFetch not denied in quantify"; else fail "5a WebFetch denied/erred: $(echo "$r" | python3 -I "$TMPD/judge.py" not-denied 2>&1)"; fi
  if [ -f "$ROOT/harness/hooks/web_fallback.py" ] && grep -q 'mcp__web__fetch' "$ROOT/harness/hooks/web_fallback.py" \
     && python3 -I -c 'import json,sys; d=json.load(open(sys.argv[1])); m=[g["matcher"] for e in d["hooks"].values() for g in e]; sys.exit(0 if any("WebFetch" in x for x in m) else 1)' "$ROOT/harness/hooks/web-fallback.json"; then
    pass "5a web_fallback hint (mcp__web__fetch) intact; web-fallback.json matches WebFetch"
  else
    fail "5a web_fallback.py hint or web-fallback.json WebFetch matcher missing"
  fi
  if [ -f "$SNIPPET" ] && python3 -I -c 'import json,re,sys; d=json.load(open(sys.argv[1])); m=d["hooks"]["PreToolUse"][0]["matcher"]; sys.exit(1 if re.fullmatch(m,"WebFetch") else 0)' "$SNIPPET"; then
    pass "5a PreToolUse matcher excludes WebFetch"
  else
    fail "5a PreToolUse matcher missing or matches WebFetch ($SNIPPET)"
  fi

  # (b) outside pilot repos: exit 0, empty stdout, < 20 ms best-of-3.
  pl=$(mkpayload PreToolUse Bash "$CONTROL" '{"command":"ls"}')
  r=$(wrap "$pl" 3 CLAUDE_PROJECT_DIR="$CONTROL")
  if echo "$r" | python3 -I "$TMPD/judge.py" silent 20 >/dev/null; then pass "5b outside pilot (ai_ap_outcomes): silent, $(echo "$r" | python3 -c 'import json,sys;print(json.load(sys.stdin)["best_ms"])') ms"; else fail "5b outside pilot: $(echo "$r" | python3 -I "$TMPD/judge.py" silent 20 2>&1)"; fi

  # (c) ctx_upgrade denied inside quantify.
  pl=$(mkpayload PreToolUse mcp__context-mode__ctx_upgrade "$QUANTIFY" '{}')
  r=$(wrap "$pl" 1 CLAUDE_PROJECT_DIR="$QUANTIFY")
  if echo "$r" | python3 -I "$TMPD/judge.py" deny >/dev/null; then pass "5c ctx_upgrade -> permissionDecision deny"; else fail "5c ctx_upgrade not denied: $(echo "$r" | python3 -I "$TMPD/judge.py" deny 2>&1)"; fi

  # (d) hook artifacts pass audit._check_hook_artifact.
  if (cd "$ROOT" && uv run --quiet python - "$ROOT/harness/hooks/telemetry-sync.json" "$SNIPPET" <<'PY'
import json, sys
from wsl_t3 import audit
for f in sys.argv[1:]:
    audit._check_hook_artifact(json.load(open(f)))
PY
  ) >"$TMPD/audit.log" 2>&1; then
    pass "5d telemetry-sync.json and staged snippet pass audit._check_hook_artifact"
  else
    fail "5d audit._check_hook_artifact: $(tail -2 "$TMPD/audit.log")"
  fi

  # (e) CONTEXT_MODE_DISABLED=1 inside quantify: exit 0, empty stdout, < 20 ms best-of-3.
  pl=$(mkpayload PreToolUse Bash "$QUANTIFY" '{"command":"ls"}')
  r=$(wrap "$pl" 3 CLAUDE_PROJECT_DIR="$QUANTIFY" CONTEXT_MODE_DISABLED=1)
  if echo "$r" | python3 -I "$TMPD/judge.py" silent 20 >/dev/null; then pass "5e CONTEXT_MODE_DISABLED=1 in quantify: silent, $(echo "$r" | python3 -c 'import json,sys;print(json.load(sys.stdin)["best_ms"])') ms"; else fail "5e kill switch: $(echo "$r" | python3 -I "$TMPD/judge.py" silent 20 2>&1)"; fi
}

# ---- Check 6 ----
check6() {
  # 6a: PostToolUse(Bash) with canaries -> hook.mjs -> hygiene -> no raw secrets in context.db*
  if [ ! -f "$BUNDLE_DIR/hook.mjs" ] || [ ! -f "$HYGIENE" ]; then fail "missing $BUNDLE_DIR/hook.mjs or $HYGIENE"; return; fi
  local data="$TMPD/ctxdata" pl
  mkdir -p "$data" && chmod 700 "$data"
  pl=$(python3 -I -c 'import json,sys; c=sys.argv[2:]; print(json.dumps({"hook_event_name":"PostToolUse","tool_name":"Bash","tool_input":{"command":"echo "+" ".join(c)},"tool_response":{"stdout":" ".join(c),"stderr":""},"cwd":sys.argv[1],"session_id":"verify-canary"}))' "$QUANTIFY" "${CANARIES[@]}")
  printf '%s' "$pl" | CONTEXT_MODE_DATA_DIR="$data" CLAUDE_PROJECT_DIR="$QUANTIFY" CONTEXT_MODE_REQUIRE_SECURITY=1 timeout 60 node "$BUNDLE_DIR/hook.mjs" --agent claude-code >/dev/null 2>"$TMPD/hook.err"
  CONTEXT_MODE_DATA_DIR="$data" python3 -I "$HYGIENE" --quiet >"$TMPD/hygiene.log" 2>&1 || { fail "hygiene exited non-zero (see $TMPD/hygiene.log)"; return; }
  local dbs hits=0 c
  dbs=$(find "$data" -name 'context.db*' | wc -l)
  if [ "$dbs" -eq 0 ]; then fail "6a no context.db* produced (positive control missing)"; return; fi
  for c in "${CANARIES[@]}"; do
    if grep -rla -F -- "$c" "$data" >/dev/null 2>&1; then hits=$((hits + 1)); echo "  leak: canary present in context.db*"; fi
  done
  [ "$hits" -eq 0 ] && pass "6a 0 canary matches in context.db* ($dbs files)" || fail "6a $hits canary(ies) found in context.db*"

  # 6b: MCP env strip.
  if [ ! -x "$MCP" ]; then fail "missing $MCP"; return; fi
  local res
  res=$(python3 -I "$TMPD/mcpprobe.py" "$MCP" '{"ANTHROPIC_API_KEY":"sk-ant-CANARY","OPENROUTER_API_KEY":"sk-or-v1-CANARY"}')
  if python3 -I -c 'import json,sys; d=json.loads(sys.argv[1]); print("ok" if d["ok"] and not d["keys_leaked"] and not d["canary_leaked"] else "bad"); sys.exit(0 if d["ok"] and not d["keys_leaked"] and not d["canary_leaked"] else 1)' "$res" >/dev/null; then
    pass "6b ctx_execute env: 0 secret keys, 0 canary values"
  else
    fail "6b env strip: $res"
  fi
}

# ---- Check 7 ----
check7() {
  if ! bash "$ROOT/scripts/verify.sh" >"$TMPD/verify.log" 2>&1; then
    fail "scripts/verify.sh failed"; tail -15 "$TMPD/verify.log"; return
  fi
  local n
  n=$(cd "$ROOT" && uv run --quiet python -c 'from wsl_t3 import tokens; print(tokens.count(open("harness/instructions/wsl_t3_self.md").read()))')
  if [ "$n" -le 150 ]; then pass "verify.sh green; wsl_t3_self.md = $n tokens (<=150)"; else fail "wsl_t3_self.md = $n tokens (>150)"; fi
}

run_check 1 "Bundle checksum & lockfile pin" check1
run_check 2 "Bundle-vs-source rebuild diff" check2
run_check 3 "Semgrep rerun (0 ERROR, 0 WARNING)" check3
run_check 4 "SkillSpector scan" check4
run_check 5 "Hook coexistence & scoping (a-e)" check5
run_check 6 "Secret canary & env strip (6a, 6b)" check6
run_check 7 "Baseline & verify.sh green" check7

echo
echo "== Summary"
echo "  passed: ${PASS_IDS[*]:-none}"
echo "  failed: ${FAIL_IDS[*]:-none}"
if [ "${#FAIL_IDS[@]}" -eq 0 ]; then echo "RESULT: PASS (7/7)"; exit 0; fi
echo "RESULT: FAIL (${#FAIL_IDS[@]} of 7 checks failed)"
exit 1
