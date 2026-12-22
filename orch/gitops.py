"""Thin git helpers. Task work happens in per-task worktrees; merges go to an integration branch."""
from __future__ import annotations

import subprocess
from pathlib import Path


class GitError(RuntimeError):
    pass


def git(cwd, *args, check=True):
    p = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    if check and p.returncode != 0:
        raise GitError(f"git {' '.join(args)} failed in {cwd}: {p.stderr.strip() or p.stdout.strip()}")
    return p.stdout.strip()


def ok(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True).returncode == 0


def root(path):
    return Path(git(path, "rev-parse", "--show-toplevel"))


def common_dir(path):
    return Path(git(path, "rev-parse", "--path-format=absolute", "--git-common-dir"))


def head(cwd):
    return git(cwd, "rev-parse", "HEAD")


def add_exclude(repo, *patterns):
    """Keep orchestrator files out of every worktree's `git status` without touching .gitignore."""
    ex = common_dir(repo) / "info" / "exclude"
    ex.parent.mkdir(parents=True, exist_ok=True)
    have = ex.read_text().splitlines() if ex.exists() else []
    new = [p for p in patterns if p not in have]
    if new:
        with ex.open("a") as f:
            f.write("\n" + "\n".join(new) + "\n")


def ensure_worktree(repo, path, branch, base):
    path = Path(path)
    if (path / ".git").exists():
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    if ok(repo, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"):
        git(repo, "worktree", "add", str(path), branch)
    else:
        git(repo, "worktree", "add", "-b", branch, str(path), base)
    return path


def remove_worktree(repo, path):
    git(repo, "worktree", "remove", "--force", str(path), check=False)


def dirty(cwd):
    return bool(git(cwd, "status", "--porcelain"))


def clean(cwd):
    git(cwd, "reset", "-q", "--hard", "HEAD")
    git(cwd, "clean", "-fdq")


def commit_all(cwd, message):
    if not dirty(cwd):
        return None
    git(cwd, "add", "-A")
    git(cwd, "-c", "user.name=orch", "-c", "user.email=orch@localhost", "commit", "-q", "--no-verify", "-m", message)
    return head(cwd)


def commits_since(cwd, base):
    """[(sha, subject, [files])] on HEAD not reachable from base, oldest first."""
    out = git(cwd, "log", "--reverse", "--format=%x1e%H%x1f%s", "--name-only", f"{base}..HEAD")
    res = []
    for block in out.split("\x1e"):
        block = block.strip()
        if not block:
            continue
        first, *files = block.splitlines()
        sha, subject = first.split("\x1f", 1)
        res.append((sha, subject, [f for f in files if f.strip()]))
    return res


def changed_since(cwd, sha, files):
    if not files:
        return []
    p = subprocess.run(["git", "diff", "--name-only", sha, "HEAD", "--", *files], cwd=cwd,
                       capture_output=True, text=True)
    if p.returncode != 0:
        return None  # unknown commit (e.g. not in this branch's history)
    return [f for f in p.stdout.splitlines() if f]


def merge(cwd, branch, message):
    p = subprocess.run(["git", "-c", "user.name=orch", "-c", "user.email=orch@localhost",
                        "merge", "--no-ff", "-m", message, branch], cwd=cwd, capture_output=True, text=True)
    if p.returncode != 0:
        conflicts = git(cwd, "diff", "--name-only", "--diff-filter=U", check=False).splitlines()
        git(cwd, "merge", "--abort", check=False)
        return False, conflicts or [p.stdout.strip() + p.stderr.strip()]
    return True, []


def behind(cwd, base):
    return int(git(cwd, "rev-list", "--count", f"HEAD..{base}", check=False) or 0)
