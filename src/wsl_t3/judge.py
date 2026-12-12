"""Batched judging: ONE prompt (<=3,000 input tokens TOTAL per reel) scores every unseen item. Backends: anthropic | openrouter | openai | openai_compat | claude_cli | heuristic | mock | replay."""
import json
import os
import re
import shutil
import subprocess
import urllib.request

from . import tokens

VERDICTS = ["upgrade_harness", "apply_project", "park", "skip"]
LABELS = {"upgrade_harness": "Upgrade Harness", "apply_project": "Apply to Project", "park": "Park in NSB", "skip": "Skip"}
V1 = {"u": "upgrade_harness", "a": "apply_project", "p": "park", "s": "skip"}
FORMS = ("skill", "claude_md", "hook", "command", "workflow", "config", "patch", "none")

SYSTEM = (
    "You triage items from ONE Instagram Reel/post for a developer's AI-agent harness and active projects. Each ITEMS row is a distinct item: "
    "tool, repo, skill, mcp, cli, or practice (a technique/convention/workflow with no named tool). Judge EVERY row independently against MANIFEST "
    "(installed harness + REPOS) and its ov: hints (similar installed skills). "
    "v: u=upgrade_harness (improves skills/MCPs/instructions/workflows), a=apply_project (clearly useful to the active REPOS named in the row's rp:), "
    "p=park (interesting, no current fit), s=skip (hype, duplicates an installed capability, stale/archived, irrelevant); a skip MUST state its concrete reason in n. "
    "For practice rows ALWAYS fill n: either WHY NOT to integrate (cite manifest evidence) or HOW (CLAUDE.md rule, hook, skill, slash command, workflow, config); "
    "when integration is plausible give a draft in a. For v=a set r=[{n:repo from the row's rp (max 3),f:0-100 fit to THAT repo's goal/domain,h:<=15 words how it helps it}]; same-domain repos strengthen fit. Be opinionated; weak fit => p or s. Never invent facts. "
    'Reply ONLY a JSON array, one object per row: [{"i":<row id>,"v":"u|a|p|s","f":0-100,"c":"Repo|Skill|MCP Server|CLI Tool|Workflow Pattern|Other",'
    '"t":["harness item or project"],"s":"<=25 words","n":"<=45 words why-not/how","r":[],"a":{"k":"skill|claude_md|hook|command|workflow|config|none","t":"title","b":"<=100 words draft"}}]'
)

CATEGORY = {"repo": "Repo", "skill": "Skill", "mcp": "MCP Server", "cli": "CLI Tool", "tool": "Other", "link": "Other", "practice": "Workflow Pattern"}


def _ov_names(ov):
    return ",".join(o.split(":")[0] for o in (ov or [])[:2])


def row_text(r, lvl):
    """lvl 0 = richest ... 3 = minimal. Row = id|type|name|facts|ov."""
    it, m, ov = r["item"], r.get("meta") or {}, r.get("ov")
    rd, ds, ev = (600, 300, 120, 0), (200, 120, 60, 0), (160, 80, 40, 0)
    rc, dc, ec, pc = rd[lvl], ds[lvl], ev[lvl], (300, 200, 120, 60)[lvl]
    head = f"{r['id']}|{it['type']}|{it['name']}"
    if it["type"] == "practice":
        facts = (it.get("desc") or it.get("evidence", ""))[:pc]
    elif m and not m.get("error"):
        facts = (f"*{m.get('stars')} {m.get('language')} {m.get('pushed_at')} {m.get('license')}" + (" ARCHIVED" if m.get("archived") else "") +
                 f"|{(m.get('description') or '')[:dc]}" + (f"|{(m.get('readme') or '')[:rc]}" if rc else ""))
    elif m:
        facts = f"UNAVAILABLE {m.get('error', '')[:40]}"
    else:
        facts = (it.get("evidence") or "")[:ec]
    return f"{head}|{facts}" + (f"|ov:{_ov_names(ov)}" if ov else "") + (f"|rp:{','.join(c['repo'] for c in r['rp'])}" if r.get("rp") else "")


