# cairn-harness — an agent harness with graph-based handoff

A cairn is a stack of stones that travellers leave on a trail so the next person does not lose the way. This
project does the same for coding agents: every session leaves markers in a task graph, so the next session,
with a fresh context window, continues the work instead of starting over. The command-line tool is `orch`.

Prototype. Python 3.9+ (stdlib only), SQLite, git worktrees. Workers: Copilot CLI (`copilot -p`),
Claude Code (`claude -p`), the CodeMie Claude wrapper (`codemie-claude`), or any command.

## See it work

Three small tasks, run by real Claude Code sessions (`examples/demo.sh` reproduces this): T1 and T2 are independent
and run in parallel, T3 depends on both.

![Task DAG: T3 waits for T1 and T2](docs/img/tasks.png)

T1 is where the harness earns its keep. Its first session (S1) reached 61% of its context window, the hard limit
for this run, so it was stopped from doing anything but `git` and `orch`. It had committed `slugify.py` but not the
tests, so `verify` failed and the task was **not** marked done. Instead S1 wrote a handoff, and a fresh session
(S3) started from a briefing built from the graph, wrote the tests, and passed `verify`:

> **State:** `slugify.py` is implemented and committed (`f8957f2`). `test_slugify.py` has not been created yet.
> **Next steps:** 1. Create `test_slugify.py` using `unittest` with at least 8 test cases covering: basic
> lowercasing/spaces, accented characters (NFKD folding), punctuation runs ... 2. Run `python3 -m unittest -q
> test_slugify` and verify all tests pass. 3. Commit, record notes, then `orch complete`.
> **Read:** `slugify.py:1-36` **Skip:** `README.md`, `.gitignore` **Changed behaviour:** none (new module)

![Session timeline: S1 hands off at the hard limit, S3 finishes T1, T3 starts after T1 and T2](docs/img/timeline.png)

![Graph around T1: both sessions, the handoff, decisions, facts and commits](docs/img/task-graph.png)

<details>
<summary>The <code>orch run</code> output of this run</summary>

```
[orch 21:04:34] T2: session S2 (claude) in /private/tmp/demo-textkit.orch-wt/T2
[orch 21:04:34] T1: session S1 (claude) in /private/tmp/demo-textkit.orch-wt/T1
[orch 21:06:50] T2: S2 exit=0 completed=True handoff=- verify=pass ctx_max=41%
[orch 21:06:50] T2: DONE, merged into orch/integration
[orch 21:08:03] T1: S1 exit=0 completed=False handoff=H1 verify=FAIL ctx_max=61%
[orch 21:08:04] T1: session S3 (claude) in /private/tmp/demo-textkit.orch-wt/T1
[orch 21:09:46] T1: S3 exit=0 completed=True handoff=- verify=pass ctx_max=40%
[orch 21:09:46] T1: DONE, merged into orch/integration
[orch 21:09:46] T3: session S4 (claude) in /private/tmp/demo-textkit.orch-wt/T3
[orch 21:11:30] T3: S4 exit=0 completed=True handoff=- verify=pass ctx_max=50%
[orch 21:11:30] T3: DONE, merged into orch/integration
[orch 21:11:30] summary: done=T1,T2,T3
```

</details>

After the run, `orch/integration` held the merged work of all three tasks and its 28 tests passed.

Notes on this demo:

- To make a handoff happen on tiny tasks, the run uses a deliberately small window (`--ctx-window 40000`, handoff
  requested at 45%, hard limit at 60%). Real projects should set the model's real window size.
- The Claude Code CLI (2.1.281) was configured with an Anthropic-compatible gateway, and the model behind it was
  not an Anthropic model. The run demonstrates the harness and its Claude Code integration, not the behaviour of any
  particular model.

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

## How the initial planner learns to use `orch`

`orch init` installs project-level guidance for both planners:

- `.github/copilot-instructions.md` for Copilot CLI;
- `CLAUDE.md` for Claude Code and the `codemie-claude` wrapper;
- `.claude/skills/orch-orchestrator/SKILL.md`, a shared detailed skill that Copilot and Claude can load.

The bootstrap files are short and tell the initial model to stay in a planning/coordination role
and use the graph for non-trivial work. The skill contains the detailed workflow: inspect the
repository, create verifiable tasks, review the dependency graph, run the worker fleet, recover
stuck tasks, and review `orch/integration`.

