#!/usr/bin/env python3
"""Acceptance tests for skills_gateway.py (skill-router, WP3).

Everything runs against a real gateway subprocess over real stdio framing, because
that is the wire a host will use. Budget: only test 2 talks to Jev (~$0.001); every
other test is offline or pointed at a local stub that answers the decision API
shape and costs nothing. `skillroute.py --eval` is deliberately not run here.

    python3 ~/.agents/tools/test_gateway.py ; echo exit=$?

Counts and exclusion expectations are read from this host's index and
`~/.agents/skill-exclusions.json`, never hardcoded, so the same file is valid on
Windows and on WSL2.

Exit 0 means all seven plan assertions plus the protocol contract hold.

The persistent-cache section (P1–P12) runs entirely against local stub or
unreachable endpoints and per-test temp files, so it adds no live API spend and
never touches `~/.agents/cache`. It covers the fail-open offline shape (A4), the
handler-failure payload shape (C5b), cache_stats counting only unexpired rows
(P2c), skill_suggest sharing the index fingerprint (M1) and the fingerprint being
a checked column rather than part of the L2 key (M2), plus the CLI flags
`--no-cache` / `--eval` writing nothing and `--clear-cache` emptying the file
(P11/P12). `SKILLROUTE_CACHE_TTL=0` only affects a child gateway when a test sets
it explicitly (the spawning env is scrubbed), so both the default run and the
`SKILLROUTE_CACHE_TTL=0` rollback run exercise the same deterministic coverage.
"""
from __future__ import annotations

import atexit
import json
import os
import queue
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
GATEWAY = HERE / "skills_gateway.py"
SKILLROUTE = HERE / "skillroute.py"
INDEX = Path.home() / ".agents" / "skill-index.json"
EXCLUSIONS = Path.home() / ".agents" / "skill-exclusions.json"
PYTHON = sys.executable
LIVE_TASK = "audit my web app for dead buttons"
DEAD_ENDPOINT = "http://127.0.0.1:9/decisions"
# Inherited settings that would otherwise decide a child's routing, cache file or
# cache namespace for it. The project dirs are scrubbed too: they are the scope
# fallback, so a host that exports one would leak it into every spawn.
SCRUB_ENV = ("SKILLROUTE_OFFLINE", "SKILLROUTE_MAX_USD", "SKILLROUTE_TIMEOUT_MS",
             "SKILLROUTE_DEBUG", "JEV_ENDPOINT", "JEV_MODEL",
             "SKILLROUTE_CACHE_TTL", "SKILLROUTE_CACHE_PATH", "SKILLROUTE_SCOPE",
             "CLAUDE_PROJECT_DIR", "PI_PROJECT_DIR")
# Persistent routing cache (L2). Every spawned gateway gets its own file inside this
# run's temp dir: a shared one would let A2's live row answer C5's dead-endpoint turn,
# and nothing this suite does may touch ~/.agents/cache.
CACHE_DIR = Path(tempfile.mkdtemp(prefix="skillroute-cache-test-"))
CACHE_SEQ = iter(range(1, 10_000))
atexit.register(shutil.rmtree, CACHE_DIR, ignore_errors=True)

RESULTS: list[tuple[str, bool]] = []


def check(label: str, ok: bool, detail: str = "") -> bool:
    RESULTS.append((label, bool(ok)))
    print(f"{'PASS' if ok else 'FAIL'}  {label}")
    if not ok and detail:
        for line in str(detail).splitlines()[:12]:
            print(f"      {line}")
    return bool(ok)


def expected_body(path: Path) -> str:
    """Read the file with no newline translation and drop one leading YAML block."""
    text = path.read_bytes().decode("utf-8")
    lines = text.split("\n")
    if lines and lines[0].strip() == "---":
        for i in range(1, len(lines)):
            if lines[i].strip() == "---":
                text = "\n".join(lines[i + 1:])
                break
    return text.strip()


def expected_counts() -> dict:
    """Skill counts derived from the live index, never hardcoded.

    Adding or removing a skill changes the index, so the expected numbers here
    follow it. The two asserts are sanity floors: a truncated index (or a scope
    split that does not add up) must fail loudly instead of quietly lowering
    every expectation below.
    """
    data = json.loads(INDEX.read_text(encoding="utf-8"))
    rows = data.get("skills") or []
    total = len(rows)
    user = sum(1 for row in rows if row.get("scope") == "user")
    builtin = sum(1 for row in rows if row.get("scope") == "builtin")
    assert total >= 365, f"skill index looks truncated: only {total} skills"
    assert user + builtin == total, f"scope split {user}+{builtin} != {total}"
    dupes = len((data.get("report") or {}).get("divergent_dupes") or [])
    return {"total": total, "user": user, "builtin": builtin, "dupes": dupes}


