"""Install project-level instructions that make a fresh planning session use orch."""
from __future__ import annotations

from pathlib import Path

MARK_BEGIN = "<!-- BEGIN ORCH PROJECT GUIDANCE -->"
MARK_END = "<!-- END ORCH PROJECT GUIDANCE -->"

BOOTSTRAP = f"""{MARK_BEGIN}
## orch orchestration

This project uses the local `orch` task orchestrator. For any non-trivial feature, project plan,
multi-file implementation, or request that needs multiple work sessions:

1. Use the `orch-orchestrator` skill/project workflow before editing application code.
2. Keep this planning session thin: inspect the repository, define verifiable tasks and
   dependencies, and execute them through `orch run` instead of implementing the whole plan in
   the current context.
3. Every task must have an independently runnable `--verify` command. A task's agent cannot mark
   it done; `orch` accepts completion only after verification.
4. Do not merge `orch/integration` into the main branch without explicit user approval.

If `orch` is not available on `PATH` or `.orch/graph.db` does not exist, run/ask for
`orch init` first rather than silently falling back to an untracked implementation.
{MARK_END}"""

SKILL = """---
name: orch-orchestrator
description: Plan, decompose, execute, hand off, monitor, and recover multi-step coding work through the local orch graph and worker fleet. Use for project planning, implementation of features spanning multiple files or sessions, parallel work, or resuming a partially completed task.
---
<!-- BEGIN ORCH MANAGED SKILL -->

# orch project orchestrator

Use this workflow when the user asks for a project plan, a multi-step feature, or implementation
large enough to outlive one reliable agent context. For a small, single-file change, normal direct
implementation is preferable.

## Planner responsibilities

The planner/lead session owns requirements, task decomposition, dependency order, verification,
monitoring, and final review. It must not become the implementation worker for the whole plan.

Before creating tasks:

1. Read the repository's project instructions, README, test/build configuration, and relevant source.
2. Establish the executable baseline and the exact commands that build or verify affected areas.
3. Identify independent work units and file ownership overlaps.
4. Ask the user to resolve genuinely ambiguous product or design requirements. Do not ask for
   implementation details that can be established from code and tests.

If the project has not been initialized, run `orch init` first. If `orch` is unavailable on
`PATH`, report that as a blocker; do not replace the graph with an informal markdown checklist.

## Create the task graph

Use `orch add` for each task. Every task needs:

- a concrete deliverable in the title;
- `--body` with relevant constraints and specification references;
- `--accept` with observable acceptance criteria;
- `--verify` with a non-interactive shell command returning zero only on success;
- `--files` when a useful scope hint is known;
- `--deps` for all tasks that must be complete and integrated first;
- `--group "name"` when several tasks belong to one feature area and should be shown together. It is optional:
  without it, groups are inferred from the files and titles. Use `orch group --name "name" T1 T2` to name
  existing tasks, and `orch groups` to see the result.

Keep dependencies minimal and tasks independently verifiable. Prefer disjoint file scopes for
parallel tasks. Do not declare two tasks ready in parallel if they both need to redesign the same
file or interface.

Commands:

```bash
orch add "..." --body "..." --accept "..." --files "..." --verify "..."
orch add "..." --body "..." --accept "..." --deps T1,T2 --verify "..."
orch ls
orch ready
orch brief --task T1 --protocol
```

Before execution, inspect `orch ls` and every task briefing. Fix vague acceptance criteria,
invalid dependencies, or a verification command that cannot run on a clean checkout.

## Execute through workers

Use the headless worker matching the environment:

```bash
orch run --agent copilot -j 2
# or
orch run --agent claude -j 2
# or, through CodeMie routing
orch run --agent codemie-claude -j 2 --profile <profile>
```

Start with `-j 1` for a coupled or unfamiliar repository. Increase parallelism only for tasks with
independent scopes. `orch run` starts a fresh worker context for each task, creates isolated
worktrees, handles context-triggered handoffs, verifies completion, and merges verified task
branches into `orch/integration`.

Do not:

- implement task-graph work directly in the planner context;
- launch an unrelated ad-hoc swarm for tasks already tracked by `orch`;
- edit a worker's task branch while it is actively running;
- trust an agent's completion claim without the `--verify` result;
- push or merge `orch/integration` into the main branch without user approval.

## Monitor and recover

```bash
orch ls
orch show <task-or-session-id>
orch graph
tail -f .orch/sessions/<session-id>/agent.log
```

If the orchestrator was interrupted:

```bash
orch reap
orch run --agent copilot -j 2
```

If a task is `stuck`, read its briefing, latest session log, failed verification, and worktree
before retrying:

```bash
orch brief --task T3
orch show T3
```

Repair the task definition or branch, then `orch reset T3`. If the task has repeated handoffs or
the scope is too large, split it with `orch subtask` from a worker, or define smaller graph tasks
with explicit dependencies. Do not repeatedly reset the same task without changing what caused
the failure.

## Finish

Run the project's full relevant checks against `orch/integration`, inspect the final diff, and report:

- tasks done/stuck;
- verification commands and their results;
- integration commits/branch diff;
- unresolved conflicts, assumptions, and manual follow-up.

Ask before merging `orch/integration` into the main branch or pushing. `orch` state is intentionally
local and excluded from git; the final code is transferred through the integration branch.
<!-- END ORCH MANAGED SKILL -->
"""


def _install_block(path: Path, block: str) -> bool:
    """Append/update one marked block; preserve all existing file content."""
    old = path.read_text() if path.exists() else ""
    if MARK_BEGIN in old and MARK_END in old:
        start = old.index(MARK_BEGIN)
        end = old.index(MARK_END, start) + len(MARK_END)
        new = old[:start] + block + old[end:]
    elif old:
        new = old.rstrip() + "\n\n" + block + "\n"
    else:
        new = block + "\n"
    if new == old:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(new)
    return True


def install(repo: Path) -> list[Path]:
    """Install planner bootstrap for Copilot + Claude and a detailed shared skill."""
    installed = []
    for relative in (".github/copilot-instructions.md", "CLAUDE.md"):
        path = repo / relative
        if _install_block(path, BOOTSTRAP):
            installed.append(path)
    skill = repo / ".claude/skills/orch-orchestrator/SKILL.md"
    skill.parent.mkdir(parents=True, exist_ok=True)
    current = skill.read_text() if skill.exists() else ""
    if (not current or "<!-- BEGIN ORCH MANAGED SKILL -->" in current) and current != SKILL:
        skill.write_text(SKILL)
        installed.append(skill)
    return installed
