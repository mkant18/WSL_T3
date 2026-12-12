"""Local-only shared graph memory (SQLite + FTS5 + recursive CTE traversal) with L0/L1/L2 progressive disclosure.

Shared across all models, agent hosts (Claude Code, Codex, Antigravity, Pi, Hermes via MCP), and wsl-t3 pipelines.
Zero external runtime dependencies, zero outbound network calls, hard secret rejection at the storage boundary.
"""
from __future__ import annotations

import os
import re
import sqlite3
import time
from pathlib import Path
from typing import Any

DEFAULT_DB_PATH = Path.home() / ".local" / "share" / "wsl_t3" / "memory.db"
MAX_L0_SUMMARY_CHARS = 120
MAX_TRAVERSE_DEPTH = 3

# High-confidence secret patterns: any write matching one is rejected outright.
_SECRET_PATTERNS = [
    re.compile(r"\bsk-(?:proj-|ant-|or-v1-)?[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b"),
    re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |PGP |DSA )?PRIVATE KEY-----"),
    re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{20,}\b"),
    re.compile(r"(?i)\b[A-Za-z0-9_-]*?(?:api[_-]?key|auth[_-]?token|access[_-]?token|secret[_-]?key|password|passwd)\s*[:=]\s*['\"]?[^\s'\"]{12,}['\"]?"),
]


class SecretRejectedError(ValueError):
    """Raised when a memory write contains a credential or secret pattern."""


def contains_secret(text: str) -> bool:
    if not text:
        return False
    return any(rx.search(text) for rx in _SECRET_PATTERNS)


def _guard_secrets(*values: str) -> None:
    for v in values:
        if v and contains_secret(str(v)):
            raise SecretRejectedError("refused to store memory containing a secret/credential pattern")


def db_path(override: str | Path | None = None) -> Path:
    if override:
        return Path(override).expanduser()
    env = os.environ.get("WSL_T3_MEMORY_DB", "").strip()
    return Path(env).expanduser() if env else DEFAULT_DB_PATH


def normalize_id(raw: str, entity_type: str = "") -> str:
    s = re.sub(r"[^a-z0-9:._/-]+", "-", (raw or "").strip().lower()).strip("-")
    if not s:
        raise ValueError("entity id/name must be non-empty")
    if ":" not in s and entity_type:
        et = re.sub(r"[^a-z0-9_-]+", "", entity_type.strip().lower())
        if et:
            return f"{et}:{s}"
    return s


