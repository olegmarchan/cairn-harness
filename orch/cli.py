"""orch — graph-backed task orchestrator with context-aware handover between agent sessions."""
from __future__ import annotations

import argparse
import json
import os
import sys
import webbrowser
from collections import Counter
from pathlib import Path

from . import brief, ctx, gitops, viz
from .project import INTEGRATION_BRANCH, Project
from .store import Store


def _csv(s):
    return [x.strip() for x in (s or "").split(",") if x.strip()]


def _open(args):
    p = Project.find(getattr(args, "repo", None))
    if not p.db_path.exists() and args.cmd != "init":
        sys.exit(f"no orch project in {p.repo}; run `orch init`")
    return p, Store(p.db_path)


def _current(args, p, st, payload_cwd=None):
    """Task/session of the calling worker: env first, then infer from the worktree we are in."""
    tid = getattr(args, "task", None) or os.environ.get("ORCH_TASK")
    sid = os.environ.get("ORCH_SESSION")
    if not tid:
        cwd = Path(payload_cwd or os.getcwd()).resolve()
        try:
            rel = cwd.relative_to(p.wt_root.resolve())
            tid = rel.parts[0] if rel.parts and st.node(rel.parts[0]) else None
        except ValueError:
            pass
    if tid and not sid:
        c = st.claim_of(tid)
        sid = c["session_id"] if c else None
    return tid, sid


def cmd_init(a):
    p = Project.find(a.repo)
    p.init(install_agent_guidance=not a.no_agent_guidance)
    s = p.settings()
    for k in ("ctx_threshold", "ctx_window", "ttl", "max_sessions"):
        if getattr(a, k) is not None:
            setattr(s, k, getattr(a, k))
    p.save_settings(s)
    Store(p.db_path).close()
    print(f"initialized {p.state}\n  integration branch: {INTEGRATION_BRANCH} (worktree {p.base_wt})\n"
          f"  settings: {json.dumps(s.__dict__)}\n"
          f"  planner guidance: {'installed/updated' if not a.no_agent_guidance else 'skipped'}")


def cmd_task_add(a):
    p, st = _open(a)
    try:
        tid = st.add_task(a.title, body=a.body or "", accept=a.accept or "", verify=a.verify or "",
                          deps=_csv(a.deps), files=_csv(a.files), group=a.group or "")
    except KeyError as e:
        sys.exit(f"error: {e.args[0]}")
    print(tid)


def cmd_subtask(a):
    p, st = _open(a)
    parent, sid = _current(a, p, st)
    if not parent:
        sys.exit("subtask must be called from a worker session (ORCH_TASK) or with --task")
    tid = st.add_task(a.title, body=a.body or "", accept=a.accept or "", verify=a.verify or "",
                      files=_csv(a.files), parent=parent, group=a.group or "")
    st.add_note("decision", parent, sid, f"split off subtask {tid}: {a.title}")
    print(f"{tid} (task {parent} now waits for it)")


def cmd_ls(a):
    p, st = _open(a)
    ready = {t["id"] for t in st.ready_tasks()}
    for t in st.nodes("task"):
        deps = st.out(t["id"], "depends_on")
        c = st.claim_of(t["id"])
        flags = []
        if t["id"] in ready:
            flags.append("READY")
        if c:
            flags.append(f"claimed:{c['session_id'] or c['owner']}")
        n_s, n_h = len(st.sessions(t["id"])), len(st.handoffs(t["id"]))
        if n_s:
            flags.append(f"sessions={n_s} handoffs={n_h}")
        if n_h >= p.settings().split_after_handoffs and t["status"] != "done":
            flags.append("SPLIT?")
        print(f"{t['id']:>5} {t['status']:<11} {t['title'][:60]:<60} "
              f"{'deps=' + ','.join(deps) if deps else '':<14} {' '.join(flags)}")


def cmd_ready(a):
    p, st = _open(a)
    for t in st.ready_tasks():
        print(f"{t['id']}\t{t['title']}")


def cmd_brief(a):
    p, st = _open(a)
    tid, sid = _current(a, p, st)
    if not tid:
        sys.exit("which task? pass --task")
    print(brief.build(st, p, tid, sid) + (brief.PROTOCOL if a.protocol else ""))


def cmd_note(a):
    p, st = _open(a)
    tid, sid = _current(a, p, st)
    if not tid:
        sys.exit("no current task (ORCH_TASK) — pass --task")
    data = {}
    files = _csv(a.files)
    if files:
        data["files"] = files
    if a.kind == "fact":
        try:
            data["commit"] = gitops.head(os.getcwd())
        except gitops.GitError:
            pass
    print(st.add_note(a.kind, tid, sid, a.text, why=a.why or "", data=data))


