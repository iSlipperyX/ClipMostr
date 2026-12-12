"""The server's database: one SQLite file (<data>/server.db) in WAL mode, so the web server's threads and the
job processes read and write it at once.

Credits only ever change through `add_credits()`, which writes a ledger row in the same transaction as the
balance: the balance is always the sum of the ledger. A job's price is taken when it's ordered (`charge`) and
the difference given back when it ends (`settle`): a failed or cancelled job costs nothing, and a job never
costs more than it was quoted.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

SCHEMA_VERSION = 1

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS users (
    id TEXT PRIMARY KEY,
    email TEXT NOT NULL UNIQUE COLLATE NOCASE,
    name TEXT NOT NULL DEFAULT '',
    pw_hash TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'member',          -- member | admin
    credits INTEGER NOT NULL DEFAULT 0,
    confirmed INTEGER NOT NULL DEFAULT 0,          -- the email address was confirmed
    free_given INTEGER NOT NULL DEFAULT 0,         -- the free credits were given (once)
    disabled INTEGER NOT NULL DEFAULT 0,
    stripe_customer TEXT NOT NULL DEFAULT '',
    created REAL NOT NULL,
    last_seen REAL NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    csrf TEXT NOT NULL,
    created REAL NOT NULL,
    expires REAL NOT NULL,
    ip TEXT NOT NULL DEFAULT '',
    agent TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS api_keys (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    name TEXT NOT NULL DEFAULT '',
    prefix TEXT NOT NULL,
    key_hash TEXT NOT NULL UNIQUE,
    created REAL NOT NULL,
    last_used REAL NOT NULL DEFAULT 0,
    revoked INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS tokens (                -- email confirmation and password reset links
    token_hash TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    purpose TEXT NOT NULL,                         -- confirm | reset
    expires REAL NOT NULL,
    used INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS invites (
    code TEXT PRIMARY KEY,
    credits INTEGER NOT NULL DEFAULT 0,
    created_by TEXT NOT NULL DEFAULT '',
    used_by TEXT NOT NULL DEFAULT '',
    created REAL NOT NULL,
    expires REAL NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    kind TEXT NOT NULL DEFAULT 'video',            -- video | script (a script to read and edit first)
    status TEXT NOT NULL,                          -- queued | running | done | failed | cancelled
    title TEXT NOT NULL DEFAULT '',
    request TEXT NOT NULL,                         -- the order, as JSON
    estimate TEXT NOT NULL DEFAULT '{}',           -- pricing.Estimate as JSON
    charged INTEGER NOT NULL DEFAULT 0,            -- credits taken when ordered
    cost TEXT NOT NULL DEFAULT '{}',               -- what it really cost to make, as JSON
    final_credits INTEGER NOT NULL DEFAULT 0,      -- credits it cost in the end
    progress REAL NOT NULL DEFAULT 0,
    stage TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL DEFAULT '',                -- the Studio's step
    log TEXT NOT NULL DEFAULT '',                  -- the last lines it wrote
    error TEXT NOT NULL DEFAULT '',
    result TEXT NOT NULL DEFAULT '{}',             -- the video: file, duration, checks, warnings, storyboard
    cache_key TEXT NOT NULL DEFAULT '',
    script_key TEXT NOT NULL DEFAULT '',
    cached_from TEXT NOT NULL DEFAULT '',
    parent TEXT NOT NULL DEFAULT '',               -- the job this one remakes or renders
    cancel INTEGER NOT NULL DEFAULT 0,
    pid INTEGER NOT NULL DEFAULT 0,
    attempts INTEGER NOT NULL DEFAULT 0,
    idem_key TEXT NOT NULL DEFAULT '',
    created REAL NOT NULL,
    started REAL NOT NULL DEFAULT 0,
    finished REAL NOT NULL DEFAULT 0,
    deleted INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS jobs_user ON jobs(user_id, created);
CREATE INDEX IF NOT EXISTS jobs_status ON jobs(status, created);
CREATE INDEX IF NOT EXISTS jobs_cache ON jobs(cache_key);
CREATE INDEX IF NOT EXISTS jobs_script ON jobs(script_key);
CREATE UNIQUE INDEX IF NOT EXISTS jobs_idem ON jobs(user_id, idem_key) WHERE idem_key != '';
CREATE TABLE IF NOT EXISTS ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    delta INTEGER NOT NULL,
    balance INTEGER NOT NULL,
    reason TEXT NOT NULL,                          -- order | refund | purchase | free | admin | invite
    job_id TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    created REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS ledger_user ON ledger(user_id, created);
CREATE TABLE IF NOT EXISTS payments (
    session_id TEXT PRIMARY KEY,                   -- Stripe Checkout Session id
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    pack TEXT NOT NULL,
    credits INTEGER NOT NULL,
    amount INTEGER NOT NULL,                       -- in the currency's smallest unit (cents)
    currency TEXT NOT NULL,
    status TEXT NOT NULL,                          -- open | paid | failed | expired
    created REAL NOT NULL,
    paid REAL NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS stripe_events (id TEXT PRIMARY KEY, type TEXT NOT NULL, received REAL NOT NULL);
CREATE TABLE IF NOT EXISTS rate (key TEXT PRIMARY KEY, count INTEGER NOT NULL, since REAL NOT NULL);
"""

