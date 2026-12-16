"""Release adapters: report the release-candidate and deployment status for a merge commit.

Adapters only observe. The factory never builds production artifacts with privileged
credentials and never deploys; the project's own CI and a human-approved deployment do.
"""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Protocol

from dev_factory.config import ReleaseConfig
from dev_factory.engine import ReleaseState, ReleaseStatus
from dev_factory.github_cli import GitHubCLI
from dev_factory.models import WorkflowRun


class ReleaseAdapter(Protocol):
    def status(self, repo: str, merge_sha: str) -> ReleaseStatus: ...


class NoneAdapter:
    """The merge commit is the candidate. Humans deploy and close the issue."""

    def __init__(self, config: ReleaseConfig):
        self.config = config

    def status(self, repo: str, merge_sha: str) -> ReleaseStatus:
        candidate = self.config.candidate_ref_template.format(sha=merge_sha)
        return ReleaseStatus(ReleaseState.READY, candidate)


class GitHubDeploymentsAdapter:
    """A workflow on the merge commit builds the candidate (e.g. a GHCR image).

    Deployment is observed through GitHub Deployments in the production environment,
    which the repository owner protects with required reviewers.
    """

    def __init__(self, config: ReleaseConfig, gh: GitHubCLI, branch: str = "main",
                 clock: Callable[[], datetime] = lambda: datetime.now(UTC)):
        self.config = config
        self.gh = gh
        self.branch = branch
        self.clock = clock

    def status(self, repo: str, merge_sha: str) -> ReleaseStatus:
        candidate = self.config.candidate_ref_template.format(sha=merge_sha)
        # A deployment that contains the merge commit settles it, whatever happened to the
        # build of that commit itself (a later commit's build may have shipped it).
        env = self.config.production_environment
        for deployment in self.gh.deployments(repo, env):
            if deployment.state == "success" and self.gh.is_ancestor(
                repo, merge_sha, deployment.sha
            ):
                detail = f"deployment {deployment.id} of {deployment.sha[:12]} to {env}"
                return ReleaseStatus(ReleaseState.DEPLOYED, candidate, detail)
        workflow = self.config.candidate_workflow or ""
        commit_runs = self.gh.workflow_runs(repo, merge_sha)
        runs = [r for r in commit_runs if self._is_build(r)]
        if not runs or any(r.status != "completed" for r in runs):
            return ReleaseStatus(ReleaseState.BUILDING, candidate)
        if any(r.conclusion == "success" for r in runs):
            return ReleaseStatus(ReleaseState.READY, candidate)
        # A later commit's build carries this commit too.
        newest = max((r.created_at for r in runs if r.created_at), default=None)
        later = self._later_build(repo, merge_sha, newest)
        if later is not None:
            return later
        if all(r.conclusion == "cancelled" for r in runs):
            # Superseded: a newer commit queued in the same concurrency group cancelled it.
            # That commit's build carries this one, and its deployment closes the issue.
            return ReleaseStatus(ReleaseState.BUILDING, candidate,
                                 "its build was superseded by a later commit")
        failed = next(r for r in runs if r.conclusion != "cancelled")
        others = [r for r in commit_runs if not self._is_build(r)]
        # Runs of this commit re-run since (e.g. its tests, which the build waits for): the
        # build follows them, so the failure may not stand.
        for run in others:
            if run.attempt > 1 and run.status != "completed":
                return ReleaseStatus(ReleaseState.BUILDING, candidate,
                                     f"{run.name} is running again")
            if (run.attempt > 1 and run.conclusion == "success" and run.updated_at
                    and newest and run.updated_at > newest
                    and self.clock() - run.updated_at < RERUN_GRACE):
                return ReleaseStatus(ReleaseState.BUILDING, candidate,
                                     f"{run.name} passed on a re-run; {workflow} follows")
        # The build usually fails because a run it depends on failed: name those.
        causes = tuple(r for r in others if r.status == "completed"
                       and r.conclusion in FAILED_CONCLUSIONS)
        detail = f"{workflow} concluded {failed.conclusion}: {failed.url}"
        if causes:
            detail += "; on the same commit " + ", ".join(
                f"{r.name} failed: {r.url}" for r in causes)
        return ReleaseStatus(ReleaseState.FAILED, candidate, detail,
                             failed_runs=causes or (failed,))

    def _is_build(self, run: WorkflowRun) -> bool:
        workflow = self.config.candidate_workflow or ""
        return run.path.endswith(f"/{workflow}") or run.path == workflow or run.name == workflow

    def _later_build(
        self, repo: str, merge_sha: str, since: datetime | None,
    ) -> ReleaseStatus | None:
        """READY with a later commit's successful build that contains merge_sha, or
        BUILDING while one is running; None without such a build."""
        workflow = (self.config.candidate_workflow or "").rsplit("/", 1)[-1]
        building = None
        for run in self.gh.workflow_history(repo, workflow, self.branch):
            if since and run.created_at and run.created_at <= since:
                break  # newest first: the rest are older than this commit's build
            if run.head_sha in ("", merge_sha) or run.conclusion not in (None, "success"):
                continue
            if not self.gh.is_ancestor(repo, merge_sha, run.head_sha):
                continue
            candidate = self.config.candidate_ref_template.format(sha=run.head_sha)
            if run.conclusion == "success":
                return ReleaseStatus(ReleaseState.READY, candidate,
                                     f"built with the later commit {run.head_sha[:12]}: "
                                     f"{run.url}")
            building = building or ReleaseStatus(
                ReleaseState.BUILDING, candidate,
                f"the build of the later commit {run.head_sha[:12]} carries it: {run.url}")
        return building


# How long a build may take to start after the run it waits for passed on a re-run.
RERUN_GRACE = timedelta(minutes=30)
FAILED_CONCLUSIONS = frozenset({"failure", "timed_out", "startup_failure"})


def make_adapter(config: ReleaseConfig, gh: GitHubCLI, branch: str = "main") -> ReleaseAdapter:
    if config.adapter == "github-deployments":
        return GitHubDeploymentsAdapter(config, gh, branch)
    return NoneAdapter(config)
