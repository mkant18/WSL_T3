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
-- v2 (multi-item): one row per distinct item; reel_items = parent -> children (+ "seen again" flag). Additive only.
create table if not exists items(key text primary key, type text, name text, url text, status text, first_reel text,
                                 ts real, data text, verdict text, llm_tokens int, notion_ref text, staged text);
create table if not exists reel_items(reel text, item text, pos int, seen int default 0, primary key(reel, item));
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

    # ---- items (v2)
    def item(self, key):
        r = self._one("select type,name,url,status,first_reel,data,verdict,llm_tokens,notion_ref,staged from items where key=?", key)
        if not r:
            return None
        return dict(key=key, type=r[0], name=r[1], url=r[2], status=r[3], first_reel=r[4], data=json.loads(r[5] or "{}"),
                    verdict=json.loads(r[6]) if r[6] else None, llm_tokens=r[7], notion_ref=r[8], staged=r[9])

    def put_item(self, it, first_reel):
        """Insert a new item row (never overwrites an existing verdict)."""
        self.db.execute("insert or ignore into items(key,type,name,url,status,first_reel,ts,data) values(?,?,?,?,?,?,?,?)",
                        (it["key"], it["type"], it["name"], it.get("url"), it["status"], first_reel, time.time(),
                         json.dumps({k: it.get(k) for k in ("evidence", "desc") if it.get(k)})))
        self.db.commit()

    def set_item(self, key, **f):
        for k in ("verdict",):
            if k in f and not isinstance(f[k], str) and f[k] is not None:
                f[k] = json.dumps(f[k])
        sets = ",".join(f"{k}=?" for k in f)
        self.db.execute(f"update items set {sets} where key=?", (*f.values(), key))
        self.db.commit()

    def link(self, reel, key, pos, seen):
        self.db.execute("insert or replace into reel_items values(?,?,?,?)", (reel, key, pos, int(seen)))
        self.db.commit()

    def reel_items(self, reel):
        rows = self.db.execute("select item,pos,seen from reel_items where reel=? order by pos", (reel,)).fetchall()
        return [dict(self.item(k), pos=p, seen=bool(s)) for k, p, s in rows]

    def seen_in(self, key, exclude=None):
        return [r[0] for r in self.db.execute("select reel from reel_items where item=? and reel!=? order by rowid", (key, exclude or ""))]

    def kv(self, k):
        r = self._one("select v from kv where k=?", k)
        return r[0] if r else None

    def put_kv(self, k, v):
        self.db.execute("insert or replace into kv values(?,?)", (k, v))
        self.db.commit()
