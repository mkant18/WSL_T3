"""Hermetic tests for skillroute multi-skill selection (vendor/skillroute).

Unit + property tests, route() wiring, and CLI / MCP-gateway end-to-end runs against a
local stub of the Jev decision API. No network, no ~/.agents, no real index.
"""
from __future__ import annotations

import json
import os
import random
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import pytest

VENDOR = Path(__file__).resolve().parent.parent / "vendor" / "skillroute"
sys.path.insert(0, str(VENDOR))
import skillroute as sr  # noqa: E402


def sk(name: str) -> dict:
    return {"name": name, "description": f"{name} desc", "path": f"/x/{name}/SKILL.md"}


def pairs(*items: tuple[str, float]) -> list[tuple[float, dict]]:
    return [(p, sk(n)) for n, p in items]


def names(matches) -> list[str]:
    return [s["name"] for _, s in matches]


# ── select_helpful: unit ─────────────────────────────────────────────────────

@pytest.mark.parametrize("matches,kwargs,expected", [
    ([("a", .90), ("b", .80), ("c", .55)], {}, ["a", "b"]),                 # c < 0.70*0.90
    ([("a", .60), ("b", .45)], {}, ["a"]),                                  # absolute floor
    ([("a", .90), ("b", .88), ("c", .87), ("d", .86)], {"top_k": 3}, ["a", "b", "c"]),  # cap
    ([("a", .90), ("b", .88)], {"top_k": 1}, ["a"]),
    ([("a", .49)], {}, []),                                                 # best below floor
    ([("a", .50)], {}, ["a"]),                                              # boundary inclusive
    ([], {}, []),
    ([("a", .95), ("b", .51)], {"rel_floor": 0.0}, ["a", "b"]),             # old behaviour
    ([("a", .90), ("b", .899)], {"rel_floor": 1.0}, ["a"]),                 # strict: only the best
    ([("a", .80), ("b", .80), ("c", .80)], {}, ["a", "b", "c"]),            # ties all kept
    ([("a", .80), ("b", .56)], {}, ["a", "b"]),                             # exactly 0.70*0.80
    ([("a", .90), ("b", .70)], {"match_threshold": 0.8, "rel_floor": 0.0}, ["a"]),
])
def test_select_helpful_table(matches, kwargs, expected):
    assert names(sr.select_helpful(pairs(*matches), **kwargs)) == expected


def test_select_helpful_top_k_zero_is_clamped_to_one():
    assert names(sr.select_helpful(pairs(("a", .9), ("b", .9)), top_k=0)) == ["a"]


def test_select_helpful_does_not_mutate_input():
    inp = pairs(("a", .9), ("b", .8), ("c", .1))
    before = list(inp)
    sr.select_helpful(inp)
    assert inp == before


def test_select_helpful_invariants_random():
    rng = random.Random(1234)
    for _ in range(500):
        probs = sorted((round(rng.random(), 3) for _ in range(rng.randint(0, 8))), reverse=True)
        matches = pairs(*[(f"s{i}", p) for i, p in enumerate(probs)])
        top_k, rel = rng.randint(1, 5), rng.choice([0.0, 0.5, 0.7, 0.9, 1.0])
        got = sr.select_helpful(matches, top_k=top_k, rel_floor=rel)
        assert len(got) <= top_k
        assert got == matches[:len(got)]                      # an order-preserving prefix
        if got:
            best = got[0][0]
            assert best == matches[0][0] >= sr.MATCH_THRESHOLD
            assert all(p >= sr.MATCH_THRESHOLD and p >= rel * best for p, _ in got)
        else:
            assert not matches or matches[0][0] < sr.MATCH_THRESHOLD
        # monotone: lowering rel_floor never drops a skill
        looser = sr.select_helpful(matches, top_k=top_k, rel_floor=rel / 2)
        assert set(names(got)) <= set(names(looser))


# ── route(): wiring ──────────────────────────────────────────────────────────

SKILLS = [sk("a"), sk("b"), sk("c"), sk("d")]


def run_route(match_probs, **kw):
    ranked = [(0.7, SKILLS[0])] + [(0.1, s) for s in SKILLS[1:]]
    matches = [(p, SKILLS[i]) for i, p in enumerate(match_probs)]
    with mock.patch.object(sr, "stage1", return_value=(ranked, 1)), \
         mock.patch.object(sr, "stage2", return_value={"needs_skill": 0.9, "matches": matches}), \
         mock.patch.object(sr, "looks_trivial", return_value=False), \
         mock.patch.dict(os.environ, {"SKILLROUTE_OFFLINE": ""}):
        return sr.route("do several things", SKILLS, use_cache=False, **kw)


