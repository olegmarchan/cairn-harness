"""Build the handover briefing: a bounded query over the task's neighbourhood in the graph.

The briefing is what a fresh session gets instead of the previous session's transcript.
"""
from __future__ import annotations

from datetime import datetime

from . import gitops
from .project import INTEGRATION_BRANCH

MAX_LIST = 12
MAX_DEP_FACTS = 5
MAX_BODY = 6000


def _ts(t):
    return datetime.fromtimestamp(t).strftime("%m-%d %H:%M")


def _cut(s, n=MAX_BODY):
    s = s or ""
    return s if len(s) <= n else s[:n] + f"\n…[truncated {len(s) - n} chars]"


def _cut_head(s, n):
    """Keep the end: command output reports its errors last."""
    s = s or ""
    return s if len(s) <= n else f"…[truncated {len(s) - n} chars]\n" + s[-n:]


def _tail(items, n=MAX_LIST):
    return items[-n:], max(0, len(items) - n)


def stale_facts(store, tid, wt):
    """Fact is stale if any file it is about changed after the commit it was recorded at."""
    res = {}
    for f in store.notes(tid, "fact"):
        files, sha = f["data"].get("files") or [], f["data"].get("commit")
        if not files or not sha or wt is None or not (wt / ".git").exists():
            res[f["id"]] = None
            continue
        ch = gitops.changed_since(wt, sha, files)
        res[f["id"]] = ch if ch is None else bool(ch)
    return res


def build(store, project, tid, session_id=None):
    t = store.node(tid)
    if t is None:
        raise KeyError(tid)
    s = project.settings()
    d = t["data"]
    wt = project.task_wt(tid)
    has_wt = (wt / ".git").exists()
    L = []
    w = L.append

    w(f"# Task {tid}: {t['title']}")
    w(f"status: {t['status']}" + (f" · this is session {session_id}" if session_id else ""))
    if t["body"]:
        w("\n" + t["body"])
    if d.get("accept"):
        w(f"\n**Done when:** {d['accept']}")
    w(f"\n**Verify command** (run by the orchestrator, decides `done`): `{d.get('verify') or '— none —'}`")
    if d.get("files"):
        w("**Scope (files):** " + ", ".join(d["files"]))
    if d.get("parent"):
        w(f"**Subtask of:** {d['parent']} — {store.node(d['parent'])['title']}")

    deps = store.deps(tid)
    if deps:
        w("\n## Dependencies (already merged into the integration branch)")
        for dep in deps:
            last = store.handoffs(dep["id"])
            summary = (dep["data"].get("summary") or (last[-1]["body"].splitlines()[0] if last else "")).strip()
            w(f"- {dep['id']} [{dep['status']}] {dep['title']}" + (f" — {summary}" if summary else ""))
            files = sorted({f for c in store.commits(dep["id"]) for f in c["data"]["files"]})
            if files:
                more = len(files) - MAX_LIST
                w("  - changed: " + ", ".join(files[:MAX_LIST]) + (f" (+{more} more)" if more > 0 else ""))
            facts, _ = _tail(store.notes(dep["id"], "fact"), MAX_DEP_FACTS)
            stale = stale_facts(store, dep["id"], wt if has_wt else None)
            for f in facts:
                flag = " **[STALE — re-check]**" if stale.get(f["id"]) else ""
                w(f"  - fact {f['id']}: {_cut(f['title'], 600)}{flag}")

    warn = []
    sessions = store.sessions(tid)
    handoffs = store.handoffs(tid)
    if len(handoffs) >= s.split_after_handoffs:
        warn.append(f"This task has already been handed off {len(handoffs)} times. Strongly consider splitting it: "
                    f"`orch subtask \"…\" --verify \"…\"` creates a subtask this task will wait for.")
    if d.get("last_verify") and not d["last_verify"].get("ok"):
        warn.append("Last verify FAILED:\n```\n" + _cut_head(d["last_verify"].get("output", ""), 2500) + "\n```")
    if d.get("merge_conflict"):
        warn.append(f"Merging into `{INTEGRATION_BRANCH}` conflicted on: {', '.join(d['merge_conflict'])}. "
                    f"Run `git merge {INTEGRATION_BRANCH}`, resolve, commit.")
    if has_wt:
        b = gitops.behind(wt, INTEGRATION_BRANCH)
        if b:
            warn.append(f"Branch is {b} commit(s) behind `{INTEGRATION_BRANCH}`; merge it if you need newer work.")
    if warn:
        w("\n## ⚠ Attention")
        for x in warn:
            w(f"- {x}")

    if handoffs:
        w(f"\n## Latest handoff ({handoffs[-1]['id']}, {_ts(handoffs[-1]['created_at'])}) — start here")
        w(_cut(handoffs[-1]["body"]))
        if len(handoffs) > 1:
            w("\nEarlier handoffs: " + "; ".join(
                f"{h['id']}: {h['body'].strip().splitlines()[0][:120] if h['body'].strip() else ''}"
                for h in handoffs[:-1]))

    for kind, head in (("decision", "Decisions (keep unless you have a strong reason)"),
                       ("attempt", "Failed attempts (do not repeat the same approach without a new reason)")):
        items, more = _tail(store.notes(tid, kind))
        if items:
            w(f"\n## {head}")
            if more:
                w(f"_{more} older omitted — `orch show {tid}`_")
            for n in items:
                why = n["data"].get("why")
                w(f"- {n['id']}: {n['title']}" + (f" — because: {why}" if why else ""))

    facts, more = _tail(store.notes(tid, "fact"))
    if facts:
        st = stale_facts(store, tid, wt if has_wt else None)
        w("\n## Facts")
        for f in facts:
            flag = {True: " **[STALE — files changed since, re-check]**", None: ""}.get(st.get(f["id"]), "")
            files = f["data"].get("files")
            w(f"- {f['id']}: {f['title']}" + (f" (files: {', '.join(files)})" if files else "") + flag)

    prog, more = _tail(store.notes(tid, "progress"), 6)
    if prog:
        w("\n## Recent progress")
        for p in prog:
            w(f"- {_ts(p['created_at'])} {p['title']}")

    commits, more = _tail(store.commits(tid))
    if commits:
        w("\n## Commits on this task branch")
        for c in commits:
            w(f"- {c['data']['sha'][:8]} {c['title']} ({', '.join(c['data']['files'][:6])}"
              + ("…" if len(c['data']['files']) > 6 else "") + ")")

    if has_wt:
        st = gitops.git(wt, "status", "--short", check=False)
        if st:
            w("\n## Uncommitted changes in worktree\n```\n" + _cut(st, 1500) + "\n```")

    if sessions:
        w(f"\n_History: {len(sessions)} session(s) so far: "
          + ", ".join(f"{x['id']}({x['status']}, ctx {x['data'].get('ctx_pct', '?')}%)" for x in sessions[-6:]) + "_")
    return "\n".join(L) + "\n"


