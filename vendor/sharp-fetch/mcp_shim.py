"""Minimal stdio MCP exposing only 'fetch' (sharp-search's fetch.py). Token-lean: ~60-token tool schema, pages capped at PAGE chars
(~2k tokens) with an offset continuation instead of dumping whole pages; fetched pages cached so continuation costs no network."""
import json
import os
import sys
from collections import OrderedDict

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fetch  # noqa: E402

PAGE = int(os.environ.get("SHARP_FETCH_PAGE_CHARS", "8000"))
TOOLS = [{"name": "fetch", "description": "Fetch a URL as Markdown text. Use when WebFetch is blocked or empty. Long pages are paged; pass the offset it prints.",
          "inputSchema": {"type": "object", "properties": {"url": {"type": "string"}, "offset": {"type": "integer", "minimum": 0}}, "required": ["url"]},
          "annotations": {"readOnlyHint": True, "openWorldHint": True}}]
cache = OrderedDict()


def get(url, offset):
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


def handle(m):
    meth = m.get("method")
    if meth == "initialize":
        return {"protocolVersion": m["params"].get("protocolVersion", "2025-06-18"), "capabilities": {"tools": {}}, "serverInfo": {"name": "sharp-fetch", "version": "1"}}
    if meth == "tools/list":
        return {"tools": TOOLS}
    if meth == "tools/call":
        a = m["params"].get("arguments", {})
        try:
            return {"content": [{"type": "text", "text": get(a["url"], int(a.get("offset") or 0))}]}
        except Exception as e:  # noqa: BLE001
            return {"isError": True, "content": [{"type": "text", "text": str(e)}]}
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