def cmd_handoff(a):
    p, st = _open(a)
    tid, sid = _current(a, p, st)
    if not tid:
        sys.exit("no current task (ORCH_TASK) — pass --task")
    parts = []
    if a.state:
        parts.append(f"**State:** {a.state}")
    if a.next:
        parts.append(f"**Next steps:** {a.next}")
    if a.verify:
        parts.append(f"**How to check:** {a.verify}")
    if a.message:
        parts.append(a.message)
    if a.file:
        parts.append(sys.stdin.read() if a.file == "-" else Path(a.file).read_text())
    if not "".join(parts).strip():
        sys.exit("empty handoff: give --state/--next/--verify/-m/--file")
    body = "\n".join(parts)
    hid = st.add_handoff(tid, sid, body, data={"head": _head_or_none()})
    print(f"{hid} recorded for {tid}. Now end your turn.")


def cmd_complete(a):
    p, st = _open(a)
    tid, sid = _current(a, p, st)
    if not tid or not sid:
        sys.exit("complete must be called from a worker session")
    st.update_node(sid, data={"completed": a.summary})
    st.add_note("progress", tid, sid, f"claimed complete: {a.summary}")
    print(f"{tid}: completion recorded; the orchestrator will run the verify command. End your turn now.")


def cmd_show(a):
    p, st = _open(a)
    n = st.node(a.id)
    if not n:
        sys.exit(f"unknown node {a.id}")
    print(json.dumps(n, indent=2, default=str))
    rows = st.db.execute("SELECT 'out' d, kind, dst other FROM edges WHERE src=? "
                         "UNION ALL SELECT 'in', kind, src FROM edges WHERE dst=?", (a.id, a.id)).fetchall()
    for r in rows:
        o = st.node(r["other"])
        print(f"  {'->' if r['d'] == 'out' else '<-'} {r['kind']:<10} {r['other']:<12} {(o or {}).get('title', '')[:70]}")


def cmd_claim(a):
    p, st = _open(a)
    ok = st.claim(a.id, a.owner, a.ttl or p.settings().ttl)
    print("claimed" if ok else "not available")
    sys.exit(0 if ok else 1)


def cmd_release(a):
    p, st = _open(a)
    st.release(a.id)
    t = st.node(a.id)
    if t and t["status"] == "in_progress":
        st.update_node(a.id, status="open")
    print("released")


def cmd_reset(a):
    p, st = _open(a)
    st.update_node(a.id, status="open")
    st.release(a.id)
    print(f"{a.id} -> open")


def cmd_reap(a):
    p, st = _open(a)
    print("\n".join(st.reap()) or "nothing expired")


def cmd_run(a):
    from .runner import Runner
    p, st = _open(a)
    st.close()
    s = p.settings()
    if a.threshold:
        s.ctx_threshold = a.threshold
        p.save_settings(s)
    if a.agent == "cmd" and not a.agent_cmd:
        sys.exit("--agent cmd requires --agent-cmd")
    if (a.profile or a.provider) and a.agent != "codemie-claude":
        sys.exit("--profile and --provider are supported only with --agent codemie-claude")
    r = Runner(p, agent=a.agent, parallel=a.parallel, model=a.model, agent_cmd=a.agent_cmd,
               max_total=a.max_sessions, profile=a.profile, provider=a.provider)
    by = r.run()
    sys.exit(0 if set(by) <= {"done"} else 2)


def cmd_hook(a):
    raw = sys.stdin.read()
    try:
        payload = json.loads(raw) if raw.strip() else {}
    except ValueError:
        payload = {}
    try:
        p = Project.find()
        if not p.db_path.exists():
            return
        st = Store(p.db_path)
        env = dict(os.environ)
        if not env.get("ORCH_SESSION"):
            tid, sid = _current(argparse.Namespace(task=None), p, st, payload.get("cwd"))
            env.update({k: v for k, v in (("ORCH_TASK", tid), ("ORCH_SESSION", sid)) if v})
        out = ctx.handle(a.event, payload, st, p, env)
    except Exception as e:  # a broken hook must never break the agent
        print(f"orch hook error: {e!r}", file=sys.stderr)
        return
    if out:
        print(json.dumps(out))


def cmd_graph(a):
    p, st = _open(a)
    kinds = _csv(a.kinds)
    bad = [k for k in kinds if k not in viz.ALL_KINDS]
    if bad:
        sys.exit(f"unknown node kind(s): {', '.join(bad)}; choose from {', '.join(viz.ALL_KINDS)}")
    try:
        text = (viz.to_dot if a.format == "dot" else viz.to_mermaid)(viz.snapshot(st, p), kinds or None, a.task)
    except KeyError as e:
        sys.exit(f"error: {e.args[0]}")
    if a.output:
        Path(a.output).write_text(text + "\n")
        print(a.output)
    else:
        print(text)


