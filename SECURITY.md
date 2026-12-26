# Security policy

## Supported versions

cairn-harness is a prototype. Only the latest commit on `main` receives fixes; there are no maintained
release branches.

## Reporting a vulnerability

Please report security issues privately, not in public issues or pull requests.

1. Preferred: use GitHub's private reporting. Open the repository's **Security** tab and choose
   **Report a vulnerability**.
2. If that is not available, email **oleg.marchan@gmail.com** with the subject `cairn-harness security`.

Include what you found, the steps or a minimal example to reproduce it, and the impact you expect. You can
expect an acknowledgement within a few days. This is a spare-time project, so fixes are best effort; I will
tell you whether I consider the report valid and coordinate disclosure with you.

## What to keep in mind when using it

Some behaviour is by design and not a vulnerability, but it is important to understand before you run the tool:

- **Workers run with full permissions.** The Copilot, Claude Code and CodeMie adapters start the agent with
  full file-edit and shell access inside its task worktree so that hooks can steer a non-interactive session.
  Run `orch run` only in repositories and on machines where that is acceptable, and never in an untrusted checkout.
- **The hard context limit is a guardrail, not a sandbox.** The PreToolUse hook denies everything except `git`
  and `orch` commands once the limit is reached. It keeps a drifting agent on track; it does not contain a
  malicious or compromised one.
- **`verify` commands are executed as shell commands.** They come from the task graph (`orch add --verify`),
  which any worker can extend through `orch subtask`. Treat the contents of `.orch/graph.db` as code.
- **Agent transcripts and logs stay on disk.** `.orch/sessions/*/agent.log` and the briefing files can contain
  anything the agent saw, including secrets that were present in the repository or environment.
  `.orch/` is excluded from git; keep it that way and do not share it without reviewing it.
- **The live view is local.** `orch viz --serve` listens on `127.0.0.1` only and serves the graph, including
  handoff text and verify output, without authentication. Do not expose it to other hosts.

Reports about the points above that show a way to go beyond these documented limits (for example, an escape
from the worktree, command injection through task titles, or reading data from another project) are in scope.
