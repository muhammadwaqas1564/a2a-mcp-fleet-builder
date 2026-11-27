"""Durable memory in SQLite.

WorkerStore      - one per worker: tasks by task_key + a journal of every LLM call and tool call,
                   so a task interrupted by a crash replays its finished calls instead of repeating them.
CoordinatorStore - jobs and their steps, so an interrupted job resumes where it stopped.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path


class _DB:
    def __init__(self, path: Path, schema: str):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        self.conn().executescript(schema)

    def conn(self) -> sqlite3.Connection:
        c = getattr(self._local, "c", None)
        if c is None:
            c = sqlite3.connect(str(self.path), timeout=30, isolation_level=None, check_same_thread=False)
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA synchronous=FULL")
            c.execute("PRAGMA busy_timeout=30000")
            self._local.c = c
        return c

    def close(self):
        c = getattr(self._local, "c", None)
        if c is not None:
            c.close()
            self._local.c = None

    def tx(self, sql_list):
        """Run several statements atomically."""
        c = self.conn()
        c.execute("BEGIN IMMEDIATE")
        try:
            for sql, args in sql_list:
                c.execute(sql, args)
            c.execute("COMMIT")
        except Exception:
            c.execute("ROLLBACK")
            raise

    def one(self, sql, args=()):
        r = self.conn().execute(sql, args).fetchone()
        return dict(r) if r else None

    def all(self, sql, args=()):
        return [dict(r) for r in self.conn().execute(sql, args).fetchall()]


def _j(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, default=str)


class WorkerStore(_DB):
    SCHEMA = """
    CREATE TABLE IF NOT EXISTS tasks (
        task_key TEXT PRIMARY KEY, a2a_task_id TEXT NOT NULL, context_id TEXT NOT NULL,
        status TEXT NOT NULL, input_json TEXT, result_json TEXT, error TEXT,
        attempts INTEGER NOT NULL DEFAULT 0, created REAL, updated REAL);
    CREATE UNIQUE INDEX IF NOT EXISTS tasks_by_id ON tasks(a2a_task_id);
    CREATE TABLE IF NOT EXISTS journal (
        task_key TEXT NOT NULL, seq INTEGER NOT NULL, kind TEXT NOT NULL,
        request_json TEXT NOT NULL, response_json TEXT NOT NULL, created REAL,
        PRIMARY KEY (task_key, seq));
    """

    def __init__(self, path):
        super().__init__(path, self.SCHEMA)

    def get(self, task_key):
        return self.one("SELECT * FROM tasks WHERE task_key=?", (task_key,))

    def by_id(self, a2a_task_id):
        return self.one("SELECT * FROM tasks WHERE a2a_task_id=?", (a2a_task_id,))

    def start(self, task_key, a2a_task_id, context_id, task_input) -> dict:
        """Create the task (or reopen an interrupted/failed one) and count the attempt."""
        now = time.time()
        self.tx([("INSERT INTO tasks(task_key,a2a_task_id,context_id,status,input_json,attempts,created,updated) "
                  "VALUES(?,?,?,?,?,0,?,?) ON CONFLICT(task_key) DO NOTHING",
                  (task_key, a2a_task_id, context_id, "working", _j(task_input), now, now)),
                 ("UPDATE tasks SET status='working', error=NULL, attempts=attempts+1, updated=? WHERE task_key=?",
                  (now, task_key))])
        return self.get(task_key)

    def finish(self, task_key, status, result=None, error=None):
        self.tx([("UPDATE tasks SET status=?, result_json=?, error=?, updated=? WHERE task_key=?",
                  (status, _j(result) if result is not None else None, error, time.time(), task_key))])

    def journal_get(self, task_key, seq):
        return self.one("SELECT * FROM journal WHERE task_key=? AND seq=?", (task_key, seq))

    def journal_put(self, task_key, seq, kind, request, response):
        self.tx([("INSERT OR REPLACE INTO journal(task_key,seq,kind,request_json,response_json,created) "
                  "VALUES(?,?,?,?,?,?)", (task_key, seq, kind, _j(request), _j(response), time.time()))])

    def journal_truncate(self, task_key, from_seq):
        self.tx([("DELETE FROM journal WHERE task_key=? AND seq>=?", (task_key, from_seq))])

    def journal_count(self, task_key):
        return self.one("SELECT COUNT(*) AS n FROM journal WHERE task_key=?", (task_key,))["n"]


class CoordinatorStore(_DB):
    SCHEMA = """
    CREATE TABLE IF NOT EXISTS jobs (
        job_id TEXT PRIMARY KEY, input TEXT NOT NULL, status TEXT NOT NULL,
        final_json TEXT, error TEXT, created REAL, updated REAL);
    CREATE TABLE IF NOT EXISTS steps (
        job_id TEXT NOT NULL, step_no INTEGER NOT NULL, worker TEXT NOT NULL, round INTEGER NOT NULL,
        task_key TEXT NOT NULL UNIQUE, status TEXT NOT NULL, output_json TEXT, error TEXT,
        a2a_task_id TEXT, created REAL, updated REAL, PRIMARY KEY (job_id, step_no));
    """

    def __init__(self, path):
        super().__init__(path, self.SCHEMA)

    def create_job(self, job_id, text):
        now = time.time()
        self.tx([("INSERT INTO jobs(job_id,input,status,created,updated) VALUES(?,?,?,?,?)",
                  (job_id, text, "running", now, now))])

    def job(self, job_id):
        return self.one("SELECT * FROM jobs WHERE job_id=?", (job_id,))

    def jobs(self, limit=20):
        return self.all("SELECT * FROM jobs ORDER BY created DESC LIMIT ?", (limit,))

    def set_job(self, job_id, status, final=None, error=None):
        self.tx([("UPDATE jobs SET status=?, final_json=COALESCE(?, final_json), error=?, updated=? WHERE job_id=?",
                  (status, _j(final) if final is not None else None, error, time.time(), job_id))])

    def steps(self, job_id):
        return self.all("SELECT * FROM steps WHERE job_id=? ORDER BY step_no", (job_id,))

    def add_step(self, job_id, step_no, worker, rnd, task_key):
        now = time.time()
        self.tx([("INSERT OR IGNORE INTO steps(job_id,step_no,worker,round,task_key,status,created,updated) "
                  "VALUES(?,?,?,?,?,?,?,?)", (job_id, step_no, worker, rnd, task_key, "pending", now, now))])

    def update_step(self, job_id, step_no, status, output=None, error=None, a2a_task_id=None):
        self.tx([("UPDATE steps SET status=?, output_json=COALESCE(?, output_json), error=?, "
                  "a2a_task_id=COALESCE(?, a2a_task_id), updated=? WHERE job_id=? AND step_no=?",
                  (status, _j(output) if output is not None else None, error, a2a_task_id, time.time(),
                   job_id, step_no))])
