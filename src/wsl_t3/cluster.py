"""Tier 2 local embeddings & greedy incremental clustering engine (0 LLM tokens)."""
import hashlib
import math
import os
import re
import struct
import zlib
from collections import Counter
from pathlib import Path

from . import manifest

DIM = 512

_STOPWORDS = frozenset({
    "action", "outcome", "user", "followup", "the", "and", "for", "that", "this",
    "with", "from", "you", "your", "are", "was", "were", "have", "has", "had",
    "into", "onto", "about", "just", "here", "there", "please", "note", "bash",
    "edit", "read", "write", "tool", "result", "text", "none",
})

_GENERIC_TRIGGER_WORDS = frozenset({
    "wrong", "no", "not", "error", "err", "failed", "fail", "again", "stop",
    "fix", "undo", "revert", "broken", "issue", "problem", "mistake", "instead",
    "why", "did", "don", "dont", "use", "run", "change",
})

_WORD_RE = re.compile(r"[\w.\-]+")  # unicode-aware (str patterns are UNICODE by default); callers lowercase first


def embedder_key(cfg, resolved: str) -> str:
    """Identity stored on clusters: a different fastembed model (and so dimension) must not reuse old centroids."""
    if resolved == "fastembed":
        return f"fastembed:{cfg.get('telemetry', {}).get('fastembed_model', 'BAAI/bge-small-en-v1.5')}"
    return resolved


_STATUS_RANK = {"dismissed": 1, "staged": 2, "applied": 3}


def _carry_over(st, snapshot: list[dict]) -> None:
    """Map pre-reset clusters onto the rebuilt ones by member-signal majority; keep status and patch_evals links."""
    if not snapshot:
        return
    sig2cid = {s["id"]: s["cluster_id"] for s in st.signals() if s.get("cluster_id") is not None}
    best: dict[int, tuple[str, str | None]] = {}
    for old in snapshot:
        votes = Counter(sig2cid[i] for i in old["signal_ids"] if i in sig2cid)
        if not votes:
            continue
        new_cid = sorted(votes.items(), key=lambda kv: (-kv[1], kv[0]))[0][0]
        new_cl = st.cluster(new_cid)
        st.remap_patch_eval_cluster(old["id"], new_cid, (new_cl or {}).get("fingerprint"), commit=False)
        if _STATUS_RANK.get(old["status"], 0) > _STATUS_RANK.get(best.get(new_cid, ("", None))[0], 0):
            best[new_cid] = (old["status"], old.get("status_reason"))
    for new_cid, (status, reason) in best.items():
        st.set_cluster_status(new_cid, status, reason=reason, commit=False)


def resolve_embedder(cfg, embedder=None) -> str:
    """Resolve active embedder ('tfidf' or 'fastembed') without unintended network calls."""
    tcfg = cfg.get("telemetry", {})
    want = embedder or tcfg.get("embedder", "auto")
    if want == "tfidf":
        return "tfidf"
    if want == "fastembed":
        try:
            import fastembed  # noqa: F401
        except ImportError as exc:
            raise RuntimeError("fastembed requested but not installed") from exc
        return "fastembed"
    if want == "auto":
        try:
            from fastembed import TextEmbedding
        except ImportError:
            return "tfidf"
        allow_dl = bool(tcfg.get("allow_model_download", False))
        cache_dir = Path(os.environ.get("FASTEMBED_CACHE_PATH") or "~/.cache/fastembed").expanduser()
        has_cache = cache_dir.is_dir() and any(cache_dir.iterdir())
        if not (allow_dl or has_cache):
            return "tfidf"
        try:
            model_name = tcfg.get("fastembed_model", "BAAI/bge-small-en-v1.5")
            kwargs = {"model_name": model_name, "cache_dir": str(cache_dir)}
            if not allow_dl:
                kwargs["local_files_only"] = True
            TextEmbedding(**kwargs)
            return "fastembed"
        except Exception:
            return "tfidf"
    raise ValueError(f"Unknown embedder: {want}")