Existing instruction files are not overwritten. `orch init` appends or replaces only a block between
`<!-- BEGIN ORCH PROJECT GUIDANCE -->` and `<!-- END ORCH PROJECT GUIDANCE -->`; all other project
instructions remain intact. The operation is idempotent, so it is safe to run `init` again when
upgrading the prototype.

The recommended bootstrap sequence for a new repository is therefore:

```bash
cd /path/to/target-repo
orch init

# Start a fresh planner only after init so it sees the project instructions:
copilot
# or:
claude
```

Then ask normally, for example: “Plan and implement feature X.” The planner should inspect the repo,
populate `orch`, show the resulting task graph, and start `orch run` when execution is approved.
For an opt-out, `orch init --no-agent-guidance` skips all three files; the orchestrator still works,
but the initial model will not receive the automatic planning policy.

Do not put the full workflow into a personal/global instruction unless `orch` is intended to govern
all repositories. Project-local instructions are safer: they activate only after `init`.

## Run a real project

The command is named **`orch`**. Run it from a target repository after adding this prototype's `bin`
directory to `PATH`.

### 0. Prerequisites

You need:

- Python 3.9 or newer (the test suite runs on 3.9, 3.10, 3.12 and 3.13) and git;
- a git repository with at least one commit;
- Copilot CLI (`copilot`), Claude Code (`claude`), or the CodeMie Claude wrapper
  (`codemie-claude`) installed and authenticated;
- test/build commands that work non-interactively;
- permission to let an agent edit files and run shell commands in isolated worktrees.

Check the agent CLI before doing project work:

```bash
python3 --version
git --version
copilot --version       # for the Copilot worker
copilot login           # if it is not authenticated
# or:
claude --version        # for the Claude worker
# complete Claude login first if needed
# or:
codemie-claude health   # for the CodeMie-routed Claude worker
```

Install the `orch` command (recommended; there are no dependencies):

```bash
pipx install git+https://github.com/olegmarchan/cairn-harness.git
# or, with uv:
uv tool install git+https://github.com/olegmarchan/cairn-harness.git

orch --help
```

To upgrade, repeat the command with `--force`. To try the unreleased development version, install the `develop`
branch instead: `uv tool install --force --reinstall "git+https://github.com/olegmarchan/cairn-harness.git@develop"`
(`orch --version` then shows the branch and commit).

Or run it from a checkout, which is handy for development:

```bash
git clone https://github.com/olegmarchan/cairn-harness.git
cd cairn-harness
export PATH="$PWD/bin:$PATH"
orch --help
```

If you run from a checkout and want `orch` available from any directory, create a symlink in `~/.local/bin`
and add that directory to the appropriate shell profile.

For zsh (the default shell on macOS):

```bash
mkdir -p ~/.local/bin
ln -sf "/absolute/path/to/cairn-harness/bin/orch" ~/.local/bin/orch

grep -qxF 'export PATH="$HOME/.local/bin:$PATH"' ~/.zshrc ||
  echo 'export PATH="$HOME/.local/bin:$PATH"' >> ~/.zshrc
source ~/.zshrc

orch --help
```

For bash:

```bash
mkdir -p ~/.local/bin
ln -sf "/absolute/path/to/cairn-harness/bin/orch" ~/.local/bin/orch

profile=~/.bashrc
[[ "$(uname -s)" == "Darwin" ]] && profile=~/.bash_profile
grep -qxF 'export PATH="$HOME/.local/bin:$PATH"' "$profile" ||
  echo 'export PATH="$HOME/.local/bin:$PATH"' >> "$profile"
source "$profile"

orch --help
```

The symlink remains valid when the repository code changes, so updates do not need to be
reinstalled. However you install it, `orch` must be on `PATH`: if it is not, a worker cannot call `orch` for
notes, handoff, and completion.

### 1. Prepare the target repository

Start from the branch and commit that should be the baseline:

```bash
cd /path/to/your/repo
git switch main                 # or the intended baseline branch
git status --short
git log -1 --oneline
```

Commit or stash your local work first. The repository does **not** have to be clean at `init`, but a
clear baseline makes it much easier to understand task branches and review the final merge.

Make sure generated files are ignored. In particular, verify/build output that is accidentally
committed by an agent becomes part of its task branch. A typical test is:

```bash
git status --short
```

### 2. Initialize `orch`

