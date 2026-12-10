import http.server
import json
import threading

import pytest

from wsl_t3 import cli, doctor, judge

ROW = {"id": 1, "item": {"type": "repo", "name": "a/b", "key": "repo:a/b"}, "meta": None, "ov": []}
PACKET = {"system": "s", "user": "u", "total": 123, "tokens": {}, "method": "t"}
KEYS = ("OPENROUTER_API_KEY", "ANTHROPIC_API_KEY", "OPENAI_API_KEY")


@pytest.fixture(autouse=True)
def nokeys(monkeypatch):
    for k in KEYS:
        monkeypatch.delenv(k, raising=False)


def test_auto_resolution_order(cfg, monkeypatch):
    assert judge.resolve(cfg)["name"] == "heuristic"
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    assert judge.resolve(cfg)["name"] == "anthropic"
    monkeypatch.setenv("OPENROUTER_API_KEY", "y")
    b = judge.resolve(cfg)
    assert b["name"] == "openrouter" and b["key"] == "y" and b["model"].startswith("anthropic/")


def test_cli_override_ignores_config_model(cfg, monkeypatch):
    cfg["llm"].update(backend="openai", model="gpt-x", base_url="http://h/v1", api_key_env="K")
    assert judge.resolve(cfg)["model"] == "gpt-x" and judge.resolve(cfg)["key_env"] == "K"
    assert judge.resolve(cfg, "anthropic")["model"] == "claude-haiku-5-5"  # forced other backend: preset, not config.model
    assert judge.resolve(cfg, "mock") == {"name": "mock"}
    with pytest.raises(ValueError):
        judge.resolve(cfg, "nope")


class _H(http.server.BaseHTTPRequestHandler):
    seen = []
    reply = None

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["content-length"])))
        _H.seen.append((self.path, dict(self.headers), body))
        out = json.dumps(_H.reply).encode()
        self.send_response(200)
        self.send_header("content-length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, *a):
        pass


@pytest.fixture
def server():
    s = http.server.HTTPServer(("127.0.0.1", 0), _H)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    _H.seen.clear()
    yield f"http://127.0.0.1:{s.server_port}/v1"
    s.shutdown()


V = '[{"i":1,"v":"u","f":71,"c":"Repo","t":["skills"],"s":"good fit","n":""}]'


def test_openai_compat_roundtrip(cfg, server, monkeypatch):
    cfg["llm"].update(backend="openai_compat", base_url=server, model="m1", api_key_env="K")
    monkeypatch.setenv("K", "sekret")
    _H.reply = {"choices": [{"message": {"content": "```json\n" + V + "\n```"}}], "usage": {"prompt_tokens": 2500}}
    out, billed, used = judge.judge(cfg, "auto", PACKET, "", [ROW])
    path, hdr, body = _H.seen[0]
    assert path == "/v1/chat/completions" and hdr["Authorization"] == "Bearer sekret"
    assert body["model"] == "m1" and [m["role"] for m in body["messages"]] == ["system", "user"]
    assert out["repo:a/b"]["verdict"] == "upgrade_harness" and out["repo:a/b"]["fit"] == 71 and billed == 2500 and used == "openai_compat:m1"


def test_anthropic_roundtrip(cfg, server, monkeypatch):
    cfg["llm"].update(backend="anthropic", base_url=server)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "ak")
    _H.reply = {"content": [{"type": "text", "text": V}], "usage": {"input_tokens": 99}}
    out, billed, used = judge.judge(cfg, None, PACKET, "", [ROW])
    assert _H.seen[0][0] == "/v1/messages" and _H.seen[0][1]["X-Api-Key"] == "ak"
    assert out["repo:a/b"]["fit"] == 71 and billed == 99 and used.startswith("anthropic:")


@pytest.mark.parametrize("reply", [{"choices": [{"message": {"content": "no json here"}}]}, {"oops": 1}])
def test_bad_response_falls_back_to_heuristic(cfg, server, monkeypatch, reply):
    cfg["llm"].update(backend="openai_compat", base_url=server, model="m")
    _H.reply = reply
    out, billed, used = judge.judge(cfg, None, PACKET, "", [ROW])
    assert "repo:a/b" in out and used.startswith("heuristic (openai_compat failed")


