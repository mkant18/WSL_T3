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
    monkeypatch.setenv("WSL_T3_DISABLE_CLAUDE_CLI", "1")
    monkeypatch.delenv("WSL_T3_CLAUDE_BIN", raising=False)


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
    for b in ("openrouter", "openai", "openai_compat", "anthropic", "claude_cli", "heuristic", "mock", "replay"):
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


def _make_fake_claude(tmp_path, *, logged_in=True, result_text=V, exit_code=0, input_tokens=432):
    script = tmp_path / "fake_claude"
    auth_json = json.dumps({"loggedIn": logged_in, "authMethod": "claude.ai", "subscriptionType": "max", "planTier": "max_5x"})
    reply_json = json.dumps({"result": result_text, "usage": {"input_tokens": input_tokens}, "is_error": False})
    args_log = tmp_path / "claude_args.json"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        f"if sys.argv[1:3] == ['auth', 'status']:\n"
        f"    print({auth_json!r})\n"
        "    sys.exit(0)\n"
        f"open({str(args_log)!r}, 'w').write(json.dumps({{'argv': sys.argv[1:], 'stdin': sys.stdin.read()}}))\n"
        f"if {exit_code} != 0:\n"
        "    sys.stderr.write('auth error')\n"
        f"    sys.exit({exit_code})\n"
        f"print({reply_json!r})\n"
    )
    script.chmod(0o755)
    return script, args_log


def test_claude_cli_auto_resolution_and_roundtrip(cfg, tmp_path, monkeypatch):
    fake, args_log = _make_fake_claude(tmp_path, logged_in=True)
    monkeypatch.delenv("WSL_T3_DISABLE_CLAUDE_CLI", raising=False)
    monkeypatch.setenv("WSL_T3_CLAUDE_BIN", str(fake))
    b = judge.resolve(cfg)
    assert b["name"] == "claude_cli" and b["model"] == "haiku"
    out, billed, used = judge.judge(cfg, "auto", PACKET, "", [ROW])
    assert used == "claude_cli:haiku" and billed == 432 and out["repo:a/b"]["fit"] == 71
    recorded = json.loads(args_log.read_text())
    assert "-p" in recorded["argv"] and "--no-session-persistence" in recorded["argv"]
    assert "--bare" not in recorded["argv"]  # --bare disables OAuth
    assert recorded["stdin"] == PACKET["user"]


def test_claude_cli_logged_out_and_failure_fallbacks(cfg, tmp_path, monkeypatch):
    fake_out, _ = _make_fake_claude(tmp_path, logged_in=False)
    monkeypatch.delenv("WSL_T3_DISABLE_CLAUDE_CLI", raising=False)
    monkeypatch.setenv("WSL_T3_CLAUDE_BIN", str(fake_out))
    assert judge.resolve(cfg)["name"] == "heuristic"
    # Explicit claude_cli with non-zero exit fails safe to heuristic
    fake_err, _ = _make_fake_claude(tmp_path, logged_in=True, exit_code=1)
    monkeypatch.setenv("WSL_T3_CLAUDE_BIN", str(fake_err))
    out, billed, used = judge.judge(cfg, "claude_cli", PACKET, "", [ROW])
    assert "repo:a/b" in out and used.startswith("heuristic (claude_cli failed") and billed == 0


def test_doctor_reports_claude_cli_oauth(cfg, tmp_path, monkeypatch):
    fake, _ = _make_fake_claude(tmp_path, logged_in=True)
    monkeypatch.delenv("WSL_T3_DISABLE_CLAUDE_CLI", raising=False)
    monkeypatch.setenv("WSL_T3_CLAUDE_BIN", str(fake))
    rows = {n: (s, d) for n, s, d in doctor.checks(cfg, offline=True)}
    assert rows["judge backend"][0] == "ok" and "claude_cli:haiku" in rows["judge backend"][1] and "max_5x" in rows["judge backend"][1]


def test_judge_model_compatibility_and_park_target_validation(cfg, monkeypatch):
    # #19: gpt-5-mini in llm.model is not forwarded to anthropic in auto mode; per-backend models win
    cfg["llm"]["model"] = "gpt-5-mini"
    monkeypatch.setenv("ANTHROPIC_API_KEY", "ak")
    assert judge.resolve(cfg)["model"] == "claude-haiku-5-5"
    cfg["llm"]["models"] = {"anthropic": "claude-sonnet-4-5"}
    assert judge.resolve(cfg)["model"] == "claude-sonnet-4-5"
    # #20: park verdict drops hallucinated repo targets when candidates are supplied
    v = judge.validate({"v": "p", "f": 40, "c": "Repo", "t": ["real-repo", "ghost-repo"], "s": "park"}, cfg,
                       candidates={"real-repo": "real-repo"})
    assert v["targets"] == ["real-repo"]