def assemble(cfg, manifest, digest, rows):
    L, b = cfg["llm"], cfg["llm"]["budget"]
    sys_t = tokens.count(SYSTEM)
    man, dig = tokens.trim(manifest, b["manifest"]), tokens.trim(digest, b["digest"])
    lvl = 0
    while True:
        blk = "\n".join(row_text(r, lvl) for r in rows) or "(none)"
        if tokens.count(blk) <= b["items"] or lvl == 3:
            break
        lvl += 1
    while True:
        user = f"MANIFEST\n{man}\n\nREEL\n{dig}\n\nITEMS (id|type|name|facts|ov)\n{blk}"
        total = sys_t + tokens.count(user) + 8  # +8 message framing
        if total <= L["max_input_tokens"]:
            break
        if tokens.count(dig) > 80:
            dig = tokens.trim(dig, int(tokens.count(dig) * 0.8))
        elif tokens.count(man) > 200:
            man = tokens.trim(man, int(tokens.count(man) * 0.85))
        else:
            blk = "\n".join(f"{r['id']}|{r['item']['type']}|{r['item']['name']}" for r in rows)  # names only: last resort
            user = f"MANIFEST\n{man}\n\nREEL\n{dig}\n\nITEMS\n{blk}"
            total = sys_t + tokens.count(user) + 8
            break
    parts = {"system": sys_t, "manifest": tokens.count(man), "digest": tokens.count(dig), "items": tokens.count(blk),
             "framing": total - sys_t - tokens.count(user), "rows": len(rows), "detail_level": lvl}
    return {"system": SYSTEM, "digest": dig, "user": user, "tokens": parts, "total": total, "method": tokens.method()}


# ---------------------------------------------------------------- heuristic backend (free, deterministic)
HARNESS_TERMS = re.compile(r"\b(skills?|mcp|claude|agents?|subagents?|hooks?|codex|slash commands?)\b")
FORM_BY_PATTERN = {"tool-hooks": "hook", "slash-commands": "command", "claude-md-conventions": "claude_md", "context-hygiene": "claude_md",
                   "minimal-agent-harness": "claude_md", "plan-mode": "claude_md", "ralph-loop": "skill", "subagents": "workflow",
                   "git-worktrees": "workflow", "headless-mode": "workflow"}
FORM_RULES = [("hook", r"\bhooks?\b|pre-?commit|before (?:every |each )?(?:commit|push|tool)|after (?:every |each )?(?:edit|commit)"),
              ("command", r"slash command|\bcommands?\b"), ("skill", r"\bskills?\b|chain of steps|checklist|template"),
              ("claude_md", r"always|never|\brules?\b|convention|claude\.md|prompt|instruction|context|keep|avoid|don'?t|delete|cut"),
              ("workflow", r"workflow|steps?|process|loop")]
FORM_HOW = {"claude_md": "add a rule to CLAUDE.md", "hook": "add a settings.json hook", "command": "add a slash command",
            "skill": "add a skill", "workflow": "adopt it as a workflow change", "config": "make a config tweak"}


def _v(verdict, fit, cat, primary, targets, summary, note="", art=None, repos=None):
    return {"verdict": verdict, "fit": fit, "category": cat, "primary": primary, "targets": targets, "summary": summary,
            "note": note, "artifact": art or {"kind": "none", "title": "", "body": ""}, "repos": repos or []}


def repo_fits(rp, how="shares: "):
    return [{"repo": c["repo"], "fit": c["fit"], "how": how + ", ".join(c["shared"] + c["domains"][:1]) if (c["shared"] or c["domains"]) else how.strip(": ")} for c in rp]


def _evidence(manifest):
    n = re.search(r"skills\[(\d+)", manifest)
    h = re.search(r"hooks: ([^;\n]*)", manifest)
    return f"manifest lists {n.group(1) if n else '?'} installed skills, hooks: {h.group(1) if h else 'none'}"


