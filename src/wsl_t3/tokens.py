"""Token counting. tiktoken cl100k when available (an estimate for Claude), else a conservative chars/3 bound."""
_enc = None


def count(text: str) -> int:
    global _enc
    if _enc is None:
        try:
            import tiktoken
            _enc = tiktoken.get_encoding("cl100k_base")
        except Exception:
            _enc = False
    return len(_enc.encode(text)) if _enc else -(-len(text) // 3)


def method() -> str:
    count("x")
    return "tiktoken/cl100k_base (estimate for Claude)" if _enc else "chars/3 upper bound (tiktoken unavailable)"


def trim(text: str, limit: int) -> str:
    """Trim to <= limit tokens, preferring line boundaries."""
    if count(text) <= limit:
        return text
    lines = text.splitlines()
    while lines and count("\n".join(lines)) > limit:
        lines.pop()
    out = "\n".join(lines)
    if not out:  # single huge line: cut chars
        lo, hi = 0, len(text)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if count(text[:mid]) <= limit:
                lo = mid
            else:
                hi = mid - 1
        out = text[:lo]
    return out
