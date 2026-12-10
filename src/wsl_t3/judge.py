"""Prompt assembly with a hard token budget, plus judge backends (anthropic | heuristic | mock)."""
import json
import os
import re
import urllib.request

from . import tokens

VERDICTS = ["upgrade_harness", "apply_project", "park", "skip"]
LABELS = {"upgrade_harness": "Upgrade Harness", "apply_project": "Apply to Project", "park": "Park in NSB", "skip": "Skip"}

SYSTEM = (
    "You triage ideas from Instagram Reels/posts for one developer's AI-agent harness and active projects. An idea may be a tool, repo, skill, MCP, plugin, convention, prompting/workflow practice, config change or habit. "
    "You get: HARNESS/PROJECTS manifest, REEL digest, CANDIDATES (GitHub metadata), LOCAL_OVERLAPS (installed skills that look similar). "
    "Pick exactly one verdict: upgrade_harness (improves skills/MCPs/instructions/workflows), apply_project (clearly useful to ONE named active project), "
    "park (interesting, no current fit), skip (hype, duplicates an installed capability, stale/archived, irrelevant). "
    "If no tool is named but the reel teaches a transferable practice, name that practice as primary (category Workflow Pattern) and judge it. Be opinionated: weak fit => park or skip. Never invent facts beyond the input. "
    "Reply with ONLY compact JSON: "
    '{"verdict":"upgrade_harness|apply_project|park|skip","fit":0-100,"category":"Repo|Skill|MCP Server|CLI Tool|Workflow Pattern|Other",'
    '"primary":"<candidate name>","targets":["<harness item or project name>"],"summary":"<=40 words, actionable",'
    '"artifact":{"kind":"skill|config|patch|none","title":"","body":"<=120 words, ready to review"}}'
)


def cand_block(cands, metas, per_readme_chars):
    rows = []
    for c in cands[:4]:
        m = metas.get(c["name"].lower())
        if m and not m.get("error"):
            rd = m.get("readme", "")[:per_readme_chars]
            rows.append(f"- repo {m['full_name']} stars={m.get('stars')} lang={m.get('language')} pushed={m.get('pushed_at')} "
                        f"lic={m.get('license')} archived={m.get('archived', False)} topics={','.join(m.get('topics', []))}: "
                        f"{m.get('description', '')} | README: {rd}")
        elif m:
            rows.append(f"- repo {c['name']} UNAVAILABLE ({m.get('error')})")
        else:
            rows.append(f"- {c['type']} {c['name']}: {c['evidence'][:160]}")
    return "\n".join(rows)


def assemble(cfg, manifest, digest, cands, metas, overlaps):
    L = cfg["llm"]
    b = L["budget"]
    sys_t = tokens.count(SYSTEM)
    man = tokens.trim(manifest, b["manifest"])
    dig = tokens.trim(digest, b["digest"])
    chars = 1200
    while True:
        cb = tokens.trim(cand_block(cands, metas, chars), b["repos"])
        ov = "\n".join("- " + o for o in overlaps)
        user = f"MANIFEST\n{man}\n\nREEL\n{dig}\n\nCANDIDATES\n{cb}\n\nLOCAL_OVERLAPS\n{ov or '(none)'}"
        total = sys_t + tokens.count(user) + 8  # +8 message framing
        if total <= L["max_input_tokens"] or (chars <= 100 and tokens.count(dig) < 60):
            break
        if tokens.count(dig) > 120:
            dig = tokens.trim(dig, int(tokens.count(dig) * 0.85))
        else:
            chars = max(100, int(chars * 0.7))
    parts = {"system": sys_t, "manifest": tokens.count(man), "digest": tokens.count(dig),
             "candidates+repo_meta": tokens.count(cb), "overlaps": tokens.count(ov), "framing": total - sys_t - tokens.count(user)}
    return {"system": SYSTEM, "digest": dig, "user": user, "tokens": parts, "total": total, "method": tokens.method()}