def guess_form(it):
    if it["name"] in FORM_BY_PATTERN:
        return FORM_BY_PATTERN[it["name"]]
    t = (it["name"] + " " + (it.get("desc") or "")).lower()
    return next((f for f, rx in FORM_RULES if re.search(rx, t)), "workflow")


def _draft(form, it):
    t, d = it["name"].replace("-", " ").strip().capitalize(), (it.get("desc") or it.get("evidence") or "")[:240]
    slug = re.sub(r"[^a-z0-9]+", "-", t.lower()).strip("-")[:30]
    if form == "claude_md":
        return {"kind": "claude_md", "title": t, "body": f"## {t}\n- {d}\n- Apply by default; mention when deviating."}
    if form == "hook":
        return {"kind": "hook", "title": t, "body": json.dumps({"hooks": {"PostToolUse": [{"matcher": "Edit|Write", "hooks": [
            {"type": "command", "command": f"# TODO enforce: {t}"}]}]}}, indent=2)}
    if form == "command":
        return {"kind": "command", "title": t, "body": f"---\ndescription: {t}\n---\n{d}\n\nArguments: $ARGUMENTS"}
    if form == "skill":
        return {"kind": "skill", "title": slug, "body": f"# {t}\n\nUse when: {d}\n\n1. (fill in steps from the reel)\n2. Mark each step human / model / script."}
    return {"kind": "workflow", "title": t, "body": f"1. {d}\n2. Try it on one branch/project.\n3. Keep it only if it measurably helps."}


def heuristic_practice(manifest, it, ov):
    title, desc = it["name"], it.get("desc") or it.get("evidence", "")
    kws = {w for w in re.findall(r"[a-z]{4,}", (title + " " + SYN_FOR(it)).lower())} - {"with", "your", "that", "this", "from", "have", "claude"}
    def _hit(o):  # covered only on >=2 shared name tokens, or one distinctive (>=7 chars) token
        sh = {w for w in re.findall(r"[a-z]{4,}", o.split(":")[0].lower())} & kws
        return len(sh) >= 2 or any(len(w) >= 7 for w in sh)
    cover = next((o for o in ov or [] if _hit(o)), None)
    ev = _evidence(manifest)
    if cover:
        n, _, dsc = cover.partition(": ")
        return _v("skip", 18, "Workflow Pattern", title, [n], f"Already covered by installed skill {n}.",
                  f"WHY NOT: installed skill '{n}' ({dsc[:60]}) already covers this; {ev}. Adding a rule would duplicate it.")
    form = guess_form(it)
    how = FORM_HOW.get(form, "adopt it as a workflow change")
    if it.get("src") == "gist" or len(desc.split()) < 8:
        return _v("park", 35, "Workflow Pattern", title, [], f"Practice worth revisiting: {title}.",
                  f"HOW (if adopted): {how}. Not staged: the reel gives too little detail to draft it. Evidence: {ev}.")
    return _v("upgrade_harness", 55, "Workflow Pattern", title, ["CLAUDE.md/harness"], f"Integrate as {how}: {title}.",
              f"HOW: {how} - \"{desc[:150]}\" Draft staged for approval. No installed skill/hook matches it ({ev}).", _draft(form, it))


def SYN_FOR(it):
    from .items import SYN
    return SYN.get(it["name"], "")


def _apply(name, cat, rp):
    rf = repo_fits(rp)
    names = ", ".join(c["repo"] for c in rp)
    return _v("apply_project", rf[0]["fit"], cat, name, [c["repo"] for c in rp], f"Evaluate {name} in {names} ({rf[0]['how']}).", repos=rf)


