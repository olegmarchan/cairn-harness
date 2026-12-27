"""Graph export and visualisation: Mermaid, Graphviz DOT, and a self-contained interactive HTML page."""
from __future__ import annotations

import heapq
import json
import math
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


SIMILARITY = 0.4     # two clusters of tasks are merged while their average similarity stays above this
MIN_GROUP = 2        # a cluster smaller than this is left ungrouped
MAX_CLUSTERED = 3000  # beyond this many tasks only subtask groups are computed
HUB_FILES = 40       # a feature shared by more tasks than this says nothing about any one of them
TEST_DIRS = {"test", "tests", "__tests__", "spec", "specs", "e2e"}
_TEST_NAME = re.compile(r"^(test_.*|.*_test\.[^.]+|.*\.(test|spec)\.[^.]+)$")
_WORD = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+")
# title words that describe the kind of work rather than what it is about
_STOP = set("""add adds added the and for with from into onto over under them they their there then than that this these
those its are was were has have can will all any each also more most make makes using use uses used via per new next
other between about after before when while where which what how not but out off one two doc docs test tests testing
fix fixes bug bugs update updates implement implements support supports show shows build builds create creates
refactor cleanup change changes""".split())


def _num(task_id):
    return int(re.sub(r"\D", "", task_id) or 0)


def _is_test_file(path):
    parts = path.split("/")
    return any(p in TEST_DIRS for p in parts[:-1]) or bool(_TEST_NAME.match(parts[-1]))


def _words(text):
    return [w.lower() for w in _WORD.findall(text) if len(w) >= 3 and not w.isdigit()]


def _stem(path):
    """File name without extension or test marker, so `replay.ts` and `test/replay.test.ts` agree."""
    base = path.rsplit("/", 1)[-1]
    base = base.rsplit(".", 1)[0] if "." in base else base
    return re.sub(r"(\.test|\.spec|_test|^test_|Test$)", "", base)


def _features(task):
    """Weighted features describing what a task works on: files, directories, and words in names and the title."""
    feats = {}

    def put(key, weight):
        feats[key] = max(feats.get(key, 0), weight)

    for raw in task["data"].get("files") or []:
        path = raw.strip().strip("/")
        if not path:
            continue
        parts = path.split("/")
        is_dir = raw.strip().endswith("/")
        folder = parts if is_dir else parts[:-1]
        if not is_dir and not _is_test_file(path):
            put("f:" + path, 1.5)
        if folder and not (not is_dir and _is_test_file(path)):
            put("d:" + "/".join(folder), 1.0)
            if len(folder) > 1:
                put("d:" + "/".join(folder[:-1]), 0.6)
        if not is_dir:
            for w in _words(_stem(path)):
                put("w:" + w, 1.0)
    for w in _words(task["title"]):
        if w not in _STOP:
            put("w:" + w, 0.6)
    return feats


def _cluster(tasks):
    """Average-linkage clustering of tasks by the cosine similarity of their IDF-weighted features."""
    ids = [t["id"] for t in tasks]
    n = len(ids)
    feats = {t["id"]: _features(t) for t in tasks}
    df = Counter(k for f in feats.values() for k in f)
    limit = min(max(4, 0.3 * n), HUB_FILES)
    idf = {k: math.log((n + 1) / (c + 0.5)) for k, c in df.items() if 2 <= c <= limit}
    vec = {i: {k: w * idf[k] for k, w in f.items() if k in idf} for i, f in feats.items()}
    norm = {i: math.sqrt(sum(x * x for x in v.values())) or 1.0 for i, v in vec.items()}
    owners = {}
    for i in ids:
        for k in vec[i]:
            owners.setdefault(k, []).append(i)
    dots = Counter()
    for k, who in owners.items():
        for x in range(len(who)):
            for y in range(x + 1, len(who)):
                dots[(who[x], who[y])] += vec[who[x]][k] * vec[who[y]][k]
    link = {i: {} for i in ids}     # link[a][b]: summed pairwise similarity between clusters a and b
    for (x, y), d in dots.items():
        link[x][y] = link[y][x] = d / (norm[x] * norm[y])
    members = {i: [i] for i in ids}
    heap = [(-v, a, b) for a in ids for b, v in link[a].items() if a < b]
    heapq.heapify(heap)
    while heap:
        neg, a, b = heapq.heappop(heap)
        if a not in members or b not in members or b not in link[a]:
            continue
        avg = link[a][b] / (len(members[a]) * len(members[b]))
        if abs(avg + neg) > 1e-9:   # stale entry: the clusters changed since it was queued
            heapq.heappush(heap, (-avg, a, b))
            continue
        if avg < SIMILARITY:
            break
        members[a] += members.pop(b)
        for c, v in link.pop(b).items():
            if c == a:
                continue
            del link[c][b]
            link[a][c] = link[c][a] = link[a].get(c, 0) + v
            lo, hi = sorted((a, c), key=_num)
            heapq.heappush(heap, (-link[a][c] / (len(members[a]) * len(members[c])), lo, hi))
        link[a].pop(b, None)
    return [sorted(m, key=_num) for m in members.values() if len(m) >= MIN_GROUP], feats, df, idf


# names that describe a layer or boilerplate rather than a feature; used for a group name only as a last resort
_GENERIC = set("""index app main styles style utils util helpers common config types constants setup init server client
src lib public static assets component components readme""".split())