def test_route_selects_multiple_helpful_skills():
    res = run_route([.92, .85, .30, .10])
    assert [s["name"] for s in res["skills"]] == ["a", "b"] and res["needs_skill"] is True


def test_route_single_clear_winner_selects_one():
    assert [s["name"] for s in run_route([.92, .55, .20, .1])["skills"]] == ["a"]


def test_route_respects_top_k_cap():
    res = run_route([.9, .89, .88, .87], top_k=2)
    assert [s["name"] for s in res["skills"]] == ["a", "b"]


def test_route_rel_floor_zero_keeps_old_behaviour():
    res = run_route([.92, .55, .20, .1], rel_floor=0.0)
    assert [s["name"] for s in res["skills"]] == ["a", "b"]


def test_route_nothing_matches_means_no_skills():
    res = run_route([.40, .30, .2, .1])
    assert res["skills"] == [] and res["needs_skill"] is False


def test_route_stage2_timeout_still_returns_stage1_shortlist_unfiltered_by_rel_floor():
    ranked = [(0.7, SKILLS[0]), (0.45, SKILLS[1])]
    with mock.patch.object(sr, "stage1", return_value=(ranked, 1)), \
         mock.patch.object(sr, "stage2", side_effect=sr.JevTimeout("slow")), \
         mock.patch.object(sr, "looks_trivial", return_value=False), \
         mock.patch.dict(os.environ, {"SKILLROUTE_OFFLINE": ""}):
        res = sr.route("x", SKILLS, use_cache=False)
    assert res["degraded"] is True and len(res["skills"]) == 2


def test_rel_floor_is_part_of_the_cache_key():
    seen = []
    with mock.patch.object(sr, "_cache_get", lambda t, params: seen.append(params)), \
         mock.patch.object(sr, "_l2_get", return_value=None), \
         mock.patch.object(sr, "looks_trivial", return_value=True):
        sr.route("x", SKILLS, rel_floor=0.5)
        sr.route("x", SKILLS, rel_floor=0.9)
    assert seen[0] != seen[1]


# ── end-to-end against a stub Jev API ────────────────────────────────────────

class StubJev:
    """Stage 1 (choice) and stage 2 (noul) answers driven by name -> probability."""

    def __init__(self, targets):
        self.targets = dict(targets)
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                return

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                answers = {k: outer.answer(k, q) for k, q in (body.get("questions") or {}).items()}
                data = json.dumps({"answers": answers}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}/decisions"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def answer(self, key, q):
        crit = q.get("criteria") or {}
        if q.get("type") == "choice":
            probs = {o: 0.01 for o in crit}
            for o, text in crit.items():
                for n, p in self.targets.items():
                    if str(text).startswith(f"{n}:"):
                        probs[o] = p
            return {"type": "choice", "choice": max(probs, key=probs.get), "probabilities": probs}
        if key == "needs_skill":
            return {"type": "noul", "noul": 0.9}
        for n, p in self.targets.items():
            if str(crit.get("true", "")).startswith(f"{n}:"):
                return {"type": "noul", "noul": p}
        return {"type": "noul", "noul": 0.05}

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture()
def env(tmp_path):
    """Temp skill index (3 real SKILL.md files) + stub API + scrubbed environment."""
    rows = []
    for name in ("alpha", "beta", "gamma"):
        d = tmp_path / "skills" / name
        d.mkdir(parents=True)
        (d / "SKILL.md").write_text(f"---\nname: {name}\n---\nBODY-OF-{name.upper()}\n")
        (d / "extra.md").write_text("ref")
        rows.append({"name": name, "description": f"{name} does {name} things",
                     "path": str(d / "SKILL.md")})
    index = tmp_path / "index.json"
    index.write_text(json.dumps({"skills": rows}))
    stub = StubJev([("alpha", .90), ("beta", .80), ("gamma", .55)])
    e = {k: v for k, v in os.environ.items()
         if not k.startswith(("SKILLROUTE_", "JEV_")) and k not in ("CLAUDE_PROJECT_DIR", "PI_PROJECT_DIR")}
    e.update(JEV_ENDPOINT=stub.url, JEV_API_KEY="test", SKILLROUTE_CACHE_PATH=str(tmp_path / "c.sqlite3"),
             SKILLROUTE_SCOPE="t", PYTHONDONTWRITEBYTECODE="1")
    yield {"index": index, "env": e, "stub": stub}
    stub.stop()