def cmd_group(a):
    p, st = _open(a)
    if bool(a.name) == bool(a.clear):
        sys.exit("give --name NAME to put the tasks in a group, or --clear to take them out of it")
    unknown = [t for t in a.ids if not (st.node(t) and st.node(t)["kind"] == "task")]
    if unknown:
        sys.exit(f"error: unknown task {', '.join(unknown)}")
    for tid in a.ids:
        st.set_group(tid, "" if a.clear else a.name)
    print(f"{' '.join(a.ids)}: " + ("group cleared" if a.clear else f"group {a.name.strip()!r}"))


def cmd_groups(a):
    p, st = _open(a)
    snap = viz.snapshot(st, p)
    status = {n["id"]: n["status"] for n in snap["nodes"]}
    for g in snap["groups"]:
        mix = ", ".join(f"{n} {s}" for s, n in sorted(Counter(status[t] for t in g["tasks"]).items()))
        print(f"{g['label'][:46]:<48} {g['kind']:<6} {len(g['tasks']):>3} tasks  ({mix})  {' '.join(g['tasks'])}")
    grouped = {t for g in snap["groups"] for t in g["tasks"]}
    rest = [n["id"] for n in snap["nodes"] if n["kind"] == "task" and n["id"] not in grouped]
    if rest:
        print(f"ungrouped: {len(rest)} tasks ({' '.join(rest[:20])}{' ...' if len(rest) > 20 else ''})")


def cmd_viz(a):
    p, st = _open(a)
    if a.serve:
        st.close()
        viz.serve(p, port=a.port, open_browser=a.open)
        return
    out = Path(a.output) if a.output else p.state / "viz.html"
    out.write_text(viz.render_html(viz.snapshot(st, p)))
    print(out.resolve())
    if a.open:
        webbrowser.open(out.resolve().as_uri())


def _head_or_none():
    try:
        return gitops.head(os.getcwd())
    except gitops.GitError:
        return None


def version_string():
    """cairn-harness version plus where the running code comes from (branch and commit)."""
    from . import __version__
    origin = ""
    try:
        from importlib.metadata import distribution
        raw = distribution("cairn-harness").read_text("direct_url.json")
        info = json.loads(raw) if raw else {}
        vcs = info.get("vcs_info") or {}
        if vcs.get("commit_id"):
            origin = f"{vcs.get('requested_revision') or 'default branch'} @ {vcs['commit_id'][:7]}"
    except Exception:
        pass
    if not origin:
        root = Path(__file__).resolve().parent.parent
        if (root / ".git").exists():
            sha = gitops.git(root, "rev-parse", "--short", "HEAD", check=False)
            branch = gitops.git(root, "branch", "--show-current", check=False) or "detached"
            dirty = " +local changes" if gitops.git(root, "status", "--porcelain", check=False) else ""
            origin = f"checkout: {branch} @ {sha}{dirty}"
    return f"cairn-harness {__version__}" + (f" ({origin})" if origin else "")


class _Version(argparse.Action):
    def __init__(self, option_strings, dest, **kw):
        super().__init__(option_strings, dest, nargs=0, **kw)

    def __call__(self, parser, namespace, values, option_string=None):
        print(version_string())
        parser.exit()