def heuristic_named(manifest, it, m, ov, rp=None):
    m = m or {}
    name, cat = it["name"], CATEGORY[it["type"]]
    if m.get("error"):
        return _v("skip", 5, cat, name, [], f"{name} unavailable on GitHub ({m['error'][:60]}).", "WHY NOT: cannot be verified.")
    if m.get("archived"):
        return _v("skip", 10, cat, name, [], f"{name} is archived; skip.", "WHY NOT: archived upstream.")
    text = " ".join([name, it.get("evidence", ""), m.get("description", ""), m.get("readme", ""), " ".join(m.get("topics", []))]).lower()
    terms = set(HARNESS_TERMS.findall(text))
    rp = rp or []
    if ov:
        o = ov[0].split(":")[0]
        exact = o.lower() == name.split("/")[-1].lower()
        return _v("skip" if exact else "park", 15 if exact else 35, cat, name, [o],
                  f"Already installed as skill {o}; nothing to adopt." if exact else f"Overlaps installed skill {o}; compare before adopting {name}.",
                  f"WHY NOT: {_evidence(manifest)}; '{o}' covers it.")
    fit = 25 + 12 * min(len(terms), 4) + (5 if (m.get("stars") or 0) >= 1000 else 0)  # calibrated: distinct terms, not mentions
    if m.get("pushed_at"):
        age = (__import__("datetime").date.today() - __import__("datetime").date.fromisoformat(m["pushed_at"])).days
        fit += 5 if age <= 120 else (-15 if age > 730 else 0)
    fit = max(5, min(80, fit))  # a heuristic never claims >80: only the LLM judge can
    if it["type"] == "repo" and rp and len(terms) < 3:
        return _apply(name, cat, rp)
    if (it["type"] in ("skill", "mcp") or len(terms) >= 3) and fit >= 60:
        return _v("upgrade_harness", fit, cat, name, ["skills/MCP harness"], f"Adopt {name} into the harness; review staged draft.")
    if rp:
        return _apply(name, cat, rp)
    if (m.get("stars") or 0) >= 500 or len(terms) >= 2:
        return _v("park", min(fit, 45), cat, name, [], f"{name} is of interest but has no current fit; park in NSB.")
    return _v("skip", 15, cat, name, [], f"No fit found for {name}: no harness or project overlap in its description.", "WHY NOT: no overlap with manifest.")


def heuristic(manifest, r):
    it = r["item"]
    return heuristic_practice(manifest, it, r.get("ov")) if it["type"] == "practice" else heuristic_named(manifest, it, r.get("meta"), r.get("ov"), r.get("rp"))


# ---------------------------------------------------------------- LLM backend
PRESETS = {  # name -> wire protocol, endpoint, default model, key env var
    "anthropic": {"proto": "anthropic", "base_url": "https://api.anthropic.com/v1", "model": "claude-haiku-5-5", "key_env": "ANTHROPIC_API_KEY"},
    "openrouter": {"proto": "openai", "base_url": "https://openrouter.ai/api/v1", "model": "anthropic/claude-haiku-5-5", "key_env": "OPENROUTER_API_KEY"},
    "openai": {"proto": "openai", "base_url": "https://api.openai.com/v1", "model": "gpt-5-mini", "key_env": "OPENAI_API_KEY"},
    "openai_compat": {"proto": "openai", "base_url": "http://localhost:11434/v1", "model": "", "key_env": ""},  # Ollama/Together/vLLM: set llm.base_url + model
    "claude_cli": {"proto": "claude_cli", "base_url": "local:claude-cli", "model": "haiku", "key_env": ""},  # headless official `claude -p` using Claude OAuth login
}
AUTO_ORDER = ("openrouter", "anthropic")  # API key order; claude_cli checked next if logged in; else heuristic
OFFLINE = ("heuristic", "mock", "replay")
_TRUTHY = frozenset({"1", "true", "yes", "on"})


def _claude_bin() -> str | None:
    override = os.environ.get("WSL_T3_CLAUDE_BIN", "").strip()
    if override:
        return override if os.path.isfile(override) and os.access(override, os.X_OK) else shutil.which(override)
    return shutil.which("claude")


