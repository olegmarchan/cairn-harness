# orch — agent orchestrator with a task graph and context-driven handover

Prototype. Python 3.10+ (stdlib only), SQLite, git worktrees. Workers: Copilot CLI (`copilot -p`),
Claude Code (`claude -p`) or any command.

## Idea

- **Memoryless orchestrator.** The `orch run` loop keeps no history in its own context: all state
  lives in the graph `.orch/graph.db` and in git.
- **One session per task.** Each task gets its own worktree and branch `orch/task/<id>`; an agent session
  starts with a clean window and a **briefing**. The briefing is a query over the task's neighbourhood in the graph:
  acceptance criteria, dependencies, latest handoff, decisions, failed attempts, facts (marked
  STALE if their files changed), commits, uncommitted changes.
- **Context-driven handover.** Agent hooks (`orch hook pre|post|stop|start`) measure window fill
  after every tool call:
  - at the `threshold` (default 60%) an instruction is added to the model context: "commit, `orch handoff`, stop";
  - at `threshold + hard_margin` (default +15) PreToolUse denies everything except `git` and `orch` commands;
  - Stop: a session cannot end without `orch complete` or `orch handoff`.
  If the agent crashed without writing a handoff, the orchestrator commits the leftovers and writes an automatic handoff.
- **`done` is set by verification, not by the agent.** A task is closed only if the agent called `orch complete`
  and the `verify` command passed in the task worktree. The branch is then merged into `orch/integration`,
  and verify runs again after the merge. On a conflict or failure the merge is rolled back and the next
  session gets a warning in its briefing.
- **TTL claims.** The lease is renewed by a heartbeat while the agent process and the verify/merge step run.
  If the orchestrator dies, the lease expires and the task returns to the queue (`orch reap`).
- **Task splitting.** After `split_after_handoffs` handoffs the briefing suggests splitting the task. `orch subtask`
  creates a subtask that the parent waits for (a `depends_on` edge).
- **Limit.** After `max_sessions` sessions (or as many worker crashes) a task becomes `stuck` and needs a human.

Graph:

```
task ─depends_on→ task          session ─works_on→ task      session ─continues→ session
handoff|decision|attempt|fact|progress ─for→ task, ─by→ session
commit ─for→ task, ─touches→ file        task ─scope→ file        fact ─about→ file
```

## Quick start

```bash
export PATH="$PWD/bin:$PATH"          # from the prototype directory
cd /path/to/your/repo                 # needs at least one commit
orch init --ctx-threshold 50
orch add "Add a config parser" --accept "..." --verify "pytest -q tests/test_config.py"
orch add "CLI command validate" --deps T1 --verify "pytest -q tests/test_cli.py"
orch ls
orch run --agent copilot -j 2          # or --agent claude, or --agent cmd --agent-cmd "..."
orch ls; orch graph > graph.mmd        # Mermaid
git merge orch/integration             # take the result when you are happy with it
```

Worker commands (called by the agent inside a session; task and session come from env):
`orch note progress|decision|attempt|fact "..." [--why ...] [--files ...]`, `orch handoff --state --next --verify`,
`orch complete "summary"`, `orch subtask "..." --verify ...`, `orch brief`.

Management: `orch show <id>`, `orch ready`, `orch reset <id>` (put a `stuck` task back to work), `orch claim/release/reap`.

Settings live in `.orch/settings.json`: `ctx_threshold`, `ctx_hard_margin`, `ctx_window`, `ttl`, `max_sessions`,
`split_after_handoffs`, `session_timeout`.

## How agents are wired

| | Copilot CLI | Claude Code |
|---|---|---|
| launch | `copilot -p … --no-ask-user --output-format json`, `COPILOT_ALLOW_ALL=true` | `claude -p … --output-format stream-json --settings <session>/claude-settings.json --permission-mode bypassPermissions` |
| hooks | `<worktree>/.github/hooks/orch.json` (excluded via `.git/info/exclude`) | `--settings` file in the session directory |
| window fill | `~/.copilot/session-state/<sid>/events.jsonl` → `session.usage_record.inputTokens / maxPromptTokens` | `transcript_path` → `usage` of the last reply (input + cache) / `ctx_window` |
| hook response format | top-level `additionalContext`, `permissionDecision` | `hookSpecificOutput.{additionalContext, permissionDecision}` |
| after compaction | — | SessionStart(compact) re-injects the briefing |

Workers run with full tool permissions inside their worktree and in their own process group (killed as a
group on timeout or Ctrl-C). Only run them on repositories and machines where that is acceptable.

## What has been verified

- `python3 -m unittest discover -s tests` (10 tests). A fake agent covers: dependent tasks, threshold handoff,
  automatic handoff after a crash, an agent lying about completion → `stuck`, splitting via subtask, parallelism 3,
  cleanup of verify artifacts, stale facts, TTL and reap, crash-loop protection, no rollback of an earlier merge
  after a failed no-op merge.
- Live run on Copilot CLI 1.0.129 (gpt-5.6-luna): six tasks including a dependency chain. On task T5 with an 8%
  threshold and `hard_margin` 1: S8 (hard limit, handoff H1) → S9 (code and tests, handoff H2) → S10 (verify, complete)
  → merge.
- Claude Code: the adapter is written from the documentation but **has not been tested live** (no login on this machine).

## Limitations and next steps

- Window fill is measured from the last model call. For Claude the window size comes from `ctx_window`
  (set it accordingly for 1M-context models).
- The model can ignore the soft reminder: in the live run the agent finished an almost complete task instead. The hard
  deny (PreToolUse) is a guardrail against drift, not a sandbox.
- A subtask branches from `orch/integration` and does not see the parent's work that is not yet integrated.
- `orch/integration` has to be merged into the main branch manually.
- Junk the agent commits itself (`__pycache__` when there is no `.gitignore`) ends up in the branch.
- Next steps: task weights or priorities, search across other workers' traces (`agent.log`), an MCP wrapper
  around `orch`, a "thin planner" mode that fills the graph with tasks from a spec.