def cli(env, *args):
    return subprocess.run([sys.executable, str(VENDOR / "skillroute.py"), "--index", str(env["index"]),
                           "--no-cache", *args], capture_output=True, text=True, env=env["env"], timeout=60)


def test_cli_json_selects_two_by_default(env):
    out = cli(env, "--json", "do alpha and beta work")
    assert out.returncode == 0, out.stderr
    assert [s["name"] for s in json.loads(out.stdout)["skills"]] == ["alpha", "beta"]


def test_cli_rel_floor_zero_selects_all_three(env):
    out = cli(env, "--json", "--rel-floor", "0", "do alpha and beta work")
    assert [s["name"] for s in json.loads(out.stdout)["skills"]] == ["alpha", "beta", "gamma"]


def test_cli_top_one_returns_only_best(env):
    out = cli(env, "--json", "--top", "1", "do alpha and beta work")
    assert [s["name"] for s in json.loads(out.stdout)["skills"]] == ["alpha"]


def test_cli_load_prints_every_selected_body_and_not_the_rest(env):
    out = cli(env, "--load", "do alpha and beta work").stdout
    assert "BODY-OF-ALPHA" in out and "BODY-OF-BETA" in out and "BODY-OF-GAMMA" not in out
    assert out.index("BODY-OF-ALPHA") < out.index("BODY-OF-BETA")
    assert "name: alpha" not in out                         # front matter stripped


class Gateway:
    def __init__(self, env):
        self.proc = subprocess.Popen([sys.executable, "-u", str(VENDOR / "skills_gateway.py"),
                                      "--index", str(env["index"])], stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                     env=env["env"], text=True)
        self.n = 0

    def rpc(self, method, params):
        self.n += 1
        self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": self.n, "method": method,
                                          "params": params}) + "\n")
        self.proc.stdin.flush()
        return json.loads(self.proc.stdout.readline())

    def route(self, **args):
        return self.rpc("tools/call", {"name": "skill_route", "arguments": args})

    def close(self):
        self.proc.kill()


@pytest.fixture()
def gw(env):
    g = Gateway(env)
    g.rpc("initialize", {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "t"}})
    yield g
    g.close()


def payload(resp):
    return resp["result"]["structuredContent"]


def test_gateway_load_returns_bodies_for_every_selected_skill(gw):
    p = payload(gw.route(task="do alpha and beta work", load=True))
    assert [b["name"] for b in p["bodies"]] == ["alpha", "beta"] == [s["name"] for s in p["skills"]]
    assert "BODY-OF-ALPHA" in p["bodies"][0]["body"] and "BODY-OF-BETA" in p["bodies"][1]["body"]
    assert p["body"] == p["bodies"][0]["body"] and p["refs"] == p["bodies"][0]["refs"]
    assert [Path(r).name for r in p["bodies"][0]["refs"]] == ["extra.md"]


def test_gateway_without_load_has_no_bodies(gw):
    p = payload(gw.route(task="do alpha and beta work"))
    assert len(p["skills"]) == 2 and not {"body", "bodies", "refs"} & set(p)


def test_gateway_rel_floor_zero_and_top_k(gw):
    assert len(payload(gw.route(task="t1 alpha beta", rel_floor=0))["skills"]) == 3
    assert len(payload(gw.route(task="t2 alpha beta", rel_floor=0, top_k=2))["skills"]) == 2
    assert len(payload(gw.route(task="t3 alpha beta", rel_floor=1))["skills"]) == 1


@pytest.mark.parametrize("bad", [1.5, -0.1, "high", True])
def test_gateway_rejects_invalid_rel_floor(gw, bad):
    r = gw.route(task="x", rel_floor=bad)
    assert r["error"]["code"] == -32602 and "rel_floor" in r["error"]["message"]


def test_gateway_unreadable_skill_degrades_instead_of_raising(gw, env):
    Path(json.loads(env["index"].read_text())["skills"][1]["path"]).unlink()   # beta
    p = payload(gw.route(task="do alpha and beta work", load=True))
    assert p["degraded"] is True and "beta" in p["error"] and "bodies" not in p


def test_gateway_schema_advertises_rel_floor(gw):
    tools = {t["name"]: t for t in gw.rpc("tools/list", {})["result"]["tools"]}
    props = tools["skill_route"]["inputSchema"]["properties"]
    assert props["rel_floor"]["default"] == 0.7 and "bodies" in props["load"]["description"]