def claude_cli_auth_status(timeout: int = 5) -> dict:
    """Offline-safe local auth probe via `claude auth status`. Never reads or exposes OAuth tokens."""
    if os.environ.get("WSL_T3_DISABLE_CLAUDE_CLI", "").strip().lower() in _TRUTHY:
        return {"available": False, "loggedIn": False, "reason": "disabled via WSL_T3_DISABLE_CLAUDE_CLI"}
    bin_path = _claude_bin()
    if not bin_path:
        return {"available": False, "loggedIn": False, "reason": "claude CLI not found on PATH"}
    try:
        r = subprocess.run([bin_path, "auth", "status"], capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)
        raw = (r.stdout or "").strip()
        data = json.loads(raw) if raw else {}
        if not isinstance(data, dict):
            return {"available": True, "loggedIn": False, "bin": bin_path, "reason": "unparseable auth status"}
        return {
            "available": True,
            "bin": bin_path,
            "loggedIn": bool(data.get("loggedIn")),
            "authMethod": str(data.get("authMethod") or ""),
            "subscriptionType": str(data.get("subscriptionType") or ""),
            "planTier": str(data.get("planTier") or ""),
            "loginExpiresAt": str(data.get("loginExpiresAt") or ""),
        }
    except Exception as e:
        return {"available": True, "loggedIn": False, "bin": bin_path, "reason": f"{type(e).__name__}: {str(e)[:80]}"}


def _model_compatible(backend_name: str, model: str) -> bool:
    """Guard #19: never pass an obvious OpenAI model name to Anthropic/Claude CLI or vice versa in auto mode."""
    m = (model or "").strip().lower()
    if not m:
        return False
    if backend_name in ("anthropic", "claude_cli") and re.match(r"^(?:gpt-|o[134]-|o[134]$)", m):
        return False
    if backend_name == "openai" and m.startswith("claude"):
        return False
    return True


def resolve(cfg, backend=None):
    """-> {name, proto, base_url, model, key_env, key} for an LLM backend, or {name} for heuristic/mock/replay.
    An explicitly chosen backend (config llm.backend or the CLI, if it equals config) takes llm.base_url/model/api_key_env over the preset.
    An auto-picked backend takes per-backend llm.models[name] or a compatible llm.model; base_url/api_key_env are never forwarded in auto mode."""
    L = cfg["llm"]
    backend = None if backend == "auto" else backend  # CLI "auto" = defer to config
    want = backend or L.get("backend") or "auto"
    auto_picked = want == "auto"
    if auto_picked:
        want = next((n for n in AUTO_ORDER if os.environ.get(PRESETS[n]["key_env"])), None)
        if want is None:
            st = claude_cli_auth_status()
            want = "claude_cli" if st.get("loggedIn") else "heuristic"
    own = not auto_picked and want == (L.get("backend") or "auto")
    if want in OFFLINE:
        return {"name": want}
    if want not in PRESETS:
        raise ValueError(f"unknown judge backend {want!r}; choose from {sorted(PRESETS) + list(OFFLINE) + ['auto']}")
    b = dict(PRESETS[want], name=want)
    per_backend_models = L.get("models") if isinstance(L.get("models"), dict) else {}
    if own:
        for k, ck in (("base_url", "base_url"), ("model", "model"), ("key_env", "api_key_env")):
            if L.get(ck):
                b[k] = L[ck]
    elif auto_picked and L.get("model") and _model_compatible(want, L["model"]):
        b["model"] = L["model"]
    if per_backend_models.get(want):
        b["model"] = str(per_backend_models[want])
    b["key"] = os.environ.get(b["key_env"], "") if b["key_env"] else ""
    return b


def _post(url, body, headers):
    req = urllib.request.Request(url, json.dumps(body).encode(), {"content-type": "application/json", **headers})
    return json.load(urllib.request.urlopen(req, timeout=90))


def _array(txt):
    return json.loads(re.search(r"\[.*\]", txt, re.S).group(0))


def call_anthropic(b, cfg, packet):
    r = _post(b["base_url"].rstrip("/") + "/messages", {"model": b["model"], "max_tokens": cfg["llm"]["output_cap"], "system": packet["system"],
              "messages": [{"role": "user", "content": packet["user"]}]}, {"x-api-key": b["key"], "anthropic-version": "2023-06-01"})
    return _array("".join(x.get("text", "") for x in r["content"])), r["usage"]["input_tokens"]