def expected_exclusions() -> list[dict]:
    """Exclusion entries recorded on this host, never a hardcoded Windows count.

    Each entry names a SKILL.md this host cannot read (for example the seven
    ACL-denied dev-factory copies on Windows). Another host legitimately has none,
    so the doctor assertions are derived from this file instead of assuming seven.
    """
    try:
        data = json.loads(EXCLUSIONS.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    entries = data.get("exclusions") if isinstance(data, dict) else None
    return [e for e in entries or [] if isinstance(e, dict) and e.get("path")]


def clean_env(extra: dict | None = None) -> dict:
    """This process's environment minus every routing/cache setting, plus `extra`."""
    env = {key: value for key, value in os.environ.items() if key not in SCRUB_ENV}
    env.update(extra or {})
    env["PYTHONDONTWRITEBYTECODE"] = "1"   # leave no .pyc behind in ~/.agents/tools
    return env


def run_cli(args: list[str], env_extra: dict, timeout: float = 120.0) -> subprocess.CompletedProcess:
    """One CLI run of skillroute.py against a scrubbed environment."""
    return subprocess.run([PYTHON, str(SKILLROUTE), *args], capture_output=True, text=True,
                          env=clean_env(env_extra), timeout=timeout)


def cache_rows(path: Path) -> list[tuple]:
    """Read the L2 table from this process. An absent, locked or non-file path has
    no rows — the same answer the router gives."""
    if not path.is_file():
        return []
    try:
        conn = sqlite3.connect(str(path), timeout=5.0)
    except sqlite3.Error:
        return []
    try:
        return conn.execute(
            "SELECT key, scope, fingerprint, stamp, expires, result FROM entries").fetchall()
    except sqlite3.Error:
        return []
    finally:
        conn.close()


def stable_answer(answer: dict) -> dict:
    """The part of a route answer that must be byte-identical on an L2 hit."""
    return {key: answer.get(key) for key in
            ("needs_skill", "skills", "source", "degraded", "status", "best_prior",
             "top_match_name", "top_match_prob", "needs_skill_prob",
             "fallback_candidates", "body", "refs")}


# ── gateway subprocess over stdio ────────────────────────────────────────────

class Gateway:
    def __init__(self, env_extra: dict | None = None, label: str = "gateway",
                 extra_args: list[str] | None = None):
        env = clean_env(env_extra)
        env.setdefault("SKILLROUTE_CACHE_PATH",
                       str(CACHE_DIR / f"{label}-{next(CACHE_SEQ)}.sqlite3"))
        self.label = label
        self.next_id = 0
        self.responses: queue.Queue = queue.Queue()
        self.stderr: list[str] = []
        self.proc = subprocess.Popen(
            [PYTHON, "-u", str(GATEWAY), *(extra_args or [])],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
        )
        threading.Thread(target=self._read_stdout, daemon=True).start()
        threading.Thread(target=self._read_stderr, daemon=True).start()

    def _read_stdout(self) -> None:
        assert self.proc.stdout is not None
        for raw in self.proc.stdout:
            text = raw.decode("utf-8", "replace").strip()
            if not text:
                continue
            try:
                self.responses.put(json.loads(text))
            except json.JSONDecodeError:
                self.responses.put({"_unparsed": text})

    def _read_stderr(self) -> None:
        assert self.proc.stderr is not None
        for raw in self.proc.stderr:
            self.stderr.append(raw.decode("utf-8", "replace").rstrip())

    def send_raw(self, text: str) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write((text + "\n").encode("utf-8"))
        self.proc.stdin.flush()

    def send(self, message: dict) -> int:
        self.send_raw(json.dumps(message))
        return int(message.get("id") or 0)

    def await_id(self, msg_id: int, timeout: float = 120.0) -> dict:
        deadline = time.time() + timeout
        while True:
            remaining = deadline - time.time()
            if remaining <= 0:
                raise AssertionError(f"{self.label}: no reply to id {msg_id}; stderr={self.stderr[-6:]}")
            try:
                message = self.responses.get(timeout=remaining)
            except queue.Empty:
                continue
            if message.get("id") == msg_id:
                return message
            raise AssertionError(f"{self.label}: unexpected message while waiting for {msg_id}: {message}")

    def rpc(self, method: str, params: dict | None = None, timeout: float = 120.0) -> dict:
        self.next_id += 1
        message = {"jsonrpc": "2.0", "id": self.next_id, "method": method}
        if params is not None:
            message["params"] = params
        self.send(message)
        return self.await_id(self.next_id, timeout)

    def tools(self, method: str, params: dict | None = None, timeout: float = 120.0) -> dict:
        reply = self.rpc(method, params, timeout)
        if "error" in reply:
            raise AssertionError(f"{self.label}: {method} -> {reply['error']}")
        return reply["result"]

    def tool(self, name: str, arguments: dict | None = None, timeout: float = 120.0) -> dict:
        result = self.tools("tools/call", {"name": name, "arguments": arguments or {}}, timeout)
        structured = result.get("structuredContent")
        if isinstance(structured, dict):
            return structured
        return json.loads(result["content"][0]["text"])

    def close(self) -> None:
        try:
            if self.proc.stdin:
                self.proc.stdin.close()
        except OSError:
            pass
        try:
            self.proc.terminate()
            self.proc.wait(timeout=10)
        except Exception:  # noqa: BLE001
            self.proc.kill()


# ── local decision-API stub: real requests, $0 ───────────────────────────────

class StubJev:
    """Answers stage 1 (choice) and stage 2 (noul) so the cache test bills real
    requests without touching OpenRouter. Stage-1 probabilities come from `targets`."""

    def __init__(self, targets: list[tuple[str, float]]):
        self.targets = targets
        self.hits = 0
        self._lock = threading.Lock()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):  # noqa: ARG002 - silence the stub's access log
                return

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
                with outer._lock:
                    outer.hits += 1
                answers = {key: outer.answer(key, question)
                           for key, question in (body.get("questions") or {}).items()}
                payload = json.dumps({"answers": answers}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}/decisions"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def answer(self, key: str, question: dict) -> dict:
        if question.get("type") == "choice":
            options = list((question.get("criteria") or {}).keys())
            probs = {option: 0.01 for option in options}
            for name, prob in self.targets:
                for option, text in (question.get("criteria") or {}).items():
                    if str(text).startswith(f"{name}:"):
                        probs[option] = prob
            best = max(probs, key=lambda option: probs[option])
            return {"type": "choice", "choice": best, "probabilities": probs}
        if key == "needs_skill":
            return {"type": "noul", "noul": 0.9}
        for name, prob in self.targets:
            if name in str((question.get("criteria") or {}).get("true", "")):
                return {"type": "noul", "noul": prob}
        return {"type": "noul", "noul": 0.05}

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


# ── the acceptance run ───────────────────────────────────────────────────────

