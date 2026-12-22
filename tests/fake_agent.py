#!/usr/bin/env python3
"""Scripted stand-in for an agent CLI. Behaviour is chosen by a keyword in the task title."""
import json
import os
import subprocess
from pathlib import Path

task = os.environ["ORCH_TASK"]
prompt = Path(os.environ["ORCH_PROMPT_FILE"]).read_text()
title = prompt.splitlines()[0]


def sh(*a, stdin=None):
    return subprocess.run(a, capture_output=True, text=True, input=stdin, check=True).stdout


def orch(*a, stdin=None):
    return sh("orch", *a, stdin=stdin)


def commit(path, text, msg):
    Path(path).write_text(text)
    sh("git", "add", "-A")
    sh("git", "-c", "user.name=fake", "-c", "user.email=f@x", "commit", "-qm", msg)


def hook(event, payload):
    out = orch("hook", event, stdin=json.dumps(payload)).strip()
    return json.loads(out) if out else None


# lets the test inspect what each session received
with open(os.path.join(os.environ["ORCH_REPO"], ".orch", f"briefs-{task}.log"), "a") as f:
    f.write(prompt + "\n=====\n")

if "simple" in title:
    commit(f"{task}.txt", "ok\n", f"{task}: implement")
    orch("note", "fact", f"{task}.txt holds ok", "--files", f"{task}.txt")
    orch("complete", "wrote file")

elif "long" in title:
    if "NEXT-STEP-MARKER" not in prompt:
        commit(f"{task}.txt", "part1\n", f"{task}: part 1")
        orch("note", "decision", "write in two parts", "--why", "simulating a big task")
        orch("note", "attempt", "single pass", "--why", "context ran out")
        low = hook("post", {"ctx_pct": 20})
        high = hook("post", {"ctx_pct": 75})
        Path(os.environ["ORCH_REPO"], ".orch", f"hooks-{task}.json").write_text(json.dumps([low, high]))
        blocked = hook("stop", {"stop_hook_active": False})
        Path(os.environ["ORCH_REPO"], ".orch", f"stop-{task}.json").write_text(json.dumps(blocked))
        orch("handoff", "--state", "part1 written", "--next", "NEXT-STEP-MARKER: append part2",
             "--verify", "grep part2")
        after = hook("stop", {"stop_hook_active": False})
        Path(os.environ["ORCH_REPO"], ".orch", f"stop2-{task}.json").write_text(json.dumps(after))
    else:
        with open(f"{task}.txt", "a") as f:
            f.write("part2\n")
        orch("complete", "both parts")  # leaves the change uncommitted: orchestrator must auto-commit

elif "crash" in title:
    if "Automatic handoff" not in prompt:
        Path(f"{task}.txt").write_text("half\n")
        raise SystemExit(3)
    with open(f"{task}.txt", "a") as f:
        f.write("done\n")
    orch("complete", "recovered")

elif "liar" in title:
    orch("complete", "trust me")

elif "split" in title:
    if "split off subtask" not in prompt:
        orch("subtask", "simple piece of split", "--verify", "true")
        orch("handoff", "--state", "split", "--next", "finish after subtask")
    else:
        commit(f"{task}.txt", "joined\n", f"{task}: join")
        orch("complete", "joined")
