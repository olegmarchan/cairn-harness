"""Graph export and visualisation: Mermaid, Graphviz DOT, and a self-contained interactive HTML page."""
from __future__ import annotations

import json
import re
import time
import webbrowser
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .store import Store

ALL_KINDS = ("task", "session", "handoff", "decision", "attempt", "fact", "progress", "commit", "file")
DEFAULT_KINDS = ("task", "session", "handoff", "decision", "attempt")

# (fill, stroke) per status; kinds without a status use KIND_COLORS
STATUS_COLORS = {
    "done": ("#d1fae5", "#059669"), "in_progress": ("#dbeafe", "#2563eb"), "running": ("#dbeafe", "#2563eb"),
    "open": ("#f3f4f6", "#6b7280"), "cancelled": ("#f3f4f6", "#9ca3af"),
    "stuck": ("#fee2e2", "#dc2626"), "crashed": ("#fee2e2", "#dc2626"), "handed_off": ("#fef3c7", "#d97706"),
}
KIND_COLORS = {
    "handoff": ("#fef3c7", "#d97706"), "decision": ("#ede9fe", "#7c3aed"), "attempt": ("#ffedd5", "#ea580c"),
    "fact": ("#cffafe", "#0891b2"), "progress": ("#f3f4f6", "#6b7280"), "commit": ("#f1f5f9", "#475569"),
    "file": ("#ffffff", "#94a3b8"),
}
TEXT = "#1c1917"


def snapshot(st: Store, project=None) -> dict:
    """The whole graph as plain JSON-serialisable data."""
    nodes = []
    for r in st.db.execute("SELECT * FROM nodes ORDER BY created_at, rowid"):
        d = dict(r)
        d["data"] = json.loads(d["data"] or "{}")
        nodes.append(d)
    edges = [dict(r) for r in st.db.execute("SELECT src, dst, kind FROM edges ORDER BY created_at, rowid")]
    claims = {r["task_id"]: dict(r) for r in st.db.execute("SELECT * FROM claims")}
    settings = {}
    if project is not None:
        s = project.settings()
        settings = {k: getattr(s, k) for k in ("ctx_threshold", "ctx_hard_margin", "split_after_handoffs",
                                               "max_sessions", "session_timeout")}
    return {"generated": time.time(), "repo": project.repo.name if project is not None else "",
            "settings": settings, "ready": [t["id"] for t in st.ready_tasks()], "claims": claims,
            "groups": infer_groups({"nodes": nodes}), "nodes": nodes, "edges": edges}


MIN_GROUP = 3  # a directory becomes a group only when at least this many tasks work under it
TEST_DIRS = {"test", "tests", "__tests__", "spec", "specs", "e2e"}
_TEST_NAME = re.compile(r"^(test_.*|.*_test\.[^.]+|.*\.(test|spec)\.[^.]+)$")


def _num(task_id):
    return int(re.sub(r"\D", "", task_id) or 0)


def _is_test_file(path):
    parts = path.split("/")
    return any(p in TEST_DIRS for p in parts[:-1]) or bool(_TEST_NAME.match(parts[-1]))


def _task_dir(files):
    """The directory a task works in: the common directory of its files.

    Test files are ignored when the task also touches other files, so `src/a.py` plus `tests/test_a.py`
    is a task in `src`. A path ending in `/` is a directory scope. Returns () when there is no common directory.
    """
    entries = [f.strip() for f in files if f.strip().strip("/")]
    code = [f for f in entries if f.endswith("/") or not _is_test_file(f.strip("/"))] or entries
    dirs = [f.strip("/").split("/") if f.endswith("/") else f.strip("/").split("/")[:-1] for f in code]
    if not dirs:
        return ()
    common = dirs[0]
    for d in dirs[1:]:
        n = 0
        while n < min(len(common), len(d)) and common[n] == d[n]:
            n += 1
        common = common[:n]
    return tuple(common)