PROTOCOL = """
---
## How to work (orchestrator protocol)

You are one worker session in a multi-agent orchestrator. Your context window is limited; anything not
written to the graph or committed to git is lost when this session ends. The `orch` command is on PATH
and already knows your task and session (env ORCH_TASK / ORCH_SESSION).

1. First run the verify command (if any) to see the real current state; trust code over notes.
2. Work in small steps. After each meaningful step: `git commit`, then record what matters:
   - `orch note progress 'what was done'`
   - `orch note decision 'chose X' --why 'reason'`
   - `orch note attempt 'tried Y' --why 'failed because Z'`   (so nobody repeats it)
   - `orch note fact 'foo() at src/foo.py:40-62 returns bar' --files src/foo.py`   (re-checked when files change)
   Quote orch text with single quotes: in double quotes the shell expands `$` and backticks, so `orch`
   rejects such commands.
3. If the task is too large: `orch subtask 'title' --verify 'cmd' --accept 'criteria'` and hand off.
4. When you believe the task is complete: commit, then `orch complete 'one-line summary'` and stop.
   The orchestrator runs the verify command; only that marks the task done.
5. If you are told the context is getting full, or you cannot finish: commit, then write a handoff and stop.
   The next session has the same context budget, so spare it from re-reading. Pass the text on stdin with a
   quoted heredoc, so the shell cannot alter it:
```
orch handoff --file - <<'EOF'
**State:** what is done and committed, what is not
**Next steps:** exact actions, in order
**Read:** path:lines the next session needs, and only those
**Skip:** files or areas not worth reading again
**Changed behaviour:** existing behaviour you altered, where regressions could hide (or "none")
**How to check:** command
EOF
```
   Being stopped by the context guard is not a failed attempt; do not record it with `orch note attempt`.
Do not work on other tasks. Do not edit files under .orch/.
"""