# ---------------------------------------------------------------- backends
CAT = {"tool": "Other", "repo": "Repo", "skill": "Skill", "mcp": "MCP Server", "cli": "CLI Tool", "pattern": "Workflow Pattern"}
HARNESS_TERMS = re.compile(r"\b(skills?|mcp|claude|agents?|subagents?|hooks?|codex|slash commands?)\b")
STACK_WORDS = {"py": ["python"], "node": ["typescript", "javascript", "node"], "rs": ["rust"], "go": ["go"]}


def _projects(manifest):
    out, on = [], False
    for ln in manifest.splitlines():
        if ln.startswith("# ACTIVE"):
            on = True
        elif on and ln.count("|") >= 3:
            n, stack, _, purpose = ln.split("|", 3)
            out.append((n, stack, purpose))
    return out


IDEA_TERMS = re.compile(r"\b(workflows?|prompts?|prompting|conventions?|habits?|process|plugins?|automat\w*|context|memory|rules|claude\.md|agents\.md|hooks?|skills?|agents?|harness|pipeline|setup|template|checklist|review|spec|plan(ning)?|tokens?)\b")


def heuristic(manifest, cands, metas, overlaps, digest=""):
    prim = next((c for c in cands if c["type"] in ("repo", "skill", "mcp", "tool", "cli")), None) or \
        next((c for c in cands if c["type"] == "pattern"), None)
    if not prim:
        hits = IDEA_TERMS.findall((digest or "").lower())
        if len(hits) >= 6:
            top = ", ".join(w for w, _ in __import__("collections").Counter(h[0] for h in hits).most_common(3))
            return _v("park", 35, "Workflow Pattern", "practice: " + top, [], f"No named tool, but the content discusses a transferable practice ({top}); review the digest for a workflow change.")
        return _v("skip", 5, "Other", "-", [], "No tool, repo, skill, pattern or transferable practice found.")
    prim = next((c for c in cands if c["type"] == "repo"), prim)
    for c in cands:  # prefer the first concrete candidate that does not duplicate an installed skill
        if c["type"] in ("repo", "skill", "mcp") and isinstance(overlaps, dict) and not overlaps.get(c["name"]):
            prim = c
            break
    m = metas.get(prim["name"].lower()) or {}
    text = " ".join([prim["name"], prim["evidence"], m.get("description", ""), m.get("readme", ""), " ".join(m.get("topics", []))]).lower()
    cat = CAT[prim["type"]]
    if m.get("error"):
        return _v("skip", 5, cat, prim["name"], [], f"{prim['name']} unavailable on GitHub ({m['error'][:60]}).")
    if m.get("archived"):
        return _v("skip", 10, cat, prim["name"], [], f"{prim['name']} is archived; skip.")
    hs = len(HARNESS_TERMS.findall(text))
    best, bscore = None, 0
    for n, stack, purpose in _projects(manifest):
        words = {w for w in re.findall(r"[a-z]{4,}", (n + " " + purpose).lower())}
        sc = len(words & set(re.findall(r"[a-z]{4,}", text))) + sum(1 for st in stack.split(",") for w in STACK_WORDS.get(st, []) if w in text)
        if sc > bscore:
            best, bscore = n, sc
    ovp = overlaps.get(prim["name"], []) if isinstance(overlaps, dict) else []
    if ovp and prim["type"] in ("skill", "mcp", "tool", "repo"):
        o = ovp[0].split(":")[0]
        base = prim["name"].split("/")[-1].lower()
        exact = o.lower() == base
        return _v("park", 20 if exact else 35, cat, prim["name"], [o],
                  (f"Already installed as skill {o}; nothing to adopt." if exact else f"Overlaps installed skill {o}; compare before adopting {prim['name']}."), prim)
    if prim["type"] == "repo" and best and bscore >= 2 and hs < 4:
        return _v("apply_project", min(85, 45 + 8 * bscore), cat, prim["name"], [best], f"Evaluate {prim['name']} in {best} (shared stack/purpose terms: {bscore}).", prim)
    if prim["type"] == "tool" and not m:
        return _v("park", 30, cat, prim["name"], [], f"{prim['name']} named in the Reel but not found on GitHub; needs a manual look.", prim)
    if prim["type"] in ("skill", "mcp", "pattern") or hs >= 3:
        fit = min(90, 40 + 10 * min(hs, 5))
        if fit >= 60:
            return _v("upgrade_harness", fit, cat, prim["name"], ["skills/MCP harness"], f"Adopt {prim['name']} into the harness; review staged draft.", prim)
    if best and bscore >= 2:
        return _v("apply_project", min(85, 45 + 8 * bscore), cat, prim["name"], [best], f"Evaluate {prim['name']} in {best} (shared stack/purpose terms: {bscore}).", prim)
    if m.get("stars", 0) >= 500:
        return _v("park", 40, cat, prim["name"], [], f"{prim['name']} is popular but has no current fit; park in NSB.", prim)
    return _v("skip", 15, cat, prim["name"], [], f"No fit found for {prim['name']}.", prim)


