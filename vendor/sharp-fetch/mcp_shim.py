import json, sys
sys.path.insert(0, __file__.rsplit("/",1)[0])
import fetch
for line in sys.stdin:
    try: m = json.loads(line)
    except ValueError: continue
    mid, meth = m.get("id"), m.get("method")
    if mid is None: continue
    if meth == "initialize": res = {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}}, "serverInfo": {"name": "native-fetch", "version": "0"}}
    elif meth == "tools/call":
        try:
            p = fetch.fetch(m["params"]["arguments"]["url"]); res = {"content": [{"type": "text", "text": "# %s\n\n%s" % (p["title"], p["text"])}]}
        except Exception as e: res = {"isError": True, "content": [{"type": "text", "text": str(e)}]}
    else: res = {}
    print(json.dumps({"jsonrpc": "2.0", "id": mid, "result": res}), flush=True)
