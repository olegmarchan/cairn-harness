import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from orch import brief, ctx, gitops, viz  # noqa: E402
from orch.agents import CodemieClaude  # noqa: E402
from orch.brief import build  # noqa: E402
from orch.guidance import MARK_BEGIN  # noqa: E402
from orch.project import INTEGRATION_BRANCH, Project  # noqa: E402
from orch.runner import Runner  # noqa: E402
from orch.store import Store  # noqa: E402

FAKE = f"{sys.executable} {ROOT / 'tests' / 'fake_agent.py'}"


def make_repo(tmp):
    repo = Path(tmp) / "repo"
    repo.mkdir()
    for c in (["init", "-q", "-b", "main"], ["config", "user.email", "t@t"], ["config", "user.name", "t"]):
        subprocess.run(["git", *c], cwd=repo, check=True)
    (repo / "README").write_text("x\n")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=repo, check=True)
    return repo


class LauncherTests(unittest.TestCase):
    def test_launcher_resolves_symlink_from_outside_repository(self):
        with tempfile.TemporaryDirectory() as tmp:
            bindir = Path(tmp) / "home" / ".local" / "bin"
            bindir.mkdir(parents=True)
            link = bindir / "orch"
            link.symlink_to(ROOT / "bin" / "orch")
            p = subprocess.run([str(link), "--help"], cwd=tmp, capture_output=True, text=True)
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertIn("graph-backed task orchestrator", p.stdout)

    def test_launcher_resolves_relative_symlink_chains(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            (t / "bin").mkdir()
            link1 = t / "bin" / "orch"
            link2 = t / "orch-current"
            link2.symlink_to(ROOT / "bin" / "orch")
            link1.symlink_to("../orch-current")
            p = subprocess.run([str(link1), "--help"], cwd=t, capture_output=True, text=True)
            self.assertEqual(p.returncode, 0, p.stderr)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = make_repo(self.tmp.name)
        os.environ["ORCH_WT_ROOT"] = str(Path(self.tmp.name) / "wt")
        os.environ.pop("ORCH_REPO", None)
        self.p = Project(self.repo)
        self.p.init()
        self.st = Store(self.p.db_path)

    def tearDown(self):
        self.st.close()
        os.environ.pop("ORCH_WT_ROOT", None)
        self.tmp.cleanup()


class StoreTests(Base):
    def test_init_installs_shared_planner_guidance(self):
        self.assertIn(MARK_BEGIN, (self.repo / ".github/copilot-instructions.md").read_text())
        self.assertIn(MARK_BEGIN, (self.repo / "CLAUDE.md").read_text())
        skill = self.repo / ".claude/skills/orch-orchestrator/SKILL.md"
        self.assertIn("name: orch-orchestrator", skill.read_text())
        self.assertIn("Keep this planning session thin",
                      (self.repo / ".github/copilot-instructions.md").read_text())

    def test_guidance_preserves_existing_instructions_and_is_idempotent(self):
        copilot = self.repo / ".github/copilot-instructions.md"
        copilot.write_text("# Existing guidance\nKeep this line.\n\n" + copilot.read_text())
        before_tail = copilot.read_text()
        self.p.init()
        text = copilot.read_text()
        self.assertTrue(text.startswith("# Existing guidance\nKeep this line."))
        self.assertEqual(text.count(MARK_BEGIN), 1)
        self.p.init()
        self.assertEqual((self.repo / ".github/copilot-instructions.md").read_text(), text)
        self.assertIn("Keep this line", before_tail)

    def test_init_does_not_overwrite_foreign_orch_skill(self):
        skill = self.repo / ".claude/skills/orch-orchestrator/SKILL.md"
        skill.write_text("---\nname: orch\ndescription: Team-specific workflow\n---\nCustom text.\n")
        self.p.init()
        self.assertIn("Custom text.", skill.read_text())
        self.assertNotIn("BEGIN ORCH MANAGED SKILL", skill.read_text())

    def test_init_can_skip_agent_guidance(self):
        other_parent = Path(self.tmp.name) / "other-parent"
        other_parent.mkdir()
        other = make_repo(other_parent)
        Project(other).init(install_agent_guidance=False)
        self.assertFalse((other / "CLAUDE.md").exists())
        self.assertFalse((other / ".github/copilot-instructions.md").exists())
        self.assertFalse((other / ".claude/skills/orch-orchestrator/SKILL.md").exists())

    def test_ready_respects_deps_and_leases(self):
        a = self.st.add_task("a")
        b = self.st.add_task("b", deps=[a])
        self.assertEqual([t["id"] for t in self.st.ready_tasks()], [a])
        self.assertTrue(self.st.claim(a, "w1", ttl=100))
        self.assertFalse(self.st.claim(a, "w2", ttl=100))
        self.assertEqual(self.st.ready_tasks(), [])
        # an expired lease (dead worker) puts the task back into the queue
        self.assertEqual(self.st.reap(now=time.time() + 101), [a])
        self.assertTrue(self.st.claim(a, "w2", ttl=100))
        self.st.update_node(a, status="done")
        self.st.release(a)
        self.assertEqual([t["id"] for t in self.st.ready_tasks()], [b])


    def test_add_task_with_unknown_dep_creates_nothing(self):
        with self.assertRaises(KeyError):
            self.st.add_task("x", deps=["T99"])
        self.assertEqual(self.st.nodes("task"), [])


class RunnerFailureTests(Base):
    def setUp(self):
        super().setUp()
        s = self.p.settings()
        s.max_sessions = 2
        self.p.save_settings(s)

    def test_crashing_worker_ends_stuck_instead_of_looping(self):
        tid = self.st.add_task("simple")
        r = Runner(self.p, agent="cmd", agent_cmd=FAKE, log=lambda m: None)
        r.adapter.prepare = lambda *a: (_ for _ in ()).throw(RuntimeError("boom"))
        r.run()
        t = self.st.node(tid)
        self.assertEqual((t["status"], t["data"]["crashes"]), ("stuck", 2))
        self.assertIsNone(self.st.claim_of(tid))

    def test_failed_noop_merge_does_not_roll_back_earlier_merge(self):
        a = self.st.add_task("simple A", verify="test -f T1.txt")
        # passes in the task worktree, fails in the integration worktree; agent commits nothing
        self.st.add_task("liar B", deps=[a],
                         verify='test "$(git rev-parse --abbrev-ref HEAD)" != orch/integration')
        Runner(self.p, agent="cmd", agent_cmd=FAKE, log=lambda m: None).run()
        self.assertTrue((self.p.base_wt / "T1.txt").exists())
        self.assertEqual(self.st.node("T2")["status"], "stuck")


class HookTests(Base):
    def setUp(self):
        super().setUp()
        self.tid = self.st.add_task("t")
        self.sid = self.st.start_session(self.tid, "copilot", "o")
        self.env = {"ORCH_TASK": self.tid, "ORCH_SESSION": self.sid, "ORCH_AGENT": "copilot",
                    "ORCH_CTX_THRESHOLD": "60"}

    def h(self, ev, payload, **env):
        return ctx.handle(ev, payload, self.st, self.p, {**self.env, **env})

    def test_post_nudges_once_above_threshold_in_agent_format(self):
        self.assertIsNone(self.h("post", {"ctx_pct": 30}))
        self.assertIn("handoff", self.h("post", {"ctx_pct": 61})["additionalContext"])
        self.assertIsNone(self.h("post", {"ctx_pct": 62}))  # no spam on every tool call
        self.assertIsNotNone(self.h("post", {"ctx_pct": 67}))
        out = self.h("post", {"ctx_pct": 80}, ORCH_AGENT="claude")
        self.assertEqual(out["hookSpecificOutput"]["hookEventName"], "PostToolUse")

    def test_pre_denies_non_orch_tools_above_hard_limit(self):
        bash = lambda c: {"tool_name": "Bash", "tool_input": {"command": c}}
        self.h("post", {"ctx_pct": 74})
        self.assertIsNone(self.h("pre", bash("pytest")))  # below threshold + hard margin (60+15)
        self.h("post", {"ctx_pct": 80})
        self.assertEqual(self.h("pre", bash("pytest; git status"))["permissionDecision"], "deny")
        self.assertIn("hookSpecificOutput", self.h("pre", {"tool_name": "Edit", "tool_input": {}}, ORCH_AGENT="claude"))
        self.assertIsNone(self.h("pre", bash('git commit -am "wip; part 1" && orch handoff --next "a | b"')))
        self.st.add_handoff(self.tid, self.sid, "x")
        self.assertIsNone(self.h("pre", bash("pytest")))

    def test_pre_denies_orch_text_the_shell_would_rewrite_at_any_context_size(self):
        payload = {"tool_name": "Bash", "tool_input": {"command": 'orch handoff --next "use $(\'alarm\') here"'}}
        self.h("post", {"ctx_pct": 1})
        out = self.h("pre", payload)
        self.assertEqual(out["permissionDecision"], "deny")
        self.assertIn("<<'EOF'", out["permissionDecisionReason"])
        claude = self.h("pre", payload, ORCH_AGENT="claude")["hookSpecificOutput"]
        self.assertEqual(claude["permissionDecision"], "deny")

    def test_nudge_points_to_the_stdin_handoff(self):
        self.assertIn("orch handoff --file -", self.h("post", {"ctx_pct": 61})["additionalContext"])

    def test_handoff_from_stdin_is_stored_verbatim(self):
        body = "**State:** uses $('alarm'), costs $16, runs `build`"
        env = dict(os.environ, ORCH_REPO=str(self.repo), ORCH_TASK=self.tid, ORCH_SESSION=self.sid)
        run = lambda text: subprocess.run([sys.executable, "-m", "orch", "handoff", "--file", "-"], cwd=ROOT,
                                          env=env, input=text, capture_output=True, text=True)
        r = run(body + "\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.st.handoffs(self.tid)[-1]["body"].strip(), body)
        self.assertNotEqual(run("  \n").returncode, 0)
        self.assertEqual(len(self.st.handoffs(self.tid)), 1)

    def test_stop_blocked_until_handoff_or_complete(self):
        self.assertEqual(self.h("stop", {})["decision"], "block")
        self.assertIsNone(self.h("stop", {"stop_hook_active": True}))
        self.st.add_handoff(self.tid, self.sid, "x")
        self.assertIsNone(self.h("stop", {}))

    def test_measure_from_real_transcript_formats(self):
        d = Path(self.tmp.name)
        cl = d / "claude.jsonl"
        cl.write_text("\n".join(json.dumps(o) for o in [
            {"type": "assistant", "message": {"usage": {"input_tokens": 10, "cache_read_input_tokens": 90000,
                                                         "cache_creation_input_tokens": 10000}}},
            {"type": "assistant", "isSidechain": True, "message": {"usage": {"input_tokens": 5}}},
            {"type": "user", "message": {"content": "x"}}]))
        self.assertEqual(ctx.measure("claude", {"transcript_path": str(cl)}, 200000)[0], 50)
        cp = d / "events.jsonl"
        cp.write_text("\n".join(json.dumps(o) for o in [
            {"type": "session.usage_record", "data": {"usage": {"inputTokens": 50000, "maxPromptTokens": 200000}}},
            {"type": "session.usage_record", "data": {"usage": {"inputTokens": 150000, "maxPromptTokens": 200000}}},
            {"type": "assistant.message", "data": {}}]))
        self.assertEqual(ctx.measure("copilot", {"transcript_path": str(cp)}, 1)[0], 75)

    def test_codemie_claude_is_measured_as_claude(self):
        cp = Path(self.tmp.name) / "claude.jsonl"
        cp.write_text(json.dumps({
            "type": "assistant",
            "message": {"usage": {"input_tokens": 1, "cache_read_input_tokens": 99,
                                  "cache_creation_input_tokens": 0}},
        }))
        self.assertEqual(ctx.measure("codemie-claude", {"transcript_path": str(cp)}, 200)[0], 50)


class CommandFilterTests(unittest.TestCase):
    def assert_filter(self, expected, *commands):
        for cmd in commands:
            with self.subTest(cmd=cmd):
                self.assertIs(ctx.only_orch_or_git(cmd), expected)

    def test_allows_orch_and_git_in_every_shell_form(self):
        self.assert_filter(
            True,
            'orch note progress "a" && \\\norch note fact "b" --files x && \\\n  orch handoff \\\n  --state "c"',
            'git add a.py \\\n  b.py',
            'orch handoff --state "line one\nrm -rf is only text; | here"',
            "git commit -m \"$(cat <<'EOF'\nsubject\n\nit's a \"body\"\nEOF\n)\"",
            "git commit -F - <<-EOF\n\tdon't stop\n\tEOF\norch complete done",
            "# save state; don't lose it\ngit add -A  # everything\norch handoff -m '#1 done'",
            "git status 2>&1\ngit log -1 >/dev/null 2>&1; orch ls &>/dev/null",
            "git commit -am x\n\n",
        )

    def test_denies_other_commands_wherever_they_hide(self):
        self.assert_filter(
            False,
            'orch note progress "a"\nrm -rf x',
            'git status\n\nrm -rf x',
            'orch ls # note\nrm -rf x',
            'git log x#y && rm -rf x',
            'orch note progress "#1" && rm -rf x',
            'orch ls && \\\nrm -rf x',
            'orch ls \\\\\nrm -rf x',
            'orch ls & rm -rf x',
            'orch note x $(rm -rf x)',
            "git commit -F - <<EOF\nmsg\nEOF\nrm -rf x",
            "orch ls <<< a\nrm -rf x",
            "orch note 'unterminated",
            "",
            "# only a comment",
        )


class ShellRewriteTests(unittest.TestCase):
    def assert_rewritten(self, expected, *commands):
        for cmd in commands:
            with self.subTest(cmd=cmd):
                self.assertIs(ctx.rewritten_orch_text(cmd), expected)

    def test_detects_text_the_shell_would_change(self):
        self.assert_rewritten(
            True,
            'orch handoff --next "use $(\'alarmLevel\') here"',
            'orch note progress "costs $16 000"',
            'orch note fact "see `build`"',
            'orch handoff --state $(cat x)',
            'orch complete "done in $HOME"',
            'orch subtask "t" --verify "test $(wc -l f)"',
            '/x/.orch/bin/orch --repo /x note decision "y" --why "${z}"',
            'orch note progress "ok" && \\\norch handoff --next "$(x)"',
            "orch handoff --file - <<EOF\nuse $('a')\nEOF",
        )

    def test_leaves_safe_commands_alone(self):
        self.assert_rewritten(
            False,
            "orch handoff --next 'use $(\"alarmLevel\") and `x`'",
            'orch note progress "costs \\$16 000"',
            'orch note progress "100% $ done, regex a$"',
            "orch handoff --file - <<'EOF'\nuse $('a') `b` $5\nEOF",
            "orch handoff --file - <<EOF\nplain text\nEOF",
            "git commit -m \"$(cat <<'EOF'\nmsg\nEOF\n)\"",
            'orch show T1 && echo $HOME',
            "orch note 'unterminated",
        )


class AdapterTests(unittest.TestCase):
    def test_codemie_claude_command_keeps_claude_flags_and_wrapper_routing(self):
        a = CodemieClaude(Path("/tmp/orch"), model="claude-sonnet", profile="team", provider="litellm")
        cmd = a.command("do work", Path("/tmp/session"))
        self.assertEqual(cmd[0], "codemie-claude")
        self.assertIn("--provider", cmd)
        self.assertIn("litellm", cmd)
        self.assertIn("--profile", cmd)
        self.assertIn("team", cmd)
        self.assertIn("--task", cmd)
        self.assertIn("--settings", cmd)
        self.assertIn("--output-format", cmd)
        self.assertIn("do work", cmd)
        self.assertIn("--no-analytics-report", cmd)


class BriefTests(Base):
    def test_fact_goes_stale_when_its_file_changes(self):
        tid = self.st.add_task("t")
        wt = gitops.ensure_worktree(self.p.repo, self.p.task_wt(tid), self.p.task_branch(tid), INTEGRATION_BRANCH)
        (wt / "a.py").write_text("1")
        gitops.commit_all(wt, "a")
        self.st.add_note("fact", tid, None, "a is 1", data={"files": ["a.py"], "commit": gitops.head(wt)})
        self.assertNotIn("STALE", build(self.st, self.p, tid))
        (wt / "a.py").write_text("2")
        gitops.commit_all(wt, "a2")
        self.assertIn("STALE", build(self.st, self.p, tid))

    def test_failed_verify_output_keeps_the_error_at_the_end(self):
        tid = self.st.add_task("t")
        output = "FIRST-LINE\n" + "passing test\n" * 400 + "AssertionError: THE-REAL-REASON"
        self.st.update_node(tid, data={"last_verify": {"ok": False, "output": output}})
        text = build(self.st, self.p, tid)
        self.assertIn("THE-REAL-REASON", text)
        self.assertIn("truncated", text)
        self.assertNotIn("FIRST-LINE", text)


    def test_dependent_task_gets_files_and_facts_of_its_dependencies(self):
        a = self.st.add_task("base")
        b = self.st.add_task("next", deps=[a])
        self.st.add_commit(a, None, "a" * 40, "impl", ["src/api.py", "src/util.py"])
        self.st.add_commit(a, None, "b" * 40, "fix", ["src/api.py"])
        self.st.add_note("fact", a, None, "api() returns bytes", data={"files": ["src/api.py"]})
        text = build(self.st, self.p, b)
        self.assertIn("changed: src/api.py, src/util.py", text)
        self.assertIn("api() returns bytes", text)

    def test_protocol_asks_for_line_pointers_and_a_quoted_heredoc(self):
        for needle in ("orch handoff --file - <<'EOF'", "**Read:**", "path:lines", "**Skip:**",
                       "**Changed behaviour:**", "single quotes"):
            self.assertIn(needle, brief.PROTOCOL)


class EndToEnd(Base):
    def test_fleet_with_handover(self):
        s = self.p.settings()
        s.max_sessions = 2
        s.ttl = 30
        self.p.save_settings(s)
        A = self.st.add_task("simple A", verify="test -f T1.txt && touch build-artifact.tmp")
        B = self.st.add_task("long B", deps=[A], verify="touch build-artifact.tmp; grep -q part2 T2.txt")
        C = self.st.add_task("crash C", verify="grep -q done T3.txt")
        D = self.st.add_task("liar D", verify="false")
        E = self.st.add_task("split E", verify="test -f T5.txt")

        by = Runner(self.p, agent="cmd", agent_cmd=FAKE, parallel=3, log=lambda m: None).run()
        st = self.st
        status = {t["id"]: t["status"] for t in st.nodes("task")}
        self.assertEqual(status, {A: "done", B: "done", C: "done", D: "stuck", E: "done", "T6": "done"}, by)

        # context handover: nudge only above threshold, stop blocked before handoff, allowed after
        low, high = json.loads((self.p.state / f"hooks-{B}.json").read_text())
        self.assertIsNone(low)
        self.assertIn("75% full", high["hookSpecificOutput"]["additionalContext"])
        self.assertEqual(json.loads((self.p.state / f"stop-{B}.json").read_text())["decision"], "block")
        self.assertIsNone(json.loads((self.p.state / f"stop2-{B}.json").read_text()))

        # the second session of B got the handoff, decisions and failed attempts from the graph
        second = (self.p.state / f"briefs-{B}.log").read_text().split("=====")[1]
        for needle in ("NEXT-STEP-MARKER", "write in two parts", "single pass", "context ran out",
                       "Dependencies", "simple A"):
            self.assertIn(needle, second)
        self.assertEqual(len(st.sessions(B)), 2)

        # crash -> automatic handoff, then recovery
        self.assertTrue(st.handoffs(C)[0]["data"].get("auto"))
        # liar -> recorded failed attempts, never merged
        self.assertTrue(any("verify failed" in a["title"] for a in st.notes(D, "attempt")))

        base = self.p.base_wt
        self.assertEqual((base / "T2.txt").read_text(), "part1\npart2\n")  # incl. auto-committed leftover
        for f in ("T1.txt", "T3.txt", "T5.txt", "T6.txt"):
            self.assertTrue((base / f).exists(), f)
        self.assertFalse((base / "T4.txt").exists())
        self.assertEqual(gitops.git(base, "status", "--porcelain"), "")  # verify artifacts cleaned up
        self.assertNotIn("build-artifact.tmp", gitops.git(base, "ls-files"))
        self.assertNotIn(".orch", gitops.git(base, "ls-files"))
        self.assertNotIn(".github/hooks", gitops.git(base, "ls-files"))


class VizTests(Base):
    def setUp(self):
        super().setUp()
        st = self.st
        self.a = st.add_task("Parser <b>bold</b> \"quoted\"", verify="true", files=["src/a.py"])
        self.b = st.add_task("CLI", deps=[self.a])
        s = st.start_session(self.a, "fake", "o")
        st.update_node(s, status="handed_off", data={"started": 1000.0, "duration_s": 60, "ctx_max": 70})
        st.add_handoff(self.a, s, "state")
        st.add_note("fact", self.a, s, "uses yaml", data={"files": ["src/a.py"]})
        st.add_commit(self.a, s, "c" * 40, "Add parser", ["src/a.py"])
        self.snap = viz.snapshot(st, self.p)

    def test_snapshot_has_graph_ready_and_settings(self):
        self.assertEqual(self.snap["ready"], [self.a])
        self.assertEqual(self.snap["settings"]["ctx_threshold"], 60)
        self.assertEqual(self.snap["settings"]["session_timeout"], 3600)
        kinds = {n["kind"] for n in self.snap["nodes"]}
        self.assertTrue({"task", "session", "handoff", "fact", "commit", "file"} <= kinds)
        json.dumps(self.snap)

    def test_neighbourhood_selection(self):
        nodes, edges = viz.select(self.snap, task=self.a)
        ids = {n["id"] for n in nodes}
        self.assertIn(self.b, ids)  # a dependent is a direct neighbour
        self.assertTrue(any(i.startswith("C:") for i in ids) and "file:src/a.py" in ids)
        self.assertTrue(all(e["src"] in ids and e["dst"] in ids for e in edges))
        nodes, _ = viz.select(self.snap, kinds=["task", "session"], task=self.b)
        self.assertEqual({n["kind"] for n in nodes}, {"task"})
        self.assertEqual({n["id"] for n in nodes}, {self.a, self.b})
        with self.assertRaises(KeyError):
            viz.select(self.snap, task="S1")

    def test_mermaid_is_well_formed(self):
        text = viz.to_mermaid(self.snap, task=self.a)
        self.assertTrue(text.startswith("graph LR"))
        self.assertIn(f"{self.b} -->|depends_on| {self.a}", text)
        self.assertIn("classDef s_open", text)
        self.assertIn(f"class {self.a} focus", text)
        for line in text.splitlines():  # ids must not contain characters Mermaid rejects
            if "-->" in line:
                src, dst = line.split("-->")[0].split()[0], line.split("|")[-1].strip()
                self.assertRegex(src + dst, r"^\w+$")
        self.assertNotIn('"quoted"', text)  # quotes in titles are neutralised
        self.assertNotIn("<b>", text)
        self.assertNotIn("file:", text)

    def test_dot_escapes_and_covers_all_nodes(self):
        text = viz.to_dot(self.snap, kinds=list(viz.ALL_KINDS))
        self.assertTrue(text.startswith("digraph orch {") and text.rstrip().endswith("}"))
        self.assertIn('\\"quoted\\"', text)
        edge_lines = [l for l in text.splitlines() if re.match(r"^\s+\w+ -> \w+ \[", l)]
        self.assertEqual(len(edge_lines), len(self.snap["edges"]))

    def test_html_embeds_data_safely(self):
        self.st.add_task("</script><script>alert(1)</script>")
        html = viz.render_html(viz.snapshot(self.st, self.p))
        self.assertNotIn("</script><script>alert", html)
        self.assertIn("\\u003c/script", html)
        self.assertEqual(html.count("</script>"), 1)
        live = viz.render_html(None, live=True)
        self.assertIn('"live": true', live)

    def test_cli_graph_and_viz(self):
        env = dict(os.environ, ORCH_REPO=str(self.repo))
        run = lambda *a: subprocess.run([sys.executable, "-m", "orch", *a], cwd=ROOT, env=env,
                                        capture_output=True, text=True)
        r = run("graph", "--task", self.a, "--format", "dot")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("digraph orch", r.stdout)
        self.assertNotEqual(run("graph", "--kinds", "nope").returncode, 0)
        self.assertNotEqual(run("graph", "--task", "T99").returncode, 0)
        out = Path(self.tmp.name) / "v.html"
        r = run("viz", "-o", str(out))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("orch graph", out.read_text())


class VersionTests(unittest.TestCase):
    def test_version_names_the_running_code(self):
        from orch.cli import version_string
        v = version_string()
        self.assertTrue(v.startswith("cairn-harness 0."), v)
        r = subprocess.run([sys.executable, "-m", "orch", "--version"], cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), v)
        self.assertIn("checkout:", v)  # these tests run from a source checkout


class GroupTests(Base):
    def groups(self):
        return viz.infer_groups(viz.snapshot(self.st, self.p))

    def members(self):
        return sorted(sorted(g["tasks"]) for g in self.groups())

    def test_no_tasks_no_groups(self):
        self.assertEqual(viz.infer_groups({"nodes": []}), [])

    def test_feature_spans_directories(self):
        # one feature worked across server, client and tests: no common directory, but shared files and names
        a = self.st.add_task("record replays", files=["src/replay.ts", "src/world.ts", "test/replay.test.ts"])
        b = self.st.add_task("replay viewer", files=["src/replay.ts", "public/replayPlayer.js", "public/replay.html"])
        c = self.st.add_task("replay overlay", files=["public/replay.js", "public/replayPlayer.js"])
        d = self.st.add_task("minimap", files=["public/minimap.js", "test/minimap.test.ts"])
        e = self.st.add_task("minimap scale", files=["public/minimap.js"])
        f = self.st.add_task("audio cues", files=["public/audio.js"])
        by = {tuple(g["tasks"]): g for g in self.groups()}
        self.assertEqual(set(by), {(a, b, c), (d, e)})
        self.assertTrue(any("replay" in k for k in by[(a, b, c)]["keys"]), by[(a, b, c)]["keys"])
        self.assertIn("replay", by[(a, b, c)]["label"])
        self.assertEqual(by[(a, b, c)]["kind"], "feature")
        self.assertTrue(by[(a, b, c)]["id"].startswith("feature:"))
        self.assertNotIn(f, [t for g in by.values() for t in g["tasks"]])

    def test_shared_directory_groups_a_module(self):
        ids = [self.st.add_task(f"work {i}", files=[f"src/auth/m{i}.py", f"tests/auth/test_m{i}.py"]) for i in range(4)]
        other = [self.st.add_task(f"misc {i}", files=[f"docs/page{i}.md"]) for i in range(2)]
        by = [g for g in self.groups() if g["tasks"] == ids]
        self.assertEqual(len(by), 1)
        self.assertIn("src/auth/", by[0]["keys"])
        self.assertTrue(all(o not in by[0]["tasks"] for o in other))  # the docs pages are a separate pair at most

    def test_files_touched_by_everyone_do_not_merge_unrelated_tasks(self):
        for name in ("alpha", "beta", "gamma", "delta", "epsilon", "zeta", "eta", "theta"):
            self.st.add_task(f"build {name}", files=["public/app.js", "public/index.html", f"public/{name}.js"])
        self.assertEqual(self.groups(), [])

    def test_task_with_no_files_stays_ungrouped(self):
        self.st.add_task("a", files=["src/x/a.py"])
        self.st.add_task("b", files=["src/x/b.py"])
        lone = self.st.add_task("nothing in common")
        self.assertNotIn(lone, [t for g in self.groups() for t in g["tasks"]])

    def test_subtasks_group_transitively_and_take_precedence(self):
        root = self.st.add_task("big task", files=["src/auth/a.py"])
        s1 = self.st.add_task("piece 1", parent=root, files=["src/auth/b.py"])
        s2 = self.st.add_task("piece 2", parent=s1, files=["src/auth/c.py"])
        self.st.add_task("solo", files=["src/auth/d.py"])
        g = {x["id"]: x for x in self.groups()}
        self.assertEqual(g[f"parent:{root}"]["tasks"], [root, s1, s2])
        self.assertEqual(g[f"parent:{root}"]["label"], "big task")
        self.assertEqual(sum(1 for x in g.values() for t in x["tasks"] if t == s1), 1)  # in exactly one group

    def test_group_name_keeps_phrases_and_drops_duplicates(self):
        self.st.add_task("Build first-person hands", files=["public/viewmodel.js"])
        self.st.add_task("Add first-person gadget props", files=["public/viewmodel.js", "test/viewmodel.test.ts"])
        self.st.add_task("Show replay viewer", files=["public/replayPlayer.js", "test/replayViewer.test.ts"])
        self.st.add_task("Replay viewer polish", files=["public/replayPlayer.js"])
        by = {g["label"]: g for g in self.groups()}
        self.assertIn("first-person · viewmodel", by)      # a phrase stays whole instead of "first · person"
        self.assertIn("replay-viewer", by)                  # not "replay-viewer · replay player"

    def test_group_names_skip_layer_and_boilerplate_names(self):
        ids = [self.st.add_task(f"ui work {i}", files=["public/index.html", "public/styles.css", f"public/feature{i}.js"])
               for i in range(3)]
        ids += [self.st.add_task(f"search part {i}", files=[f"src/search/part{i}.py"]) for i in range(3)]
        labels = [g["label"] for g in self.groups()]
        self.assertFalse(any(w in l for l in labels for w in ("index", "styles", "public")), labels)

    def test_group_labels_are_unique(self):
        for i in range(3):
            self.st.add_task(f"cache a{i}", files=[f"src/cache/a{i}.py"])
        for i in range(3):
            self.st.add_task(f"cache b{i}", files=[f"lib/cache/b{i}.py"])
        labels = [g["label"] for g in self.groups()]
        self.assertEqual(len(labels), len(set(labels)), labels)

    def test_named_group_wins_over_inference(self):
        a = self.st.add_task("record replays", files=["src/replay.ts"], group="Client UI")
        b = self.st.add_task("replay viewer", files=["src/replay.ts", "public/replayPlayer.js"])
        c = self.st.add_task("replay overlay", files=["public/replayPlayer.js"])
        g = {x["id"]: x for x in self.groups()}
        self.assertEqual(g["label:client ui"]["tasks"], [a])           # one task is enough when you name it
        self.assertEqual(g["label:client ui"]["kind"], "label")
        self.assertEqual(g["label:client ui"]["label"], "Client UI")
        self.assertTrue(all(a not in x["tasks"] for x in g.values() if x["kind"] != "label"))
        self.assertTrue(any(x["tasks"] == [b, c] for x in g.values()))  # the rest is still inferred

    def test_group_names_compare_ignoring_case_and_spacing(self):
        a = self.st.add_task("a", group="client ui")
        b = self.st.add_task("b", group="  Client   UI ")
        g = self.groups()
        self.assertEqual([(x["label"], x["tasks"]) for x in g], [("client ui", [a, b])])

    def test_subtask_inherits_the_parents_named_group(self):
        root = self.st.add_task("big", group="Billing")
        inherit = self.st.add_task("piece", parent=root)
        own = self.st.add_task("other piece", parent=root, group="Reports")
        by = {x["label"]: x["tasks"] for x in self.groups()}
        self.assertEqual(by["Billing"], [root, inherit])
        self.assertEqual(by["Reports"], [own])

    def test_orch_group_command_sets_and_clears(self):
        ids = [self.st.add_task(f"t{i}") for i in range(3)]
        env = dict(os.environ, ORCH_REPO=str(self.repo))
        run = lambda *a: subprocess.run([sys.executable, "-m", "orch", *a], cwd=ROOT, env=env, capture_output=True, text=True)
        r = run("group", "--name", "client UI", ids[0], ids[1])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual({x["label"]: x["tasks"] for x in self.groups()}, {"client UI": ids[:2]})
        self.assertEqual(run("group", "--clear", ids[0]).returncode, 0)
        self.assertEqual({x["label"]: x["tasks"] for x in self.groups()}, {"client UI": [ids[1]]})
        self.assertEqual(run("group", "--clear", ids[1]).returncode, 0)
        self.assertEqual(self.groups(), [])                              # nobody has the name any more
        bad = run("group", "--name", "x", ids[2], "T99")                  # nothing changes when one id is unknown
        self.assertNotEqual(bad.returncode, 0)
        self.assertEqual(self.st.node(ids[2])["data"]["group"], "")
        self.assertNotEqual(run("group", ids[2]).returncode, 0)            # neither --name nor --clear

    def test_add_command_accepts_group(self):
        env = dict(os.environ, ORCH_REPO=str(self.repo))
        r = subprocess.run([sys.executable, "-m", "orch", "add", "task", "--group", "Search"], cwd=ROOT, env=env,
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.st.node(r.stdout.strip())["data"]["group"], "Search")

    def test_grouping_is_deterministic(self):
        for i in range(6):
            self.st.add_task(f"w{i}", files=[f"src/mod{i % 2}/f{i}.py"])
        self.assertEqual(self.groups(), self.groups())

    def test_snapshot_and_cli_expose_groups(self):
        ids = [self.st.add_task(f"t{i}", files=[f"src/payments/m{i}.py"]) for i in range(3)]
        self.assertEqual(viz.snapshot(self.st, self.p)["groups"][0]["tasks"], ids)
        env = dict(os.environ, ORCH_REPO=str(self.repo))
        r = subprocess.run([sys.executable, "-m", "orch", "groups"], cwd=ROOT, env=env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("src/payments/", r.stdout)
        self.assertIn("3 tasks", r.stdout)


if __name__ == "__main__":
    unittest.main()
