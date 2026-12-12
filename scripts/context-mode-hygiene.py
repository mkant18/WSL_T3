#!/usr/bin/env python3
"""context-mode pilot hygiene: prune idle project DBs, then redact secrets in every remaining DB.

usage: context-mode-hygiene.py [--data-dir DIR] [--retention-days N]
  --data-dir        default $CONTEXT_MODE_DATA_DIR or ~/.local/state/wsl_t3/context-mode-pilot
  --retention-days  default 7; *.db files (except context.db) and their -wal/-shm/-journal sidecars whose
                    newest mtime is older than this are deleted

Fail-open: a data dir that does not exist yet exits 0. Per-DB errors go to stderr and make the exit status 1.
"""
import argparse
import os
import sqlite3
import sys
import time
from pathlib import Path

try:
    from wsl_t3.telemetry import redact_secrets
except ImportError:  # not installed: use the src/ tree this script lives in
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
    from wsl_t3.telemetry import redact_secrets  # noqa: E402

DEFAULT_DATA_DIR = Path(os.environ.get("CONTEXT_MODE_DATA_DIR") or Path.home() / ".local/state/wsl_t3/context-mode-pilot")
SIDECARS = ("-wal", "-shm", "-journal")
KEEP_NAME = "context.db"


def _q(ident: str) -> str:
    return '"' + ident.replace('"', '""') + '"'


def prune(data: Path, days: int) -> list[Path]:
    """Delete idle project DBs (never context.db) and their sidecars. Idle = newest mtime across the set."""
    cutoff = time.time() - days * 86400
    removed: list[Path] = []
    for db in sorted(data.rglob("*.db")):
        if db.name == KEEP_NAME or not db.is_file():
            continue
        group = [db] + [Path(str(db) + s) for s in SIDECARS]
        group = [p for p in group if p.exists()]
        if max(p.stat().st_mtime for p in group) >= cutoff:
            continue
        for p in group:
            p.unlink()
            removed.append(p)
    return removed


def redact_db(path: Path) -> int:
    """Redact string values in every non-internal table in one transaction, then checkpoint + VACUUM.
    Returns the number of cells changed."""
    changed = 0
    conn = sqlite3.connect(str(path), isolation_level=None, timeout=10)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            tables = [r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchall()]
            for table in tables:
                info = conn.execute(f"PRAGMA table_info({_q(table)})").fetchall()
                cols = [r[1] for r in info]
                pk = [r[1] for r in sorted((r for r in info if r[5]), key=lambda r: r[5])]
                try:
                    conn.execute(f"SELECT rowid FROM {_q(table)} LIMIT 0")
                    key = ["rowid"]
                except sqlite3.OperationalError:  # WITHOUT ROWID: address rows by primary key instead
                    key = pk
                if not key:
                    raise sqlite3.DatabaseError(f"table {table}: no rowid and no primary key; cannot redact")
                key_sql = ", ".join(k if k == "rowid" else _q(k) for k in key)
                cur = conn.execute(f"SELECT {key_sql}, {', '.join(_q(c) for c in cols)} FROM {_q(table)}")
                nk = len(key)
                updates = []
                for row in cur:  # fully consumed before any UPDATE runs
                    keyvals = row[:nk]
                    for col, val in zip(cols, row[nk:]):
                        if isinstance(val, str):
                            red = redact_secrets(val)
                            if red != val:
                                updates.append((col, red, keyvals))
                where = " AND ".join(f"{k if k == 'rowid' else _q(k)} IS ?" for k in key)
                for col, red, keyvals in updates:
                    conn.execute(f"UPDATE {_q(table)} SET {_q(col)} = ? WHERE {where}", (red, *keyvals))
                changed += len(updates)
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
        conn.execute("VACUUM")
    finally:
        conn.close()
    return changed


def _chmod_600(db: Path) -> None:
    for p in [db] + [Path(str(db) + s) for s in SIDECARS]:
        if p.exists():
            os.chmod(p, 0o600)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Prune idle context-mode DBs and redact secrets in the rest.")
    ap.add_argument("--data-dir", default=None, help="context-mode data dir (default: $CONTEXT_MODE_DATA_DIR or the pilot state dir)")
    ap.add_argument("--retention-days", type=int, default=7, help="prune project DBs idle longer than this (default 7)")
    ap.add_argument("-q", "--quiet", action="store_true", help="suppress informational stdout")
    ns = ap.parse_args(argv)
    if ns.retention_days < 1:
        ap.error("--retention-days must be >= 1")

    data = Path(ns.data_dir).expanduser() if ns.data_dir else DEFAULT_DATA_DIR
    if not data.is_dir():
        if not ns.quiet:
            print(f"context-mode-hygiene: {data} does not exist yet; nothing to do")
        return 0

    errors = 0
    for db in prune(data, ns.retention_days):
        if not ns.quiet:
            print(f"pruned {db}")

    for db in sorted(data.rglob("*.db")):
        try:
            n = redact_db(db)
            if not ns.quiet:
                print(f"{db}: redacted {n} cell(s)")
        except (sqlite3.Error, OSError) as e:
            errors += 1
            print(f"context-mode-hygiene: {db}: {e}", file=sys.stderr)
        finally:
            try:
                _chmod_600(db)
            except OSError as e:
                errors += 1
                print(f"context-mode-hygiene: chmod {db}: {e}", file=sys.stderr)
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
