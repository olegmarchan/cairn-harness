"""The orchestrator loop: claim ready tasks, run one worker session per task in its own worktree,
then ingest git, verify, merge or hand over to a fresh session."""
from __future__ import annotations

import os
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, FIRST_COMPLETED, wait
from pathlib import Path

from . import brief, gitops
from .agents import ADAPTERS
from .project import INTEGRATION_BRANCH, Project
from .store import Store

PKG_PARENT = Path(__file__).resolve().parent.parent


def write_shim(project: Project) -> Path:
    d = project.state / "bin"
    d.mkdir(parents=True, exist_ok=True)
    shim = d / "orch"
    shim.write_text(
        "#!/bin/sh\n"
        f': "${{ORCH_REPO:={project.repo}}}"; export ORCH_REPO\n'
        f'PYTHONPATH="{PKG_PARENT}${{PYTHONPATH:+:$PYTHONPATH}}" exec "{sys.executable}" -m orch "$@"\n')
    shim.chmod(0o755)
    return shim


def kill_tree(proc, grace=10):
    """Terminate the whole process group (agent CLI + the tools it spawned)."""
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(proc.pid, sig)
        except ProcessLookupError:
            return
        try:
            proc.wait(timeout=grace)
            return
        except subprocess.TimeoutExpired:
            continue


def run_verify(cmd, cwd, timeout=1800):
    p = subprocess.Popen(cmd, shell=True, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         stdin=subprocess.DEVNULL, text=True, start_new_session=True)
    try:
        out, _ = p.communicate(timeout=timeout)
        return p.returncode == 0, out[-4000:]
    except subprocess.TimeoutExpired:
        kill_tree(p)
        p.communicate()
        return False, f"verify timed out after {timeout}s"


class LeaseLost(RuntimeError):
    pass


