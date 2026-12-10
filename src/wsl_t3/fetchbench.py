"""Fetch benchmark: an MCP fetch tool (stdio, e.g. sharp-search in Docker) vs a plain HTTP baseline on a URL list.

  uv run python -m wsl_t3.fetchbench fixtures/blocked_urls.txt --mcp "docker run -i --rm ghcr.io/belluxx/sharp-search-mcp"

Success = real page content (>= MIN_CHARS, no bot-wall marker). Prints per-fetcher n/N plus median seconds; exit 1 if the MCP fetcher
does not beat the baseline by --margin pages (the adoption gate). Needs network and, for sharp-search, a working Docker.
"""
import argparse
import json
import shlex
import statistics
import subprocess
import sys
import time
import urllib.request

MIN_CHARS = 400
WALLS = ("just a moment", "enable javascript", "captcha", "access denied", "verify you are human", "are you a robot", "attention required")


def ok(text) -> bool:
    t = (text or "").strip()
    return len(t) >= MIN_CHARS and not any(w in t[:2000].lower() for w in WALLS)


def baseline(url, timeout=20) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (X11; Linux x86_64)"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read(200_000).decode("utf-8", "replace")
    except Exception:
        return ""


class Mcp:
    def __init__(self, cmd):
        self.p = subprocess.Popen(shlex.split(cmd), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        self.n = 0
        self._rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "wsl-t3-bench", "version": "1"}})
        self.p.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
        self.p.stdin.flush()

    def _rpc(self, method, params):
        self.n += 1
        self.p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": self.n, "method": method, "params": params}) + "\n")
        self.p.stdin.flush()
        while True:
            line = self.p.stdout.readline()
            if not line:
                raise RuntimeError("MCP server closed stdout")
            try:
                m = json.loads(line)
            except ValueError:
                continue
            if m.get("id") == self.n:
                return m

    def fetch(self, url) -> str:
        m = self._rpc("tools/call", {"name": "fetch", "arguments": {"url": url}})
        if "error" in m or m.get("result", {}).get("isError"):
            return ""
        return "".join(c.get("text", "") for c in m["result"].get("content", []))

    def close(self):
        self.p.terminate()


def run(urls, fetchers):
    res = {}
    for name, fn in fetchers.items():
        wins, times = 0, []
        for u in urls:
            t = time.monotonic()
            good = ok(fn(u))
            times.append(time.monotonic() - t)
            wins += good
        res[name] = {"ok": wins, "n": len(urls), "median_s": round(statistics.median(times), 2)}
    return res


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("urls")
    ap.add_argument("--mcp", required=True, help="stdio command of the MCP server exposing a 'fetch' tool")
    ap.add_argument("--margin", type=int, default=3, help="MCP must fetch at least this many more pages than baseline")
    a = ap.parse_args(argv)
    urls = [l.strip() for l in open(a.urls) if l.strip() and not l.startswith("#")]
    mcp = Mcp(a.mcp)
    try:
        res = run(urls, {"baseline_http": baseline, "mcp": mcp.fetch})
    finally:
        mcp.close()
    print(json.dumps(res, indent=2))
    gain = res["mcp"]["ok"] - res["baseline_http"]["ok"]
    print(f"gain={gain} pages (need >= {a.margin}): {'PASS' if gain >= a.margin else 'FAIL'}")
    return 0 if gain >= a.margin else 1


if __name__ == "__main__":
    sys.exit(main())