def pack_vec(vec: list[float]) -> bytes:
    """Serialize float vector to little-endian float32 bytes."""
    if not vec:
        return b""
    return struct.pack(f"<{len(vec)}f", *vec)


def unpack_vec(blob: bytes) -> list[float]:
    """Deserialize little-endian float32 bytes to float list."""
    if not blob:
        return []
    return list(struct.unpack(f"<{len(blob) // 4}f", blob))


def _normalize(vec: list[float]) -> list[float]:
    norm = math.sqrt(sum(x * x for x in vec))
    if norm == 0.0:
        return vec
    return [x / norm for x in vec]


def cosine(a: list[float], b: list[float]) -> float:
    """Cosine similarity handling empty or mismatched vectors safely."""
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


def _stem(word: str) -> str:
    """Lightweight suffix stemmer for words > 4 chars."""
    if len(word) <= 4:
        return word
    if len(word) > 5 and word.endswith("ing"):
        return word[:-3]
    if word.endswith("ed"):
        return word[:-2]
    if word.endswith("es"):
        return word[:-2]
    if word.endswith("s"):
        return word[:-1]
    return word


def _extract_stems(text: str) -> list[str]:
    """Extract normalized, stopword-filtered stemmed tokens from text."""
    out = []
    for raw in _WORD_RE.findall((text or "").lower()):
        tok = raw.strip("._-")
        if not tok or tok in _STOPWORDS:
            continue
        st = _stem(tok)
        if st and st not in _STOPWORDS:
            out.append(st)
    return out


def _embed_single_tfidf(sig: dict) -> list[float]:
    """Deterministic, invariant-weight feature-hashed TF embedding for one signal."""
    feats: Counter[str] = Counter()
    weights: dict[str, float] = {}

    def add(feat: str, w: float):
        feats[feat] += 1
        weights[feat] = w

    for tag in (sig.get("struct_tags") or "").split():
        if tag.startswith("host:"):
            continue
        if tag.startswith(("cmd:", "err:", "ext:", "skill:")):
            tag_w = 2.0
        elif tag in ("trigger:git_revert", "trigger:tool_error_loop", "trigger:edit_thrash", "trigger:user_interrupt"):
            tag_w = 1.2
        elif tag.startswith("tool:"):
            tag_w = 0.7
        elif tag in ("trigger:user_correction", "trigger:user_approval_ship"):
            tag_w = 0.3
        else:
            tag_w = 1.0
        add(f"tag:{tag}", tag_w)
        if ":" in tag:
            pfx, key = tag.split(":", 1)
            if pfx in ("cmd", "err", "ext", "skill"):
                for part in re.split(r"[_\-.]+", key.lower()):
                    if part and part not in _STOPWORDS:
                        add(f"tag_part:{pfx}:{_stem(part)}", 1.0)

    raw_tokens = []
    for raw in _WORD_RE.findall((sig.get("window_text") or "").lower()):
        tok = raw.strip("._-")
        if not tok or tok in _STOPWORDS:
            continue
        st = _stem(tok)
        if st and st not in _STOPWORDS:
            raw_tokens.append((tok, st))

    for tok, st in raw_tokens:
        w = 0.35 if (tok in _GENERIC_TRIGGER_WORDS or st in _GENERIC_TRIGGER_WORDS) else 1.4
        add(f"w1:{st}", w)

    for i in range(len(raw_tokens) - 1):
        t1, s1 = raw_tokens[i]
        t2, s2 = raw_tokens[i + 1]
        if (t1 in _GENERIC_TRIGGER_WORDS or s1 in _GENERIC_TRIGGER_WORDS) and (
            t2 in _GENERIC_TRIGGER_WORDS or s2 in _GENERIC_TRIGGER_WORDS
        ):
            w = 0.25
        else:
            w = 0.8
        add(f"w2:{s1}_{s2}", w)

    for tok, _ in raw_tokens:
        if tok in _GENERIC_TRIGGER_WORDS or len(tok) < 2:
            continue
        padded = f"^{tok}$"
        for n in (3, 4, 5):
            if len(padded) >= n:
                for i in range(len(padded) - n + 1):
                    add(f"c{n}:{padded[i : i + n]}", 0.25)

    vec = [0.0] * DIM
    for feat, tf in feats.items():
        w = weights[feat] * (1.0 + math.log(tf))
        h = zlib.crc32(feat.encode("utf-8"))
        idx = h % DIM
        sign = 1.0 if ((h >> 8) & 1) else -1.0
        vec[idx] += sign * w

    return _normalize(vec)