def infer_groups(snap: dict) -> list:
    """Group tasks by structure the graph already records; nothing has to be labelled by hand.

    1. `parent`: a task and everything split off from it (transitively) form one group.
    2. `dir`: of the remaining tasks, those that work under the same directory, using the deepest directory
       shared by at least MIN_GROUP tasks. Groups are flat and a task is in at most one group.
    """
    tasks = {n["id"]: n for n in snap["nodes"] if n["kind"] == "task"}

    def root(tid):
        seen = set()
        while tasks[tid]["data"].get("parent") in tasks and tid not in seen:
            seen.add(tid)
            tid = tasks[tid]["data"]["parent"]
        return tid

    by_root = {}
    for tid in tasks:
        by_root.setdefault(root(tid), []).append(tid)
    groups, taken = [], set()
    for r, members in by_root.items():
        if len(members) >= 2:
            groups.append({"id": f"parent:{r}", "kind": "parent", "label": tasks[r]["title"], "root": r,
                           "tasks": sorted(members, key=_num)})
            taken.update(members)

    dirs = {t: _task_dir(tasks[t]["data"].get("files") or []) for t in tasks if t not in taken}
    tally = Counter()
    for d in dirs.values():
        for n in range(1, len(d) + 1):
            tally[d[:n]] += 1
    by_dir = {}
    for t, d in dirs.items():
        for n in range(len(d), 0, -1):
            if tally[d[:n]] >= MIN_GROUP:
                by_dir.setdefault(d[:n], []).append(t)
                break
    for d, members in by_dir.items():
        path = "/".join(d)
        groups.append({"id": f"dir:{path}", "kind": "dir", "label": path + "/", "tasks": sorted(members, key=_num)})
    return sorted(groups, key=lambda g: _num(g["tasks"][0]))


def select(snap: dict, kinds=None, task=None):
    """Nodes and edges to draw. With `task`, only its one-hop neighbourhood (all kinds unless `kinds` is given)."""
    by_id = {n["id"]: n for n in snap["nodes"]}
    kinds = set(kinds) if kinds else (set(ALL_KINDS) if task else set(DEFAULT_KINDS))
    if task:
        if task not in by_id or by_id[task]["kind"] != "task":
            raise KeyError(f"unknown task {task}")
        keep = {task}
        for e in snap["edges"]:
            if e["src"] == task:
                keep.add(e["dst"])
            elif e["dst"] == task:
                keep.add(e["src"])
        keep = {i for i in keep if i == task or by_id[i]["kind"] in kinds}
    else:
        keep = {n["id"] for n in snap["nodes"] if n["kind"] in kinds}
    nodes = [n for n in snap["nodes"] if n["id"] in keep]
    edges = [e for e in snap["edges"] if e["src"] in keep and e["dst"] in keep]
    return nodes, edges


def _label(n):
    if n["kind"] == "commit":
        return f"{n['data'].get('sha', n['id'])[:8]} {n['title']}"
    if n["kind"] == "file":
        return n["title"]
    status = f" {n['status']}" if n["status"] else ""
    return f"{n['id']}{status} {n['title']}".strip()


def _colors(n):
    return STATUS_COLORS.get(n["status"]) or KIND_COLORS.get(n["kind"]) or ("#ffffff", "#6b7280")


def _unique_ids(nodes, edges):
    """Mermaid/DOT-safe ids; `file:src/a.js` and `C:abc` contain characters both formats reject."""
    ids, used = {}, set()
    for i in [n["id"] for n in nodes] + [x for e in edges for x in (e["src"], e["dst"])]:
        if i in ids:
            continue
        s = re.sub(r"\W", "_", i)
        while s in used:
            s += "_"
        used.add(s)
        ids[i] = s
    return ids