class MemoryGraph:
    """SQLite + FTS5 knowledge graph with L0/L1/L2 progressive disclosure."""

    def __init__(self, path: str | Path | None = None):
        self.path = db_path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 5000")
        return conn

    def _init_schema(self) -> None:
        conn = self._connect()
        try:
            with conn:
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS entities (
                        id TEXT PRIMARY KEY,
                        type TEXT NOT NULL,
                        name TEXT NOT NULL,
                        summary TEXT NOT NULL DEFAULT '',
                        scope TEXT NOT NULL DEFAULT 'global',
                        confidence REAL NOT NULL DEFAULT 0.8,
                        valid_from REAL NOT NULL,
                        valid_to REAL,
                        source_host TEXT NOT NULL DEFAULT '',
                        source_session TEXT NOT NULL DEFAULT '',
                        updated_ts REAL NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS relations (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        src_id TEXT NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
                        rel_type TEXT NOT NULL,
                        dst_id TEXT NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
                        weight REAL NOT NULL DEFAULT 1.0,
                        evidence TEXT NOT NULL DEFAULT '',
                        valid_from REAL NOT NULL,
                        valid_to REAL,
                        source_host TEXT NOT NULL DEFAULT '',
                        created_ts REAL NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS observations (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        entity_id TEXT NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
                        fact TEXT NOT NULL,
                        confidence REAL NOT NULL DEFAULT 0.8,
                        valid_from REAL NOT NULL,
                        valid_to REAL,
                        superseded_by INTEGER REFERENCES observations(id),
                        source_host TEXT NOT NULL DEFAULT '',
                        source_session TEXT NOT NULL DEFAULT '',
                        created_ts REAL NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_rel_src ON relations(src_id, rel_type);
                    CREATE INDEX IF NOT EXISTS idx_rel_dst ON relations(dst_id, rel_type);
                    CREATE INDEX IF NOT EXISTS idx_obs_ent ON observations(entity_id);
                    CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts USING fts5(
                        entity_id UNINDEXED,
                        name,
                        summary,
                        facts
                    );
                    """
                )
        finally:
            conn.close()

    def _reindex_entity(self, conn: sqlite3.Connection, entity_id: str) -> None:
        row = conn.execute(
            "SELECT id, name, summary FROM entities WHERE id = ? AND valid_to IS NULL", (entity_id,)
        ).fetchone()
        conn.execute("DELETE FROM memory_fts WHERE entity_id = ?", (entity_id,))
        if not row:
            return
        facts = " ".join(
            r["fact"]
            for r in conn.execute(
                "SELECT fact FROM observations WHERE entity_id = ? AND valid_to IS NULL ORDER BY id DESC LIMIT 50",
                (entity_id,),
            ).fetchall()
        )
        conn.execute(
            "INSERT INTO memory_fts(entity_id, name, summary, facts) VALUES (?, ?, ?, ?)",
            (row["id"], row["name"], row["summary"], facts),
        )

    # ---- Writes ----

    def upsert_entity(
        self,
        name: str,
        entity_type: str = "concept",
        summary: str = "",
        *,
        entity_id: str | None = None,
        scope: str = "global",
        confidence: float = 0.8,
        source_host: str = "",
        source_session: str = "",
    ) -> dict[str, Any]:
        _guard_secrets(name, summary, entity_id or "", scope, entity_type, source_host, source_session)
        eid = normalize_id(entity_id or name, entity_type)
        now = time.time()
        clean_summary = " ".join((summary or "").split())[:400]
        conf = max(0.0, min(1.0, float(confidence)))
        conn = self._connect()
        try:
            with conn:
                conn.execute(
                    """
                    INSERT INTO entities(id, type, name, summary, scope, confidence, valid_from, valid_to, source_host, source_session, updated_ts)
                    VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        type = excluded.type,
                        name = excluded.name,
                        summary = CASE WHEN excluded.summary != '' THEN excluded.summary ELSE entities.summary END,
                        scope = excluded.scope,
                        confidence = excluded.confidence,
                        valid_to = NULL,
                        source_host = CASE WHEN excluded.source_host != '' THEN excluded.source_host ELSE entities.source_host END,
                        source_session = CASE WHEN excluded.source_session != '' THEN excluded.source_session ELSE entities.source_session END,
                        updated_ts = excluded.updated_ts
                    """,
                    (eid, entity_type.strip().lower() or "concept", name.strip(), clean_summary, scope.strip() or "global",
                     conf, now, source_host.strip(), source_session.strip(), now),
                )
                self._reindex_entity(conn, eid)
                row = dict(conn.execute("SELECT * FROM entities WHERE id = ?", (eid,)).fetchone())
            return row
        finally:
            conn.close()

    def add_relation(
        self,
        src_id: str,
        rel_type: str,
        dst_id: str,
        *,
        weight: float = 1.0,
        evidence: str = "",
        source_host: str = "",
    ) -> dict[str, Any]:
        _guard_secrets(src_id, rel_type, dst_id, evidence, source_host)
        rt = re.sub(r"[^a-z0-9_-]+", "_", (rel_type or "").strip().lower()).strip("_")
        if not rt:
            raise ValueError("rel_type must be non-empty")
        now = time.time()
        conn = self._connect()
        try:
            with conn:
                for eid in (src_id, dst_id):
                    if not conn.execute("SELECT 1 FROM entities WHERE id = ?", (eid,)).fetchone():
                        raise ValueError(f"unknown entity_id: {eid!r}; upsert entity first")
                # A relation is activity: keep both endpoints fresh so prune() never drops a live hub.
                conn.execute("UPDATE entities SET updated_ts = ? WHERE id IN (?, ?)", (now, src_id, dst_id))
                existing = conn.execute(
                    "SELECT id FROM relations WHERE src_id = ? AND rel_type = ? AND dst_id = ? AND valid_to IS NULL",
                    (src_id, rt, dst_id),
                ).fetchone()
                if existing:
                    conn.execute(
                        "UPDATE relations SET weight = ?, evidence = CASE WHEN ? != '' THEN ? ELSE evidence END WHERE id = ?",
                        (float(weight), evidence, evidence[:300], existing["id"]),
                    )
                    rid = existing["id"]
                else:
                    cur = conn.execute(
                        """
                        INSERT INTO relations(src_id, rel_type, dst_id, weight, evidence, valid_from, valid_to, source_host, created_ts)
                        VALUES (?, ?, ?, ?, ?, ?, NULL, ?, ?)
                        """,
                        (src_id, rt, dst_id, float(weight), evidence[:300], now, source_host.strip(), now),
                    )
                    rid = cur.lastrowid
                row = dict(conn.execute("SELECT * FROM relations WHERE id = ?", (rid,)).fetchone())
            return row
        finally:
            conn.close()

    def add_observation(
        self,
        entity_id: str,
        fact: str,
        *,
        confidence: float = 0.8,
        source_host: str = "",
        source_session: str = "",
    ) -> dict[str, Any]:
        _guard_secrets(entity_id, fact, source_host, source_session)
        clean_fact = " ".join((fact or "").split()).strip()
        if not clean_fact:
            raise ValueError("fact must be non-empty")
        now = time.time()
        conf = max(0.0, min(1.0, float(confidence)))
        conn = self._connect()
        try:
            # BEGIN IMMEDIATE takes the write lock before the duplicate check, so two writers cannot both miss the dup.
            conn.execute("BEGIN IMMEDIATE")
            try:
                if not conn.execute("SELECT 1 FROM entities WHERE id = ? AND valid_to IS NULL", (entity_id,)).fetchone():
                    raise ValueError(f"unknown entity_id: {entity_id!r}; upsert entity first")
                dup = conn.execute(
                    "SELECT * FROM observations WHERE entity_id = ? AND fact = ? AND valid_to IS NULL",
                    (entity_id, clean_fact),
                ).fetchone()
                if dup:
                    conn.commit()
                    return dict(dup)
                cur = conn.execute(
                    """
                    INSERT INTO observations(entity_id, fact, confidence, valid_from, valid_to, superseded_by, source_host, source_session, created_ts)
                    VALUES (?, ?, ?, ?, NULL, NULL, ?, ?, ?)
                    """,
                    (entity_id, clean_fact, conf, now, source_host.strip(), source_session.strip(), now),
                )
                conn.execute("UPDATE entities SET updated_ts = ? WHERE id = ?", (now, entity_id))
                self._reindex_entity(conn, entity_id)
                row = dict(conn.execute("SELECT * FROM observations WHERE id = ?", (cur.lastrowid,)).fetchone())
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
            return row
        finally:
            conn.close()

    def supersede_observation(
        self,
        obs_id: int,
        new_fact: str,
        *,
        reason: str = "",
        confidence: float = 0.85,
        source_host: str = "",
        source_session: str = "",
    ) -> dict[str, Any]:
        _guard_secrets(new_fact, reason, source_host, source_session)
        clean_fact = " ".join((new_fact or "").split()).strip()
        if not clean_fact:
            raise ValueError("new_fact must be non-empty")
        now = time.time()
        conn = self._connect()
        try:
            with conn:
                old = conn.execute("SELECT * FROM observations WHERE id = ?", (int(obs_id),)).fetchone()
                if not old:
                    raise ValueError(f"unknown observation id: {obs_id}")
                if old["valid_to"] is not None:
                    raise ValueError(f"observation {obs_id} is already superseded; supersede its current successor instead")
                note_fact = f"{clean_fact} [supersedes #{obs_id}: {reason}]" if reason else clean_fact
                cur = conn.execute(
                    """
                    INSERT INTO observations(entity_id, fact, confidence, valid_from, valid_to, superseded_by, source_host, source_session, created_ts)
                    VALUES (?, ?, ?, ?, NULL, NULL, ?, ?, ?)
                    """,
                    (old["entity_id"], note_fact, max(0.0, min(1.0, float(confidence))), now,
                     source_host.strip(), source_session.strip(), now),
                )
                new_id = cur.lastrowid
                conn.execute(
                    "UPDATE observations SET valid_to = ?, superseded_by = ? WHERE id = ?",
                    (now, new_id, int(obs_id)),
                )
                conn.execute("UPDATE entities SET updated_ts = ? WHERE id = ?", (now, old["entity_id"]))
                self._reindex_entity(conn, old["entity_id"])
                return {
                    "superseded_id": int(obs_id),
                    "new_observation": dict(conn.execute("SELECT * FROM observations WHERE id = ?", (new_id,)).fetchone()),
                }
        finally:
            conn.close()

    # ---- L0 / L1 / L2 Progressive-Disclosure Reads ----

    def search(
        self,
        query: str,
        *,
        scope: str | None = None,
        entity_type: str | None = None,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        """L0 read: compact entity index cards (~25-40 tokens each). Never dumps full observation lists."""
        lim = max(1, min(50, int(limit)))
        q = (query or "").strip()
        conn = self._connect()
        try:
            eids: list[str] = []
            if q:
                fts_terms = [re.sub(r"[^a-zA-Z0-9_-]+", "", t) for t in q.split()]
                fts_terms = [t for t in fts_terms if t]
                if fts_terms:
                    fts_q = " OR ".join(f'"{t}"*' for t in fts_terms[:8])
                    try:
                        rows = conn.execute(
                            "SELECT entity_id FROM memory_fts WHERE memory_fts MATCH ? ORDER BY bm25(memory_fts) LIMIT ?",
                            (fts_q, lim * 3),
                        ).fetchall()
                        eids = [r["entity_id"] for r in rows]
                    except sqlite3.OperationalError:
                        eids = []
                if not eids:
                    like = f"%{q}%"
                    rows = conn.execute(
                        "SELECT id FROM entities WHERE valid_to IS NULL AND (id LIKE ? OR name LIKE ? OR summary LIKE ?) ORDER BY updated_ts DESC LIMIT ?",
                        (like, like, like, lim * 3),
                    ).fetchall()
                    eids = [r["id"] for r in rows]
            else:
                rows = conn.execute(
                    "SELECT id FROM entities WHERE valid_to IS NULL ORDER BY updated_ts DESC LIMIT ?",
                    (lim * 3,),
                ).fetchall()
                eids = [r["id"] for r in rows]

            out = []
            for eid in dict.fromkeys(eids):
                r = conn.execute("SELECT * FROM entities WHERE id = ? AND valid_to IS NULL", (eid,)).fetchone()
                if not r:
                    continue
                if scope and r["scope"] != scope:
                    continue
                if entity_type and r["type"] != entity_type.strip().lower():
                    continue
                rc = conn.execute(
                    "SELECT COUNT(*) FROM relations WHERE valid_to IS NULL AND (src_id = ? OR dst_id = ?)",
                    (eid, eid),
                ).fetchone()[0]
                oc = conn.execute(
                    "SELECT COUNT(*) FROM observations WHERE valid_to IS NULL AND entity_id = ?",
                    (eid,),
                ).fetchone()[0]
                out.append({
                    "level": "L0",
                    "id": r["id"],
                    "type": r["type"],
                    "name": r["name"],
                    "summary": (r["summary"] or "")[:MAX_L0_SUMMARY_CHARS],
                    "scope": r["scope"],
                    "rel_count": int(rc),
                    "obs_count": int(oc),
                })
                if len(out) >= lim:
                    break
            return out
        finally:
            conn.close()

    def overview(self, entity_id: str, *, max_obs: int = 5, max_rels: int = 12) -> dict[str, Any]:
        """L1 read: entity card + immediate 1-hop typed relations + top active observations."""
        conn = self._connect()
        try:
            ent = conn.execute("SELECT * FROM entities WHERE id = ?", (entity_id,)).fetchone()
            if not ent:
                raise KeyError(f"unknown entity_id: {entity_id!r}")
            rels = conn.execute(
                """
                SELECT src_id, rel_type, dst_id, weight, evidence
                FROM relations
                WHERE valid_to IS NULL AND (src_id = ? OR dst_id = ?)
                ORDER BY weight DESC, id DESC LIMIT ?
                """,
                (entity_id, entity_id, max(1, min(50, int(max_rels)))),
            ).fetchall()
            obs = conn.execute(
                """
                SELECT id, fact, confidence, source_host
                FROM observations
                WHERE valid_to IS NULL AND entity_id = ?
                ORDER BY confidence DESC, id DESC LIMIT ?
                """,
                (entity_id, max(1, min(50, int(max_obs)))),
            ).fetchall()
            return {
                "level": "L1",
                "entity": {
                    "id": ent["id"],
                    "type": ent["type"],
                    "name": ent["name"],
                    "summary": ent["summary"],
                    "scope": ent["scope"],
                    "confidence": ent["confidence"],
                },
                "relations": [dict(r) for r in rels],
                "observations": [dict(o) for o in obs],
            }
        finally:
            conn.close()

    def traverse(
        self,
        entity_id: str,
        *,
        depth: int = 2,
        rel_types: list[str] | None = None,
        direction: str = "both",
        limit: int = 50,
    ) -> dict[str, Any]:
        """L2 read: recursive CTE multi-hop graph traversal (1..3 hops, cycle-safe)."""
        max_d = max(1, min(MAX_TRAVERSE_DEPTH, int(depth)))
        lim = max(1, min(200, int(limit)))
        direction = (direction or "both").lower()
        if direction not in ("out", "in", "both"):
            raise ValueError("direction must be 'out', 'in', or 'both'")
        rt_filter = [re.sub(r"[^a-z0-9_-]+", "_", r.strip().lower()) for r in (rel_types or []) if r and r.strip()]
        conn = self._connect()
        try:
            if not conn.execute("SELECT 1 FROM entities WHERE id = ? AND valid_to IS NULL", (entity_id,)).fetchone():
                raise KeyError(f"unknown entity_id: {entity_id!r}")

            edge_parts = []
            if direction in ("out", "both"):
                edge_parts.append("SELECT src_id AS a, dst_id AS b, rel_type, weight, evidence, src_id, dst_id FROM relations WHERE valid_to IS NULL")
            if direction in ("in", "both"):
                edge_parts.append("SELECT dst_id AS a, src_id AS b, rel_type, weight, evidence, src_id, dst_id FROM relations WHERE valid_to IS NULL")
            edges_sql = " UNION ALL ".join(edge_parts)
            params: list[Any] = [entity_id, f"|{entity_id}|", max_d]
            rt_clause = ""
            if rt_filter:
                placeholders = ",".join("?" for _ in rt_filter)
                rt_clause = f" AND e.rel_type IN ({placeholders})"
                params.extend(rt_filter)
            params.append(lim)

            sql = f"""
                WITH RECURSIVE
                all_edges(a, b, rel_type, weight, evidence, src_id, dst_id) AS ({edges_sql}),
                walk(node_id, hop, path, rel_type, src_id, dst_id, weight, evidence) AS (
                    SELECT ?, 0, ?, '', '', '', 0.0, ''
                    UNION ALL
                    SELECT e.b, w.hop + 1, w.path || e.b || '|', e.rel_type, e.src_id, e.dst_id, e.weight, e.evidence
                    FROM walk w
                    JOIN all_edges e ON e.a = w.node_id
                    JOIN entities x ON x.id = e.b AND x.valid_to IS NULL
                    WHERE w.hop < ?
                      AND instr(w.path, '|' || e.b || '|') = 0
                      {rt_clause}
                )
                SELECT DISTINCT node_id, hop, rel_type, src_id, dst_id, weight, evidence
                FROM walk
                ORDER BY hop ASC, weight DESC
                LIMIT ?
            """
            rows = conn.execute(sql, params).fetchall()
            node_ids = list(dict.fromkeys(r["node_id"] for r in rows))
            nodes = []
            for nid in node_ids:
                ent = conn.execute("SELECT id, type, name, summary, scope FROM entities WHERE id = ? AND valid_to IS NULL", (nid,)).fetchone()
                if ent:
                    nodes.append(dict(ent))
            edges = []
            seen_edges = set()
            for r in rows:
                if r["hop"] == 0:
                    continue
                ek = (r["src_id"], r["rel_type"], r["dst_id"])
                if ek not in seen_edges:
                    seen_edges.add(ek)
                    edges.append({
                        "src_id": r["src_id"],
                        "rel_type": r["rel_type"],
                        "dst_id": r["dst_id"],
                        "weight": r["weight"],
                        "evidence": r["evidence"],
                        "hop": r["hop"],
                    })
            return {"level": "L2", "root": entity_id, "depth": max_d, "nodes": nodes, "edges": edges}
        finally:
            conn.close()

    def detail(self, entity_id: str, *, include_superseded: bool = False) -> dict[str, Any]:
        """L2 read: full entity metadata, all observations (with provenance), and all relations."""
        conn = self._connect()
        try:
            ent = conn.execute("SELECT * FROM entities WHERE id = ?", (entity_id,)).fetchone()
            if not ent:
                raise KeyError(f"unknown entity_id: {entity_id!r}")
            obs_sql = "SELECT * FROM observations WHERE entity_id = ?" + ("" if include_superseded else " AND valid_to IS NULL") + " ORDER BY id DESC"
            rels = conn.execute(
                "SELECT * FROM relations WHERE valid_to IS NULL AND (src_id = ? OR dst_id = ?) ORDER BY id DESC",
                (entity_id, entity_id),
            ).fetchall()
            return {
                "level": "L2",
                "entity": dict(ent),
                "observations": [dict(o) for o in conn.execute(obs_sql, (entity_id,)).fetchall()],
                "relations": [dict(r) for r in rels],
            }
        finally:
            conn.close()

    def prune(self, *, stale_days: int = 90, dry_run: bool = False) -> dict[str, Any]:
        cutoff = time.time() - max(1, int(stale_days)) * 86400
        conn = self._connect()
        try:
            stale = conn.execute(
                "SELECT id FROM entities WHERE valid_to IS NULL AND updated_ts < ?", (cutoff,)
            ).fetchall()
            ids = [r["id"] for r in stale]
            if not dry_run and ids:
                now = time.time()
                with conn:
                    for eid in ids:
                        conn.execute("UPDATE entities SET valid_to = ? WHERE id = ?", (now, eid))
                        conn.execute(
                            "UPDATE relations SET valid_to = ? WHERE valid_to IS NULL AND (src_id = ? OR dst_id = ?)",
                            (now, eid, eid),
                        )
                        self._reindex_entity(conn, eid)
            return {"stale_days": stale_days, "dry_run": dry_run, "pruned": len(ids), "entity_ids": ids}
        finally:
            conn.close()

    def import_markdown_dir(self, base_dir: Path, *, source_host: str, scope: str = "global") -> dict[str, Any]:
        """Opt-in one-way import of markdown memory notes (e.g. ~/.claude/projects/*/memory or ~/.hermes/memories)."""
        base = Path(base_dir).expanduser()
        imported, skipped_secret = 0, 0
        if not base.is_dir():
            return {"imported": 0, "skipped_secret": 0, "source": str(base)}
        base_resolved = base.resolve()
        for md in sorted(base.rglob("*.md")):
            # Skip symlinks whose target escapes the import dir (e.g. planted links to private files).
            if not md.resolve().is_relative_to(base_resolved):
                continue
            try:
                text = md.read_text(encoding="utf-8", errors="replace").strip()
            except OSError:
                continue
            if not text:
                continue
            if contains_secret(text):
                skipped_secret += 1
                continue
            first_line = next((l.lstrip("# ").strip() for l in text.splitlines() if l.strip()), md.stem)
            source_session = md.relative_to(base).as_posix()
            try:
                ent = self.upsert_entity(
                    name=md.stem,
                    entity_type="note",
                    summary=first_line[:MAX_L0_SUMMARY_CHARS],
                    scope=scope,
                    source_host=source_host,
                )
                self._sync_imported_note(ent["id"], text[:1000], source_host=source_host, source_session=source_session)
            except SecretRejectedError:
                # e.g. a file name carrying a credential pattern: skip this file, keep importing the rest.
                skipped_secret += 1
                continue
            imported += 1
        return {"imported": imported, "skipped_secret": skipped_secret, "source": str(base)}

    def _sync_imported_note(self, entity_id: str, text: str, *, source_host: str, source_session: str) -> None:
        """Make the active observations from one source file equal its current text.

        Observations are keyed by (entity, source_host, source_session=relative file path). An edited note supersedes
        the previous text (no-op when unchanged); a new file is a plain insert.
        """
        clean = " ".join(text.split()).strip()
        conn = self._connect()
        try:
            prior = [dict(r) for r in conn.execute(
                "SELECT id, fact FROM observations WHERE entity_id = ? AND source_host = ? AND source_session = ? AND valid_to IS NULL ORDER BY id",
                (entity_id, source_host.strip(), source_session),
            ).fetchall()]
        finally:
            conn.close()
        if any(p["fact"] == clean for p in prior):
            return
        if not prior:
            self.add_observation(entity_id, clean, source_host=source_host, source_session=source_session)
            return
        for old in prior:
            self.supersede_observation(old["id"], clean, reason="", source_host=source_host, source_session=source_session)

    def stats(self) -> dict[str, Any]:
        conn = self._connect()
        try:
            return {
                "db_path": str(self.path),
                "entities": int(conn.execute("SELECT COUNT(*) FROM entities WHERE valid_to IS NULL").fetchone()[0]),
                "relations": int(conn.execute("SELECT COUNT(*) FROM relations WHERE valid_to IS NULL").fetchone()[0]),
                "observations": int(conn.execute("SELECT COUNT(*) FROM observations WHERE valid_to IS NULL").fetchone()[0]),
                "superseded_observations": int(conn.execute("SELECT COUNT(*) FROM observations WHERE valid_to IS NOT NULL").fetchone()[0]),
            }
        finally:
            conn.close()