```bash
orch init \
  --ctx-threshold 50 \
  --ctx-window 200000 \
  --ttl 600 \
  --max-sessions 4
```

`init` creates:

- `.orch/graph.db` — SQLite task, session, handoff, and commit graph;
- `.orch/settings.json` — orchestration settings;
- `.orch/sessions/<session-id>/` — worker brief, raw worker log, and metadata;
- branch `orch/integration`, initially pointing at the current `HEAD`;
- a sibling worktree directory `<repo>.orch-wt/`, with `_integration` for the integration branch and
  one directory per task, such as `<repo>.orch-wt/T1`.

It also installs the project-local planner guidance described above. These instruction and skill
files are part of the target repository, so commit them if the team should use `orch` after clone.
Use `--no-agent-guidance` if only local experimentation is wanted.

`.orch` and the generated Copilot hook are excluded locally through `.git/info/exclude`; they are
not committed into task branches. Set `ORCH_WT_ROOT` before `init` if task worktrees must live elsewhere:

```bash
export ORCH_WT_ROOT=/absolute/path/to/worktrees
```

The example sets 50%; the built-in default is 60%. Treat the value as an operational limit, not a
task-progress signal. A lower value is useful for deliberately short worker sessions. The hard stop
happens at `ctx_threshold + ctx_hard_margin`.

### 3. Decompose the project into verifiable tasks

Each task must have an independently runnable acceptance check. A task definition has:

- `title` — a concrete deliverable;
- `--body` — constraints, relevant architecture, and links to a spec;
- `--accept` — observable acceptance criteria;
- `--verify` — a non-interactive shell command whose exit code decides success;
- `--files` — optional comma-separated scope hint;
- `--deps` — optional comma-separated task IDs that must finish first;
- `--group` — optional name of the feature area the task belongs to (see "Visualize the graph").

Example:

```bash
orch add "Create and validate the configuration parser" \
  --body "Support YAML and JSON. Preserve the public API described in docs/config.md." \
  --accept "Parser unit tests pass; invalid files return ConfigError." \
  --files "src/config.py,tests/test_config.py" \
  --verify "pytest -q tests/test_config.py"
# prints T1

orch add "Add the config validate CLI command" \
  --body "Use the parser from T1. Read a file path and exit 2 for an invalid config." \
  --accept "Both happy-path and invalid-input CLI tests pass." \
  --files "src/cli.py,tests/test_config_cli.py" \
  --deps T1 \
  --verify "pytest -q tests/test_config.py tests/test_config_cli.py"
# prints T2
```

Dependencies are directed: the task in `--deps` must be merged before the new task becomes ready.
`orch ready` lists currently claimable tasks:

```bash
orch ready
orch ls
orch brief --task T1 --protocol
```

Good task boundaries:

- one worker should normally finish within a handful of files and a few commits;
- each task should own disjoint files when possible; parallel tasks that edit the same file will
  create merge work later;
- verification must not require interactive input, a browser, credentials, or a long-lived server
  unless the command starts and stops that dependency itself;
- write the full integration-sensitive test command, not merely a syntax check;
- use `--deps` for order, not just as documentation.

If a verification command creates build output, add it to the repository's `.gitignore` or make the
command clean up after itself. Orchestrator-side cleanup does not remove output that the worker has
already committed.

### 4. Start the worker fleet

Use Copilot:

```bash
orch run --agent copilot -j 3 --model auto
```

Use Claude:

```bash
orch run --agent claude -j 2 --model auto
```

Use Claude through CodeMie:

```bash
orch run --agent codemie-claude -j 2

# Select a CodeMie profile/provider/model explicitly when required:
orch run --agent codemie-claude --profile default --provider ai-run-sso --model claude-sonnet-4-5
```

`codemie-claude` is a separate adapter but uses Claude-compatible hooks and transcript parsing. The
wrapper is launched in silent headless mode with `--task`; `--profile`, `--provider`, and `--model`
are consumed by CodeMie, while `--settings`, hook files, and JSON streaming are passed to Claude
Code underneath.

`-j` limits concurrent task sessions. Ready tasks are claimed with leases, workers run in separate
worktrees, and integration branch merges are serialized. Start with `-j 1`; increase it once tasks
are known to be independent.

Useful `run` controls:

```bash
# Persist a different context handover threshold.
orch run --agent copilot --threshold 40 -j 2

# Stop launching sessions after 8 attempts in this invocation.
# Per-task retry count still comes from max_sessions in settings.
orch run --agent copilot --max-sessions 8

# Test another headless agent. It must read $ORCH_PROMPT_FILE itself.
orch run --agent cmd --agent-cmd "/path/to/worker --non-interactive" -j 1
```

All production adapters run the child agent with full edit/shell permissions so hooks can guide a
non-interactive worker. Do not run them in an untrusted checkout.

`orch run` continues until there is no runnable task, or the invocation-level
`--max-sessions` cap is reached. Handoff creates a new worker session for the same task. A successful
`done` task is merged into `orch/integration`, after which dependent tasks become ready.

### 5. Understand what happens to a task

For each task, `orch`:

1. creates/reuses `orch/task/T1` and `<repo>.orch-wt/T1`;
2. gives the worker a graph briefing and the standard worker protocol;
3. starts a headless agent session and monitors context use;
4. records notes, handoffs, and commits in `.orch/graph.db`;
5. commits worker leftovers when the agent exits;
6. runs the task's `--verify` command;
7. if the worker called `orch complete` and verification passed, merges the task branch into
   `orch/integration` and verifies the integration worktree;
8. otherwise starts another session, or marks the task `stuck` at `max_sessions`.

The soft context threshold is a request. The hard threshold is enforced by the PreToolUse hook: once
reached, only `git` and `orch` commands are allowed. The worker should therefore commit, write
`orch handoff`, and stop immediately rather than continue editing.

Workers are instructed to use:

```bash
orch note progress 'Added the parser and baseline tests'
orch note decision 'Read YAML through safe_load' --why 'Avoid arbitrary object construction'
orch note attempt 'Tried parser X' --why 'Did not support duplicate-key detection'
orch note fact 'parse_config (src/config.py:40-58) raises ConfigError for malformed YAML' --files src/config.py

orch handoff --file - <<'EOF'
**State:** Parser and happy-path tests are committed in abc1234; invalid-input case is unfinished.
**Next steps:** Add the two malformed-YAML tests, fix error wrapping, then run the verify command.
**Read:** src/config.py:40-58, tests/test_config.py:1-30
**Skip:** src/cli.py (unchanged)
**Changed behaviour:** none
**How to check:** pytest -q tests/test_config.py
EOF

orch complete 'Configuration parser implemented and verified'
```

The text must reach `orch` unchanged: PreToolUse rejects `orch note|handoff|complete|subtask` commands whose
text the shell would expand (`$` or backticks in double quotes, or an unquoted heredoc), at any context size.
A task with dependencies also receives their changed files and facts in its briefing.

Use `attempt` for approaches that should not be repeated. Do not use it merely because a context
limit forced handoff.

### 6. Monitor and inspect a run

In another terminal, from the target repository:

```bash
orch ls
orch ready
orch show T1
orch show S3
orch brief --task T1
orch viz --serve --open        # live graph in the browser, see "Visualize the graph" below
tail -f .orch/sessions/S3/agent.log
```

`orch ls` shows task state, readiness, dependencies, session count, handoff count, and `SPLIT?` when
repeated handoffs suggest a task is too large. `orch show` prints a node and its graph edges. The raw
session log is useful for debugging tool calls and hook denials.

Task states are:

- `open` — waiting for work, possibly blocked by dependencies;
- `in_progress` — claimed by a live worker;
- `done` — verify passed in both task and integration worktrees, and the branch was merged;
- `stuck` — session/crash limit reached, human intervention needed.

#### Visualize the graph

Interactive page (one self-contained HTML file, no network access needed):

```bash
orch viz                       # writes .orch/viz.html
orch viz --open                # ... and opens it
orch viz --serve --open        # live: follows a running `orch run`, refreshes every 3 s (127.0.0.1:8765)
orch viz --serve --port 0      # pick a free port
```

Four views, switchable at the top; the side panel shows the selected node in full (handoff text, decisions with
reasons, failed attempts, last verify output, commits, sessions):

- **Attention** (the default) — what needs a person, most blocking first, plus a summary of the whole project. Each
  item names the problem (`STUCK`, `VERIFY FAILED`, `MERGE CONFLICT`, `STALE CLAIM` for a task nobody is working on,
  `SPLIT?`), says how many tasks wait behind it, shows the tail of the failing output and the command to fix it.
  Below are the sessions running now with their context fill, and the tasks that are ready to start. A badge on
  the tab counts the problems.