def to_mermaid(snap: dict, kinds=None, task=None) -> str:
    nodes, edges = select(snap, kinds, task)
    ids = _unique_ids(nodes, edges)
    shape = {"task": ('["', '"]'), "session": ('("', '")'), "handoff": ('>"', '"]'), "decision": ('{{"', '"}}'),
             "attempt": ('[/"', '/]'), "fact": ('["', '"]'), "progress": ('("', '")'), "commit": ('["', '"]'),
             "file": ('(["', '"])')}
    mm = lambda s: s.replace('"', "'").replace("<", "#lt;").replace(">", "#gt;").replace("\n", " ")
    out, classes = ["graph LR"], {}
    for n in nodes:
        l, r = shape[n["kind"]]
        title = mm(n["title"][:40] + ("…" if len(n["title"]) > 40 else ""))
        if n["kind"] in ("task", "session", "handoff", "decision", "attempt"):
            label = f"{n['id']}{' ' + n['status'] if n['status'] else ''}<br/>{title}"
        else:
            label = mm(_label({**n, "title": title}))
        out.append(f"  {ids[n['id']]}{l}{label}{r}")
        classes.setdefault(f"s_{n['status']}" if n["status"] in STATUS_COLORS else f"k_{n['kind']}", []).append(
            ids[n["id"]])
    for e in edges:
        out.append(f"  {ids[e['src']]} -->|{e['kind']}| {ids[e['dst']]}")
    for name, (fill, stroke) in [(f"s_{k}", v) for k, v in STATUS_COLORS.items()] + \
                                [(f"k_{k}", v) for k, v in KIND_COLORS.items()]:
        if name in classes:
            out.append(f"  classDef {name} fill:{fill},stroke:{stroke},color:{TEXT}")
            out.append(f"  class {','.join(classes[name])} {name}")
    if task:
        out.append("  classDef focus stroke-width:4px")
        out.append(f"  class {ids[task]} focus")
    return "\n".join(out)


def to_dot(snap: dict, kinds=None, task=None) -> str:
    nodes, edges = select(snap, kinds, task)
    ids = _unique_ids(nodes, edges)
    shape = {"task": "box", "session": "ellipse", "handoff": "note", "decision": "hexagon",
             "attempt": "parallelogram", "fact": "tab", "progress": "plaintext", "commit": "component",
             "file": "folder"}
    q = lambda s: s.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
    out = ["digraph orch {", "  rankdir=LR;", '  node [fontname="Helvetica", fontsize=10, style="filled"];',
           '  edge [fontname="Helvetica", fontsize=9, color="#78716c"];']
    for n in nodes:
        fill, stroke = _colors(n)
        title = n["title"][:40] + ("…" if len(n["title"]) > 40 else "")
        label = _label({**n, "title": title}) if n["kind"] in ("commit", "file") else \
            f"{n['id']}{' ' + n['status'] if n['status'] else ''}\n{title}"
        style = '"rounded,filled"' if n["kind"] == "task" else "filled"
        pen = 3 if n["id"] == task else 1
        out.append(f'  {ids[n["id"]]} [label="{q(label)}", shape={shape[n["kind"]]}, style={style}, '
                   f'fillcolor="{fill}", color="{stroke}", penwidth={pen}];')
    for e in edges:
        extra = ", style=bold, color=\"#1c1917\"" if e["kind"] == "depends_on" else ""
        out.append(f'  {ids[e["src"]]} -> {ids[e["dst"]]} [label="{e["kind"]}"{extra}];')
    out.append("}")
    return "\n".join(out)


TEMPLATE = Path(__file__).with_name("viz.html")


def render_html(snap: dict | None, live: bool = False) -> str:
    boot = json.dumps({"live": live, "data": snap}).replace("<", "\\u003c")
    return TEMPLATE.read_text().replace("/*__ORCH_BOOT__*/ null", boot)


def serve(project, host="127.0.0.1", port=8765, open_browser=False):
    """Live view: the page polls /data.json, so it follows a running `orch run`."""
    def current():
        st = Store(project.db_path)
        try:
            return snapshot(st, project)
        finally:
            st.close()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            path = self.path.split("?")[0]
            if path in ("/", "/index.html"):
                body, ctype = render_html(None, live=True).encode(), "text/html; charset=utf-8"
            elif path == "/data.json":
                body, ctype = json.dumps(current()).encode(), "application/json"
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    try:
        httpd = ThreadingHTTPServer((host, port), Handler)
    except OSError as e:
        raise SystemExit(f"cannot listen on {host}:{port}: {e}")
    url = f"http://{host}:{httpd.server_address[1]}/"
    print(f"orch viz: serving {project.repo.name} at {url}  (Ctrl-C to stop)", flush=True)
    if open_browser:
        webbrowser.open(url)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