class Runner:
    def __init__(self, project: Project, agent="copilot", parallel=1, model=None, agent_cmd=None,
                 max_total=None, log=None, profile=None, provider=None):
        self.p = project
        self.s = project.settings()
        self.agent = agent
        self.parallel = parallel
        self.max_total = max_total
        self.owner = f"orch-{os.getpid()}-{uuid.uuid4().hex[:6]}"
        self.shim = write_shim(project)
        self.adapter = ADAPTERS[agent](self.shim, model=model, cmd=agent_cmd,
                                       profile=profile, provider=provider)
        exe = shlex.split(agent_cmd)[0] if agent == "cmd" else agent
        if not shutil.which(exe):
            raise SystemExit(f"agent executable not found: {exe}")
        self.cancel = threading.Event()
        self.merge_lock = threading.Lock()
        self.procs: dict[str, subprocess.Popen] = {}
        self.started = 0
        self.log = log or (lambda m: print(f"[orch {time.strftime('%H:%M:%S')}] {m}", flush=True))

    def store(self):
        return Store(self.p.db_path)

    # ------------------------------------------------------------------ main loop
    def run(self):
        st = self.store()
        running = {}
        with ThreadPoolExecutor(self.parallel) as ex:
            try:
                while True:
                    for tid in st.reap():
                        self.log(f"lease expired on {tid}; back to queue")
                    can_start = self.max_total is None or self.started < self.max_total
                    for t in (st.ready_tasks() if can_start else []):
                        if len(running) >= self.parallel or (self.max_total and self.started >= self.max_total):
                            break
                        if t["id"] in running.values() or not st.claim(t["id"], self.owner, self.s.ttl):
                            continue
                        self.started += 1
                        running[ex.submit(self.work, t["id"])] = t["id"]
                    if not running:
                        break
                    done, _ = wait(running, return_when=FIRST_COMPLETED)
                    for f in done:
                        tid = running.pop(f)
                        try:
                            f.result()
                        except LeaseLost:
                            self.log(f"{tid}: lease lost to another runner; result discarded")
                        except Exception as e:  # keep the fleet going
                            self.log(f"{tid}: worker crashed: {e!r}")
                            self._crashed(st, tid, e)
            except KeyboardInterrupt:
                self.log("interrupted: stopping workers, releasing leases")
                self.cancel.set()
                for p in list(self.procs.values()):
                    kill_tree(p, grace=3)
                for tid in running.values():
                    st.release(tid, self.owner)
                    t = st.node(tid)
                    if t and t["status"] == "in_progress":
                        st.update_node(tid, status="open")
                raise
        return self.summary(st)

    def _crashed(self, st, tid, err):
        for sess in st.sessions(tid):
            if sess["status"] == "running" and sess["data"].get("owner") == self.owner:
                st.update_node(sess["id"], status="crashed", data={"error": repr(err)[:500]})
        crashes = st.node(tid)["data"].get("crashes", 0) + 1
        st.update_node(tid, data={"crashes": crashes, "last_error": repr(err)[:500]})
        self._requeue_or_stuck(st, tid)

    def _requeue_or_stuck(self, st, tid):
        t = st.node(tid)
        if len(st.sessions(tid)) >= self.s.max_sessions or t["data"].get("crashes", 0) >= self.s.max_sessions:
            st.update_node(tid, status="stuck")
            self.log(f"{tid}: STUCK after {self.s.max_sessions} sessions — needs a human or a split")
            result = "stuck"
        else:
            st.update_node(tid, status="open")
            result = "handed_off"
        st.release(tid, self.owner)
        return result

    def summary(self, st):
        tasks = st.nodes("task")
        by = {}
        for t in tasks:
            by.setdefault(t["status"], []).append(t["id"])
        self.log("summary: " + ", ".join(f"{k}={','.join(v)}" for k, v in sorted(by.items())))
        return by

    # ------------------------------------------------------------------ one session
    def work(self, tid):
        st = self.store()
        try:
            return self._work(st, tid)
        finally:
            st.close()

    def _work(self, st: Store, tid):
        t = st.node(tid)
        wt = gitops.ensure_worktree(self.p.repo, self.p.task_wt(tid), self.p.task_branch(tid), INTEGRATION_BRANCH)
        sid = st.start_session(tid, self.agent, self.owner)
        if not st.claim(tid, self.owner, self.s.ttl, sid):
            st.update_node(sid, status="cancelled")
            raise LeaseLost(tid)
        sdir = self.p.session_dir(sid)
        prompt = brief.build(st, self.p, tid, sid) + brief.PROTOCOL
        (sdir / "brief.md").write_text(prompt)
        self.log(f"{tid}: session {sid} ({self.agent}) in {wt}")

        env = dict(os.environ, ORCH_REPO=str(self.p.repo), ORCH_TASK=tid, ORCH_SESSION=sid, ORCH_AGENT=self.agent,
                   ORCH_CTX_THRESHOLD=str(self.s.ctx_threshold), ORCH_PROMPT_FILE=str(sdir / "brief.md"),
                   PATH=f"{self.shim.parent}{os.pathsep}{os.environ.get('PATH', '')}")
        self.adapter.prepare(wt, sdir, env)

        stop = threading.Event()
        lost = threading.Event()
        hb = threading.Thread(target=self._heartbeat, args=(tid, stop, lost), daemon=True)
        hb.start()
        logf = sdir / "agent.log"
        t0 = time.time()
        try:
            with logf.open("w") as out:
                proc = subprocess.Popen(self.adapter.command(prompt, sdir), cwd=wt, env=env, stdout=out,
                                        stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, start_new_session=True)
                self.procs[tid] = proc
                try:
                    rc = proc.wait(timeout=self.s.session_timeout)
                except subprocess.TimeoutExpired:
                    kill_tree(proc)
                    rc = proc.returncode
                    st.add_note("attempt", tid, sid, f"session {sid} killed after {self.s.session_timeout}s timeout")
                finally:
                    self.procs.pop(tid, None)
            info = self.adapter.parse_log(logf)
            st.update_node(sid, data={"exit_code": rc, "duration_s": round(time.time() - t0), **info})
            if self.cancel.is_set():
                st.update_node(sid, status="cancelled")
                return "cancelled"
            return self._after_session(st, tid, sid, wt, rc, info, lost)
        finally:
            stop.set()  # keep the lease alive through verify and merge

    def _heartbeat(self, tid, stop, lost):
        st = self.store()
        try:
            while not stop.wait(max(1, self.s.ttl / 3)):
                try:
                    if not st.heartbeat(tid, self.owner, self.s.ttl):
                        lost.set()
                        self.log(f"{tid}: lease lost")
                        return
                except Exception as e:  # e.g. database locked; retry on the next tick
                    self.log(f"{tid}: heartbeat error {e!r}")
        finally:
            st.close()

    def _check_lease(self, st, tid, lost):
        if lost.is_set() or not st.holds(tid, self.owner):
            raise LeaseLost(tid)

    # ------------------------------------------------------------------ outcome
    def _after_session(self, st: Store, tid, sid, wt, rc, info, lost):
        self._check_lease(st, tid, lost)
        leftover = gitops.commit_all(wt, f"orch: uncommitted work left by {sid} on {tid}")
        if leftover:
            st.add_note("progress", tid, sid, f"orchestrator auto-committed leftover changes {leftover[:8]}")
        for sha, subject, files in gitops.commits_since(wt, INTEGRATION_BRANCH):
            st.add_commit(tid, sid, sha, subject, files)

        t, sess = st.node(tid), st.node(sid)
        completed = sess["data"].get("completed")
        handoff = st.session_handoff(sid)
        verify = t["data"].get("verify")
        if verify:
            ok, out = run_verify(verify, wt)
            self._check_lease(st, tid, lost)
            gitops.clean(wt)  # agent work is committed above; drop verify artifacts so they never get committed
        else:
            ok, out = bool(completed), "no verify command: accepted the agent's completion claim"
        st.update_node(tid, data={"last_verify": {"ok": ok, "output": out, "session": sid, "at": time.time()}})
        self.log(f"{tid}: {sid} exit={rc} completed={bool(completed)} handoff={handoff['id'] if handoff else '-'} "
                 f"verify={'pass' if ok else 'FAIL'} ctx_max={sess['data'].get('ctx_max', '?')}%")

        if completed and ok:
            merged, why = self._merge(st, tid, sid, wt, lost)
            if merged:
                st.update_node(tid, status="done", data={"summary": completed, "merge_conflict": None})
                st.update_node(sid, status="done")
                st.release(tid, self.owner)
                gitops.remove_worktree(self.p.repo, wt)
                self.log(f"{tid}: DONE, merged into {INTEGRATION_BRANCH}")
                return "done"
            st.add_note("attempt", tid, sid, f"merge into {INTEGRATION_BRANCH} failed", why=why)
        elif completed and not ok:
            st.add_note("attempt", tid, sid, f"{sid} claimed completion but verify failed",
                        why=out.strip().splitlines()[-1][:300] if out.strip() else "")

        if not handoff and not completed:
            body = (f"**Automatic handoff** — session {sid} ended (exit {rc}) without writing a handoff.\n"
                    f"Commits are listed above; verify {'passed' if ok else 'failed'}.\n\n"
                    f"Last agent message:\n> " + (info.get("final") or "(none)").strip()[-1500:].replace("\n", "\n> "))
            st.add_handoff(tid, sid, body, data={"auto": True})
        st.update_node(sid, status="handed_off")
        return self._requeue_or_stuck(st, tid)

    def _merge(self, st, tid, sid, wt, lost):
        with self.merge_lock:
            self._check_lease(st, tid, lost)
            base = self.p.base_wt
            gitops.ensure_worktree(self.p.repo, base, INTEGRATION_BRANCH, INTEGRATION_BRANCH)
            gitops.clean(base)  # orchestrator-owned; verify runs leave build artifacts behind
            pre = gitops.head(base)
            ok, conflicts = gitops.merge(base, self.p.task_branch(tid), f"orch: merge {tid} {st.node(tid)['title']}")
            if not ok:
                st.update_node(tid, data={"merge_conflict": conflicts})
                return False, "conflicts: " + ", ".join(conflicts)
            verify = st.node(tid)["data"].get("verify")
            if verify:
                vok, out = run_verify(verify, base)
                gitops.clean(base)
                if not vok:
                    if gitops.head(base) != pre:
                        gitops.git(base, "reset", "-q", "--hard", pre)
                    return False, "verify failed after merging with integration branch: " + out[-500:]
            return True, ""
