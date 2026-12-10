"""Reel -> distinct items (named things AND practices). Deterministic, zero LLM tokens."""
import re

from .extract import HOT, STOP

NAMED = ("repo", "skill", "mcp", "cli")
CTA = re.compile(r"\b(follow (?:me )?for|link in (?:the )?(?:bio|comments?)|comment [\"'“]|subscribe|like and|save this|share this|dm me|"
                 r"tell me in the comments|let me know in the comments)\b", re.I)
CUE = re.compile(r"\b(always|never|every time|make sure|you should|you need to|you can|should|don'?t|do not|instead of|the trick|the key|"
                 r"rule of thumb|start (?:with|by)|before you|after you|once you|i (?:always|usually|run|use|keep|put|write|set|built|made)|"
                 r"stop \w+ing|avoid|try to|keep (?:your|it|the)|only (?:load|use|keep)|ask (?:the model|it|claude)|number (?:one|two|three|\d)|"
                 r"firstly|secondly|thirdly|for beginners|for advanced|advanced)\b", re.I)
LEAD = re.compile(r"^(?:and|so|but|then|now|well|okay|ok|also|firstly|secondly|thirdly|first|second|third|number \w+|honestly|basically|here'?s (?:the )?\w+)[,:]?\s+", re.I)
SYN = {"subagents": "subagent dispatching parallel agents", "git-worktrees": "git worktrees isolated workspace",
       "plan-mode": "plans planning brainstorming spec", "ralph-loop": "loop autonomous iterate", "claude-md-conventions": "claude md instructions conventions",
       "tool-hooks": "hooks pre post tool automation", "slash-commands": "slash commands", "headless-mode": "headless non interactive cli",
       "minimal-agent-harness": "minimal harness tools", "context-hygiene": "context window checkpoint handoff"}


def norm(s):
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")


def key_of(it):
    t = it["type"]
    if t == "repo":
        return "repo:" + it["name"].lower()
    if t == "practice":
        return "practice:" + norm(it["name"])[:60]
    if t == "link":
        return "url:" + (it.get("url") or it["name"]).lower().rstrip("/")
    if t == "mcp":
        return "mcp:" + norm(it["name"])
    return "named:" + norm(it["name"])  # skill / cli / unresolved tool share one namespace


def _sents(text):
    return [s.strip() for s in re.split(r"(?<=[.!?])\s+|\n+", text) if len(s.strip()) > 25]


def _title(s):
    s = re.sub(r"\s+", " ", s).strip()
    m = re.match(r"^(?:if|when|once|before|after|for|while)\b[^,]{3,60},\s+(.{12,})$", s, re.I)  # lead with the main clause
    s = m.group(1) if m else s
    s = re.split(r"[,;:]|\.\s|\s[-–—]\s", s)[0] if len(s.split()) > 9 else s
    for _ in range(2):
        s = LEAD.sub("", s)
    w = s.rstrip(".!?").split()[:9]
    t = " ".join(w)
    return (t[:1].upper() + t[1:]) if t else "Practice"


ENUM = re.compile(r"(?:(?<=[.!?]\s)|^)(?:(?:and|so|then|now)\s+)?(Number (?:one|two|three|four|five|six|\d+)|Firstly|Secondly|Thirdly|Fourthly|First|Second|Third|Fourth|Finally|Lastly)\b(?!\s+(?:is|are)\b)[,.:]?\s+", re.M)


def _clean(s):
    return len(s) >= 25 and len(re.findall(r"\d[\d.,]*", s)) < 2 and not re.search(r"\d\s*(?:seconds?|minutes?|ms|x|%|lines)\b", s) and "[slide" not in s and sum(c.isalpha() or c == " " for c in s) / len(s) > 0.8 and not CTA.search(s)


def enumerated(transcript, strict=False):
    """'Firstly... Secondly... / Number one... Number two...' -> one practice per segment."""
    ms = list(ENUM.finditer(transcript))
    if len(ms) < 2:
        return []
    out = []
    for i, m in enumerate(ms):
        seg = transcript[m.end(): ms[i + 1].start() if i + 1 < len(ms) else len(transcript)]
        ss = [s.strip() for s in re.split(r"(?<=[.!?])\s+", seg) if s.strip()]
        if "github dot com" in seg or "http" in seg or (strict and (not re.search(r"\b(always|never|should|every time|instead of|make sure|don'?t|avoid|stop)\b", " ".join(ss[:2]), re.I) or len(ss[0].split()) < 3)):
            continue
        if any(re.match(r"(?:it|that|this|they|he|she|its)\b", s, re.I) for s in ss[: 2 if len(ss[0].split()) < 4 else 1]):  # describes a tool (roundup entry), not a practice
            continue
        ss = ss[:next((j for j, s in enumerate(ss) if CTA.search(s) or re.match(r"(?:so )?pick one|let'?s keep", s, re.I)), len(ss))]
        if not ss:
            continue
        head = ss[0] if len(ss[0].split()) >= 4 or len(ss) < 2 else ss[0].rstrip(".") + ": " + ss[1]
        desc = " ".join(ss[:3])[:340]
        out.append({"type": "practice", "name": _title(head), "desc": desc, "evidence": desc, "src": "enum"})
    return out


