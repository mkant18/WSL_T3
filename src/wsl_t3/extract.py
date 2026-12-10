"""Deterministic extraction of repos / skills / MCPs / CLIs / workflow patterns. Zero LLM tokens."""
import re

STOP = {"a", "the", "this", "that", "new", "cool", "custom", "claude", "agent", "agents", "your", "my", "one", "any",
        "every", "each", "an", "first", "second", "great", "best", "own", "same", "whole", "entire", "code", "using",
        "called", "named", "licensed", "based", "powered", "free", "open", "source", "and", "or", "of", "for", "to", "in", "is", "it", "i", "you", "we", "skill", "skills", "mcp", "slash"}
BAD_OWNERS = {"features", "sponsors", "orgs", "topics", "marketplace", "about", "pricing", "login", "settings",
              "collections", "trending", "explore", "enterprise", "readme"}
PATTERNS = {  # keyword -> pattern name
    r"sub-?agents?": "subagents", r"git worktrees?": "git-worktrees", r"plan mode": "plan-mode",
    r"ralph (?:loop|wiggum)": "ralph-loop", r"claude\.md": "claude-md-conventions",
    r"hooks?\b.{0,30}(?:pre|post)": "tool-hooks", r"slash commands?": "slash-commands",
    r"headless mode": "headless-mode", r"agent harness": "minimal-agent-harness", r"context window": "context-hygiene",
}

URL = re.compile(r"https?://[^\s)>\]\"']+")
GH = re.compile(r"github\.com/([\w.-]+)/([\w.-]+)", re.I)
GH_SPOKEN = re.compile(r"github\s+dot\s+com\s+slash\s+([\w.-]+)\s+slash\s+([\w.-]+)", re.I)
GH_BARE = re.compile(r"\b(?:repo|repository|github)\b[\s:,'\"-]*(?:called|named|is|at|link)?[\s:,'\"-]*([\w-]{2,}/[\w.-]{2,})", re.I)
NPX = re.compile(r"\b(?:npx|bunx|pnpm dlx)\s+(?:-y\s+)?(@?[\w][\w./@-]*)", re.I)
INSTALL = re.compile(r"\b(?:pip|pipx|uv tool|npm|brew|cargo)\s+(?:install|i|add)\s+(?:-g\s+|--global\s+)?([@\w][\w./@-]*)", re.I)
UVX = re.compile(r"\buvx\s+([\w][\w./-]*)", re.I)
MCP_ADD = re.compile(r"claude\s+mcp\s+add\s+(?:--\S+\s+)*([\w.-]+)", re.I)
MCP_NAME = re.compile(r"\b([\w-]{3,})\s+mcp(?:\s+server)?\b", re.I)
SKILL_NAMED = re.compile(r"\bskills?\s+(?:called|named)\s+[\"'/`]?([\w-]{3,})", re.I)
SKILL_SLASH = re.compile(r"\bskill\s+called\s+/([\w-]{3,})|(?:built|made|wrote)[^.]{0,40}\bskill\s+(?:called\s+)?/([\w-]{3,})", re.I)
# Named tools with no URL: "it's called X", "First is X", "5. lean-us-law" lists
TOOL_CALLED = re.compile(r"\b(?i:it'?s|is|are|plugin|tool|library|framework|extension|repo|app)\s+(?i:called|named)\s+([A-Z][\w-]+(?: [A-Z][\w-]+)?)")
TOOL_ORD = re.compile(r"\b(?:first|second|third|fourth|fifth|sixth|seventh|eighth|ninth|tenth|finally|number \d+)(?:,)?\s+(?:is\s+)?(?:\w+'s\s+)?([A-Z][\w-]+(?: [A-Z][\w-]+){0,2})", re.I)
TOOL_LIST = re.compile(r"^\s*\d{1,2}[.)]\s+([A-Za-z][\w.-]{2,30}(?: [\w.-]+){0,3})\s*$", re.M)
SKILL_SUFFIX = re.compile(r"[\"'`]([\w-]{3,})[\"'`]\s+skill\b|\b([\w]+-[\w-]+)\s+skill\b", re.I)
SKILL_FILE = re.compile(r"([\w-]+)/SKILL\.md", re.I)


def _clean_repo(owner, name):
    name = re.sub(r"(\.git)?[.,;:)!?]*$", "", name)
    if owner.lower() in BAD_OWNERS or not name:
        return None
    return owner, name


def _snip(text, m, w=70):
    return re.sub(r"\s+", " ", text[max(0, m.start() - w): m.end() + w]).strip()


