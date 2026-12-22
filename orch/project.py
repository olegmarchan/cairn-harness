"""Project layout and settings."""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, asdict
from pathlib import Path

from . import gitops, guidance

STATE_DIR = ".orch"
INTEGRATION_BRANCH = "orch/integration"


@dataclass
class Settings:
    ctx_threshold: int = 60        # % of context window at which the worker must hand off
    ctx_window: int = 200_000      # fallback window size when the agent does not report it
    ttl: int = 600                 # claim lease, seconds; renewed by heartbeat while the worker runs
    max_sessions: int = 4          # sessions per task before it is marked stuck
    split_after_handoffs: int = 2  # this many handoffs on one task -> suggest splitting
    ctx_hard_margin: int = 15      # above threshold+margin, tools other than orch/git are denied
    session_timeout: int = 3600


class Project:
    def __init__(self, repo):
        self.repo = gitops.root(repo)
        self.state = self.repo / STATE_DIR
        self.db_path = self.state / "graph.db"
        self.wt_root = Path(os.environ.get("ORCH_WT_ROOT") or (self.repo.parent / f"{self.repo.name}.orch-wt"))
        self.base_wt = self.wt_root / "_integration"
        self.settings_path = self.state / "settings.json"

    @classmethod
    def find(cls, start=None):
        """Locate the project; works from inside a task worktree via ORCH_REPO."""
        return cls(os.environ.get("ORCH_REPO") or start or os.getcwd())

    def settings(self) -> Settings:
        s = Settings()
        if self.settings_path.exists():
            for k, v in json.loads(self.settings_path.read_text()).items():
                if hasattr(s, k):
                    setattr(s, k, v)
        return s

    def save_settings(self, s: Settings):
        self.settings_path.write_text(json.dumps(asdict(s), indent=2) + "\n")

    def task_wt(self, tid):
        return self.wt_root / tid

    def task_branch(self, tid):
        return f"orch/task/{tid}"

    def session_dir(self, sid):
        d = self.state / "sessions" / sid
        d.mkdir(parents=True, exist_ok=True)
        return d

    def init(self, install_agent_guidance=True):
        self.state.mkdir(exist_ok=True)
        gitops.add_exclude(self.repo, f"/{STATE_DIR}/", "/.github/hooks/orch.json")
        if not gitops.ok(self.repo, "rev-parse", "--verify", "--quiet", "HEAD"):
            raise SystemExit("repository has no commits; make an initial commit first")
        if not gitops.ok(self.repo, "show-ref", "--verify", "--quiet", f"refs/heads/{INTEGRATION_BRANCH}"):
            gitops.git(self.repo, "branch", INTEGRATION_BRANCH, "HEAD")
        gitops.ensure_worktree(self.repo, self.base_wt, INTEGRATION_BRANCH, INTEGRATION_BRANCH)
        if not self.settings_path.exists():
            self.save_settings(Settings())
        if install_agent_guidance:
            guidance.install(self.repo)