def listed(caption):
    """Numbered lines in the caption ('1. ...') that are statements, not tool names."""
    out = []
    for m in re.finditer(r"^\s*\d{1,2}[.)]\s+(.{20,200})$", caption, re.M):
        s = m.group(1).strip()
        if len(s.split()) >= 5 and _clean(s):
            out.append({"type": "practice", "name": _title(s), "desc": s, "evidence": s, "src": "list"})
    return out


def practices(caption, transcript, cands, k=4, roundup=False):
    """Practice items: enumerated segments, caption lists, named patterns, top cue sentences. Never tool names.
    Roundup reels (>=3 named tools) yield none: their sentences describe the tools, which are already items."""
    out = enumerated(transcript, strict=roundup) + ([] if roundup else listed(caption))
    if roundup:
        return out[:k]
    for c in cands:
        if c["type"] == "pattern" and len(out) < k:
            out.append({"type": "practice", "name": c["name"], "desc": c["evidence"], "evidence": c["evidence"], "src": "pattern"})
    if len(out) >= 2:
        return out[:k]
    sents = [s for s in _sents(caption + "\n" + transcript) if _clean(s)]
    names = [c["name"].split("/")[-1].lower() for c in cands if c["type"] in NAMED + ("tool",) and c["name"].lower() not in STOP]
    scored, used = [], set()
    for i, s in enumerate(sents):
        if len(s.split()) < 6 or not CUE.search(s):
            continue
        sc = 2 * len(CUE.findall(s)) + len(HOT.findall(s)) - (3 if any(n and n in s.lower() for n in names) else 0) + (1 if i < 3 else 0)
        if sc >= 2:
            scored.append((sc, i))
    for sc, i in sorted(scored, key=lambda x: (-x[0], x[1])):
        if len(out) >= min(k, 3):
            break
        if any(abs(i - j) <= 1 for j in used):
            continue
        used.add(i)
        desc = sents[i] + ((" " + sents[i + 1]) if i + 1 < len(sents) and len(sents[i]) < 120 else "")
        out.append({"type": "practice", "name": _title(sents[i]), "desc": desc[:300], "evidence": desc[:300], "src": "cue"})
    return out[:k]


def gist(caption, transcript):
    """Fallback so a reel never yields nothing: its opening claim as a practice."""
    src = [s for s in _sents(re.sub(r"#\w+", "", caption)) if _clean(s)] or [s for s in _sents(transcript) if _clean(s)]
    if not src:
        return None
    return {"type": "practice", "name": _title(src[0]), "desc": " ".join(src[:2])[:300], "evidence": " ".join(src[:2])[:300], "src": "gist"}


def build(reel, cap=10, reserve=3):
    """Ordered distinct items. status: new | needs_resolution | deferred. Judged items <= cap."""
    cands = reel["candidates"]
    named, unres, seen = [], [], set()
    for c in cands:
        t = c["type"]
        if t in ("pattern",) or (t in ("skill", "tool", "cli") and c["name"].lower() in STOP):
            continue
        it = {"type": t, "name": c["name"], "url": c.get("url"), "evidence": c.get("evidence", ""), "status": "new"}
        if t in ("tool", "link"):
            it["status"] = "needs_resolution"
        it["key"] = key_of(it)
        if it["key"] in seen:
            continue
        seen.add(it["key"])
        (named if it["status"] == "new" else unres).append(it)
    pr = reel.get("practices")
    if pr is None:
        pr = practices(reel["caption"], reel["transcript"], cands, roundup=sum(1 for n in named if n["type"] in NAMED) >= 3)
        if not pr and not named:
            g = gist(reel["caption"], reel["transcript"])
            pr = [g] if g else []
    prs = []
    for p in pr:
        p = dict(p, url=None, status="new")
        p["key"] = key_of(p)
        if p["key"] not in seen:
            seen.add(p["key"])
            prs.append(p)
    keep_p = prs[:max(reserve, cap - len(named))] if len(named) < cap else prs[:min(reserve, len(prs))]
    keep_n = named[:cap - len(keep_p)]
    for it in named[len(keep_n):] + prs[len(keep_p):]:
        it["status"] = "deferred"
    items = keep_n + keep_p + unres + [i for i in named[len(keep_n):] + prs[len(keep_p):]]
    for n, it in enumerate(items):
        it["pos"] = n
    return items
