"""Disposable git workspaces. Everything here can be deleted and rebuilt from GitHub.

Layout under <runtime_root>/<project_id>/:
  repo/          clone used only by the orchestrator
  work/<branch>  git worktree the orchestrator commits from
  agent/<branch>-<id>  plain copy without .git that the agent (or verification container)
                       sees, mounted at /workspace; unique per task

The agent never sees a .git directory, so it cannot plant hooks or config that the
orchestrator's own git commands would execute.
"""

import fnmatch
import logging
import shutil
import subprocess
import uuid
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger(__name__)

# Orchestrator git commands never run repository-controlled code.
_SAFE_GIT = ["-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false"]
_GH_CREDENTIALS = ["-c", "credential.helper=", "-c", "credential.helper=!gh auth git-credential"]


class WorkspaceError(RuntimeError):
    pass


@dataclass(frozen=True)
class Task:
    branch: str
    worktree: Path
    agent_dir: Path
    base_sha: str
    # merge_base: the default branch was merged in (uncommitted); files left with conflicts.
    merging: bool = False
    conflicts: tuple[str, ...] = ()
    # Tree the agent copy started from: collect() reports changes against it.
    start_tree: str = ""


class Workspace:
    def __init__(
        self, root: Path, repository: str, *, author_name: str, author_email: str,
        timeout_seconds: int = 600, remote_url: str | None = None,
    ):
        self.root = root
        self.repository = repository
        self.author = (author_name, author_email)
        self.timeout = timeout_seconds
        self.repo_dir = root / "repo"
        self.remote_url = remote_url or f"https://github.com/{repository}.git"

    def _git(self, *args: str, cwd: Path | None = None) -> str:
        cmd = ["git", *_SAFE_GIT, *_GH_CREDENTIALS, *args]
        try:
            result = subprocess.run(
                cmd, cwd=cwd or self.repo_dir, text=True, capture_output=True,
                timeout=self.timeout, check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise WorkspaceError(f"git {args[0]} timed out") from exc
        if result.returncode != 0:
            raise WorkspaceError(f"git {' '.join(args[:2])} failed: {result.stderr.strip()[-500:]}")
        return result.stdout

    def _ensure_clone(self) -> None:
        if (self.repo_dir / ".git").is_dir():
            self._git("fetch", "--prune", "origin")
            return
        shutil.rmtree(self.repo_dir, ignore_errors=True)
        self.repo_dir.parent.mkdir(parents=True, exist_ok=True)
        self._git("clone", "--no-checkout", self.remote_url, str(self.repo_dir),
                  cwd=self.root.parent)

    def _remote_has(self, branch: str) -> bool:
        out = self._git("ls-remote", "--heads", "origin", f"refs/heads/{branch}")
        return bool(out.strip())

    def prepare(self, branch: str, base_branch: str, *, merge_base: bool = False) -> Task:
        """Fresh worktree on the branch (continuing it if it exists remotely) plus an agent copy.

        merge_base: merge the base branch in without committing, leaving conflict markers in
        the conflicting files for the agent; commit_and_push then records the merge."""
        self.root.mkdir(parents=True, exist_ok=True)
        self._ensure_clone()
        slug = branch.replace("/", "-")
        worktree = self.root / "work" / slug
        agent_dir = self.root / "agent" / f"{slug}-{uuid.uuid4().hex[:8]}"
        if worktree.exists():
            self._git("worktree", "remove", "--force", str(worktree))
        shutil.rmtree(worktree, ignore_errors=True)
        self._git("worktree", "prune")
        start = f"origin/{branch}" if self._remote_has(branch) else f"origin/{base_branch}"
        worktree.parent.mkdir(parents=True, exist_ok=True)
        self._git("worktree", "add", "--force", "-B", branch, str(worktree), start)
        base_sha = self._git("rev-parse", "HEAD", cwd=worktree).strip()
        merging, conflicts = False, ()
        if merge_base:
            merging, conflicts = self._merge(worktree, f"origin/{base_branch}")
        self._git("add", "--all", cwd=worktree)
        start_tree = self._git("write-tree", cwd=worktree).strip()
        shutil.copytree(worktree, agent_dir, symlinks=True, ignore=shutil.ignore_patterns(".git"))
        return Task(branch, worktree, agent_dir, base_sha, merging, conflicts, start_tree)

    def _merge(self, worktree: Path, ref: str) -> tuple[bool, tuple[str, ...]]:
        """Merge ref into the worktree without committing: (merge in progress, conflicts)."""
        name, email = self.author
        cmd = ["git", *_SAFE_GIT, "-c", f"user.name={name}", "-c", f"user.email={email}",
               "merge", "--no-ff", "--no-commit", ref]
        try:
            result = subprocess.run(cmd, cwd=worktree, text=True, capture_output=True,
                                    timeout=self.timeout, check=False)
        except subprocess.TimeoutExpired as exc:
            raise WorkspaceError("git merge timed out") from exc
        unmerged = self._git("diff", "--name-only", "--diff-filter=U", "-z", cwd=worktree)
        conflicts = tuple(p for p in unmerged.split("\0") if p)
        if result.returncode != 0 and not conflicts:
            raise WorkspaceError(f"git merge failed: {result.stderr.strip()[-500:]}")
        # "Already up to date" leaves no MERGE_HEAD: there is nothing to commit.
        try:
            self._git("rev-parse", "-q", "--verify", "MERGE_HEAD", cwd=worktree)
            merging = True
        except WorkspaceError:
            merging = False
        return merging, conflicts

    def collect(self, task: Task) -> list[str]:
        """Mirror the agent copy into the worktree, stage everything, return changed paths."""
        for entry in task.worktree.iterdir():
            if entry.name == ".git":
                continue
            if entry.is_dir() and not entry.is_symlink():
                shutil.rmtree(entry)
            else:
                entry.unlink()
        shutil.copytree(task.agent_dir, task.worktree, symlinks=True, dirs_exist_ok=True,
                        ignore=shutil.ignore_patterns(".git"))
        self._git("add", "--all", cwd=task.worktree)
        out = self._git("diff", "--cached", "--no-renames", "--name-only", "-z",
                        *([task.start_tree] if task.start_tree else []), cwd=task.worktree)
        return [p for p in out.split("\0") if p]

    def unresolved(self, task: Task) -> list[str]:
        """Conflicting files that still hold conflict markers after collect."""
        found = []
        for path in task.conflicts:
            file = task.worktree / path
            if file.is_file() and not file.is_symlink() and any(
                    line.startswith((b"<<<<<<< ", b">>>>>>> ")) or line.rstrip() == b"======="
                    for line in file.read_bytes().splitlines()):
                found.append(path)
        return found

    def hold_back(self, task: Task, paths: list[str]) -> str:
        """Take the staged changes to paths (after collect) out of the commit: returns them
        as a patch, and restores those paths to the branch's version."""
        specs = [f":(literal){p}" for p in paths]
        patch = self._git("diff", "--cached", "--binary", "--no-renames", "--", *specs,
                          cwd=task.worktree)
        self._git("restore", "--source=HEAD", "--staged", "--worktree", "--", *specs,
                  cwd=task.worktree)
        return patch

    def apply_patch(self, task: Task, patch: str) -> list[str]:
        """Apply a patch to the worktree and stage it; returns the paths it changes."""
        file = task.worktree.parent / f"{task.worktree.name}.patch"
        file.write_text(patch, encoding="utf-8")
        try:
            numstat = self._git("apply", "--numstat", "-z", str(file), cwd=task.worktree)
            self._git("apply", "--index", str(file), cwd=task.worktree)
        finally:
            file.unlink(missing_ok=True)
        # -z: "added<TAB>deleted<TAB>path<NUL>", paths unquoted
        return [e.split("\t", 2)[2] for e in numstat.split("\0") if e.count("\t") >= 2]

    def commit_diff(self, sha: str, limit: int = 4000) -> str:
        """Subject and diff of one commit (just the subject for a merge), cut to limit."""
        out = self._git("show", "--no-color", "--format=%s", "--diff-merges=off", sha,
                        cwd=self.repo_dir)
        return out if len(out) <= limit else out[:limit] + "\n[diff cut]"

    def leaks(self, task: Task, paths: list[str], secrets: tuple[str, ...]) -> list[str]:
        """Changed files (after collect) that contain any of the secrets."""
        needles = [s.encode() for s in secrets]
        found = []
        for path in paths:
            file = task.worktree / path
            if not needles or file.is_symlink() or not file.is_file():
                continue
            data = file.read_bytes()
            if any(n in data for n in needles):
                found.append(path)
        return found

    def commit_and_push(self, task: Task, message: str) -> str:
        name, email = self.author
        self._git("-c", f"user.name={name}", "-c", f"user.email={email}",
                  "commit", "--no-verify", "-m", message, cwd=task.worktree)
        sha = self._git("rev-parse", "HEAD", cwd=task.worktree).strip()
        # Never force-push: if the remote moved, fail and let the next poll re-observe.
        self._git("push", "origin", f"HEAD:refs/heads/{task.branch}", cwd=task.worktree)
        return sha

    def cleanup(self, task: Task) -> None:
        try:
            self._git("worktree", "remove", "--force", str(task.worktree))
        except WorkspaceError:
            shutil.rmtree(task.worktree, ignore_errors=True)
        shutil.rmtree(task.agent_dir, ignore_errors=True)


def violations(paths: list[str], protected: tuple[str, ...]) -> list[str]:
    return [p for p in paths if any(fnmatch.fnmatch(p, pattern) for pattern in protected)]