def embed_tfidf(signals: list[dict]) -> list[list[float]]:
    """Batch TF feature-hashed embeddings (identical to single-signal embeddings)."""
    return [_embed_single_tfidf(s) for s in signals]


def embed_fastembed(signals: list[dict], cfg) -> list[list[float]]:
    """Embed signals using fastembed TextEmbedding."""
    if not signals:
        return []
    from fastembed import TextEmbedding

    tcfg = cfg.get("telemetry", {})
    model_name = tcfg.get("fastembed_model", "BAAI/bge-small-en-v1.5")
    cache_dir = Path(os.environ.get("FASTEMBED_CACHE_PATH") or "~/.cache/fastembed").expanduser()
    kwargs = {"model_name": model_name, "cache_dir": str(cache_dir)}
    if not tcfg.get("allow_model_download", False):
        kwargs["local_files_only"] = True  # same cache/offline policy resolve_embedder checked
    model = TextEmbedding(**kwargs)
    texts = [f"{s.get('struct_tags', '')} | {s.get('window_text', '')}" for s in signals]
    return [_normalize([float(x) for x in v]) for v in model.embed(texts)]


def _cluster_metadata(cfg, members: list[dict], polarity: str) -> tuple[str, dict]:
    """Build deterministic 16-char fingerprint and forensic root-cause exemplar metadata."""
    tag_counts: Counter[str] = Counter()
    stem_counts: Counter[str] = Counter()
    tool_members = 0
    hook_signal_members = 0
    skill_hint_members = 0

    for s in members:
        tags = [t for t in (s.get("struct_tags") or "").split() if t and not t.startswith("host:")]
        for t in tags:
            tag_counts[t] += 1
        for st in _extract_stems(s.get("window_text") or ""):
            stem_counts[st] += 1
        has_tool = any(t.startswith("tool:") for t in tags)
        has_hook_sig = any(
            t.startswith(("cmd:", "err:"))
            or t in ("trigger:git_revert", "trigger:tool_error_loop", "trigger:edit_thrash")
            for t in tags
        )
        has_skill_hint = has_tool or any(
            t.startswith("skill:") or t == "trigger:user_correction" for t in tags
        )
        if has_tool:
            tool_members += 1
        if has_hook_sig:
            hook_signal_members += 1
        if has_skill_hint:
            skill_hint_members += 1

    top3_tags = sorted(t for t, _ in sorted(tag_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:3])
    top4_stems = sorted(st for st, _ in sorted(stem_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:4])
    fp_raw = "|".join([polarity, *top3_tags, *top4_stems])
    fingerprint = hashlib.sha256(fp_raw.encode("utf-8")).hexdigest()[:16]

    n = len(members)
    if polarity == "WIN":
        recommended_lever = "anchor"
        hook_matcher = ""
        trigger_pattern = ""
    else:
        if n > 0 and tool_members >= 0.6 * n and hook_signal_members >= 0.6 * n:
            recommended_lever = "hook"
            edit_thrash_cnt = tag_counts.get("trigger:edit_thrash", 0)
            bash_cnt = sum(
                c for t, c in tag_counts.items()
                if t.startswith(("cmd:", "err:")) or t in ("trigger:git_revert", "trigger:tool_error_loop")
            )
            hook_matcher = "Edit|Write" if edit_thrash_cnt > bash_cnt else "Bash"
            hook_tags = [
                t for t, _ in sorted(tag_counts.items(), key=lambda kv: (-kv[1], kv[0]))
                if t.startswith(("cmd:", "err:"))
                or t in ("trigger:git_revert", "trigger:tool_error_loop", "trigger:edit_thrash")
            ]
            trigger_pattern = ", ".join(hook_tags[:4])
        elif n > 0 and skill_hint_members > n / 2:
            recommended_lever = "skill"
            hook_matcher = ""
            trigger_pattern = ""
        else:
            recommended_lever = "instruction"
            hook_matcher = ""
            trigger_pattern = ""

    top_tags = [t for t, _ in sorted(tag_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:8]]
    exemplars: list[str] = []
    seen_ex: set[str] = set()
    for s in members:
        wt = (s.get("window_text") or "").strip()
        if wt and wt not in seen_ex:
            seen_ex.add(wt)
            exemplars.append(wt)
            if len(exemplars) >= 3:
                break

    projects = sorted({s["project"] for s in members if s.get("project")})
    hosts = sorted({s["host"] for s in members if s.get("host")})
    triggers = sorted({s["trigger_type"] for s in members if s.get("trigger_type")})
    avg_severity = round(sum(s.get("severity", 1) for s in members) / max(n, 1), 2)

    title_src = exemplars[0].splitlines()[0].strip() if exemplars else ""
    if len(title_src) > 80:
        title_src = title_src[:77] + "..."
    title = title_src or f"{polarity}: {', '.join(top_tags[:3]) or fingerprint}"

    summary_text = " ".join([title, *top_tags, *exemplars])
    try:
        skill_overlaps = manifest.overlaps(cfg, summary_text, k=2)
    except Exception:
        skill_overlaps = []

    exemplar = {
        "title": title,
        "exemplars": exemplars,
        "top_tags": top_tags,
        "projects": projects,
        "hosts": hosts,
        "triggers": triggers,
        "recommended_lever": recommended_lever,
        "hook_matcher": hook_matcher,
        "trigger_pattern": trigger_pattern,
        "avg_severity": avg_severity,
        "skill_overlaps": skill_overlaps,
    }
    return fingerprint, exemplar


