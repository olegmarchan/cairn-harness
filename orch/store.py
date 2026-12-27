"""Graph store on SQLite: nodes + edges + claims.

Node kinds:   task, session, handoff, decision, attempt, fact, progress, commit, file
Edge kinds:   depends_on (task->task), works_on (session->task), continues (session->session),
              for (handoff|note|commit -> task), by (handoff|note|commit -> session),
              touches (commit->file), scope (task->file)
"""
from __future__ import annotations

import json
import os
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS nodes (
  id TEXT PRIMARY KEY,
  kind TEXT NOT NULL,
  title TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT '',
  body TEXT NOT NULL DEFAULT '',
  data TEXT NOT NULL DEFAULT '{}',
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS nodes_kind ON nodes(kind, status);
CREATE TABLE IF NOT EXISTS edges (
  src TEXT NOT NULL,
  dst TEXT NOT NULL,
  kind TEXT NOT NULL,
  created_at REAL NOT NULL,
  PRIMARY KEY (src, dst, kind)
);
CREATE INDEX IF NOT EXISTS edges_dst ON edges(dst, kind);
CREATE TABLE IF NOT EXISTS claims (
  task_id TEXT PRIMARY KEY,
  owner TEXT NOT NULL,
  session_id TEXT,
  expires_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""

PREFIX = {
    "task": "T", "session": "S", "handoff": "H", "decision": "D",
    "attempt": "A", "fact": "F", "progress": "P",
}
NOTE_KINDS = ("decision", "attempt", "fact", "progress")


class Store:
    def __init__(self, path: str | os.PathLike):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA busy_timeout=30000")
        self.db.executescript(SCHEMA)

    def close(self):
        self.db.close()

    @contextmanager
    def tx(self):
        """Write transaction that takes the lock up front (safe across processes)."""
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield self.db
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    # ---- meta ----
    def get_meta(self, key, default=None):
        r = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return json.loads(r["value"]) if r else default

    def set_meta(self, key, value):
        self.db.execute("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)", (key, json.dumps(value)))

    # ---- nodes / edges ----
    def _next_id(self, kind):
        key = f"seq:{kind}"
        r = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        n = (json.loads(r["value"]) if r else 0) + 1
        self.db.execute("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)", (key, json.dumps(n)))
        return f"{PREFIX[kind]}{n}"

    def add_node(self, kind, title="", status="", body="", data=None, node_id=None):
        now = time.time()
        with self.tx():
            nid = node_id or self._next_id(kind)
            self.db.execute(
                "INSERT INTO nodes(id,kind,title,status,body,data,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)"
                " ON CONFLICT(id) DO UPDATE SET updated_at=excluded.updated_at",
                (nid, kind, title, status, body, json.dumps(data or {}), now, now),
            )
        return nid

    def node(self, nid):
        r = self.db.execute("SELECT * FROM nodes WHERE id=?", (nid,)).fetchone()
        return _row(r)

    def update_node(self, nid, *, status=None, title=None, body=None, data=None):
        """`data` is merged into existing data."""
        with self.tx():
            n = self.node(nid)
            if n is None:
                raise KeyError(nid)
            d = n["data"]
            if data:
                d.update(data)
            self.db.execute(
                "UPDATE nodes SET status=?, title=?, body=?, data=?, updated_at=? WHERE id=?",
                (status if status is not None else n["status"], title if title is not None else n["title"],
                 body if body is not None else n["body"], json.dumps(d), time.time(), nid),
            )

    def add_edge(self, src, dst, kind):
        self.db.execute("INSERT OR IGNORE INTO edges(src,dst,kind,created_at) VALUES(?,?,?,?)",
                        (src, dst, kind, time.time()))

    def out(self, src, kind):
        return [r["dst"] for r in self.db.execute(
            "SELECT dst FROM edges WHERE src=? AND kind=? ORDER BY created_at, rowid", (src, kind))]

    def into(self, dst, kind, node_kind=None):
        q = ("SELECT n.* FROM edges e JOIN nodes n ON n.id=e.src WHERE e.dst=? AND e.kind=?"
             + (" AND n.kind=?" if node_kind else "") + " ORDER BY n.created_at, n.rowid")
        args = (dst, kind, node_kind) if node_kind else (dst, kind)
        return [_row(r) for r in self.db.execute(q, args)]

    def nodes(self, kind, status=None):
        if status:
            rows = self.db.execute("SELECT * FROM nodes WHERE kind=? AND status=? ORDER BY created_at, rowid",
                                   (kind, status))
        else:
            rows = self.db.execute("SELECT * FROM nodes WHERE kind=? ORDER BY created_at, rowid", (kind,))
        return [_row(r) for r in rows]

    # ---- tasks ----
    def add_task(self, title, *, body="", accept="", verify="", deps=(), files=(), parent=None, group=""):
        for d in list(deps) + ([parent] if parent else []):
            if self.node(d) is None or self.node(d)["kind"] != "task":
                raise KeyError(f"unknown task {d}")
        group = (group or "").strip()
        if parent and not group:  # a subtask stays in its parent's named group
            group = (self.node(parent)["data"].get("group") or "").strip()
        tid = self.add_node("task", title=title, status="open", body=body,
                            data={"accept": accept, "verify": verify, "files": list(files), "parent": parent,
                                  "group": group})
        with self.tx():
            for d in deps:
                self.add_edge(tid, d, "depends_on")
            for f in files:
                self._ensure_file(f)
                self.add_edge(tid, f"file:{f}", "scope")
            if parent:
                # splitting: the parent now waits for the subtask
                self.add_edge(parent, tid, "depends_on")
        return tid

    def set_group(self, tid, name):
        """Name the group a task belongs to; an empty name removes it."""
        n = self.node(tid)
        if n is None or n["kind"] != "task":
            raise KeyError(f"unknown task {tid}")
        self.update_node(tid, data={"group": (name or "").strip()})

    def _ensure_file(self, path):
        now = time.time()
        self.db.execute("INSERT OR IGNORE INTO nodes(id,kind,title,status,body,data,created_at,updated_at)"
                        " VALUES(?,?,?,?,?,?,?,?)", (f"file:{path}", "file", path, "", "", "{}", now, now))

    def deps(self, tid):
        return [self.node(d) for d in self.out(tid, "depends_on")]

    def ready_tasks(self, now=None):
        now = now or time.time()
        out = []
        for t in self.db.execute(
                "SELECT * FROM nodes WHERE kind='task' AND status IN ('open','in_progress') ORDER BY created_at, rowid"):
            t = _row(t)
            c = self.db.execute("SELECT expires_at FROM claims WHERE task_id=?", (t["id"],)).fetchone()
            if c and c["expires_at"] > now:
                continue
            if all(d["status"] == "done" for d in self.deps(t["id"])):
                out.append(t)
        return out

    # ---- claims (TTL leases) ----
    def claim(self, tid, owner, ttl, session_id=None):
        now = time.time()
        with self.tx():
            c = self.db.execute("SELECT * FROM claims WHERE task_id=?", (tid,)).fetchone()
            if c and c["expires_at"] > now and c["owner"] != owner:
                return False
            t = self.node(tid)
            if t is None or t["status"] not in ("open", "in_progress"):
                return False
            self.db.execute("INSERT OR REPLACE INTO claims(task_id,owner,session_id,expires_at) VALUES(?,?,?,?)",
                            (tid, owner, session_id, now + ttl))
            self.db.execute("UPDATE nodes SET status='in_progress', updated_at=? WHERE id=?", (now, tid))
        return True

    def heartbeat(self, tid, owner, ttl):
        with self.tx():
            cur = self.db.execute("UPDATE claims SET expires_at=? WHERE task_id=? AND owner=?",
                                  (time.time() + ttl, tid, owner))
        return cur.rowcount == 1

    def release(self, tid, owner=None):
        with self.tx():
            if owner:
                self.db.execute("DELETE FROM claims WHERE task_id=? AND owner=?", (tid, owner))
            else:
                self.db.execute("DELETE FROM claims WHERE task_id=?", (tid,))

    def reap(self, now=None):
        """Drop expired leases; their tasks go back to the queue."""
        now = now or time.time()
        with self.tx():
            rows = self.db.execute("SELECT task_id FROM claims WHERE expires_at<=?", (now,)).fetchall()
            self.db.execute("DELETE FROM claims WHERE expires_at<=?", (now,))
        return [r["task_id"] for r in rows]

    def holds(self, tid, owner):
        c = self.claim_of(tid)
        return bool(c and c["owner"] == owner and c["expires_at"] > time.time())

    def claim_of(self, tid):
        r = self.db.execute("SELECT * FROM claims WHERE task_id=?", (tid,)).fetchone()
        return dict(r) if r else None

    # ---- sessions / notes / handoffs ----
    def start_session(self, tid, agent, owner):
        prev = self.sessions(tid)
        sid = self.add_node("session", title=f"{agent} on {tid}", status="running",
                            data={"agent": agent, "owner": owner, "started": time.time()})
        with self.tx():
            self.add_edge(sid, tid, "works_on")
            if prev:
                self.add_edge(sid, prev[-1]["id"], "continues")
        return sid

    def sessions(self, tid):
        return self.into(tid, "works_on", "session")

    def add_note(self, kind, tid, sid, text, why="", data=None):
        assert kind in NOTE_KINDS, kind
        d = dict(data or {})
        if why:
            d["why"] = why
        nid = self.add_node(kind, title=text, data=d)
        with self.tx():
            self.add_edge(nid, tid, "for")
            if sid:
                self.add_edge(nid, sid, "by")
            for f in d.get("files", []):
                self._ensure_file(f)
                self.add_edge(nid, f"file:{f}", "about")
        return nid

    def notes(self, tid, kind):
        return self.into(tid, "for", kind)

    def add_handoff(self, tid, sid, body, data=None):
        hid = self.add_node("handoff", title=f"handoff {sid or '?'} -> next", body=body, data=data or {})
        with self.tx():
            self.add_edge(hid, tid, "for")
            if sid:
                self.add_edge(hid, sid, "by")
        return hid

    def handoffs(self, tid):
        return self.into(tid, "for", "handoff")

    def session_handoff(self, sid):
        hs = self.into(sid, "by", "handoff")
        return hs[-1] if hs else None

    # ---- commits ----
    def add_commit(self, tid, sid, sha, message, files):
        cid = f"C:{sha}"
        if self.node(cid):
            return cid
        self.add_node("commit", title=message, status="", data={"sha": sha, "files": files}, node_id=cid)
        with self.tx():
            self.add_edge(cid, tid, "for")
            if sid:
                self.add_edge(cid, sid, "by")
            for f in files:
                self._ensure_file(f)
                self.add_edge(cid, f"file:{f}", "touches")
        return cid

    def commits(self, tid):
        return self.into(tid, "for", "commit")


def _row(r):
    if r is None:
        return None
    d = dict(r)
    d["data"] = json.loads(d["data"] or "{}")
    return d
