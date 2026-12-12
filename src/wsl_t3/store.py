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
-- telemetry (phase 2): incremental session cursors, extracted signals, clusters, audits, patch evals.
create table if not exists session_cursors(path text primary key, host text, project text, model text, inode int,
                                           file_size int, byte_offset int, mtime real,
                                           turn_count int default 0, tool_calls int default 0, tool_errors int default 0,
                                           skills_json text default '[]', tail_state_json text default '{}',
                                           first_ts real, last_ts real, updated_ts real);
create table if not exists signals(id integer primary key autoincrement, session_path text, host text, project text,
                                   model text, ts real, polarity text, trigger_type text,
                                   severity int default 1, confidence real default 0.8,
                                   turn_idx int default 0, struct_tags text default '',
                                   window_text text, window_hash text unique, cluster_id integer);
create index if not exists idx_signals_cluster on signals(cluster_id);
create index if not exists idx_signals_ts on signals(ts);
create table if not exists clusters(id integer primary key autoincrement, polarity text, embedder text,
                                    fingerprint text unique, count int default 0, session_count int default 0,
                                    impact_score real default 0.0, first_ts real, last_ts real,
                                    centroid_blob blob, exemplar_json text default '{}', status text default 'open');
create table if not exists audits(id integer primary key autoincrement, ts real, window_days int, prompt_tokens int,
                                  health_score real, proposals_json text default '[]', notion_ref text);
create table if not exists patch_evals(slug text primary key, applied_ts real, effective_ts real,
                                       cluster_id integer, fingerprint text, lever text,
                                       pre_health real, pre_cluster_rate real, pre_win_rate real,
                                       post_health real, post_cluster_rate real, post_win_rate real,
                                       verdict text);
-- skillopt & self-improvement (phase 3): rejected-edit buffer, optimization runs, skill evals, telemetry labels.
create table if not exists rejected_edits(id integer primary key autoincrement, ts real, pillar text,
                                          target text, epoch int default 1, edit_json text,
                                          score_delta real, gate_reason text);
create index if not exists idx_rejected_target on rejected_edits(pillar, target, epoch);
create table if not exists opt_runs(id integer primary key autoincrement, ts real, pillar text,
                                    target text, epoch int default 1, baseline_score real,
                                    candidate_score real, accepted int default 0, edits_applied int default 0,
                                    tokens_before int, tokens_after int, report_json text);
create table if not exists skill_evals(id integer primary key autoincrement, ts real, skill text,
                                       version_sha text, dev_score real, held_score real,
                                       token_count int, trigger_precision real, trigger_recall real,
                                       no_regression int default 1);
create table if not exists telemetry_labels(id integer primary key autoincrement, ts real,
                                            window_hash text unique, window_text text,
                                            predicted_polarity text, true_polarity text,
                                            true_trigger text, split text default 'dev',
                                            notes text default '');