def main() -> int:
    started = time.time()
    index_stat = INDEX.stat()
    counts = expected_counts()
    gateways: list[Gateway] = []
    stub: StubJev | None = None
    auxiliary_stubs: list[StubJev] = []
    live_spend = {"requests": 0, "cost_usd": 0.0}
    live_notes: list[str] = []

    def spawn(env_extra: dict | None = None, label: str = "gateway",
              extra_args: list[str] | None = None) -> Gateway:
        gateway = Gateway(env_extra, label, extra_args)
        gateways.append(gateway)
        return gateway

    try:
        # ── handshake + assertion 1: exactly six tools ──────────────────────
        gw = spawn(label="offline")
        init = gw.tools("initialize", {"protocolVersion": "2025-06-18",
                                       "capabilities": {}, "clientInfo": {"name": "test_gateway"}})
        check("initialize: server identifies itself",
              init.get("serverInfo", {}).get("name") == "skills-gateway", json.dumps(init)[:400])

        listed = gw.tools("tools/list")["tools"]
        names = [tool["name"] for tool in listed]
        wanted = {"skill_route", "skill_load", "skill_search", "skill_suggest",
                  "skill_catalog", "skill_doctor"}
        check("A1  tools/list returns exactly 6 tools",
              len(listed) == 6 and set(names) == wanted, f"got {names}")
        check("A1b every tool carries an object inputSchema with a name",
              all(t.get("inputSchema", {}).get("type") == "object" and t.get("description")
                  for t in listed), json.dumps(listed)[:600])

        # ── assertion 2: live routing puts audit-my-app in the top 3 ────────
        live = spawn(label="live")
        route = {}
        for attempt in (1, 2):
            route = live.tool("skill_route", {"task": LIVE_TASK, "top_k": 3}, timeout=180)
            live_spend["requests"] += int(route.get("requests") or 0)
            live_spend["cost_usd"] += float(route.get("cost_usd") or 0.0)
            live_notes.append(f"attempt {attempt}: source={route.get('source')} "
                              f"requests={route.get('requests')} "
                              f"cost=${float(route.get('cost_usd') or 0):.6f} "
                              f"names={[s['name'] for s in route.get('skills') or []]}")
            if route.get("source") == "jev" and route.get("skills"):
                break
        top3 = [s["name"] for s in route.get("skills") or []][:3]
        check(f"A2  live skill_route puts audit-my-app in the top 3 for {LIVE_TASK!r}",
              "audit-my-app" in top3,
              " | ".join(live_notes) + f" | error={route.get('error')}")
        check("A2b live route reports source/needs_skill/latency/cost and is not degraded",
              route.get("source") == "jev" and route.get("needs_skill") is True
              and isinstance(route.get("latency_ms"), int)
              and route.get("degraded") is False,
              json.dumps(route)[:600])

        # ── assertion 3: load returns the file minus frontmatter, exactly ───
        skill_path = Path.home() / ".agents" / "skills" / "context-checkpoint" / "SKILL.md"
        loaded = gw.tool("skill_load", {"name": "context-checkpoint"})
        want_body = expected_body(skill_path)
        check("A3  skill_load body is byte-identical to the file minus frontmatter",
              loaded.get("body") == want_body and loaded.get("path") == str(skill_path)
              and len(want_body) > 1000,
              f"got {len(loaded.get('body') or '')} chars, want {len(want_body)}; "
              f"path={loaded.get('path')}")
        check("A3b skill_load refs are paths only (empty unless include_refs)",
              loaded.get("refs") == [], json.dumps(loaded)[:300])

        with_refs = gw.tool("skill_load", {"name": "2d-pixel-perfect", "include_refs": True})
        refs = with_refs.get("refs") or []
        check("A3c include_refs lists existing absolute paths and no body leaks into them",
              with_refs.get("body") == expected_body(
                  Path.home() / ".agents" / "skills" / "2d-pixel-perfect" / "SKILL.md")
              and len(refs) >= 2
              and all(Path(r).is_absolute() and Path(r).is_file() for r in refs)
              and all(Path(r).name != "SKILL.md" for r in refs),
              json.dumps(refs)[:600])

        # ── assertion 4: offline fails open, zero requests, no crash ─────────
        offline = spawn({"SKILLROUTE_OFFLINE": "1"}, label="offline-2")
        off = offline.tool("skill_route", {"task": "fix blurry pixel art in my Unity game"})
        check("A4  SKILLROUTE_OFFLINE=1 -> fail-open shape: local-bm25, degraded, no load",
              off.get("source") == "local-bm25" and off.get("requests") == 0
              and off.get("cost_usd") == 0.0 and not off.get("error")
              and off.get("degraded") is True and off.get("needs_skill") is False
              and off.get("skills") == []
              and isinstance(off.get("fallback_candidates"), list)
              and bool(off.get("fallback_candidates")),
              json.dumps(off)[:600])

        # ── assertion 5: the cache bills one turn across two identical calls ─
        stub = StubJev([("audit-my-app", 0.90), ("impeccable", 0.70), ("ui-ux-pro-max", 0.55)])
        cached = spawn({"JEV_ENDPOINT": stub.url}, label="stub")
        first = cached.tool("skill_route", {"task": "wire the gateway cache", "top_k": 3})
        second = cached.tool("skill_route", {"task": "wire the gateway cache", "top_k": 3})
        total = int(first.get("requests") or 0) + int(second.get("requests") or 0)
        check("A5  same task twice with the cache on bills one turn's worth of requests",
              int(first.get("requests") or 0) > 0 and second.get("requests") == 0
              and second.get("cached") is True and total == int(first.get("requests") or 0)
              and int(first.get("requests") or 0) == stub.hits,
              f"first={first.get('requests')} second={second.get('requests')} total={total} "
              f"stub_hits={stub.hits}")
        check("A5b the cached answer is the same answer (2 helpful skills, ordered, not degraded)",
              [s["name"] for s in first.get("skills") or []] ==
              [s["name"] for s in second.get("skills") or []]
              and [s["name"] for s in first.get("skills") or []] == ["audit-my-app", "impeccable"]
              and first.get("degraded") is False,
              json.dumps(first)[:500])
        # Multi-select: 0.55 clears the 0.50 floor but is < 0.70 * 0.90, so it is dropped
        # by default and only returned when the relative floor is lifted.
        wide = cached.tool("skill_route", {"task": "wire the gateway cache", "top_k": 3, "rel_floor": 0})
        check("A5d rel_floor=0 restores every skill above 0.50 (3 skills)",
              [s["name"] for s in wide.get("skills") or []] ==
              ["audit-my-app", "impeccable", "ui-ux-pro-max"],
              json.dumps(wide)[:400])
        multi = cached.tool("skill_route", {"task": "wire the gateway cache", "top_k": 3, "load": True})
        bodies = multi.get("bodies") or []
        check("A5e load=true returns a body for every selected skill; body/refs stay the top skill's",
              [b.get("name") for b in bodies] == [s["name"] for s in multi.get("skills") or []]
              and len(bodies) == 2 and all(b.get("body") for b in bodies)
              and multi.get("body") == bodies[0]["body"] and multi.get("refs") == bodies[0]["refs"],
              json.dumps({"n": len(bodies), "names": [b.get("name") for b in bodies]}))
        one = cached.tool("skill_route", {"task": "wire the gateway cache", "top_k": 1})
        check("A5c top_k=1 returns one skill: the same top-ranked one",
              [s["name"] for s in one.get("skills") or []][:1] ==
              [s["name"] for s in first.get("skills") or []][:1],
              json.dumps(one)[:400])

        no_load = cached.tool("skill_route", {"task": "wire the gateway cache", "top_k": 3})
        check("A5f load=false returns neither body, refs nor bodies",
              no_load.get("skills") and not any(k in no_load for k in ("body", "refs", "bodies")),
              json.dumps(sorted(no_load))[:300])
        for bad_value in (1.5, -0.1, "high"):
            bad_floor = cached.rpc("tools/call", {"name": "skill_route",
                                                  "arguments": {"task": "x", "rel_floor": bad_value}})
            check(f"A5g rel_floor={bad_value!r} is rejected as invalid params (-32602)",
                  (bad_floor.get("error") or {}).get("code") == -32602
                  and "rel_floor" in str((bad_floor.get("error") or {}).get("message")),
                  json.dumps(bad_floor)[:300])

        # ── assertion 6: catalog counts the whole index, limits the rows ────
        catalog = gw.tool("skill_catalog", {"limit": 5})
        check(f"A6  skill_catalog limit=5 -> 5 rows and count={counts['total']}",
              len(catalog.get("skills") or []) == 5
              and catalog.get("count") == counts["total"],
              json.dumps(catalog)[:500])
        check("A6b catalog rows carry name, origin and a <=160 char description",
              all(len(str(r.get("description") or "")) <= 160 and r.get("name") and r.get("origin")
                  for r in catalog.get("skills") or []),
              json.dumps(catalog.get("skills"))[:500])
        users = gw.tool("skill_catalog", {"scope": "user", "limit": 1})
        builtins = gw.tool("skill_catalog", {"scope": "builtin", "limit": 1})
        check(f"A6c scope narrows the count (user {counts['user']}, "
              f"builtin {counts['builtin']}, sum {counts['total']})",
              users.get("count") == counts["user"]
              and builtins.get("count") == counts["builtin"]
              and users.get("count", 0) + builtins.get("count", 0) == counts["total"],
              f"user={users.get('count')} builtin={builtins.get('count')}")

        # ── assertion 7: doctor reports this host's permanent exclusions ────
        wanted_exclusions = expected_exclusions()
        doctor = gw.tool("skill_doctor")
        known = doctor.get("known_excluded") or []
        unreadable = doctor.get("unreadable") or []
        known_paths = {str(k.get("path")) for k in known}
        check(f"A7  skill_doctor lists the {len(wanted_exclusions)} known exclusions",
              len(known) == len(wanted_exclusions)
              and len(unreadable) == len(wanted_exclusions)
              and all(e["path"] in known_paths for e in wanted_exclusions),
              json.dumps({"count": doctor.get("count"),
                          "unreadable": unreadable,
                          "known": sorted(known_paths)})[:900])
        check("A7b every listed exclusion still resolves from a readable origin (A3)",
              (doctor.get("known_excluded_resolvable") is True
               and all(k.get("resolvable") and Path(k["resolves_to"]).is_file() for k in known))
              if wanted_exclusions else
              (known == [] and doctor.get("known_excluded_resolvable") is False),
              json.dumps([(k.get("name"), k.get("resolves_to")) for k in known])[:900])
        check("A7c doctor reports index age, count, dupes and problem counts",
              doctor.get("count") == counts["total"]
              and doctor.get("index_age") not in (None, "", "unknown")
              and (doctor.get("dupes") or {}).get("count") == counts["dupes"]
              and (doctor.get("problems") or {}).get("fatal") == 0
              and (doctor.get("problems") or {}).get("known_excluded") == len(wanted_exclusions),
              json.dumps({k: doctor.get(k) for k in ("index_age", "count", "dupes", "problems")})[:700])

        # ── protocol contract ───────────────────────────────────────────────
        unknown = gw.rpc("tools/call", {"name": "skill_nope", "arguments": {}})
        check("C1  unknown tool -> JSON-RPC error -32601",
              (unknown.get("error") or {}).get("code") == -32601, json.dumps(unknown)[:300])

        bad = gw.rpc("tools/call", {"name": "skill_route", "arguments": {"task": "x", "top_k": "many"}})
        message = str((bad.get("error") or {}).get("message") or "")
        check("C2  malformed arg -> -32602 naming the bad field",
              (bad.get("error") or {}).get("code") == -32602 and "top_k" in message,
              json.dumps(bad)[:300])

        missing = gw.rpc("tools/call", {"name": "skill_load", "arguments": {}})
        missing_message = str((missing.get("error") or {}).get("message") or "")
        check("C2b missing required arg -> -32602 naming it",
              (missing.get("error") or {}).get("code") == -32602 and "'name'" in missing_message,
              json.dumps(missing)[:300])

        no_method = gw.rpc("resources/list", {})
        check("C3  unknown method -> -32601",
              (no_method.get("error") or {}).get("code") == -32601, json.dumps(no_method)[:300])

        gw.send_raw("{this is not json")
        raw = gw.responses.get(timeout=30)
        check("C4  unparseable line -> -32700 and the server keeps serving",
              (raw.get("error") or {}).get("code") == -32700
              and gw.tool("skill_doctor").get("count") == counts["total"],
              json.dumps(raw)[:300])

        # ── dead endpoint: error, no fabricated load ────────────────────────
        dead = spawn({"JEV_ENDPOINT": DEAD_ENDPOINT, "SKILLROUTE_TIMEOUT_MS": "1500"}, label="dead")
        unreachable = dead.tool("skill_route", {"task": LIVE_TASK})
        check("C5  dead JEV_ENDPOINT -> source local-bm25 + error, no fabricated load",
              unreachable.get("source") == "local-bm25" and bool(unreachable.get("error"))
              and unreachable.get("needs_skill") is False and unreachable.get("skills") == []
              and unreachable.get("degraded") is True,
              json.dumps(unreachable)[:700])

        absent_index = CACHE_DIR / "absent-index.json"
        broken_index = spawn(label="missing-index", extra_args=["--index", str(absent_index)])
        handler_failure = broken_index.tool("skill_route", {"task": "anything at all"})
        check("C5b a handler failure keeps the route shape additive (cache=bypass, cached=false)",
              handler_failure.get("source") == "local-bm25"
              and bool(handler_failure.get("error"))
              and handler_failure.get("needs_skill") is False
              and handler_failure.get("skills") == []
              and handler_failure.get("degraded") is True
              and handler_failure.get("status") == "fail_open"
              and handler_failure.get("cached") is False
              and handler_failure.get("cache") == "bypass",
              json.dumps(handler_failure)[:700])

        # ── search and suggest stay local ───────────────────────────────────
        search = gw.tool("skill_search", {"query": LIVE_TASK, "limit": 3})
        check("C6  skill_search is BM25: 0 requests, name/prob/path only",
              search.get("requests") == 0 and len(search.get("skills") or []) == 3
              and all(set(row) == {"name", "prob", "path"} for row in search["skills"]),
              json.dumps(search)[:500])

        suggest = offline.tool("skill_suggest", {"task": LIVE_TASK})
        check("C7  skill_suggest returns {suggestion, prob} and loads nothing",
              set(suggest) >= {"suggestion", "prob"} and "body" not in suggest
              and (suggest.get("suggestion") is None or isinstance(suggest.get("suggestion"), str))
              and 0.0 <= float(suggest.get("prob") or 0.0) <= 1.0,
              json.dumps(suggest)[:400])

        # ── A13: the gateway's own ceiling, only when the caller left it unset ─
        probe = ("import os, skills_gateway, sys; "
                 "sys.stdout.write(os.environ.get('SKILLROUTE_MAX_USD', ''))")
        base_env = {k: v for k, v in os.environ.items() if k != "SKILLROUTE_MAX_USD"}
        base_env["PYTHONDONTWRITEBYTECODE"] = "1"
        default_env = subprocess.run([PYTHON, "-c", probe], cwd=str(HERE), env=base_env,
                                     capture_output=True, text=True, timeout=120)
        preset_env = subprocess.run([PYTHON, "-c", probe], cwd=str(HERE),
                                    env={**base_env, "SKILLROUTE_MAX_USD": "0.07"},
                                    capture_output=True, text=True, timeout=120)
        check("C8  gateway sets SKILLROUTE_MAX_USD=0.50 only when unset (A13)",
              default_env.stdout.strip() == "0.50" and preset_env.stdout.strip() == "0.07",
              f"default={default_env.stdout!r} preset={preset_env.stdout!r} "
              f"stderr={default_env.stderr[-300:]!r}")

        # ── read-only: the index is never rewritten by the gateway ──────────
        after = INDEX.stat()
        check("C9  the gateway never rewrote the index (mtime/size unchanged)",
              (after.st_mtime_ns, after.st_size) == (index_stat.st_mtime_ns, index_stat.st_size),
              f"before={(index_stat.st_mtime_ns, index_stat.st_size)} "
              f"after={(after.st_mtime_ns, after.st_size)}")

        # ══ assertion 8: the persistent routing cache (L2) ══════════════════
        # Every case below has its own temp cache file and unique task text, so the
        # checks cannot interfere with each other or with ~/.agents/cache.
        def l2(name: str) -> Path:
            return CACHE_DIR / f"l2-{name}.sqlite3"

        cross_cache = l2("cross-process")
        cross_env = {"JEV_ENDPOINT": stub.url, "SKILLROUTE_CACHE_TTL": "7200",
                     "SKILLROUTE_CACHE_PATH": str(cross_cache), "SKILLROUTE_SCOPE": "cross"}
        producer = spawn(cross_env, label="l2-writer")
        produced = producer.tool("skill_route", {"task": "wire the gateway cache", "load": True})
        produced_hits = stub.hits
        consumer = spawn(cross_env, label="l2-reader")
        consumed = consumer.tool("skill_route", {"task": "wire the gateway cache", "load": True})
        check("P1  L2 hit across processes -> cached, cache='hit', 0 requests, $0",
              produced.get("cache") == "miss" and produced.get("requests", 0) > 0
              and consumed.get("cached") is True and consumed.get("cache") == "hit"
              and consumed.get("requests") == 0 and consumed.get("cost_usd") == 0.0
              and stub.hits == produced_hits,
              f"first={produced.get('cache')}/{produced.get('requests')} "
              f"second={consumed.get('cache')}/{consumed.get('requests')}/"
              f"{consumed.get('cost_usd')} stub_hits={produced_hits}->{stub.hits}")
        check("P1b an L2 hit is the same answer, and load=true still returns body/refs",
              stable_answer(consumed) == stable_answer(produced)
              and bool(consumed.get("body")) and isinstance(consumed.get("refs"), list),
              json.dumps({"identical": stable_answer(consumed) == stable_answer(produced),
                          "body": len(consumed.get("body") or ""),
                          "refs": consumed.get("refs")})[:600])

        ttl_cache = l2("ttl")
        ttl_env = {"JEV_ENDPOINT": stub.url, "SKILLROUTE_CACHE_TTL": "1",
                   "SKILLROUTE_CACHE_PATH": str(ttl_cache), "SKILLROUTE_SCOPE": "ttl"}
        warmer = spawn(ttl_env, label="l2-ttl-warm")
        warmed = warmer.tool("skill_route", {"task": "ttl probe about pixel art"})
        rows_now = cache_rows(ttl_cache)
        expiry = max((float(row[4]) for row in rows_now), default=time.time())
        time.sleep(max(0.0, expiry - time.time()) + 0.25)
        # An expired row written outside the router must be swept by the next write.
        conn = sqlite3.connect(str(ttl_cache), timeout=5.0)
        with conn:
            conn.execute("INSERT OR REPLACE INTO entries"
                         " (key, scope, fingerprint, stamp, expires, result)"
                         " VALUES ('stale-sentinel', 'ttl', '', ?, ?, '{}')",
                         (time.time() - 100, time.time() - 50))
        conn.close()
        # Doctor runs before the next write sweeps the sentinel, so both rows are on
        # disk and both are expired: only unexpired rows may be reported (P2c).
        expired_stats = spawn(ttl_env, label="l2-ttl-stats")
        expired_doctor = expired_stats.tool("skill_doctor")
        physical_rows = len(cache_rows(ttl_cache))
        expired = spawn(ttl_env, label="l2-ttl-expired")
        after_expiry = expired.tool("skill_route", {"task": "ttl probe about pixel art"})
        check("P2  TTL expiry: an expired L2 row misses in a new process",
              warmed.get("cache") == "miss" and after_expiry.get("cache") == "miss"
              and after_expiry.get("requests", 0) > 0 and len(rows_now) == 1,
              f"warm={warmed.get('cache')} expired={after_expiry.get('cache')}/"
              f"{after_expiry.get('requests')} rows={len(rows_now)}")
        check("P2c skill_doctor counts only unexpired rows",
              physical_rows == 2 and int(expired_doctor.get("cache_rows") or 0) == 0,
              f"physical={physical_rows} reported={expired_doctor.get('cache_rows')}")
        check("P2b expired rows are swept on the next cache write",
              all(row[0] != "stale-sentinel" for row in cache_rows(ttl_cache)),
              str([row[0] for row in cache_rows(ttl_cache)])[:400])

        scope_cache = l2("scope")
        scope_base = {"JEV_ENDPOINT": stub.url, "SKILLROUTE_CACHE_TTL": "7200",
                      "SKILLROUTE_CACHE_PATH": str(scope_cache)}
        scope_a = spawn({**scope_base, "SKILLROUTE_SCOPE": "project-a"}, label="l2-scope-a")
        scope_b = spawn({**scope_base, "SKILLROUTE_SCOPE": "project-b"}, label="l2-scope-b")
        a_row = scope_a.tool("skill_route", {"task": "scope probe for the cache"})
        b_row = scope_b.tool("skill_route", {"task": "scope probe for the cache"})
        a_again = scope_b.tool("skill_route", {"task": "scope probe for the cache",
                                              "scope": "project-a"})
        check("P3  different SKILLROUTE_SCOPE values do not cross-hit",
              a_row.get("cache") == "miss" and b_row.get("cache") == "miss"
              and b_row.get("requests", 0) > 0,
              f"a={a_row.get('cache')} b={b_row.get('cache')}/{b_row.get('requests')}")
        check("P3b an explicit scope argument shares the env scope's namespace",
              a_again.get("cache") == "hit" and a_again.get("requests") == 0,
              json.dumps(a_again)[:400])

        index_copy = CACHE_DIR / "l2-index.json"
        shutil.copy2(INDEX, index_copy)
        idx_cache = l2("index")
        idx_env = {"JEV_ENDPOINT": stub.url, "SKILLROUTE_CACHE_TTL": "7200",
                   "SKILLROUTE_CACHE_PATH": str(idx_cache), "SKILLROUTE_SCOPE": "index"}
        idx_warm = spawn(idx_env, label="l2-index-warm",
                         extra_args=["--index", str(index_copy)])
        idx_1 = idx_warm.tool("skill_route", {"task": "index probe for the cache"})
        idx_2 = idx_warm.tool("skill_route", {"task": "index probe for the cache"})
        stamp = index_copy.stat()
        os.utime(index_copy, ns=(stamp.st_atime_ns, stamp.st_mtime_ns + 5_000_000_000))
        idx_new = spawn(idx_env, label="l2-index-new",
                        extra_args=["--index", str(index_copy)])
        idx_3 = idx_new.tool("skill_route", {"task": "index probe for the cache"})
        check("P4  an index fingerprint change invalidates L2 across processes",
              idx_1.get("cache") == "miss" and idx_2.get("cache") == "hit"
              and idx_3.get("cache") == "miss" and idx_3.get("requests", 0) > 0,
              f"first={idx_1.get('cache')} repeat={idx_2.get('cache')} "
              f"after-touch={idx_3.get('cache')}/{idx_3.get('requests')}")
        stamp = index_copy.stat()
        os.utime(index_copy, ns=(stamp.st_atime_ns, stamp.st_mtime_ns + 5_000_000_000))
        idx_4 = idx_warm.tool("skill_route", {"task": "index probe for the cache"})
        check("P4b an index fingerprint change also invalidates L1 in the same process",
              idx_4.get("cache") == "miss" and idx_4.get("requests", 0) > 0,
              json.dumps(idx_4)[:400])

        # ── skill_suggest shares the index fingerprint, and the fingerprint is a
        # checked column rather than part of the L2 key ────────────────────────
        sug_index = CACHE_DIR / "suggest-index.json"
        shutil.copy2(INDEX, sug_index)
        sug_cache = l2("suggest")
        sug_env = {"JEV_ENDPOINT": stub.url, "SKILLROUTE_CACHE_TTL": "7200",
                   "SKILLROUTE_CACHE_PATH": str(sug_cache), "SKILLROUTE_SCOPE": "suggest"}
        sug_first_gw = spawn(sug_env, label="suggest-warm",
                             extra_args=["--index", str(sug_index)])
        sug_first = sug_first_gw.tool("skill_suggest", {"task": "wire the gateway cache"})
        sug_first_rows = cache_rows(sug_cache)
        hits_after_parent = stub.hits
        sug_reader_gw = spawn(sug_env, label="suggest-reader",
                              extra_args=["--index", str(sug_index)])
        sug_second = sug_reader_gw.tool("skill_suggest", {"task": "wire the gateway cache"})
        hits_after_hit = stub.hits
        sug_stamp = sug_index.stat()
        os.utime(sug_index, ns=(sug_stamp.st_atime_ns, sug_stamp.st_mtime_ns + 5_000_000_000))
        sug_rebuilt_gw = spawn(sug_env, label="suggest-rebuilt",
                               extra_args=["--index", str(sug_index)])
        sug_third = sug_rebuilt_gw.tool("skill_suggest", {"task": "wire the gateway cache"})
        sug_third_rows = cache_rows(sug_cache)
        check("M1  skill_suggest L2 rows carry the index fingerprint and miss after a rebuild",
              bool(sug_first.get("suggestion")) and len(sug_first_rows) == 1
              and bool(sug_first_rows[0][2])
              and hits_after_hit == hits_after_parent        # fresh process hit: no request
              and stub.hits > hits_after_hit                 # rebuilt index: miss
              and sug_second.get("prob") == sug_first.get("prob"),
              f"rows={len(sug_first_rows)} fp={bool(sug_first_rows and sug_first_rows[0][2])} "
              f"hits={hits_after_parent}->{hits_after_hit}->{stub.hits} "
              f"probs={sug_first.get('prob')}/{sug_second.get('prob')}")
        check("M2  a rebuilt suggest row replaces the stale one in place (key stays, row count does not grow)",
              len(sug_third_rows) == 1
              and sug_third_rows[0][0] == sug_first_rows[0][0]
              and sug_third_rows[0][2] != sug_first_rows[0][2],
              f"before={len(sug_first_rows)} after={len(sug_third_rows)} "
              f"keys={[r[0][:12] for r in sug_first_rows + sug_third_rows]} "
              f"fps={[r[2][:12] for r in sug_first_rows + sug_third_rows]}")

        fail_cache = l2("fail-open")
        dead_gw = spawn({"JEV_ENDPOINT": DEAD_ENDPOINT, "SKILLROUTE_TIMEOUT_MS": "1200",
                         "SKILLROUTE_CACHE_TTL": "7200",
                         "SKILLROUTE_CACHE_PATH": str(fail_cache)}, label="l2-dead")
        failed = dead_gw.tool("skill_route", {"task": "dead endpoint cache probe"})
        fail_rows = cache_rows(fail_cache)
        recovered = spawn({"JEV_ENDPOINT": stub.url, "SKILLROUTE_CACHE_TTL": "7200",
                           "SKILLROUTE_CACHE_PATH": str(fail_cache)}, label="l2-recovered")
        back = recovered.tool("skill_route", {"task": "dead endpoint cache probe"})
        check("P5  a fail-open answer is never stored in L2",
              failed.get("degraded") is True and bool(failed.get("error"))
              and fail_rows == []
              and back.get("cache") == "miss" and back.get("requests", 0) > 0,
              f"degraded={failed.get('degraded')} rows={len(fail_rows)} "
              f"recovered={back.get('cache')}/{back.get('requests')}")
        ceiling_cache = l2("degraded-ceiling")
        ceiling_gw = spawn({"JEV_ENDPOINT": stub.url, "SKILLROUTE_CACHE_TTL": "7200",
                            "SKILLROUTE_MAX_USD": "0",
                            "SKILLROUTE_CACHE_PATH": str(ceiling_cache)}, label="l2-ceiling")
        ceiling = ceiling_gw.tool("skill_route", {"task": "cost ceiling cache probe"})
        check("P5b a degraded (cost-ceiling) answer is never stored in L2",
              ceiling.get("degraded") is True and ceiling.get("requests") == 0
              and cache_rows(ceiling_cache) == [], json.dumps(ceiling)[:400])

        offline_cache = l2("offline")
        offline_gw = spawn({"SKILLROUTE_OFFLINE": "1", "SKILLROUTE_CACHE_TTL": "7200",
                            "SKILLROUTE_CACHE_PATH": str(offline_cache)}, label="l2-offline")
        bm25_task = "fix blurry pixel art in my Unity game"
        bm25_first = offline_gw.tool("skill_route", {"task": bm25_task})
        bm25_again = offline_gw.tool("skill_route", {"task": bm25_task})
        offline_rows = cache_rows(offline_cache)
        after_offline_gw = spawn({"JEV_ENDPOINT": stub.url, "SKILLROUTE_CACHE_TTL": "7200",
                                  "SKILLROUTE_CACHE_PATH": str(offline_cache)},
                                 label="l2-after-offline")
        after_offline = after_offline_gw.tool("skill_route", {"task": bm25_task})
        check("P6  a local-bm25 answer stays in L1 only, never promoted to L2",
              bm25_first.get("source") == "local-bm25"
              and bm25_again.get("cached") is True
              and offline_rows == []
              and after_offline.get("source") == "jev"
              and after_offline.get("cache") == "miss"
              and after_offline.get("requests", 0) > 0,
              f"first={bm25_first.get('source')} rows={len(offline_rows)} "
              f"online={after_offline.get('source')}/{after_offline.get('cache')}")

        negative_cache = l2("stage1-negative")
        negative_stub = StubJev([("audit-my-app", 0.10)])
        auxiliary_stubs.append(negative_stub)
        negative_env = {"JEV_ENDPOINT": negative_stub.url, "SKILLROUTE_CACHE_TTL": "7200",
                        "SKILLROUTE_CACHE_PATH": str(negative_cache)}
        negative_first = spawn(negative_env, label="l2-negative-a")
        neg_1 = negative_first.tool("skill_route", {"task": "count the stars in this picture"})
        negative_second = spawn(negative_env, label="l2-negative-b")
        neg_2 = negative_second.tool("skill_route", {"task": "count the stars in this picture"})
        check("P7  a stage-1 negative verdict (below the prior floor) is cached in L2",
              neg_1.get("needs_skill") is False and neg_1.get("cache") == "miss"
              and neg_1.get("reason") == "no skill beat the prior floor"
              and neg_2.get("cached") is True and neg_2.get("cache") == "hit"
              and neg_2.get("requests") == 0 and neg_2.get("needs_skill") is False,
              f"first={neg_1.get('cache')}/{neg_1.get('reason')} "
              f"second={neg_2.get('cache')}/{neg_2.get('requests')}")

        unusable = CACHE_DIR / "l2-unusable.sqlite3"
        unusable.mkdir()
        broken_gw = spawn({"JEV_ENDPOINT": stub.url, "SKILLROUTE_CACHE_TTL": "7200",
                           "SKILLROUTE_CACHE_PATH": str(unusable)}, label="l2-unusable")
        broken_1 = broken_gw.tool("skill_route", {"task": "unusable cache probe"})
        broken_2 = broken_gw.tool("skill_route", {"task": "unusable cache probe"})
        broken_doc = broken_gw.tool("skill_doctor")
        check("P8  an unusable SKILLROUTE_CACHE_PATH is a miss: routing works, doctor shows 0 rows",
              broken_1.get("source") == "jev" and not broken_1.get("error")
              and broken_1.get("cache") == "miss"
              and broken_2.get("cached") is True and broken_2.get("cache") == "hit"
              and broken_doc.get("cache_rows") == 0
              and broken_doc.get("cache_path") == str(unusable)
              and "error" not in broken_doc,
              json.dumps({"route": broken_1.get("cache"),
                          "repeat": broken_2.get("cache"),
                          "doctor": {k: broken_doc.get(k) for k in
                                     ("cache_path", "cache_rows", "cache_ttl")}})[:700])

        race_cache = l2("concurrent")
        race_env = {"JEV_ENDPOINT": stub.url, "SKILLROUTE_CACHE_TTL": "7200",
                    "SKILLROUTE_CACHE_PATH": str(race_cache), "SKILLROUTE_SCOPE": "race"}
        race_warm = spawn(race_env, label="l2-race-warm")
        race_warm.tool("skill_route", {"task": "concurrent cache warmup"})

        def race(index: int) -> dict:
            writer = spawn(race_env, label=f"l2-race-{index}")
            return writer.tool("skill_route", {"task": f"concurrent write probe number {index}"})

        with ThreadPoolExecutor(max_workers=4) as pool:
            race_results = list(pool.map(race, range(4)))
        rows_after_race = cache_rows(race_cache)
        check("P9  four concurrent writers to one L2 file all route and persist",
              all(row.get("source") == "jev" and not row.get("error")
                  and row.get("requests", 0) > 0 for row in race_results)
              and len(rows_after_race) >= 5,
              f"sources={[row.get('source') for row in race_results]} "
              f"rows={len(rows_after_race)}")
        race_reader = spawn(race_env, label="l2-race-reader")
        race_hit = race_reader.tool("skill_route", {"task": "concurrent write probe number 2"})
        check("P9b a fresh process hits a row written during concurrent writes",
              race_hit.get("cache") == "hit" and race_hit.get("requests") == 0,
              json.dumps(race_hit)[:300])

        consumer.tool("skill_route", {"task": "doctor stats probe for a miss"})
        stats = consumer.tool("skill_doctor")
        check("P10 skill_doctor reports read-only cache_path/rows/ttl/hits/misses",
              stats.get("cache_path") == str(cross_cache)
              and int(stats.get("cache_rows") or 0) >= 1
              and float(stats.get("cache_ttl") or 0.0) == 7200.0
              and int(stats.get("cache_hits") or 0) >= 1
              and int(stats.get("cache_misses") or 0) >= 1,
              json.dumps({k: stats.get(k) for k in
                          ("cache_path", "cache_rows", "cache_ttl",
                           "cache_hits", "cache_misses")}))
        ttl0_cache = l2("ttl-zero")
        ttl0_gw = spawn({"JEV_ENDPOINT": stub.url, "SKILLROUTE_CACHE_TTL": "0",
                         "SKILLROUTE_CACHE_PATH": str(ttl0_cache), "SKILLROUTE_SCOPE": "zero"},
                        label="l2-ttl-zero")
        zero_1 = ttl0_gw.tool("skill_route", {"task": "ttl zero probe about pixel art"})
        zero_2 = ttl0_gw.tool("skill_route", {"task": "ttl zero probe about pixel art"})
        zero_stats = ttl0_gw.tool("skill_doctor")
        check("P10b SKILLROUTE_CACHE_TTL=0 disables L2 only (L1 still answers), ttl 0 in doctor",
              zero_1.get("requests", 0) > 0 and zero_2.get("cached") is True
              and cache_rows(ttl0_cache) == []
              and float(zero_stats.get("cache_ttl") or 0.0) == 0.0
              and int(zero_stats.get("cache_rows") or 0) == 0,
              f"first={zero_1.get('cache')}/{zero_1.get('requests')} "
              f"second={zero_2.get('cache')} rows={len(cache_rows(ttl0_cache))} "
              f"ttl={zero_stats.get('cache_ttl')}")

        # ── CLI cache flags: bypassing must not write, clearing must remove ────
        cli_cache_env = {"JEV_ENDPOINT": stub.url, "SKILLROUTE_CACHE_TTL": "7200"}
        no_cache_path = l2("cli-nocache")
        no_cache_run = run_cli(["--no-cache", "wire the gateway cache"],
                               {**cli_cache_env, "SKILLROUTE_CACHE_PATH": str(no_cache_path)})
        eval_file = CACHE_DIR / "cli-eval.jsonl"
        eval_file.write_text(json.dumps({"turn": "wire the gateway cache",
                                         "expect": "audit-my-app"}) + "\n", encoding="utf-8")
        eval_cache_path = l2("cli-eval")
        eval_run = run_cli(["--eval", str(eval_file)],
                           {**cli_cache_env, "SKILLROUTE_CACHE_PATH": str(eval_cache_path)})
        check("P11 --no-cache and --eval runs write nothing to the L2 file",
              no_cache_run.returncode == 0 and eval_run.returncode == 0
              and cache_rows(no_cache_path) == [] and cache_rows(eval_cache_path) == []
              and "[jev]" in no_cache_run.stdout and "PASS" in eval_run.stdout,
              f"nocache rc={no_cache_run.returncode} rows={len(cache_rows(no_cache_path))} "
              f"out={no_cache_run.stdout.strip()[:120]!r} err={no_cache_run.stderr.strip()[:200]!r} "
              f"eval rc={eval_run.returncode} rows={len(cache_rows(eval_cache_path))} "
              f"err={eval_run.stderr.strip()[:200]!r}")

        clear_path = l2("cli-clear")
        clear_env = {**cli_cache_env, "SKILLROUTE_CACHE_PATH": str(clear_path)}
        clear_write = run_cli(["wire the gateway cache"], clear_env)
        rows_before_clear = cache_rows(clear_path)
        clear_run = run_cli(["--clear-cache"], clear_env)
        check("P12 skillroute.py --clear-cache removes the L2 rows",
              clear_write.returncode == 0 and len(rows_before_clear) == 1
              and cache_rows(clear_path) == [] and clear_run.returncode == 0
              and "cleared 1 cache row" in clear_run.stdout,
              f"write rc={clear_write.returncode} rows={len(rows_before_clear)} "
              f"clear rc={clear_run.returncode} out={clear_run.stdout.strip()[:120]!r} "
              f"after={len(cache_rows(clear_path))}")

        # ── m8: the fingerprint carries a content hash, so an edit that
        # preserves mtime and size (cp -p, tar -x, backup restore) still misses.
        m8_index = CACHE_DIR / "m8-index.json"
        shutil.copy2(INDEX, m8_index)
        m8_env = {"JEV_ENDPOINT": stub.url, "SKILLROUTE_CACHE_TTL": "7200",
                  "SKILLROUTE_CACHE_PATH": str(l2("m8-content")), "SKILLROUTE_SCOPE": "m8"}
        m8_warm = spawn(m8_env, label="m8-warm", extra_args=["--index", str(m8_index)])
        m8_first = m8_warm.tool("skill_route", {"task": "content-preserving edit probe"})
        m8_again = m8_warm.tool("skill_route", {"task": "content-preserving edit probe"})
        before = m8_index.stat()
        raw = bytearray(m8_index.read_bytes())
        anchor = raw.find(b'"name": "')
        q = (anchor + len(b'"name": "')) if anchor != -1 else 0
        while q < len(raw) and not (65 <= raw[q] <= 122):
            q += 1
        assert q < len(raw)
        raw[q] ^= 32                      # flip one letter's case: same size, new content
        m8_index.write_bytes(bytes(raw))
        os.utime(m8_index, ns=(before.st_atime_ns, before.st_mtime_ns))
        after = m8_index.stat()
        m8_new = spawn(m8_env, label="m8-new", extra_args=["--index", str(m8_index)])
        m8_third = m8_new.tool("skill_route", {"task": "content-preserving edit probe"})
        check("P13  a same-size mtime-preserving index edit invalidates L2 (content hash)",
              m8_first.get("cache") == "miss" and m8_again.get("cache") == "hit"
              and m8_third.get("cache") == "miss" and m8_third.get("requests", 0) > 0
              and after.st_size == before.st_size,
              f"first={m8_first.get('cache')} repeat={m8_again.get('cache')} "
              f"edited={m8_third.get('cache')}/{m8_third.get('requests')} "
              f"size {before.st_size}->{after.st_size}")

        # ── m9: read connections never touch journal_mode, so a read-only cache
        # file (checkpointed, no -wal/-shm) still serves hits.
        ro_path = l2("ro-cache")
        ro_env = {"JEV_ENDPOINT": stub.url, "SKILLROUTE_CACHE_TTL": "7200",
                  "SKILLROUTE_CACHE_PATH": str(ro_path), "SKILLROUTE_SCOPE": "ro"}
        ro_warm = spawn(ro_env, label="ro-warm")
        ro_first = ro_warm.tool("skill_route", {"task": "read-only cache probe"})
        conn = sqlite3.connect(str(ro_path), timeout=5.0)
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.close()
        for suffix in ("-wal", "-shm"):
            sidecar = ro_path.with_name(ro_path.name + suffix)
            if sidecar.exists():
                sidecar.unlink()
        ro_path.chmod(0o444)
        try:
            ro_reader = spawn(ro_env, label="ro-reader")
            ro_second = ro_reader.tool("skill_route", {"task": "read-only cache probe"})
        finally:
            ro_path.chmod(0o644)
        check("P14  a read-only L2 file still serves hits (reads never touch journal_mode)",
              ro_first.get("cache") == "miss" and ro_second.get("cache") == "hit"
              and ro_second.get("requests") == 0,
              f"warm={ro_first.get('cache')} readonly={ro_second.get('cache')}/"
              f"{ro_second.get('requests')}")
    finally:
            for gateway in gateways:
                gateway.close()
            if stub is not None:
                stub.stop()
            for extra in auxiliary_stubs:
                extra.stop()

    failed = [label for label, ok in RESULTS if not ok]
    print()
    print(f"live spend: {live_spend['requests']} requests, "
          f"${live_spend['cost_usd']:.6f} upstream")
    for note in live_notes:
        print(f"  {note}")
    print(f"{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed "
          f"in {time.time() - started:.1f}s")
    if failed:
        print("failed: " + "; ".join(failed))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