def cluster_signals(cfg, st, embedder=None, threshold=None) -> dict:
    """Incrementally embed unclustered signals and assign them to polarity-matched clusters."""
    resolved = resolve_embedder(cfg, embedder)
    tcfg = cfg.get("telemetry", {})
    thresh = (
        float(threshold)
        if threshold is not None
        else float(tcfg.get(f"{resolved}_threshold", 0.35 if resolved == "tfidf" else 0.72))
    )

    ekey = embedder_key(cfg, resolved)
    snapshot = st.reset_clusters_for_embedder(ekey, commit=False)
    unclustered = st.signals(unclustered_only=True)
    if unclustered:
        vecs = embed_tfidf(unclustered) if resolved == "tfidf" else embed_fastembed(unclustered, cfg)
    else:
        vecs = []

    by_pol: dict[str, list[dict]] = {}
    for c in st.clusters():
        entry = {
            "cid": c["id"],
            "existing": c,
            "polarity": c["polarity"],
            "centroid": unpack_vec(c.get("centroid_blob") or b""),
            "n": c.get("count") or 0,
            "new_signals": [],
            "touched": False,
        }
        by_pol.setdefault(c["polarity"], []).append(entry)

    for sig, vec in zip(unclustered, vecs):
        pol = sig.get("polarity") or "FRICTION"
        pool = by_pol.setdefault(pol, [])
        best_entry = None
        best_sim = -1.0
        for entry in pool:
            sim = cosine(vec, entry["centroid"])
            if sim > best_sim:
                best_sim = sim
                best_entry = entry

        if best_entry is not None and best_sim >= thresh:
            n = best_entry["n"]
            old_c = best_entry["centroid"]
            if old_c and len(old_c) == len(vec):
                best_entry["centroid"] = _normalize([c * n + v for c, v in zip(old_c, vec)])
            else:
                best_entry["centroid"] = list(vec)
            best_entry["n"] = n + 1
            best_entry["new_signals"].append(sig)
            best_entry["touched"] = True
        else:
            pool.append({
                "cid": None,
                "existing": None,
                "polarity": pol,
                "centroid": list(vec),
                "n": 1,
                "new_signals": [sig],
                "touched": True,
            })

    min_sessions = int(tcfg.get("min_cluster_sessions", 2))
    for pol, pool in by_pol.items():
        for entry in pool:
            if not entry["touched"]:
                continue
            existing = entry["existing"]
            members = (
                st.signals(cluster_id=entry["cid"]) + entry["new_signals"]
                if entry["cid"] is not None
                else entry["new_signals"]
            )
            if not members:
                continue

            session_count = len({s["session_path"] for s in members if s.get("session_path")}) or len(members)
            ts_vals = [s["ts"] for s in members if s.get("ts") is not None]
            first_ts = min(ts_vals) if ts_vals else None
            last_ts = max(ts_vals) if ts_vals else None
            avg_sev = sum(s.get("severity", 1) for s in members) / len(members)
            hosts = {s["host"] for s in members if s.get("host")}
            impact_score = round(session_count * avg_sev * (1.25 if len(hosts) >= 2 else 1.0), 2)

            fp, exemplar = _cluster_metadata(cfg, members, pol)
            if not existing:
                # A new pool entry can hash to the fingerprint of a stored cluster (or of another new
                # entry upserted earlier in this run); merge into it instead of overwriting its stats.
                clash = st.cluster_by_fp(fp)
                if clash is not None:
                    existing = clash
                    entry["cid"] = clash["id"]
                    old_members = st.signals(cluster_id=clash["id"])
                    old_c = unpack_vec(clash.get("centroid_blob") or b"")
                    old_n = len(old_members)
                    if old_c and len(old_c) == len(entry["centroid"]):
                        entry["centroid"] = _normalize(
                            [a * old_n + b * entry["n"] for a, b in zip(old_c, entry["centroid"])]
                        )
                    members = old_members + entry["new_signals"]
                    session_count = len({s["session_path"] for s in members if s.get("session_path")}) or len(members)
                    ts_vals = [s["ts"] for s in members if s.get("ts") is not None]
                    first_ts = min(ts_vals) if ts_vals else None
                    last_ts = max(ts_vals) if ts_vals else None
                    avg_sev = sum(s.get("severity", 1) for s in members) / len(members)
                    hosts = {s["host"] for s in members if s.get("host")}
                    impact_score = round(session_count * avg_sev * (1.25 if len(hosts) >= 2 else 1.0), 2)
                    _, exemplar = _cluster_metadata(cfg, members, pol)
            if existing:
                fp = existing["fingerprint"]
                old_ex = existing.get("exemplar") or {}
                for k in ("status_reason", "dismiss_reason"):
                    if k in old_ex:
                        exemplar[k] = old_ex[k]

            prev_status = (existing or {}).get("status")
            if prev_status in ("staged", "applied", "dismissed"):
                status = prev_status
                force_status = True
            elif pol == "WIN":
                status = "anchor"
                force_status = False
            else:
                status = "candidate" if session_count >= min_sessions else "noise"
                force_status = False

            cid = st.upsert_cluster(
                {
                    "polarity": pol,
                    "embedder": ekey,
                    "fingerprint": fp,
                    "count": len(members),
                    "session_count": session_count,
                    "impact_score": impact_score,
                    "first_ts": first_ts,
                    "last_ts": last_ts,
                    "centroid_blob": pack_vec(entry["centroid"]),
                    "exemplar": exemplar,
                    "status": status,
                    "force_status": force_status,
                },
                commit=False,
            )
            for sig in entry["new_signals"]:
                st.set_signal_cluster(sig["id"], cid, commit=False)

    _carry_over(st, snapshot)
    st.commit()

    final = st.clusters()
    return {
        "embedder": resolved,
        "threshold": thresh,
        "embedded_count": len(unclustered),
        "clusters_total": len(final),
        "candidates": sum(1 for c in final if c["status"] == "candidate"),
        "noise": sum(1 for c in final if c["status"] == "noise"),
        "anchors": sum(1 for c in final if c["status"] == "anchor"),
        "llm_tokens": 0,
    }
