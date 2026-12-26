"""Context-window accounting and the agent hook handler.

The same handler serves Claude Code and Copilot CLI hooks (Copilot accepts Claude event names).
  post  (PostToolUse): measure context; above threshold inject "hand off now" into the model context
  stop  (Stop):        do not let the session end without `orch complete` or `orch handoff`
  start (SessionStart, matcher compact): re-inject the briefing after in-agent compaction
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path


def _tail_lines(path, max_bytes=2_000_000):
    p = Path(path)
    if not p.exists():
        return []
    with p.open("rb") as f:
        f.seek(0, 2)
        size = f.tell()
        f.seek(max(0, size - max_bytes))
        data = f.read().decode("utf-8", "replace")
    return data.splitlines()[1 if size > max_bytes else 0:]


def claude_usage(transcript_path, window):
    for line in reversed(_tail_lines(transcript_path)):
        try:
            o = json.loads(line)
        except ValueError:
            continue
        u = (o.get("message") or {}).get("usage") if isinstance(o.get("message"), dict) else None
        if o.get("type") == "assistant" and u and not o.get("isSidechain"):
            used = sum(int(u.get(k) or 0) for k in
                       ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
            if used:
                return used, window
    return None


def copilot_events_path(session_id):
    home = Path(os.environ.get("COPILOT_HOME") or Path.home() / ".copilot")
    return home / "session-state" / session_id / "events.jsonl"


def copilot_usage(events_path, window):
    for line in reversed(_tail_lines(events_path)):
        if '"session.usage_record"' not in line:
            continue
        try:
            u = json.loads(line)["data"]["usage"]
        except (ValueError, KeyError):
            continue
        if u.get("inputTokens"):
            return int(u["inputTokens"]), int(u.get("maxPromptTokens") or window)
    return None


def measure(agent, payload, window):
    """-> (pct, used, window) or None."""
    if "ctx_pct" in payload:  # used by the fake test agent
        return int(payload["ctx_pct"]), None, None
    r = None
    if agent in ("claude", "codemie-claude") and payload.get("transcript_path"):
        r = claude_usage(payload["transcript_path"], window)
    elif agent == "copilot":
        path = payload.get("transcript_path") or (
            copilot_events_path(payload["session_id"]) if payload.get("session_id") else None)
        r = copilot_usage(path, window) if path else None
    if not r:
        return None
    used, win = r
    return int(100 * used / win), used, win


_HEREDOC = re.compile(r"(?<!<)<<(?!<)-?[ \t]*(['\"]?)([A-Za-z_]\w*)\1")
_TOKEN = re.compile(r"""
      (?P<continuation>\\\n)
    | (?P<escaped>\\.)
    | '(?P<single>[^']*)'
    | "(?P<double>(?:\\.|[^"\\])*)"
    | (?P<comment>(?<![^\s;&|()<>])\#[^\n]*)
    | (?P<redirect>&>|[<>]&?)
    | (?P<separator>[\n;&|()])
    | (?P<space>[ \t\r]+)
    | (?P<plain>[^\\'"\#<>\n;&|() \t\r]+|\#)
""", re.VERBOSE | re.DOTALL)


def _strip_heredocs(cmd):
    """Drop heredoc bodies: they are data, not commands (and may hold unbalanced quotes)."""
    lines, out, i = cmd.split("\n"), [], 0
    while i < len(lines):
        out.append(lines[i])
        delimiters = [m.group(2) for m in _HEREDOC.finditer(lines[i])]
        i += 1
        for d in delimiters:
            end = next((j for j in range(i, len(lines)) if lines[j].lstrip("\t") == d), None)
            if end is not None:
                i = end + 1
    return "\n".join(out)


def only_orch_or_git(cmd):
    """True if every command in a shell line is `orch`/`git` (or `cd`). A drift guardrail, not a sandbox."""
    text = _strip_heredocs(cmd or "")
    pos, word, commands, first = 0, None, [], True
    while pos <= len(text):
        m = _TOKEN.match(text, pos) if pos < len(text) else None
        if m is None and pos < len(text):
            return False  # unterminated quote or trailing backslash
        kind = m.lastgroup if m else "separator"
        pos = m.end() if m else pos + 1
        if kind in ("plain", "single", "double", "escaped"):
            word = (word or "") + (m.group(kind)[1:] if kind == "escaped" else m.group(kind))
        elif kind != "continuation":
            if word is not None and first:
                commands.append(word)
                first = False
            word = None
            first = first or kind == "separator"
    return bool(commands) and all(c in ("orch", "git", "cd") or c.endswith("/orch") for c in commands)


def handle(event, payload, store, project, env=os.environ):
    tid, sid, agent = env.get("ORCH_TASK"), env.get("ORCH_SESSION"), env.get("ORCH_AGENT", "claude")
    if not tid or not sid:
        return None
    s = project.settings()
    threshold = int(env.get("ORCH_CTX_THRESHOLD") or s.ctx_threshold)
    sess = store.node(sid)
    if sess is None:
        return None
    sd = sess["data"]

    if event == "start":
        from . import brief
        text = "[orch] Context was compacted. Authoritative task state from the graph:\n\n" + \
            brief.build(store, project, tid, sid) + brief.PROTOCOL
        return {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": text}}

    m = measure(agent, payload, int(env.get("ORCH_CTX_WINDOW") or s.ctx_window))
    upd = {"agent_session": payload.get("session_id") or sd.get("agent_session")}
    if payload.get("transcript_path"):
        upd["transcript"] = payload["transcript_path"]
    pct = sd.get("ctx_pct", 0)
    if m:
        pct = m[0]
        upd.update(ctx_pct=pct, ctx_used=m[1], ctx_window=m[2], ctx_max=max(pct, sd.get("ctx_max", 0)))
    finished = bool(store.session_handoff(sid)) or bool(sd.get("completed"))

    if event == "post":
        msg = None
        last = sd.get("nudged_at_pct")
        if pct >= threshold and not finished and (last is None or pct - last >= 5):
            upd["nudged_at_pct"] = pct
            upd["handoff_requested"] = True
            msg = (f"[orch] Context window is {pct}% full (handover threshold {threshold}%). "
                   "Do not start new work. Finish the current small step, `git commit`, record any decisions / "
                   "failed attempts with `orch note`, then write `orch handoff --state ... --next ... --verify ...` "
                   "and end your turn. A fresh session will continue from your handoff.")
        store.update_node(sid, data=upd)
        if not msg:
            return None
        if agent == "copilot":
            return {"additionalContext": msg}
        return {"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": msg}}

    if event == "pre":
        hard = threshold + int(env.get("ORCH_CTX_HARD_MARGIN") or s.ctx_hard_margin)
        if pct < hard or finished:
            return None
        ti = payload.get("tool_input") or payload.get("toolArgs") or {}
        if isinstance(ti, str):
            try:
                ti = json.loads(ti)
            except ValueError:
                ti = {"command": ti}
        cmd = ti.get("command", "") if isinstance(ti, dict) else ""
        if only_orch_or_git(cmd):
            return None
        reason = (f"[orch] Context is {pct}% full (hard limit {hard}%). Only `git` and `orch` commands are allowed "
                  "now: commit, then `orch handoff --state ... --next ... --verify ...`, then end your turn.")
        if agent == "copilot":
            return {"permissionDecision": "deny", "permissionDecisionReason": reason}
        return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                       "permissionDecisionReason": reason}}

    if event == "stop":
        store.update_node(sid, data=upd)
        if finished or payload.get("stop_hook_active"):
            return None
        why = ("context is above the handover threshold" if sd.get("handoff_requested")
               else "every session must leave the task in a resumable state")
        return {"decision": "block", "reason":
                f"[orch] Before stopping ({why}): commit your work, then EITHER run "
                "`orch complete \"summary\"` if the task is finished, OR "
                "`orch handoff --state ... --next ... --verify ...` so the next session can continue."}
    return None