def _names(task):
    """Candidate names for a group, as {key: (display, weight)}: whole file names, title words and phrases, module dirs."""
    out = {}

    def put(key, display, weight):
        if key not in out or weight > out[key][1]:
            out[key] = (display, weight)

    tokens = _words(task["title"])
    for w in tokens:
        if w not in _STOP:
            put(w, w, 1.0)
    for a, b in zip(tokens, tokens[1:]):
        if a not in _STOP and b not in _STOP:
            put(a + b, f"{a}-{b}", 1.1)
    for raw in task["data"].get("files") or []:
        path = raw.strip().strip("/")
        if not path:
            continue
        parts = path.split("/")
        if raw.strip().endswith("/") or not _is_test_file(path):
            folder = parts if raw.strip().endswith("/") else parts[:-1]
            if len(folder) >= 2 and folder[-1].lower() not in _GENERIC:
                put("d:" + "/".join(folder), "/".join(folder) + "/", 0.9)
        if not raw.strip().endswith("/"):
            words = _words(_stem(path))
            if words:
                put("".join(words), " ".join(words), 0.7)
    return out


def _group_names(group, names, ndf, n):
    """Name a cluster after what most of its tasks share and few other tasks do. Returns up to four names."""
    seen, shown = Counter(), {}
    weight = Counter()
    for t in group:
        for k, (display, w) in names[t].items():
            seen[k] += 1
            weight[k] += w
            shown.setdefault(k, display)
    limit = min(max(4, 0.3 * n), HUB_FILES)

    def rank(allow_generic):
        out = []
        for k, c in seen.items():
            if c < 2 or ndf[k] > limit or (k in _GENERIC) != allow_generic:
                continue
            out.append((weight[k] / len(group) * math.log((n + 1) / (ndf[k] + 0.5)), k))
        return sorted(out, key=lambda x: (-x[0], x[1]))

    ranked = rank(False) or rank(True)
    chosen, squashed, used, top = [], [], set(), 0
    for score, k in ranked:
        flat = re.sub(r"[^a-z0-9]", "", shown[k].lower())
        parts = set(re.findall(r"[a-z0-9]+", shown[k].lower()))
        if any(flat in other or other in flat for other in squashed) or parts & used:
            continue   # the same thing under another name: `replay-viewer` and `replay player`
        top = top or score
        chosen.append((score, shown[k]))
        squashed.append(flat)
        used |= parts
        if len(chosen) == 4:
            break
    return [d for _, d in chosen], [sc / top >= 0.5 for sc, _ in chosen] if chosen else []


def infer_groups(snap: dict) -> list:
    """Group tasks; a name given by hand always wins over what can be inferred from structure.

    1. `label`: tasks added or moved with `--group NAME` (names compare ignoring case and spacing).
    2. `parent`: of the rest, a task and everything split off from it (transitively) form one group.
    3. `feature`: the remaining tasks that work on the same things, judged by the files they touch (an exact
       file counts most), their directories, and the words in file names and titles. Features shared by most
       tasks (app.js, index.html) are discounted, and test files only contribute their names.
    Groups are flat and a task is in at most one group.
    """
    tasks = {n["id"]: n for n in snap["nodes"] if n["kind"] == "task"}
    groups, taken = [], set()

    named = {}
    for tid, t in tasks.items():
        label = " ".join((t["data"].get("group") or "").split())
        if label:
            named.setdefault(label.casefold(), {"label": label, "tasks": []})["tasks"].append(tid)
    for key, g in named.items():
        members = sorted(g["tasks"], key=_num)
        groups.append({"id": f"label:{key}", "kind": "label", "label": g["label"], "keys": [], "tasks": members})
        taken.update(members)

    def root(tid):
        seen = set()
        while tasks[tid]["data"].get("parent") in tasks and tid not in seen:
            seen.add(tid)
            tid = tasks[tid]["data"]["parent"]
        return tid

    by_root = {}
    for tid in tasks:
        if tid not in taken:
            by_root.setdefault(root(tid), []).append(tid)
    for r, members in by_root.items():
        if len(members) >= 2:
            groups.append({"id": f"parent:{r}", "kind": "parent", "label": tasks[r]["title"], "root": r,
                           "tasks": sorted(members, key=_num)})
            taken.update(members)

    rest = [t for tid, t in tasks.items() if tid not in taken]
    if MIN_GROUP <= len(rest) <= MAX_CLUSTERED:
        clusters, feats, df, idf = _cluster(rest)
        names = {t["id"]: _names(t) for t in rest}
        ndf = Counter(k for nm in names.values() for k in nm)
        for members in clusters:
            keys, strong = _group_names(members, names, ndf, len(rest))
            label = " · ".join([k for k, ok in zip(keys, strong) if ok][:2]) or ", ".join(members[:3])
            groups.append({"id": f"feature:{members[0]}", "kind": "feature", "keys": keys, "label": label, "tasks": members})
    seen = Counter(g["label"] for g in groups)
    for g in groups:   # two groups must not look alike: borrow the next name, else number them
        if seen[g["label"]] > 1:
            extra = [k for k in g.get("keys", []) if k not in g["label"]]
            g["label"] += f" · {extra[0]}" if extra else f" ({g['tasks'][0]})"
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