JOB_FIELDS_JSON = ("request", "estimate", "cost", "result")
LOG_KEEP = 60  # lines of a job's log kept


class StoreError(RuntimeError):
    pass


class NotEnoughCredits(StoreError):
    def __init__(self, need: int, have: int):
        super().__init__(f"This costs {need} credits and you have {have}.")
        self.need, self.have = need, have


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


class Store:
    def __init__(self, path: Path | str):
        self.path = str(path)
        self._local = threading.local()
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        db = self.conn()
        db.executescript(SCHEMA)  # runs as its own transaction
        db.execute("INSERT OR IGNORE INTO meta VALUES ('schema', ?)", (str(SCHEMA_VERSION),))

    # ------------------------------------------------------------ connections
    def conn(self) -> sqlite3.Connection:
        db = getattr(self._local, "db", None)
        if db is None:
            db = sqlite3.connect(self.path, timeout=30, isolation_level=None, check_same_thread=False)
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA busy_timeout=30000")
            db.execute("PRAGMA synchronous=NORMAL")
            self._local.db = db
        return db

    @contextmanager
    def tx(self):
        """One transaction (BEGIN IMMEDIATE: it takes the write lock at once, so two can't both read a balance
        and both spend it)."""
        db = self.conn()
        db.execute("BEGIN IMMEDIATE")
        try:
            yield db
        except BaseException:
            db.execute("ROLLBACK")
            raise
        db.execute("COMMIT")

    def one(self, sql: str, args=()) -> dict | None:
        row = self.conn().execute(sql, args).fetchone()
        return dict(row) if row else None

    def all(self, sql: str, args=()) -> list[dict]:
        return [dict(r) for r in self.conn().execute(sql, args).fetchall()]

    def close(self) -> None:
        db = getattr(self._local, "db", None)
        if db is not None:
            db.close()
            self._local.db = None

    # ------------------------------------------------------------ people
    def add_user(self, email: str, pw_hash: str, name: str = "", role: str = "member",
                 confirmed: bool = False) -> dict:
        uid = new_id("u")
        try:
            with self.tx() as db:
                db.execute("INSERT INTO users (id, email, name, pw_hash, role, confirmed, created) VALUES "
                           "(?, ?, ?, ?, ?, ?, ?)", (uid, email.strip().lower(), name.strip()[:80], pw_hash, role,
                                                     int(confirmed), time.time()))
        except sqlite3.IntegrityError as exc:
            raise StoreError("There's already an account with that email address.") from exc
        return self.user(uid)

    def user(self, uid: str) -> dict | None:
        return self.one("SELECT * FROM users WHERE id = ?", (uid,))

    def user_by_email(self, email: str) -> dict | None:
        return self.one("SELECT * FROM users WHERE email = ?", (email.strip().lower(),))

    def update_user(self, uid: str, **values) -> None:
        allowed = {"name", "pw_hash", "role", "confirmed", "disabled", "stripe_customer", "last_seen", "free_given"}
        values = {k: v for k, v in values.items() if k in allowed}
        if not values:
            return
        with self.tx() as db:
            db.execute(f"UPDATE users SET {', '.join(f'{k} = ?' for k in values)} WHERE id = ?",
                       (*values.values(), uid))

    def users(self, query: str = "", limit: int = 200, offset: int = 0) -> list[dict]:
        like = f"%{query.strip()}%"
        return self.all("SELECT * FROM users WHERE email LIKE ? OR name LIKE ? ORDER BY created DESC LIMIT ? OFFSET ?",
                        (like, like, limit, offset))

    def count_users(self) -> int:
        return int(self.conn().execute("SELECT COUNT(*) FROM users").fetchone()[0])

    # ------------------------------------------------------------ credits
    def add_credits(self, uid: str, delta: int, reason: str, *, job_id: str = "", note: str = "",
                    db: sqlite3.Connection | None = None, allow_negative: bool = False) -> int:
        """Change a balance and write its ledger row; returns the new balance. Inside `db`'s transaction when
        given, else in one of its own."""
        def apply(c: sqlite3.Connection) -> int:
            row = c.execute("SELECT credits FROM users WHERE id = ?", (uid,)).fetchone()
            if row is None:
                raise StoreError("No such account.")
            balance = int(row[0]) + int(delta)
            if balance < 0 and not allow_negative:
                raise NotEnoughCredits(-int(delta), int(row[0]))
            c.execute("UPDATE users SET credits = ? WHERE id = ?", (balance, uid))
            c.execute("INSERT INTO ledger (user_id, delta, balance, reason, job_id, note, created) VALUES "
                      "(?, ?, ?, ?, ?, ?, ?)", (uid, int(delta), balance, reason, job_id, note[:200], time.time()))
            return balance
        if db is not None:
            return apply(db)
        with self.tx() as c:
            return apply(c)

    def ledger(self, uid: str, limit: int = 100) -> list[dict]:
        return self.all("SELECT * FROM ledger WHERE user_id = ? ORDER BY id DESC LIMIT ?", (uid, limit))

    # ------------------------------------------------------------ jobs
    def add_job(self, uid: str, request: dict, estimate: dict, charge: int, *, kind: str = "video", title: str = "",
                cache_key: str = "", script_key: str = "", parent: str = "", idem_key: str = "",
                status: str = "queued", result: dict | None = None, cached_from: str = "") -> dict:
        """A new job, its price taken from the balance in the same transaction (NotEnoughCredits when short).
        With an `idem_key` already used by this person, that job is returned instead and nothing is charged."""
        if idem_key:
            found = self.one("SELECT id FROM jobs WHERE user_id = ? AND idem_key = ?", (uid, idem_key))
            if found:
                return self.job(found["id"])
        jid = new_id("j")
        now = time.time()
        with self.tx() as db:
            if charge > 0:
                self.add_credits(uid, -charge, "order", job_id=jid, note=title[:120], db=db)
            db.execute(
                "INSERT INTO jobs (id, user_id, kind, status, title, request, estimate, charged, cache_key, "
                "script_key, parent, idem_key, created, result, cached_from, finished, progress, stage, "
                "final_credits) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (jid, uid, kind, status, title[:200], json.dumps(request), json.dumps(estimate), int(charge),
                 cache_key, script_key, parent, idem_key, now, json.dumps(result or {}), cached_from,
                 now if status == "done" else 0, 1.0 if status == "done" else 0.0,
                 "Done" if status == "done" else "Waiting its turn", int(charge) if status == "done" else 0))
        return self.job(jid)

    def job(self, jid: str) -> dict | None:
        row = self.one("SELECT * FROM jobs WHERE id = ?", (jid,))
        return _decode(row) if row else None

    def jobs(self, uid: str | None = None, *, status: str = "", limit: int = 50, before: float = 0,
             include_deleted: bool = False) -> list[dict]:
        where, args = [], []
        if uid:
            where.append("user_id = ?")
            args.append(uid)
        if status:
            where.append("status = ?")
            args.append(status)
        if before:
            where.append("created < ?")
            args.append(before)
        if not include_deleted:
            where.append("deleted = 0")
        sql = "SELECT * FROM jobs" + (" WHERE " + " AND ".join(where) if where else "") + \
              " ORDER BY created DESC LIMIT ?"
        return [_decode(r) for r in self.all(sql, (*args, limit))]

    def update_job(self, jid: str, **values) -> None:
        for k in JOB_FIELDS_JSON:
            if k in values and not isinstance(values[k], str):
                values[k] = json.dumps(values[k])
        if not values:
            return
        with self.tx() as db:
            db.execute(f"UPDATE jobs SET {', '.join(f'{k} = ?' for k in values)} WHERE id = ?", (*values.values(), jid))

    def append_log(self, jid: str, line: str) -> None:
        with self.tx() as db:
            row = db.execute("SELECT log FROM jobs WHERE id = ?", (jid,)).fetchone()
            if row is None:
                return
            lines = (row[0].splitlines() if row[0] else []) + [line.replace("\n", " ")[:400]]
            db.execute("UPDATE jobs SET log = ? WHERE id = ?", ("\n".join(lines[-LOG_KEEP:]), jid))

    def claim_next(self, running_by_user: dict[str, int], max_per_user_running: int = 1) -> dict | None:
        """The next job to run, fairly: the oldest waiting job of whoever has the fewest running now."""
        with self.tx() as db:
            rows = db.execute("SELECT id, user_id, created FROM jobs WHERE status = 'queued' AND cancel = 0 "
                              "ORDER BY created LIMIT 200").fetchall()
            if not rows:
                return None
            pick = min(rows, key=lambda r: (running_by_user.get(r["user_id"], 0), r["created"]))
            if running_by_user.get(pick["user_id"], 0) >= max_per_user_running and \
                    any(running_by_user.get(r["user_id"], 0) < max_per_user_running for r in rows):
                pick = min((r for r in rows if running_by_user.get(r["user_id"], 0) < max_per_user_running),
                           key=lambda r: r["created"])
            db.execute("UPDATE jobs SET status = 'running', started = ?, attempts = attempts + 1, "
                       "stage = 'Starting' WHERE id = ? AND status = 'queued'", (time.time(), pick["id"]))
        return self.job(pick["id"])

    def settle(self, jid: str, status: str, *, final_credits: int | None = None, error: str = "",
               result: dict | None = None, cost: dict | None = None) -> dict:
        """End a job: done (charged `final_credits`, never more than taken, the rest given back), or failed /
        cancelled (all given back). Settling twice does nothing the second time."""
        with self.tx() as db:
            row = db.execute("SELECT * FROM jobs WHERE id = ?", (jid,)).fetchone()
            if row is None:
                raise StoreError("No such job.")
            if row["status"] in ("done", "failed", "cancelled"):
                return _decode(dict(row))
            charged = int(row["charged"])
            final = 0 if status != "done" else min(charged, max(0, int(final_credits if final_credits is not None
                                                                         else charged)))
            back = charged - final
            if back > 0:
                self.add_credits(row["user_id"], back, "refund", job_id=jid,
                                 note={"done": "cost less than quoted", "failed": "the video couldn't be made",
                                       "cancelled": "cancelled"}.get(status, status), db=db)
            values = {"status": status, "final_credits": final, "finished": time.time(), "pid": 0}
            if status == "done":
                values |= {"progress": 1.0, "stage": "Done"}
            elif status == "cancelled":
                values["stage"] = "Cancelled"
            else:
                values["stage"] = "Couldn't be made"
            if error:
                values["error"] = error[:2000]
            if result is not None:
                values["result"] = json.dumps(result)
            if cost is not None:
                values["cost"] = json.dumps(cost)
            db.execute(f"UPDATE jobs SET {', '.join(f'{k} = ?' for k in values)} WHERE id = ?", (*values.values(), jid))
        return self.job(jid)

    def active_count(self, uid: str) -> int:
        return int(self.conn().execute("SELECT COUNT(*) FROM jobs WHERE user_id = ? AND status IN ('queued', "
                                       "'running')", (uid,)).fetchone()[0])

    def started_since(self, uid: str, since: float) -> int:
        return int(self.conn().execute("SELECT COUNT(*) FROM jobs WHERE user_id = ? AND created >= ? AND "
                                       "cached_from = ''", (uid, since)).fetchone()[0])

    def find_cached(self, cache_key: str, max_age: float) -> dict | None:
        row = self.one("SELECT * FROM jobs WHERE cache_key = ? AND status = 'done' AND kind = 'video' AND "
                       "cached_from = '' AND finished >= ? ORDER BY finished DESC LIMIT 1",
                       (cache_key, time.time() - max_age))
        return _decode(row) if row else None

    def find_script(self, script_key: str, max_age: float) -> dict | None:
        row = self.one("SELECT * FROM jobs WHERE script_key = ? AND status = 'done' AND finished >= ? "
                       "ORDER BY finished DESC LIMIT 1", (script_key, time.time() - max_age))
        return _decode(row) if row else None

    # ------------------------------------------------------------ rate limits
    def hit(self, key: str, limit: int, window: float) -> bool:
        """Count one attempt at `key`; False once there have been `limit` in the current `window` seconds."""
        now = time.time()
        with self.tx() as db:
            row = db.execute("SELECT count, since FROM rate WHERE key = ?", (key,)).fetchone()
            if row is None or now - row["since"] >= window:
                db.execute("INSERT OR REPLACE INTO rate VALUES (?, 1, ?)", (key, now))
                return True
            if row["count"] >= limit:
                return False
            db.execute("UPDATE rate SET count = count + 1 WHERE key = ?", (key,))
            return True

    # ------------------------------------------------------------ figures for the admin page
    def stats(self, since: float) -> dict:
        c = self.conn()
        jobs = {r[0]: r[1] for r in c.execute("SELECT status, COUNT(*) FROM jobs WHERE created >= ? GROUP BY status",
                                               (since,))}
        sold = c.execute("SELECT COALESCE(SUM(amount), 0), COUNT(*) FROM payments WHERE status = 'paid' AND "
                         "paid >= ?", (since,)).fetchone()
        spent = 0.0
        for (cost,) in c.execute("SELECT cost FROM jobs WHERE finished >= ? AND cost != '{}'", (since,)):
            try:
                spent += float(json.loads(cost).get("usd", 0.0))
            except (ValueError, TypeError, AttributeError):
                pass
        users = c.execute("SELECT COUNT(*) FROM users WHERE created >= ?", (since,)).fetchone()[0]
        return {"jobs": jobs, "revenue_cents": int(sold[0]), "payments": int(sold[1]), "cost_usd": round(spent, 4),
                "new_users": int(users)}


def _decode(row: dict) -> dict:
    for k in JOB_FIELDS_JSON:
        try:
            row[k] = json.loads(row.get(k) or "{}")
        except ValueError:
            row[k] = {}
    return row