def _v(verdict, fit, cat, primary, targets, summary, prim=None):
    return {"verdict": verdict, "fit": fit, "category": cat, "primary": primary, "targets": targets,
            "summary": summary, "artifact": {"kind": "none", "title": "", "body": ""}}


def anthropic(cfg, packet):
    key = os.environ["ANTHROPIC_API_KEY"]
    body = {"model": cfg["llm"]["model"], "max_tokens": cfg["llm"]["output_cap"], "system": packet["system"],
            "messages": [{"role": "user", "content": packet["user"]}]}
    req = urllib.request.Request("https://api.anthropic.com/v1/messages", json.dumps(body).encode(),
                                 {"x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"})
    r = json.load(urllib.request.urlopen(req, timeout=60))
    txt = "".join(b.get("text", "") for b in r["content"])
    m = re.search(r"\{.*\}", txt, re.S)
    return json.loads(m.group(0)), r["usage"]["input_tokens"]


def exact_count(cfg, packet):
    """Exact input tokens via the count_tokens endpoint (needs ANTHROPIC_API_KEY)."""
    body = {"model": cfg["llm"]["model"], "system": packet["system"], "messages": [{"role": "user", "content": packet["user"]}]}
    req = urllib.request.Request("https://api.anthropic.com/v1/messages/count_tokens", json.dumps(body).encode(),
                                 {"x-api-key": os.environ["ANTHROPIC_API_KEY"], "anthropic-version": "2023-06-01",
                                  "content-type": "application/json"})
    return json.load(urllib.request.urlopen(req, timeout=30))["input_tokens"]


def validate(v, cfg):
    cats = cfg["notion"]["categories"]
    if not isinstance(v, dict) or v.get("verdict") not in VERDICTS:
        raise ValueError("bad verdict")
    v["fit"] = max(0, min(100, int(v.get("fit", 0))))
    v.setdefault("category", "Other")
    if v["category"] not in cats:
        v["category"] = "Other"
    v["targets"] = [str(t) for t in v.get("targets", [])][:4]
    v.setdefault("summary", "")
    v.setdefault("primary", "")
    v.setdefault("artifact", {"kind": "none", "title": "", "body": ""})
    return v


def judge(cfg, backend, packet, manifest, cands, metas, overlaps):
    dg = packet.get("digest", "")
    """Returns (verdict, llm_tokens_billed, backend_used)."""
    if backend == "auto":
        backend = "anthropic" if os.environ.get("ANTHROPIC_API_KEY") else "heuristic"
    if backend == "anthropic":
        try:
            v, used = anthropic(cfg, packet)
            return validate(v, cfg), used, "anthropic"
        except Exception as e:
            v = heuristic(manifest, cands, metas, overlaps, dg)
            v["summary"] += f" [heuristic fallback: {type(e).__name__}]"
            return validate(v, cfg), 0, "heuristic"
    v = validate(heuristic(manifest, cands, metas, overlaps, dg), cfg)
    return v, (packet["total"] if backend == "mock" else 0), backend