def call_openai(b, cfg, packet):
    body = {"model": b["model"], "messages": [{"role": "system", "content": packet["system"]}, {"role": "user", "content": packet["user"]}]}
    if b["name"] == "openai":  # real OpenAI gpt-5 models reject max_tokens and temperature
        cap = int(cfg["llm"].get("openai_output_cap") or cfg["llm"]["output_cap"])
        body["max_completion_tokens"] = cap
        if cfg["llm"].get("openai_reasoning_effort"):
            body["reasoning_effort"] = str(cfg["llm"]["openai_reasoning_effort"])
    else:
        body.update(max_tokens=cfg["llm"]["output_cap"], temperature=0)
    r = _post(b["base_url"].rstrip("/") + "/chat/completions", body,
              {"authorization": "Bearer " + b["key"]} if b["key"] else {})
    return _array(r["choices"][0]["message"]["content"] or ""), (r.get("usage") or {}).get("prompt_tokens", packet["total"])


def call_claude_cli(b, cfg, packet):
    """Run the official `claude -p` CLI headlessly using its own OAuth credential store (never reads/logs tokens).
    Do NOT pass --bare (which disables OAuth); disable tools, MCPs, user settings/hooks, and session persistence instead."""
    bin_path = _claude_bin()
    if not bin_path:
        raise FileNotFoundError("claude CLI not found on PATH")
    timeout = int(cfg["llm"].get("claude_cli_timeout") or 90)
    cmd = [
        bin_path, "-p",
        "--output-format", "json",
        "--no-session-persistence",
        "--tools", "",
        "--strict-mcp-config",
        "--mcp-config", '{"mcpServers":{}}',
        "--setting-sources", "",
        "--system-prompt", packet["system"],
    ]
    if b.get("model"):
        cmd += ["--model", str(b["model"])]
    r = subprocess.run(cmd, input=packet["user"], capture_output=True, text=True, timeout=timeout)
    if r.returncode != 0:
        raise RuntimeError(f"claude CLI exited {r.returncode}: {(r.stderr or r.stdout).strip()[:160]}")
    raw = (r.stdout or "").strip()
    data = json.loads(raw)
    if isinstance(data, dict):
        if data.get("is_error"):
            raise RuntimeError(str(data.get("result") or "claude CLI returned error")[:160])
        txt = str(data.get("result") or "")
        usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
        billed = int(usage.get("input_tokens") or 0) + int(usage.get("cache_read_input_tokens") or 0) + int(usage.get("cache_creation_input_tokens") or 0)
        return _array(txt), (billed or packet["total"])
    if isinstance(data, list):
        return data, packet["total"]
    raise ValueError("unexpected claude CLI JSON output")


def call_replay(cfg, packet):
    """Canned judge reply (JSON array keyed by row id) from WSL_T3_REPLAY or llm.replay: exercises LLM parsing/validation offline."""
    return json.loads(open(os.environ.get("WSL_T3_REPLAY") or cfg["llm"]["replay"]).read()), 0


CALLS = {"anthropic": call_anthropic, "openai": call_openai, "claude_cli": call_claude_cli}


def _repos(raw, candidates):
    out, seen = [], set()
    for x in (raw if isinstance(raw, list) else [])[:6]:
        try:
            name = str(x.get("repo") or x.get("n") or "").strip()
            key = name.lower()
            if candidates is not None:
                if key not in candidates:
                    continue
                name = candidates[key]
            if not name or key in seen:
                continue
            seen.add(key)
            out.append({"repo": name, "fit": max(0, min(100, int(x.get("fit", x.get("f", 0))))), "how": str(x.get("how") or x.get("h") or "").strip()[:140]})
        except Exception:
            continue
    return out[:3]