- **Tasks** — small projects show the dependency DAG, left to right in execution order, with cards coloured by
  status and `READY`, `CLAIMED` and `SPLIT?` flags. Past about two dozen tasks the view switches to groups
  (see below) so that it stays readable: a **board** that sorts groups into *Needs attention*, *In progress*,
  *Ready to start*, *Waiting on dependencies* and *Completed*, with finished work rolled up into one card
  (`Hide completed`). Hover a card to see what it waits for and what it unlocks. Click a group to open it: you
  get its tasks as a flow, plus dimmed neighbours from other groups that you can click to jump there.
  Double-click a task to open its graph. A `Layout` switch brings back the flow view for the whole project.
- **Task graph** — one task and its direct neighbours (sessions, handoffs, decisions, attempts, facts, progress,
  commits, files). Toggle node kinds in the toolbar, drag nodes, scroll to zoom. Dotted edges are bookkeeping
  (`by`, `about`, `touches`, `scope`); hover an edge for its meaning.
- **Timeline** — one row per worker slot, so the number of rows is the peak parallelism and the view stays small
  however many tasks there are. Each bar is a session (labelled with its task); sessions that overlap in time
  land on different rows, and each row shows how busy its slot was. The strip under a bar is peak context fill
  against the handoff threshold (green, amber above the threshold, red above the hard limit). Diamonds are
  handoffs, crosses are failed attempts, dots are decisions, ticks are commits. Selecting a task, session or
  group highlights its sessions. Idle gaps longer than 15 minutes are collapsed. Scroll to move, Ctrl+scroll (or
  the + and - buttons) to zoom the time axis; the initial zoom makes a typical session readable and starts at
  the latest activity.

Groups are inferred from what the graph already records, so nothing has to be labelled by hand. A task and the
subtasks split off from it form a group. The remaining tasks are clustered by what they work on: the files they
touch (an exact shared file counts most), their directories, and the words in file names and titles. That finds
features that cut across layers (a replay viewer that touches `src/replay.ts` and `public/replayPlayer.js`) as
well as modules that live in one directory. Files that almost every task touches (`app.js`, `index.html`) are
ignored, and test files only contribute their names. A group is named after what its tasks share: a file name, a phrase from the titles (`first-person`) or a module
directory, skipping layer and boilerplate names such as `index`, `styles` or `server`; hover a card for the full list.
`orch groups` prints the result, which is also how to check why a task landed where it did; tasks with nothing in
common with the others stay ungrouped.

When the inference is weak, name the group yourself. A name always wins over what is inferred:

```bash
orch add "Show the alarm level in the HUD" --group "client UI" ...   # when creating a task
orch group --name "client UI" T14 T15 T18 T19                        # for tasks that already exist
orch group --clear T15                                               # back to the inferred group
```

Names are compared ignoring case and spacing, and a subtask stays in its parent's named group unless it is given
its own with `orch subtask --group`.

Text exports for docs and other tools:

```bash
orch graph > graph.mmd                        # Mermaid; node colours follow status
orch graph --task T3                          # T3 and its neighbours, all node kinds
orch graph --kinds task                       # only the task dependency graph
orch graph --format dot -o graph.dot          # Graphviz: dot -Tsvg graph.dot -o graph.svg
```