def main(argv=None):
    ap = argparse.ArgumentParser(prog="orch", description=__doc__)
    ap.add_argument("--version", action=_Version, help="show the version and which branch and commit it runs from")
    ap.add_argument("--repo", help="target git repo (default: cwd or $ORCH_REPO)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("init", help="set up .orch/ and the integration branch/worktree")
    s.add_argument("--ctx-threshold", type=int)
    s.add_argument("--ctx-window", type=int)
    s.add_argument("--ttl", type=int)
    s.add_argument("--max-sessions", type=int)
    s.add_argument("--no-agent-guidance", action="store_true",
                   help="do not install/update Copilot and Claude planner instructions")
    s.set_defaults(fn=cmd_init)

    s = sub.add_parser("add", help="add a task")
    s.add_argument("title")
    s.add_argument("--body", "-b")
    s.add_argument("--accept", help="acceptance criteria")
    s.add_argument("--verify", help="shell command; exit 0 = task done")
    s.add_argument("--deps", help="comma-separated task ids")
    s.add_argument("--files", help="comma-separated files in scope")
    s.add_argument("--group", help="name the feature area this task belongs to (default: inferred)")
    s.set_defaults(fn=cmd_task_add)

    s = sub.add_parser("subtask", help="(worker) split off a subtask the current task will wait for")
    s.add_argument("title")
    s.add_argument("--body", "-b")
    s.add_argument("--accept")
    s.add_argument("--verify")
    s.add_argument("--files")
    s.add_argument("--group", help="group name (default: the parent's group)")
    s.add_argument("--task")
    s.set_defaults(fn=cmd_subtask)

    sub.add_parser("ls", help="list tasks").set_defaults(fn=cmd_ls)
    sub.add_parser("ready", help="tasks that can be claimed now").set_defaults(fn=cmd_ready)

    s = sub.add_parser("brief", help="print the handover briefing for a task")
    s.add_argument("--task")
    s.add_argument("--protocol", action="store_true", help="append worker protocol")
    s.set_defaults(fn=cmd_brief)

    s = sub.add_parser("note", help="(worker) record decision|attempt|fact|progress")
    s.add_argument("kind", choices=["decision", "attempt", "fact", "progress"])
    s.add_argument("text")
    s.add_argument("--why")
    s.add_argument("--files")
    s.add_argument("--task")
    s.set_defaults(fn=cmd_note)

    s = sub.add_parser("handoff", help="(worker) write a handoff for the next session")
    s.add_argument("--state")
    s.add_argument("--next")
    s.add_argument("--verify")
    s.add_argument("-m", "--message")
    s.add_argument("--file", help="read the handoff from a file, or from stdin with `-`")
    s.add_argument("--task")
    s.set_defaults(fn=cmd_handoff)

    s = sub.add_parser("complete", help="(worker) claim the task is finished; verify decides")
    s.add_argument("summary")
    s.add_argument("--task")
    s.set_defaults(fn=cmd_complete)

    s = sub.add_parser("show", help="show a node and its edges")
    s.add_argument("id")
    s.set_defaults(fn=cmd_show)

    s = sub.add_parser("claim", help="take a TTL lease on a task (manual use)")
    s.add_argument("id")
    s.add_argument("--owner", default=f"manual-{os.getpid()}")
    s.add_argument("--ttl", type=int)
    s.set_defaults(fn=cmd_claim)
    s = sub.add_parser("release")
    s.add_argument("id")
    s.set_defaults(fn=cmd_release)
    s = sub.add_parser("reset", help="reopen a stuck task")
    s.add_argument("id")
    s.set_defaults(fn=cmd_reset)
    sub.add_parser("reap", help="drop expired leases").set_defaults(fn=cmd_reap)

    s = sub.add_parser("run", help="run the orchestrator loop")
    s.add_argument("--agent", choices=["copilot", "claude", "codemie-claude", "cmd"], default="copilot")
    s.add_argument("--agent-cmd", help="for --agent cmd: executable; prompt in $ORCH_PROMPT_FILE")
    s.add_argument("--model")
    s.add_argument("--profile", help="CodeMie provider profile (codemie-claude only)")
    s.add_argument("--provider", help="CodeMie provider override (codemie-claude only)")
    s.add_argument("--parallel", "-j", type=int, default=1)
    s.add_argument("--max-sessions", type=int, help="stop starting new sessions after this many")
    s.add_argument("--threshold", type=int, help="context %% that triggers handoff (saved to settings)")
    s.set_defaults(fn=cmd_run)

    s = sub.add_parser("hook", help="(agent hook) read hook JSON on stdin")
    s.add_argument("event", choices=["pre", "post", "stop", "start"])
    s.set_defaults(fn=cmd_hook)

    s = sub.add_parser("graph", help="export the graph as Mermaid or Graphviz DOT")
    s.add_argument("--kinds", help="comma-separated node kinds "
                                   "(default: task,session,handoff,decision,attempt; all kinds with --task)")
    s.add_argument("--task", help="only this task and its direct neighbours")
    s.add_argument("--format", choices=["mermaid", "dot"], default="mermaid")
    s.add_argument("-o", "--output", help="write to a file instead of stdout")
    s.set_defaults(fn=cmd_graph)

    s = sub.add_parser("group", help="put existing tasks in a named group, or take them out of it")
    s.add_argument("ids", nargs="+", metavar="TASK")
    s.add_argument("--name", help="group name")
    s.add_argument("--clear", action="store_true", help="remove the tasks from their named group")
    s.set_defaults(fn=cmd_group)

    sub.add_parser("groups", help="show how tasks are grouped (inferred from subtasks and file directories)"
                   ).set_defaults(fn=cmd_groups)

    s = sub.add_parser("viz", help="interactive HTML view: task DAG, task graph, session timeline")
    s.add_argument("-o", "--output", help="HTML file to write (default: .orch/viz.html)")
    s.add_argument("--open", action="store_true", help="open the result in a browser")
    s.add_argument("--serve", action="store_true", help="serve a live view that follows a running `orch run`")
    s.add_argument("--port", type=int, default=8765, help="port for --serve (0 = pick a free one)")
    s.set_defaults(fn=cmd_viz)

    a = ap.parse_args(argv)
    a.fn(a)


if __name__ == "__main__":
    main()