def extract(text: str) -> list[dict]:
    """text = caption + transcript. Returns ordered, de-duplicated candidates."""
    out, seen = [], set()

    def add(type_, name, url=None, ev=""):
        k = (type_, name.lower())
        if k not in seen and name:
            seen.add(k)
            out.append({"type": type_, "name": name, "url": url, "evidence": ev})

    for rx in (GH, GH_SPOKEN):
        for m in rx.finditer(text):
            r = _clean_repo(m.group(1), m.group(2))
            if r:
                add("repo", f"{r[0]}/{r[1]}", f"https://github.com/{r[0]}/{r[1]}", _snip(text, m))
    for m in GH_BARE.finditer(text):
        o, _, n = m.group(1).partition("/")
        r = _clean_repo(o, n)
        if r and "." not in o:
            add("repo", f"{r[0]}/{r[1]}", f"https://github.com/{r[0]}/{r[1]}", _snip(text, m))
    for m in MCP_ADD.finditer(text):
        add("mcp", m.group(1).rstrip(".-"), None, _snip(text, m))
    for m in MCP_NAME.finditer(text):
        n = m.group(1)
        if n.lower() not in STOP:
            add("mcp", n, None, _snip(text, m))
    for m in SKILL_NAMED.finditer(text):
        if m.group(1).lower() not in STOP:
            add("skill", m.group(1), None, _snip(text, m))
    for m in SKILL_SUFFIX.finditer(text):
        n = m.group(1) or m.group(2)
        if n and not ({p.lower() for p in n.split("-")} & STOP):
            add("skill", n, None, _snip(text, m))
    for m in SKILL_SLASH.finditer(text):
        add("skill", m.group(1) or m.group(2), None, _snip(text, m))
    for m in SKILL_FILE.finditer(text):
        if m.group(1).lower() not in STOP:
            add("skill", m.group(1), None, _snip(text, m))
    for rx in (NPX, UVX, INSTALL):
        for m in rx.finditer(text):
            n = m.group(1).rstrip(".,;")
            if n.lower() not in STOP and len(n) > 2:
                add("cli", n, None, _snip(text, m))
    for rx in (TOOL_CALLED, TOOL_ORD, TOOL_LIST):
        for m in rx.finditer(text):
            n = m.group(1).strip()
            if rx is TOOL_ORD and not n[0].isupper():
                continue
            if n.lower() not in STOP and n.split()[0].lower() not in STOP and len(n) > 2:
                add("tool", n, None, _snip(text, m))
    if "[slide " in text:  # OCR'd carousel: slide headings + repo-ish tokens (noisy, so resolved against GitHub later)
        for m in re.finditer(r"\[slide (\d+)\]\s+((?:[A-Z][\w-]+)(?: [A-Z][\w-]+)?)", text):
            n = m.group(2).strip()
            if m.group(1) != "1" and n.lower() not in STOP and n.split()[0].lower() not in STOP and len(n) > 2:
                add("tool", n, None, "slide heading")
        for m in re.finditer(r"(?<![\w/])([a-z][a-z0-9]{1,}[-_][a-z0-9][a-z0-9_-]{1,})(?![\w/])", text):
            if m.group(1) not in {"e-mail", "well-known", "built-in", "open-source", "so-called"}:
                add("tool", m.group(1), None, "ocr-token")
    for rx, name in PATTERNS.items():
        m = re.search(rx, text, re.I)
        if m:
            add("pattern", name, None, _snip(text, m))
    for m in URL.finditer(text):
        u = m.group(0).rstrip(".,;")
        if "github.com" in u or "instagram.com" in u:
            continue
        add("link", u, u, "")
    repo_bases = {c["name"].split("/")[1].lower() for c in out if c["type"] == "repo"}
    out = [c for c in out if c["type"] == "repo" or c["name"].lower().split("/")[-1].removesuffix("-mcp") not in repo_bases]
    # prefer concrete over noise: repos, skills, mcp, cli, pattern, link
    order = {"repo": 0, "skill": 1, "mcp": 2, "tool": 3, "cli": 4, "pattern": 5, "link": 6}
    out.sort(key=lambda c: order[c["type"]])
    return out


HOT = re.compile(r"\b(claude|skill|mcp|agent|repo|github|install|workflow|prompt|cli|open[- ]source|plugin)\b", re.I)


def digest(caption: str, transcript: str, cands: list[dict], max_tokens: int, count) -> str:
    """Compress to the sentences that matter: caption head + sentences with hits/keywords + opening."""
    sents = [s.strip() for s in re.split(r"(?<=[.!?])\s+", transcript) if s.strip()]
    names = [c["name"].split("/")[-1].lower() for c in cands if c["type"] != "link"]
    score = []
    for i, s in enumerate(sents):
        sc = (3 if any(n in s.lower() for n in names) else 0) + len(HOT.findall(s)) + (2 if i < 2 else 0)
        score.append((sc, i))
    keep = sorted(i for sc, i in sorted(score, reverse=True) if sc > 0)
    cap_line = re.sub(r"\s+", " ", caption).strip()[:400]
    body = "CAPTION: " + cap_line + "\nTRANSCRIPT: " if cap_line else "TRANSCRIPT: "
    chosen = []
    for i in sorted(keep, key=lambda i: -dict((j, s) for s, j in score)[i]):
        trial = body + " ".join(sents[j] for j in sorted(chosen + [i]))
        if count(trial) > max_tokens:
            continue
        chosen.append(i)
    return body + " ".join(sents[j] for j in sorted(chosen))