"""


class Store:
    def __init__(self, cfg):
        self.db = sqlite3.connect(cfg["paths"]["state_dir"] / "wsl_t3.db", timeout=5.0)
        self.db.row_factory = sqlite3.Row
        try:
            self.db.execute("PRAGMA journal_mode=WAL;")
        except sqlite3.DatabaseError:
            pass  # e.g. drvfs (/mnt/c) cannot do WAL; stay on the default journal
        self.db.execute("PRAGMA busy_timeout=5000;")
        self.db.executescript(SCHEMA)

    def commit(self):
        self.db.commit()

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

    # ---- telemetry: session_cursors
    @staticmethod
    def _decode_cursor(r):
        d = dict(r)
        d["skills"] = json.loads(d.get("skills_json") or "[]")
        d["tail_state"] = json.loads(d.get("tail_state_json") or "{}")
        return d

    def cursor(self, path):
        r = self._one("select * from session_cursors where path=?", path)
        return self._decode_cursor(r) if r else None

    def put_cursor(self, c, commit=True):
        skills_json = c.get("skills_json") if isinstance(c.get("skills_json"), str) else json.dumps(c.get("skills", []))
        tail_json = (
            c.get("tail_state_json")
            if isinstance(c.get("tail_state_json"), str)
            else json.dumps(c.get("tail_state", {}))
        )
        self.db.execute(
            """insert or replace into session_cursors(
                path, host, project, model, inode, file_size, byte_offset, mtime,
                turn_count, tool_calls, tool_errors, skills_json, tail_state_json,
                first_ts, last_ts, updated_ts
            ) values(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                c["path"], c.get("host"), c.get("project"), c.get("model"),
                c.get("inode"), c.get("file_size"), c.get("byte_offset"), c.get("mtime"),
                c.get("turn_count", 0), c.get("tool_calls", 0), c.get("tool_errors", 0),
                skills_json, tail_json,
                c.get("first_ts"), c.get("last_ts"), c.get("updated_ts") or time.time(),
            ),
        )
        if commit:
            self.db.commit()

    def count_cursors(self):
        return self._one("select count(*) from session_cursors")[0]

    def cursors(self, since_ts=None):
        if since_ts is not None:
            rows = self.db.execute(
                "select * from session_cursors where coalesce(last_ts, updated_ts)>=? order by last_ts desc",
                (since_ts,),
            ).fetchall()
        else:
            rows = self.db.execute("select * from session_cursors order by last_ts desc").fetchall()
        return [self._decode_cursor(r) for r in rows]

    # ---- telemetry: signals
    def put_signal(self, s, commit=True):
        cur = self.db.execute(
            """insert or ignore into signals(
                session_path, host, project, model, ts, polarity, trigger_type,
                severity, confidence, turn_idx, struct_tags, window_text, window_hash, cluster_id
            ) values(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                s.get("session_path"), s.get("host"), s.get("project"), s.get("model"),
                s.get("ts"), s.get("polarity"), s.get("trigger_type"),
                s.get("severity", 1), s.get("confidence", 0.8),
                s.get("turn_idx", 0), s.get("struct_tags", ""),
                s.get("window_text"), s.get("window_hash"), s.get("cluster_id"),
            ),
        )
        if commit:
            self.db.commit()
        return cur.rowcount > 0

    def count_signals(self):
        return self._one("select count(*) from signals")[0]

    def signals(self, polarity=None, unclustered_only=False, since_ts=None, cluster_id=None):
        clauses, params = [], []
        if polarity is not None:
            clauses.append("polarity=?")
            params.append(polarity)
        if unclustered_only:
            clauses.append("cluster_id is null")
        if since_ts is not None:
            clauses.append("ts>=?")
            params.append(since_ts)
        if cluster_id is not None:
            clauses.append("cluster_id=?")
            params.append(cluster_id)
        where = f"where {' and '.join(clauses)}" if clauses else ""
        rows = self.db.execute(f"select * from signals {where} order by ts asc, id asc", params).fetchall()
        return [dict(r) for r in rows]

    def set_signal_cluster(self, sig_id, cluster_id, commit=True):
        self.db.execute("update signals set cluster_id=? where id=?", (cluster_id, sig_id))
        if commit:
            self.db.commit()

    def clear_signal_clusters(self, commit=True):
        self.db.execute("update signals set cluster_id=null")
        if commit:
            self.db.commit()

    # ---- telemetry: clusters
    @staticmethod
    def _decode_cluster(r):
        d = dict(r)
        d["exemplar"] = json.loads(d.get("exemplar_json") or "{}")
        return d

    def clusters(self, polarity=None, status=None):
        clauses, params = [], []
        if polarity is not None:
            clauses.append("polarity=?")
            params.append(polarity)
        if status is not None:
            clauses.append("status=?")
            params.append(status)
        where = f"where {' and '.join(clauses)}" if clauses else ""
        rows = self.db.execute(f"select * from clusters {where} order by impact_score desc, id asc", params).fetchall()
        return [self._decode_cluster(r) for r in rows]

    def cluster(self, cid):
        r = self._one("select * from clusters where id=?", cid)
        return self._decode_cluster(r) if r else None

    def cluster_by_fp(self, fp):
        r = self._one("select * from clusters where fingerprint=?", fp)
        return self._decode_cluster(r) if r else None

    def upsert_cluster(self, c, commit=True):
        exemplar_json = (
            c.get("exemplar_json")
            if isinstance(c.get("exemplar_json"), str)
            else json.dumps(c.get("exemplar", {}))
        )
        force = 1 if c.get("force_status") else 0
        self.db.execute(
            """insert into clusters(
                polarity, embedder, fingerprint, count, session_count, impact_score,
                first_ts, last_ts, centroid_blob, exemplar_json, status
            ) values(?,?,?,?,?,?,?,?,?,?,?)
            on conflict(fingerprint) do update set
                polarity=excluded.polarity,
                embedder=excluded.embedder,
                count=excluded.count,
                session_count=excluded.session_count,
                impact_score=excluded.impact_score,
                first_ts=excluded.first_ts,
                last_ts=excluded.last_ts,
                centroid_blob=excluded.centroid_blob,
                exemplar_json=excluded.exemplar_json,
                status=case
                    when clusters.status in ('staged','applied','dismissed') and ?=0 then clusters.status
                    else excluded.status
                end""",
            (
                c.get("polarity"), c.get("embedder"), c["fingerprint"],
                c.get("count", 0), c.get("session_count", 0), c.get("impact_score", 0.0),
                c.get("first_ts"), c.get("last_ts"), c.get("centroid_blob"),
                exemplar_json, c.get("status", "open"), force,
            ),
        )
        cid = self._one("select id from clusters where fingerprint=?", c["fingerprint"])[0]
        if commit:
            self.db.commit()
        return cid

    def set_cluster_status(self, cid, status, reason=None, commit=True):
        if reason is not None:
            row = self._one("select exemplar_json from clusters where id=?", cid)
            ex = json.loads((row[0] if row else None) or "{}")
            ex["status_reason"] = reason
            self.db.execute("update clusters set status=?, exemplar_json=? where id=?", (status, json.dumps(ex), cid))
        else:
            self.db.execute("update clusters set status=? where id=?", (status, cid))
        if commit:
            self.db.commit()

    def reset_clusters_for_embedder(self, embedder, commit=True):
        """Drop all clusters when the embedder identity changed; return a snapshot of the ones that carry state
        (non-open status or referenced by a patch_eval) with their member signal ids, so callers can re-map them."""
        mismatch = self._one("select 1 from clusters where embedder!=? limit 1", embedder)
        if not mismatch:
            return []
        snapshot = []
        rows = self.db.execute(
            "select id, fingerprint, status, exemplar_json from clusters where status in ('staged','applied','dismissed') "
            "or id in (select cluster_id from patch_evals where cluster_id is not null)"
        ).fetchall()
        for r in rows:
            ids = [x[0] for x in self.db.execute("select id from signals where cluster_id=?", (r["id"],))]
            ex = json.loads(r["exemplar_json"] or "{}")
            snapshot.append({
                "id": r["id"], "fingerprint": r["fingerprint"], "status": r["status"],
                "status_reason": ex.get("status_reason"), "signal_ids": ids,
            })
        self.db.execute("update signals set cluster_id=null")
        self.db.execute("delete from clusters")
        if commit:
            self.db.commit()
        return snapshot

    def remap_patch_eval_cluster(self, old_id, new_id, fingerprint=None, commit=True):
        self.db.execute(
            "update patch_evals set cluster_id=?, fingerprint=coalesce(?, fingerprint) where cluster_id=?",
            (new_id, fingerprint, old_id),
        )
        if commit:
            self.db.commit()

    # ---- telemetry: audits
    @staticmethod
    def _decode_audit(r):
        d = dict(r)
        d["proposals"] = json.loads(d.get("proposals_json") or "[]")
        return d

    def put_audit(self, window_days, prompt_tokens, health_score, proposals, notion_ref=None, commit=True):
        proposals_json = proposals if isinstance(proposals, str) else json.dumps(proposals)
        cur = self.db.execute(
            "insert into audits(ts, window_days, prompt_tokens, health_score, proposals_json, notion_ref) values(?,?,?,?,?,?)",
            (time.time(), window_days, prompt_tokens, health_score, proposals_json, notion_ref),
        )
        if commit:
            self.db.commit()
        return cur.lastrowid

    def last_audit(self):
        r = self._one("select * from audits order by ts desc, id desc limit 1")
        return self._decode_audit(r) if r else None

    def audits(self, limit=10):
        rows = self.db.execute("select * from audits order by ts desc, id desc limit ?", (limit,)).fetchall()
        return [self._decode_audit(r) for r in rows]

    # ---- telemetry: patch_evals
    def put_patch_eval(self, row, commit=True):
        self.db.execute(
            """insert or replace into patch_evals(
                slug, applied_ts, effective_ts, cluster_id, fingerprint, lever,
                pre_health, pre_cluster_rate, pre_win_rate,
                post_health, post_cluster_rate, post_win_rate, verdict
            ) values(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                row["slug"], row.get("applied_ts"), row.get("effective_ts"),
                row.get("cluster_id"), row.get("fingerprint"), row.get("lever"),
                row.get("pre_health"), row.get("pre_cluster_rate"), row.get("pre_win_rate"),
                row.get("post_health"), row.get("post_cluster_rate"), row.get("post_win_rate"),
                row.get("verdict"),
            ),
        )
        if commit:
            self.db.commit()

    def patch_eval(self, slug):
        r = self._one("select * from patch_evals where slug=?", slug)
        return dict(r) if r else None

    def patch_evals(self):
        rows = self.db.execute("select * from patch_evals order by applied_ts desc, slug asc").fetchall()
        return [dict(r) for r in rows]

    def update_patch_eval(self, slug, commit=True, **fields):
        if not fields:
            return
        sets = ",".join(f"{k}=?" for k in fields)
        self.db.execute(f"update patch_evals set {sets} where slug=?", (*fields.values(), slug))
        if commit:
            self.db.commit()

    # ---- skillopt: rejected_edits, opt_runs, skill_evals, telemetry_labels
    def put_rejected_edit(self, pillar, target, edit, score_delta, gate_reason, epoch=1, commit=True):
        from .telemetry import redact_secrets  # local import: telemetry imports store
        edit_json = redact_secrets(edit if isinstance(edit, str) else json.dumps(edit))
        gate_reason = redact_secrets(str(gate_reason))
        cur = self.db.execute(
            "insert into rejected_edits(ts, pillar, target, epoch, edit_json, score_delta, gate_reason) "
            "values(?,?,?,?,?,?,?)",
            (time.time(), pillar, target, int(epoch), edit_json, float(score_delta), str(gate_reason)),
        )
        if commit:
            self.db.commit()
        return cur.lastrowid

    def rejected_edits(self, pillar=None, target=None, epoch=None, limit=25):
        sql = "select * from rejected_edits where 1=1"
        args = []
        if pillar is not None:
            sql += " and pillar=?"
            args.append(pillar)
        if target is not None:
            sql += " and target=?"
            args.append(target)
        if epoch is not None:
            sql += " and epoch=?"
            args.append(int(epoch))
        sql += " order by ts desc, id desc limit ?"
        args.append(int(limit))
        out = []
        for r in self.db.execute(sql, args).fetchall():
            d = dict(r)
            try:
                d["edit"] = json.loads(d.get("edit_json") or "{}")
            except ValueError:
                d["edit"] = {}
            out.append(d)
        return out

    def put_opt_run(self, row, commit=True):
        rep = row.get("report_json")
        if rep is None:
            rep = json.dumps(row.get("report") or {})
        elif not isinstance(rep, str):
            rep = json.dumps(rep)
        cur = self.db.execute(
            """insert into opt_runs(
                ts, pillar, target, epoch, baseline_score, candidate_score,
                accepted, edits_applied, tokens_before, tokens_after, report_json
            ) values(?,?,?,?,?,?,?,?,?,?,?)""",
            (
                row.get("ts") or time.time(), row["pillar"], row["target"], int(row.get("epoch", 1)),
                row.get("baseline_score"), row.get("candidate_score"),
                int(bool(row.get("accepted", False))), int(row.get("edits_applied", 0)),
                row.get("tokens_before"), row.get("tokens_after"), rep,
            ),
        )
        if commit:
            self.db.commit()
        return cur.lastrowid

    def opt_runs(self, pillar=None, target=None, limit=20):
        sql = "select * from opt_runs where 1=1"
        args = []
        if pillar is not None:
            sql += " and pillar=?"
            args.append(pillar)
        if target is not None:
            sql += " and target=?"
            args.append(target)
        sql += " order by ts desc, id desc limit ?"
        args.append(int(limit))
        out = []
        for r in self.db.execute(sql, args).fetchall():
            d = dict(r)
            try:
                d["report"] = json.loads(d.get("report_json") or "{}")
            except ValueError:
                d["report"] = {}
            out.append(d)
        return out

    def put_skill_eval(self, row, commit=True):
        cur = self.db.execute(
            """insert into skill_evals(
                ts, skill, version_sha, dev_score, held_score, token_count,
                trigger_precision, trigger_recall, no_regression
            ) values(?,?,?,?,?,?,?,?,?)""",
            (
                row.get("ts") or time.time(), row["skill"], row.get("version_sha") or "",
                row.get("dev_score"), row.get("held_score"), row.get("token_count"),
                row.get("trigger_precision"), row.get("trigger_recall"),
                int(bool(row.get("no_regression", True))),
            ),
        )
        if commit:
            self.db.commit()
        return cur.lastrowid

    def skill_evals(self, skill=None, limit=20):
        sql = "select * from skill_evals"
        args = []
        if skill is not None:
            sql += " where skill=?"
            args.append(skill)
        sql += " order by ts desc, id desc limit ?"
        args.append(int(limit))
        return [dict(r) for r in self.db.execute(sql, args).fetchall()]

    def put_telemetry_label(self, row, commit=True):
        self.db.execute(
            """insert or replace into telemetry_labels(
                ts, window_hash, window_text, predicted_polarity,
                true_polarity, true_trigger, split, notes
            ) values(?,?,?,?,?,?,?,?)""",
            (
                row.get("ts") or time.time(), row["window_hash"], row.get("window_text") or "",
                row.get("predicted_polarity") or "", row["true_polarity"],
                row.get("true_trigger") or "", row.get("split") or "dev", row.get("notes") or "",
            ),
        )
        if commit:
            self.db.commit()

    def telemetry_labels(self, split=None):
        sql = "select * from telemetry_labels"
        args = []
        if split is not None:
            sql += " where split=?"
            args.append(split)
        sql += " order by ts desc, id desc"
        return [dict(r) for r in self.db.execute(sql, args).fetchall()]

    def kv_get(self, k, default=None):
        r = self._one("select v from kv where k=?", k)
        return r[0] if r else default

    def kv_set(self, k, v, commit=True):
        self.db.execute("insert or replace into kv(k, v) values(?, ?)", (k, str(v)))
        if commit:
            self.db.commit()
