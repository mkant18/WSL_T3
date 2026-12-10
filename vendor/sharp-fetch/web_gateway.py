"""One MCP, two typed tools. fetch = in-process native fetch.py (no Docker); search = lazy Docker sharp-search (container exists only after the first search).
Schema is a fixed ~150 tokens however many backends we add. Backend failures come back as short, actionable tool errors, never hangs."""
import json
import os
import select
import subprocess
import sys
from collections import OrderedDict

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import fetch  # noqa: E402

PAGE = int(os.environ.get("SHARP_FETCH_PAGE_CHARS", "8000"))
SEARCH_CMD = os.environ.get("WEB_SEARCH_CMD", os.path.join(HERE, "..", "..", "scripts", "sharp-search-mcp"))
TIMEOUT = 60
TOOLS = [
    {"name": "fetch", "description": "Read a URL as Markdown. Use when WebFetch is blocked or empty. Paged: pass the printed offset.",
     "inputSchema": {"type": "object", "properties": {"url": {"type": "string"}, "offset": {"type": "integer"}}, "required": ["url"]},
     "annotations": {"readOnlyHint": True, "openWorldHint": True}},
    {"name": "search", "description": "Web search. Use when WebSearch fails or returns little.",
     "inputSchema": {"type": "object", "properties": {"query": {"type": "string"}, "limit": {"type": "integer"}}, "required": ["query"]},
     "annotations": {"readOnlyHint": True, "openWorldHint": True}},
]
cache = OrderedDict()
backend = None


def get_page(url, offset):
    if url not in cache:
        p = fetch.fetch(url)
        cache[url] = f"# {p['title']}\n\n{p['text']}" if p["title"] else p["text"]
        while len(cache) > 8:
            cache.popitem(last=False)
    text = cache[url]
    if offset >= len(text):
        return f"[end of page: offset {offset} >= length {len(text)}]"
    chunk = text[offset:offset + PAGE]
    end = offset + len(chunk)
    return chunk + (f"\n\n[more: offset={end}]" if end < len(text) else "")


class Backend:
    def __init__(self):
        self.p = subprocess.Popen([SEARCH_CMD], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.n = 0
        self.rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "web-gateway", "version": "1"}})
        self.p.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
        self.p.stdin.flush()

    def rpc(self, method, params):
        self.n += 1
        self.p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": self.n, "method": method, "params": params}) + "\n")
        self.p.stdin.flush()
        while True:
            if not select.select([self.p.stdout], [], [], TIMEOUT)[0]:
                raise RuntimeError(f"search backend silent for {TIMEOUT}s")
            line = self.p.stdout.readline()
            if not line:
                err = self.p.stderr.read()[-300:] if self.p.poll() is not None else ""
                raise RuntimeError(f"search backend exited. {err.strip()}")
            try:
                m = json.loads(line)
            except ValueError:
                continue
            if m.get("id") == self.n:
                return m


def search(query, limit):
    global backend
    if backend is None or backend.p.poll() is not None:
        backend = Backend()
    m = backend.rpc("tools/call", {"name": "search", "arguments": {"query": query, "limit": limit}})
    if "error" in m:
        raise RuntimeError(m["error"].get("message", "search error"))
    r = m["result"]
    text = "".join(c.get("text", "") for c in r.get("content", []))
    if r.get("isError"):
        raise RuntimeError(text)
    return text


def handle(m):
    meth = m.get("method")
    if meth == "initialize":
        return {"protocolVersion": m["params"].get("protocolVersion", "2025-06-18"), "capabilities": {"tools": {}}, "serverInfo": {"name": "web", "version": "1"}}
    if meth == "tools/list":
        return {"tools": TOOLS}
    if meth == "tools/call":
        name, a = m["params"].get("name"), m["params"].get("arguments", {})
        try:
            if name == "fetch":
                out = get_page(a["url"], int(a.get("offset") or 0))
            elif name == "search":
                out = search(a["query"], int(a.get("limit") or 5))
            else:
                raise KeyError(name)
            return {"content": [{"type": "text", "text": out}]}
        except KeyError as e:
            raise
        except Exception as e:  # noqa: BLE001
            hint = " Use the built-in WebSearch instead." if name == "search" else ""
            return {"isError": True, "content": [{"type": "text", "text": f"{name} failed: {str(e)[:300]}.{hint}"}]}
    if meth == "ping":
        return {}
    raise KeyError(meth)


for line in sys.stdin:
    try:
        m = json.loads(line)
    except ValueError:
        continue
    if m.get("id") is None:
        continue
    try:
        out = {"jsonrpc": "2.0", "id": m["id"], "result": handle(m)}
    except KeyError as e:
        out = {"jsonrpc": "2.0", "id": m["id"], "error": {"code": -32601, "message": f"method not found: {e.args[0]}"}}
    print(json.dumps(out), flush=True)
