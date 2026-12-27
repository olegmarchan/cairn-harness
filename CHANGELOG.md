# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses
[Semantic Versioning](https://semver.org/) once it leaves the prototype stage.

## [Unreleased]

### Added

- Tasks are grouped automatically: a task and its subtasks form a group, and the other tasks are clustered by the
  files they touch, their directories and the words in file names and titles, so a feature that spans client and
  server stays together. A group is named after what its tasks share (a file name, a phrase from the titles or a
  module directory), without layer and boilerplate names like `index` or `server` (`orch groups` lists the result).
- `orch add --group NAME`, `orch subtask --group` and `orch group --name NAME T1 T2` / `--clear` name a group by
  hand; a name always wins over the inferred groups, and subtasks inherit their parent's group.
- `orch viz` opens on a new Attention view: stuck, failing, conflicting and stale tasks with how many tasks each
  holds up, the running sessions with their context fill, and the tasks that are ready to start.
- `orch viz` Tasks view for large projects: a status board of groups (needs attention, in progress, ready,
  waiting, completed) with finished work rolled up, and a drill-down into a group with its neighbouring tasks.

- `orch --version` reports the version and the branch and commit the code runs from, and
  `scripts/deploy-dev.sh` installs the `develop` branch with uv (see CONTRIBUTING.md).

- Timeline by worker slot: rows are slots instead of tasks, with per-slot busy percentage, highlighting of the
  selected task or group, time zoom and sticky slot labels.

### Changed

- A session still marked running is drawn for at most `session_timeout`, so a stale one no longer stretches to now.
- The header lists the number of ready tasks instead of every id once there are more than four.

## [0.1.0] - 2026-12-26

First public release (prototype).

### Added

- Task graph in SQLite (`.orch/graph.db`) with dependencies, sessions, handoffs, decisions, failed attempts,
  facts and commits, and an `orch` CLI to build and inspect it.
- One worker session per task in its own git worktree and branch, started with a briefing queried from the graph.
- Context-driven handover: agent hooks measure window fill, ask the agent to hand off at a soft threshold,
  deny everything except `git` and `orch` at a hard limit, and refuse to let a session end without
  `orch complete` or `orch handoff`. Automatic handoff after a worker crash.
- Verify-gated completion: a task is `done` only after its `verify` command passes in the task worktree and again
  on `orch/integration` after the merge, with rollback on failure.
- TTL leases with heartbeat, crash recovery (`orch reap`), parallel workers (`-j`), task splitting (`orch subtask`)
  and a per-task session limit (`stuck`).
- Worker adapters for Copilot CLI, Claude Code and the CodeMie Claude wrapper, plus any command (`--agent cmd`).
- Planner guidance installed by `orch init` for Copilot and Claude Code.
- `orch graph` (Mermaid and Graphviz DOT) and `orch viz`: an interactive, self-contained HTML view with a task
  DAG, a per-task graph and a session timeline, and a live mode (`orch viz --serve`).
- Installable package: `pipx install git+https://github.com/olegmarchan/cairn-harness.git`.
- A reproducible demo (`examples/demo.sh`) and a recorded real run with Claude Code in the README.

### Known limitations

- Window fill is measured from the last model call; the hard limit is a guardrail, not a sandbox.
- A subtask branches from `orch/integration` and does not see its parent's unmerged work.
- `orch/integration` must be merged into the main branch manually.