def test_missing_key_and_network_failure_fall_back(cfg):
    out, _, used = judge.judge(cfg, "openrouter", PACKET, "", [ROW])
    assert out and "KeyError" in used
    cfg["llm"].update(backend="openai_compat", base_url="http://127.0.0.1:9/v1", model="m")
    assert judge.judge(cfg, None, PACKET, "", [ROW])[2].startswith("heuristic (openai_compat failed")


def test_partial_reply_fills_missing_rows_heuristically(cfg, tmp_path, monkeypatch):
    f = tmp_path / "r.json"
    f.write_text(V)
    monkeypatch.setenv("WSL_T3_REPLAY", str(f))
    row2 = {"id": 2, "item": {"type": "repo", "name": "c/d", "key": "repo:c/d"}, "meta": None, "ov": []}
    out, billed, used = judge.judge(cfg, "replay", PACKET, "", [ROW, row2])
    assert used == "replay" and out["repo:a/b"]["fit"] == 71 and "heuristic fallback" in out["repo:c/d"]["summary"]


def test_doctor_reports_backend(cfg, monkeypatch):
    rows = {n: (s, d) for n, s, d in doctor.checks(cfg, offline=True)}
    assert rows["judge backend"][0] == "warn" and "OPENROUTER_API_KEY" in rows["judge backend"][1]
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    rows = {n: (s, d) for n, s, d in doctor.checks(cfg, offline=True)}
    assert rows["judge backend"][0] == "ok" and "openrouter" in rows["judge backend"][1] and "judge api key" not in rows


def test_cli_accepts_all_backends():
    for b in ("openrouter", "openai", "openai_compat", "anthropic", "heuristic", "mock", "replay"):
        assert b in cli.judge.PRESETS or b in cli.judge.OFFLINE


def test_auto_never_sends_key_or_url_to_custom_endpoint(cfg, monkeypatch):
    cfg["llm"].update(backend="auto", base_url="https://api.together.xyz/v1", api_key_env="TOGETHER_API_KEY", model="")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "ak")
    b = judge.resolve(cfg)
    assert b["name"] == "anthropic" and b["base_url"] == "https://api.anthropic.com/v1"
    assert b["key_env"] == "ANTHROPIC_API_KEY" and b["key"] == "ak"
    cfg["llm"]["model"] = "claude-x"  # auto-picked backends still honour llm.model
    assert judge.resolve(cfg)["model"] == "claude-x"


@pytest.mark.parametrize("name", ["openai", "openai_compat"])
def test_openai_body_keys_by_backend(cfg, server, monkeypatch, name):
    cfg["llm"].update(backend=name, base_url=server, model="m")
    monkeypatch.setenv("OPENAI_API_KEY", "ok")  # used by the openai preset only
    _H.reply = {"choices": [{"message": {"content": V}}], "usage": {"prompt_tokens": 5}}
    judge.judge(cfg, None, PACKET, "", [ROW])
    body = _H.seen[-1][2]
    if name == "openai":
        assert body["max_completion_tokens"] == cfg["llm"]["output_cap"]
        assert "max_tokens" not in body and "temperature" not in body
    else:
        assert body["max_tokens"] == cfg["llm"]["output_cap"] and body["temperature"] == 0
        assert "max_completion_tokens" not in body


def test_invalid_backend_falls_back_to_heuristic(cfg):
    out, billed, used = judge.judge(cfg, "nope", PACKET, "", [ROW])
    assert "repo:a/b" in out and used == "heuristic (invalid backend)" and billed == 0
    cfg["llm"]["backend"] = "bogus"
    assert judge.judge(cfg, None, PACKET, "", [ROW])[2] == "heuristic (invalid backend)"
    with pytest.raises(ValueError):
        judge.resolve(cfg, "nope")
