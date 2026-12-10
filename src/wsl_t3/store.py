"""SQLite cache: reels, repo metadata, verdicts. Idempotency lives here."""
import json
import sqlite3
import time

SCHEMA = """
create table if not exists reels(shortcode text primary key, url text, ts real, data text);
create table if not exists repos(key text primary key, ts real, data text);
create table if not exists verdicts(key text primary key, ts real, verdict text, llm_tokens int,
                                    notion_ref text, staged text);
create table if not exists kv(k text primary key, v text);
"""


class Store:
    def __init__(self, cfg):
        self.db = sqlite3.connect(cfg["paths"]["state_dir"] / "wsl_t3.db")
        self.db.executescript(SCHEMA)

    def _one(self, sql, *a):
        r = self.db.execute(sql, a).fetchone()
        return r

    def reel(self, sc):
        r = self._one("select data from reels where shortcode=?", sc)
        return json.loads(r[0]) if r else None

    def put_reel(self, sc, url, data):
        self.db.execute("insert or replace into reels values(?,?,?,?)", (sc, url, time.time(), json.dumps(data)))
        self.db.commit()

    def repo(self, key, ttl=7 * 86400):
        r = self._one("select ts,data from repos where key=?", key)
        return json.loads(r[1]) if r and time.time() - r[0] < ttl else None

    def put_repo(self, key, data):
        self.db.execute("insert or replace into repos values(?,?,?)", (key, time.time(), json.dumps(data)))
        self.db.commit()

    def verdict(self, key):
        r = self._one("select verdict,llm_tokens,notion_ref,staged,ts from verdicts where key=?", key)
        return None if not r else dict(verdict=json.loads(r[0]), llm_tokens=r[1], notion_ref=r[2], staged=r[3], ts=r[4])

    def put_verdict(self, key, verdict, llm_tokens=0, notion_ref=None, staged=None):
        self.db.execute("insert or replace into verdicts values(?,?,?,?,?,?)",
                        (key, time.time(), json.dumps(verdict), llm_tokens, notion_ref, staged))
        self.db.commit()

    def kv(self, k):
        r = self._one("select v from kv where k=?", k)
        return r[0] if r else None

    def put_kv(self, k, v):
        self.db.execute("insert or replace into kv values(?,?)", (k, v))
        self.db.commit()
