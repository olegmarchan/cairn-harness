"""Worker adapters: how to launch one headless session of a given agent CLI with orch hooks attached."""
from __future__ import annotations

import json
import shlex
from pathlib import Path


class Adapter:
    name = "base"

    def __init__(self, shim: Path, model=None, cmd=None, profile=None, provider=None):
        self.shim, self.model, self.cmd = shim, model, cmd
        self.profile, self.provider = profile, provider

    def hook(self, event):
        return f"{shlex.quote(str(self.shim))} hook {event}"

    def prepare(self, wt: Path, sdir: Path, env: dict) -> None:
        pass

    def command(self, prompt: str, sdir: Path) -> list[str]:
        raise NotImplementedError

    def parse_log(self, log: Path) -> dict:
        """-> {"agent_session": ..., "final": last assistant text}"""
        return {}


class Claude(Adapter):
    name = "claude"

    def prepare(self, wt, sdir, env):
        h = lambda ev: [{"type": "command", "command": self.hook(ev), "timeout": 60}]
        settings = {"hooks": {
            "PreToolUse": [{"matcher": "*", "hooks": h("pre")}],
            "PostToolUse": [{"matcher": "*", "hooks": h("post")}],
            "Stop": [{"hooks": h("stop")}],
            "SessionStart": [{"matcher": "compact", "hooks": h("start")}],
        }}
        (sdir / "claude-settings.json").write_text(json.dumps(settings, indent=2))

    def command(self, prompt, sdir):
        c = ["claude", "-p", prompt, "--output-format", "stream-json", "--verbose",
             "--settings", str(sdir / "claude-settings.json"), "--permission-mode", "bypassPermissions"]
        return c + (["--model", self.model] if self.model else [])

    def parse_log(self, log):
        out = {}
        for o in _jsonl(log):
            if o.get("session_id"):
                out["agent_session"] = o["session_id"]
            if o.get("type") == "result" and o.get("result"):
                out["final"] = o["result"]
        return out


class Copilot(Adapter):
    name = "copilot"

    def prepare(self, wt, sdir, env):
        # Copilot loads repo hooks only from a trusted folder; COPILOT_ALLOW_ALL=true trusts the worktree.
        h = lambda ev: [{"type": "command", "bash": self.hook(ev), "timeoutSec": 60}]
        hooks = {"version": 1, "hooks": {"PreToolUse": h("pre"), "PostToolUse": h("post"), "Stop": h("stop")}}
        d = wt / ".github" / "hooks"
        d.mkdir(parents=True, exist_ok=True)
        (d / "orch.json").write_text(json.dumps(hooks, indent=2))
        env["COPILOT_ALLOW_ALL"] = "true"

    def command(self, prompt, sdir):
        c = ["copilot", "-p", prompt, "--no-ask-user", "--output-format", "json"]
        return c + (["--model", self.model] if self.model else [])

    def parse_log(self, log):
        out = {}
        for o in _jsonl(log):
            if o.get("type") == "session.start":
                out["agent_session"] = (o.get("data") or {}).get("sessionId")
            elif o.get("type") == "result" and o.get("sessionId"):
                out["agent_session"] = o["sessionId"]
            elif o.get("type") == "assistant.message" and (o.get("data") or {}).get("content"):
                out["final"] = o["data"]["content"]
        return out


class CodemieClaude(Claude):
    """CodeMie wrapper around Claude Code. Hooks and transcripts remain Claude-compatible."""

    name = "codemie-claude"

    def command(self, prompt, sdir):
        c = ["codemie-claude", "--no-analytics-report", "--silent", "--task", prompt,
             "--output-format", "stream-json", "--verbose",
             "--settings", str(sdir / "claude-settings.json"),
             "--permission-mode", "bypassPermissions"]
        if self.profile:
            c[1:1] = ["--profile", self.profile]
        if self.provider:
            c[1:1] = ["--provider", self.provider]
        if self.model:
            c[1:1] = ["--model", self.model]
        return c


class Command(Adapter):
    """Any executable; gets the prompt via $ORCH_PROMPT_FILE. Used for tests and custom agents."""
    name = "cmd"

    def command(self, prompt, sdir):
        return shlex.split(self.cmd)

    def parse_log(self, log):
        txt = Path(log).read_text(errors="replace") if Path(log).exists() else ""
        return {"final": txt[-2000:]}


ADAPTERS = {
    "claude": Claude,
    "codemie-claude": CodemieClaude,
    "copilot": Copilot,
    "cmd": Command,
}


def _jsonl(path):
    p = Path(path)
    if not p.exists():
        return
    for line in p.read_text(errors="replace").splitlines():
        try:
            o = json.loads(line)
        except ValueError:
            continue
        if isinstance(o, dict):
            yield o