def validate(v, cfg, primary="", candidates=None):
    """Normalise one item verdict (accepts compact LLM keys). candidates = {lowercase repo: name} offered for the row: repos outside it are
    dropped and an apply_project left with no valid repo becomes park. Raises ValueError on an unusable verdict."""
    if not isinstance(v, dict):
        raise ValueError("bad verdict")
    v = dict(v)
    verdict = V1.get(v.get("v"), v.get("v")) if "verdict" not in v else v["verdict"]
    if verdict not in VERDICTS:
        raise ValueError("bad verdict")
    a = v.get("artifact") or v.get("a") or {}
    kind = a.get("kind") or a.get("k") or "none"
    raw_targets = v.get("targets") or v.get("t") or []
    clean_targets = [s for s in (str(t).strip()[:80] for t in (raw_targets if isinstance(raw_targets, list) else [])) if s][:4]
    out = {"verdict": verdict, "fit": max(0, min(100, int(v.get("fit", v.get("f", 0))))),
           "category": v.get("category") or v.get("c") or "Other", "primary": v.get("primary") or primary,
           "targets": clean_targets, "summary": str(v.get("summary") or v.get("s") or "").strip(),
           "note": str(v.get("note") or v.get("n") or "").strip(),
           "artifact": {"kind": kind if kind in FORMS else "none", "title": a.get("title") or a.get("t") or "", "body": a.get("body") or a.get("b") or ""}}
    out["repos"] = _repos(v.get("repos", v.get("r")), candidates)
    if verdict == "apply_project" and candidates is not None:
        out["targets"] = [x["repo"] for x in out["repos"]]  # LLM's free-form t is untrusted: only validated repos survive
        if not out["repos"]:
            out.update(verdict="park", fit=min(out["fit"], 35), targets=[], note=(out["note"] + " [apply_project had no valid target repo]").strip())
    elif out["repos"] and not out["targets"]:
        out["targets"] = [x["repo"] for x in out["repos"]]
    elif verdict == "park" and candidates is not None:
        # #20: prevent hallucinated repo names from leaking into park display targets
        out["targets"] = [candidates[t.lower()] for t in out["targets"] if t.lower() in candidates]
    if out["category"] not in cfg["notion"]["categories"]:
        out["category"] = "Other"
    if verdict == "skip" and not (out["summary"] or out["note"]):
        raise ValueError("skip requires a written reason")
    return out


def cands(r):
    if "rp" not in r:
        return None
    return {c["repo"].lower(): c["repo"] for c in r.get("rp") or []}


def judge(cfg, backend, packet, manifest, rows):
    """rows = unseen items. Returns ({item_key: verdict}, llm_tokens_billed, backend_used)."""
    if not rows:
        return {}, 0, "none"
    try:
        b = resolve(cfg, backend)
    except ValueError:  # bad backend name must not crash ingest: heuristic for every row
        b = {"name": "heuristic"}
        bad_backend = True
    else:
        bad_backend = False
    name = b["name"]
    out, billed, used = {}, 0, name
    if bad_backend:
        used = "heuristic (invalid backend)"
    arr = None
    try:
        if name == "replay":
            arr, billed = call_replay(cfg, packet)
        elif name not in OFFLINE:
            if b["key_env"] and not b["key"]:
                raise KeyError(b["key_env"] + " unset")
            arr, billed = CALLS[b["proto"]](b, cfg, packet)
            used = f"{name}:{b['model']}"
    except Exception as e:
        used = f"heuristic ({name} failed: {type(e).__name__})"
    if arr is not None:
        by_id = {int(x.get("i", -1)): x for x in arr if isinstance(x, dict)}
        for r in rows:
            try:
                out[r["item"]["key"]] = validate(by_id[r["id"]], cfg, r["item"]["name"], cands(r))
            except Exception:
                pass  # missing/invalid row -> heuristic below
    for r in rows:
        if r["item"]["key"] not in out:
            out[r["item"]["key"]] = validate(heuristic(manifest, r), cfg, r["item"]["name"])
            if arr is not None:
                out[r["item"]["key"]]["summary"] += " [heuristic fallback for this row]"
    if name == "mock":
        billed = packet["total"]
    return out, billed, used