Mermaid renders natively in GitHub/GitLab markdown (` ```mermaid `), mermaid.live, and the VS Code Mermaid
preview. `orch viz` reads `graph.db` only; it never writes to the graph.

### 7. Resume or recover

An interrupted `orch run` can normally be started again:

```bash
orch ls
orch reap
orch run --agent copilot -j 2
```

`reap` removes expired task claims. Active claims are renewed by heartbeat and are not reaped. Do
not run `release` or `reset` while a worker is still alive.

For a `stuck` task:

```bash
orch show T3
orch brief --task T3
git -C ../<repo>.orch-wt/T3 status --short
git -C ../<repo>.orch-wt/T3 log --oneline
```

Fix the task definition or branch as needed, then:

```bash
orch reset T3
orch run --agent copilot -j 1
```

If the task is too large, split it rather than repeatedly resetting:

```bash
# from inside a worker/session context
orch subtask "Isolate parser error types" \
  --accept "Error tests pass" \
  --verify "pytest -q tests/test_errors.py"
```

Creating a subtask adds it to the graph and makes the current parent task wait for it. Subtasks start
from `orch/integration`; they do not inherit the parent's uncommitted or unmerged work.

If a task keeps failing merge verification, inspect the integration worktree directly:

```bash
git -C ../<repo>.orch-wt/_integration status --short
git -C ../<repo>.orch-wt/_integration log --oneline -10
```

When several tasks need the same files, reduce parallelism or add dependencies. `-j` protects
execution with a merge lock, but it cannot make independently authored conflicting changes
semantically compatible.

### 8. Review and land the result

`orch` never pushes and never merges into your main branch automatically. Review the integration
branch, then merge it from the original repository:

```bash
git diff main...orch/integration
git log --oneline --decorate main..orch/integration
git switch main
git merge --no-ff orch/integration
git status --short
git push origin main
```

You can also review task branches individually:

```bash
git diff main...orch/task/T1
git diff orch/task/T1..orch/integration
```

The durable automation state is in `.orch`. Because it is intentionally excluded from git, it is not
transferred by clone, push, or the final integration merge. Back up `.orch/graph.db` and
`.orch/settings.json` separately if the run history must survive workspace replacement.

### 9. Change settings

Edit `.orch/settings.json` directly between runs:

```json
{
  "ctx_threshold": 50,
  "ctx_window": 200000,
  "ttl": 600,
  "max_sessions": 4,
  "split_after_handoffs": 2,
  "ctx_hard_margin": 15,
  "session_timeout": 3600
}
```

- `ctx_threshold`: soft handoff threshold, percent;
- `ctx_hard_margin`: added to the threshold before other tools are denied;
- `ctx_window`: fallback/Claude context size; set it to the selected model's real limit;
- `ttl`: lease duration in seconds; heartbeat renews it while the worker/verification runs;
- `max_sessions`: session and worker-crash limit per task;
- `split_after_handoffs`: number after which the briefing recommends splitting;
- `session_timeout`: maximum lifetime of one worker process.

For a model with a 1M context window, set `ctx_window` to `1000000` for Claude. Copilot reports
`maxPromptTokens` in its usage events, so the measured value overrides the fallback.

## How agents are wired

| | Copilot CLI | Claude Code | CodeMie Claude wrapper |
|---|---|---|---|
| launch | `copilot -p … --no-ask-user --output-format json`, `COPILOT_ALLOW_ALL=true` | `claude -p … --output-format stream-json` | `codemie-claude --task … --output-format stream-json` |
| hooks | `<worktree>/.github/hooks/orch.json` (excluded via `.git/info/exclude`) | `--settings` file in the session directory | same Claude settings/hooks underneath the wrapper |
| window fill | Copilot usage events → `inputTokens / maxPromptTokens` | transcript `usage` of the last reply / `ctx_window` | same as Claude; `transcript_path` comes from the underlying Claude process |
| hook response format | top-level `additionalContext`, `permissionDecision` | `hookSpecificOutput.{additionalContext, permissionDecision}` | same as Claude |
| profile/model routing | `--model` | `--model` | `--profile`, `--provider`, `--model` |
| after compaction | — | SessionStart(compact) re-injects the briefing | same as Claude |

Workers run with full tool permissions inside their worktree and in their own process group (killed as a
group on timeout or Ctrl-C). Only run them on repositories and machines where that is acceptable.

## What has been verified

- `python3 -m unittest discover -s tests` (24 tests, including graph export and the visualization page's data and
  embedding). The HTML views were checked by hand in headless Chrome against a real multi-task run and a synthetic
  graph with handoffs, a stuck task, a running session and multi-day idle gaps. A fake agent covers: dependent tasks, threshold handoff,
  automatic handoff after a crash, an agent lying about completion → `stuck`, splitting via subtask, parallelism 3,
  cleanup of verify artifacts, stale facts, TTL and reap, crash-loop protection, no rollback of an earlier merge
  after a failed no-op merge.
- Live run on Copilot CLI 1.0.129 (gpt-5.6-luna): six tasks including a dependency chain. On task T5 with an 8%
  threshold and `hard_margin` 1: S8 (hard limit, handoff H1) → S9 (code and tests, handoff H2) → S10 (verify, complete)
  → merge.
- Claude Code 2.1.281, live: a single-task smoke run and a three-task run with two parallel tasks, one dependent task and
  a hard-limit handoff (see "See it work"). The CLI ran against an Anthropic-compatible gateway whose model was not
  an Anthropic model, so the Claude Code integration is verified, while behaviour with Anthropic's own models is not.
- CodeMie Claude: a complete live task was run through the wrapper (`hello.py` plus tests): hooks recorded 6%
  context use, the Claude session ID was captured, verification passed, and the task branch merged into
  `orch/integration`.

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

## Alternatives

This space moves fast and several projects solve neighbouring problems well. The notes below come from the
projects' public READMEs and documentation as checked in December 2026; they may be out of date, and corrections
are welcome. "Not mentioned" means we did not find it in their docs, not that it does not exist.

What cairn-harness is built around, in one sentence: a deterministic harness that forces a handoff when the
context window fills up, gives the next session a briefing queried from a task graph, and lets only a passing
`verify` (in the task branch and again after the merge) mark a task `done`.

| Category | Projects | Good for | How cairn-harness differs |
|---|---|---|---|
| Task graph and memory for agents | [Beads](https://github.com/gastownhall/beads) | A dependency-aware issue graph that agents claim work from (`ready`, `claim`, `close`) | It is the data layer. The agent drives it; there are no managed workers, per-task worktrees, context thresholds or verify-gated completion |
| | [Gas Town](https://github.com/gastownhall/gastown) | A workspace manager built on Beads, with a coordinator, workers and a watcher role that nudges stuck agents or triggers a handoff | Handoffs are triggered by supervising agent roles rather than by a fixed context threshold enforced in hooks |
| | [Ralph](https://github.com/snarktank/ralph) | A simple loop: a fresh context per iteration, state in git and progress/PRD files | Sequential, with no dependency graph, parallel worktrees or merge verification |
| | [claude-mem](https://github.com/thedotmack/claude-mem), [mem0](https://github.com/mem0ai/mem0), [Letta](https://github.com/letta-ai/letta) | Remembering facts across sessions | Memory only; they do not schedule work or decide when a task is finished |
| Parallel agent managers | [vibe-kanban](https://github.com/BloopAI/vibe-kanban), [Claude Squad](https://github.com/smtg-ai/claude-squad), [Emdash](https://github.com/generalaction/emdash), [Conductor](https://www.conductor.build), [groundcrew](https://github.com/ClipboardHealth/groundcrew), [vigilante](https://github.com/aliengiraffe/vigilante), [ordewell](https://github.com/ordewell/ordewell), [agetor](https://github.com/alamops/agetor) | A UI or kanban over many agents in isolated worktrees, with a human reviewing and merging | Mostly built for interactive supervision. Completion checks are left to the reviewer or to the agent's own prompt, and a context-limit handoff is not mentioned. agetor does pass a structured handoff between pipeline steps, which is workflow routing rather than a context-limit transfer |
| Vendor-native agents | Claude Code [subagents and agent teams](https://code.claude.com/docs/en/sub-agents), [GitHub Copilot cloud agent](https://docs.github.com/en/copilot/concepts/agents/coding-agent/about-coding-agent), [Devin](https://docs.devin.ai/get-started/devin-intro) | Staying inside one vendor's tooling: separate subagent contexts, resumable sessions and auto-compaction in Claude Code; one pull request per task in a cloud sandbox for Copilot; parallel cloud sessions for Devin | Tied to one vendor. cairn-harness runs the same graph and rules over Copilot CLI, Claude Code, the CodeMie wrapper or any command, and keeps all state in your repository |
| Agent frameworks | [LangGraph](https://github.com/langchain-ai/langgraph) | Building your own agent runtime; the graph is the control flow of an LLM application | A different level: cairn-harness orchestrates existing coding-agent CLIs, and its graph is the work to be done in a repository |

Choose cairn-harness when you want long, multi-task changes to survive context limits and crashes, and you want a
task to count as finished only when an independent check says so. Choose something else when you want a graphical
workspace, a hosted service, or the tightest integration with a single vendor's agent. These tools combine well:
for example, a memory layer such as claude-mem can run inside a worker session.

## License

Copyright (C) 2026 Oleh Marchan. Licensed under the [GNU Affero General Public License v3.0](LICENSE)
(AGPL-3.0-only). If you run a modified version as a network service, the AGPL requires you to offer its source
to the users of that service.
