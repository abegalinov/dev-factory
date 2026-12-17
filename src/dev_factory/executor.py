"""Carries out one Decision. Every side effect is preceded by a fresh read and is safe to repeat.

Order of operations for any transition: artifacts first, marker next, label last.
"""

import logging
import re
import shutil
import tempfile
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from dev_factory import marker as markers
from dev_factory.claude_cli import REVIEW_SCHEMA, TRIAGE_SCHEMA, AgentResult, ClaudeCLI
from dev_factory.config import PolicyConfig, ProjectConfig
from dev_factory.container import ContainerTimeout, DockerRunner
from dev_factory.engine import (
    TRIAGE_TAG,
    VERIFY_CONTEXT,
    Action,
    AIReview,
    Decision,
    Snapshot,
    code_branch,
    spec_branch,
    spec_path,
)
from dev_factory.github_cli import GitHubCLI, GitHubCLIError
from dev_factory.marker import StateMarker
from dev_factory.models import Comment, PullRequest
from dev_factory.observer import (
    APPROVE_PROTECTED,
    Observer,
    held_digest,
    held_tag,
    verification_log_tag,
)
from dev_factory.prompts import implement_prompt, review_prompt, spec_prompt, triage_prompt
from dev_factory.repo_config import BASELINE_PROTECTED
from dev_factory.state_machine import Stage, classify_labels
from dev_factory.workspace import Task, Workspace, WorkspaceError, violations

log = logging.getLogger(__name__)

SIGNATURE = "Dev Factory"
# Pre-release whose assets hold the demo videos (verification.demo_artifact).
EVIDENCE_RELEASE = "factory-evidence"
# Demo files are CI output of PR code: only these types, sizes and counts are published.
_DEMO_TYPES = {".mp4": (b"ftyp", 4, 50_000_000), ".gif": (b"GIF8", 0, 15_000_000)}
_DEMO_MAX_FILES = 6
_DEMO_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,80}")


class StaleSnapshot(RuntimeError):
    """Issue changed between observation and action; the next poll re-decides."""


# A held protected change is posted in an issue comment (at most 65536 characters).
MAX_HELD_PATCH = 50_000

class Executor:
    def __init__(
        self,
        gh: GitHubCLI,
        project: ProjectConfig,
        observer: Observer,
        agent: ClaudeCLI,
        workspace: Workspace,
        clock: Callable[[], datetime],
        runner: DockerRunner | None = None,
        *,
        policy: PolicyConfig | None = None,
    ):
        self.gh = gh
        self.project = project
        self.observer = observer
        self.agent = agent
        self.workspace = workspace
        self.clock = clock
        self.runner = runner
        self.policy = policy or PolicyConfig()
        self.repo = project.repository

    def apply(self, snap: Snapshot, decision: Decision, marker_comment: Comment | None) -> str:
        handler = {
            Action.TRANSITION: self.transition,
            Action.RUN_SPEC: self.run_spec,
            Action.RUN_IMPLEMENT: self.run_implement,
            Action.RUN_VERIFY: self.run_verify,
            Action.RUN_REVIEW: self.run_review,
            Action.RUN_TRIAGE: self.run_triage,
            Action.ANNOUNCE_CANDIDATE: self.announce_candidate,
            Action.APPLY_PROTECTED: self.apply_protected,
            Action.RERUN: self.rerun,
            Action.CLOSE: self.close,
        }.get(decision.action)
        if handler is None:
            return "no-op"
        return handler(snap, decision, marker_comment)

    # -- shared building blocks ----------------------------------------------------

    def _fresh_check(self, snap: Snapshot) -> list[str]:
        fresh = self.gh.get_issue(self.repo, snap.issue.number)
        if fresh.state != "open":
            raise StaleSnapshot("issue is no longer open")
        if classify_labels(fresh.labels, self.project.labels).stages != snap.label_state.stages:
            raise StaleSnapshot("lifecycle labels changed since observation")
        return list(fresh.labels)

    def _recheck(self, snap: Snapshot, pr: PullRequest | None) -> None:
        """After an agent run (up to claude.timeout_seconds): nothing is pushed or posted if a
        human closed or relabelled the issue, or closed or pushed to the PR, meanwhile."""
        self._fresh_check(snap)
        if pr is not None and pr.is_open:
            fresh = self.gh.get_pull(self.repo, pr.number)
            if not fresh.is_open:
                raise StaleSnapshot(f"PR #{pr.number} was closed during the agent run")
            if fresh.head_sha != pr.head_sha:
                raise StaleSnapshot(f"head of PR #{pr.number} moved during the agent run")

    def _leaks(self, task: Task, changed: list[str]) -> list[str]:
        return self.workspace.leaks(task, changed, self.agent.secrets())

    def write_marker(
        self, number: int, comment: Comment | None, marker: StateMarker, note: str
    ) -> Comment:
        marker = marker.evolve(updated_at=self.clock().isoformat(),
                               config_sha=self.project.config_sha or marker.config_sha)
        body = markers.render(marker, _status_summary(marker, note))
        if comment is None:
            return self.gh.create_comment(self.repo, number, body)
        self.gh.update_comment(self.repo, comment.id, body)
        return comment

    def transition(self, snap: Snapshot, decision: Decision, comment: Comment | None) -> str:
        target = decision.target
        assert target is not None and decision.marker is not None
        labels = self._fresh_check(snap)
        number = snap.issue.number
        if target is Stage.REVIEW and snap.code_pr is not None and snap.checks is not None:
            self._post_evidence(snap)
            self._post_demo(snap)
        self.write_marker(number, comment, decision.marker, decision.reason)
        lifecycle = set(self.project.labels.values())
        keep = [name for name in labels if name not in lifecycle]
        self.gh.set_labels(self.repo, number, [*keep, self.project.labels[target]])
        source = decision.stage.value if decision.stage else "conflicting labels"
        self.gh.create_comment(self.repo, number, f"**{SIGNATURE}:** `{source}` → "
                                                  f"`{target.value}`: {decision.reason}")
        return f"{source} -> {target.value}"

    def _post_evidence(self, snap: Snapshot) -> None:
        pr, checks = snap.code_pr, snap.checks
        assert pr is not None and checks is not None
        tag = f"<!-- dev-factory:evidence {pr.head_sha} -->"
        existing = self.gh.list_comments(self.repo, pr.number)
        if any(c.author == snap.factory_login and tag in c.body for c in existing):
            return
        rows = "\n".join(
            f"| {c.name} | {c.conclusion} | {f'[link]({c.url})' if c.url else ''} |"
            for c in checks.checks
        )
        body = (f"{tag}\n**{SIGNATURE} verification evidence** for `{pr.head_sha}`\n\n"
                f"| Check | Result | |\n|---|---|---|\n{rows}\n\n"
                "Verification only reads CI results; it does not approve or merge.")
        self.gh.create_comment(self.repo, pr.number, body)

    def _post_demo(self, snap: Snapshot) -> None:
        """Posts the demo videos CI recorded on the verified head, on the PR and the issue.

        Best effort: a missing or broken artifact never holds up the transition.
        """
        name, pr = self.project.verification.demo_artifact, snap.code_pr
        if not name or pr is None:
            return
        tag = f"<!-- dev-factory:demo {pr.head_sha} -->"
        targets = [n for n in (pr.number, snap.issue.number)
                   if not any(c.author == snap.factory_login and tag in c.body
                              for c in self.gh.list_comments(self.repo, n))]
        if not targets:
            return
        try:
            run_id = self.gh.find_artifact(self.repo, pr.head_sha, name)
            if run_id is None:
                return
            with tempfile.TemporaryDirectory() as tmp:
                download, publish = Path(tmp) / "download", Path(tmp) / "publish"
                self.gh.download_artifact(self.repo, run_id, name, download)
                publish.mkdir()
                links = []
                for file in demo_files(download):
                    asset = publish / f"pr-{pr.number}-{pr.head_sha[:12]}-{file.name}"
                    shutil.copyfile(file, asset)
                    links.append((file.name, self.gh.upload_release_asset(
                        self.repo, EVIDENCE_RELEASE, asset)))
        except (GitHubCLIError, OSError) as exc:
            log.warning("demo video not published", extra={"issue": snap.issue.number,
                                                           "error": str(exc)})
            return
        if not links:
            return
        body = demo_body(tag, pr, links)
        for number in targets:
            self.gh.create_comment(self.repo, number, body)

    def _block_now(
        self, snap: Snapshot, stage: Stage, marker: StateMarker, comment: Comment, reason: str
    ) -> str:
        decision = Decision(Action.TRANSITION, reason, stage=stage, target=Stage.BLOCKED,
                            marker=marker.evolve(stage=Stage.BLOCKED, last_failure=reason))
        return self.transition(snap, decision, comment)

    def _ask(
        self, snap: Snapshot, stage: Stage, marker: StateMarker, comment: Comment,
        result: AgentResult,
    ) -> str:
        questions = "\n".join(f"{i}. {q}" for i, q in enumerate(result.questions, 1))
        asked = self.gh.create_comment(
            self.repo, snap.issue.number,
            f"**{SIGNATURE} needs input** before continuing `{stage.value}`:\n\n{questions}\n\n"
            "Reply in a comment. A maintainer's reply resumes the work.")
        decision = Decision(
            Action.TRANSITION, "questions posted", stage=stage, target=Stage.NEEDS_INPUT,
            marker=marker.evolve(stage=Stage.NEEDS_INPUT, resume_stage=stage,
                                 asked_at=asked.created_at.isoformat()),
        )
        return self.transition(snap, decision, comment)

    def _feedback(self, pr: PullRequest | None, commit: str | None) -> str | None:
        """What to address now: reviews of the commit being reworked, and maintainers' PR
        comments written since it was pushed."""
        if pr is None or not commit:
            return None
        items = [
            f"@{author}: {text}"
            for author, text in self.gh.review_feedback(self.repo, pr.number, commit)
            if self.observer.has_write(author)
        ]
        since = self.gh.commit_date(self.repo, commit)
        items += [f"@{c.author}: {c.body}" for c in self.gh.list_comments(self.repo, pr.number)
                  if c.created_at > since and self._maintainer(c.author)]
        return "\n\n".join(items) or None

    def _overlaps(self, number: int, files: object) -> list[str]:
        """Open PRs that change the files this issue will likely edit: merging one of them
        first spares a conflict round. Best effort: a GitHub error leaves the note out."""
        predicted = {str(f).strip() for f in files or [] if str(f).strip()} \
            if isinstance(files, list) else set()
        if not predicted:
            return []
        own = {spec_branch(number), code_branch(number)}

        def touches(path: str) -> bool:
            return any(path == p or (p.endswith("/") and path.startswith(p)) for p in predicted)
        notes = []
        try:
            for pr, title, head in self.gh.open_pulls(self.repo):
                if head in own:
                    continue
                shared = sorted(f for f in self.gh.pull_files(self.repo, pr) if touches(f))
                if shared:
                    listed = ", ".join(f"`{f}`" for f in shared[:5])
                    more = f" and {len(shared) - 5} more" if len(shared) > 5 else ""
                    notes.append(f"#{pr} {title}: {listed}{more}")
        except GitHubCLIError as exc:
            log.warning("overlap check failed", extra={"issue": number, "error": str(exc)})
            return []
        return notes

    def _maintainer(self, login: str) -> bool:
        return login != self.observer.factory_login and self.observer.has_write(login)

    def _discussion(self, snap: Snapshot, pr: PullRequest | None) -> tuple[Comment, ...]:
        """The maintainers' issue comments and everything they wrote on the stage's PR,
        oldest first: instructions given in a PR review must reach every agent."""
        notes = list(snap.authorized_comments)
        if pr is not None:
            notes += [c for c in self.gh.pr_discussion(self.repo, pr.number)
                      if self._maintainer(c.author)]
        return tuple(sorted(notes, key=lambda c: c.created_at))

    def _commit_merge(self, snap: Snapshot, task: Task, marker: StateMarker,
                      comment: Comment | None) -> str:
        """The default branch merged in without conflicts (it moved since GitHub flagged the
        PR): record the merge, no agent needed."""
        number, base = snap.issue.number, self.project.default_branch
        if not task.merging:
            note = f"branch {task.branch} already contains {base}"
            self.write_marker(number, comment, marker.evolve(last_failure=note), note)
            return note
        trailers = f"Refs: #{number}"
        if self.project.config_sha:
            trailers += f"\nDev-Factory-Config: {self.project.config_sha[:12]}"
        self.workspace.commit_and_push(task, f"Merge {base} into {task.branch}\n\n{trailers}")
        note = f"merged {base} into PR #{snap.code_pr.number if snap.code_pr else '?'}"
        self.write_marker(number, comment, marker, note)
        return note

    def _recover_pushed_branch(self, branch: str, title: str, body: str) -> PullRequest | None:
        """A branch pushed before a crash, without a PR, is completed instead of redone."""
        if self.gh.branch(self.repo, branch) is None:
            return None
        if self.gh.ahead_by(self.repo, self.project.default_branch, branch) == 0:
            return None
        log.info("recovering pushed branch without PR", extra={"branch": branch})
        return self.gh.create_pull(self.repo, head=branch, base=self.project.default_branch,
                                   title=title, body=body)

    # -- agent stages ----------------------------------------------------------------

    def run_spec(self, snap: Snapshot, decision: Decision, comment: Comment | None) -> str:
        number, issue = snap.issue.number, snap.issue
        branch, path = spec_branch(number), spec_path(self.project.spec_directory, number)
        title = f"Spec: {issue.title} (#{number})"
        body = (f"Refs #{number}\n\nSpecification drafted by {SIGNATURE} at `{path}`.\n\n"
                "Merging this PR approves the spec and starts implementation.")
        self._fresh_check(snap)
        if snap.spec_pr is None and self._recover_pushed_branch(branch, title, body):
            return "recovered spec PR"
        marker = decision.marker
        assert marker is not None and self.project.agent is not None
        comment = self.write_marker(number, comment, marker, f"drafting spec (attempt "
                                                             f"{marker.attempt})")
        task = self.workspace.prepare(branch, self.project.default_branch)
        try:
            prompt = spec_prompt(self.project.agent.spec_prompt, issue,
                                 self._discussion(snap, snap.spec_pr), path,
                                 self._feedback(snap.spec_pr, marker.rework_base),
                                 self.project.agent.instructions, self.project.spec_template,
                                 triage=snap.triage_notes)
            result = self.agent.run(prompt, cwd=task.agent_dir,
                                    allowed_tools=self.project.agent.spec_allowed_tools,
                                    image=self.project.agent.image)
            log.info("spec agent finished", extra={"issue": number, "status": result.status,
                                                   "cost_usd": result.cost_usd})
            self._recheck(snap, snap.spec_pr)
            if result.status == "needs_input":
                return self._ask(snap, Stage.SPEC, marker, comment, result)
            if result.status != "done":
                self.write_marker(number, comment, marker.evolve(last_failure=result.summary),
                                  "spec attempt failed")
                return f"spec attempt failed: {result.summary[:200]}"
            changed = self.workspace.collect(task)
            if not changed:
                self.write_marker(number, comment,
                                  marker.evolve(last_failure=_no_changes(result)),
                                  "spec attempt produced no changes")
                return "spec attempt produced no changes"
            if changed != [path]:
                return self._block_now(snap, Stage.SPEC, marker, comment,
                                       f"spec agent changed files other than {path}: "
                                       f"{', '.join(changed[:10])}")
            if self._leaks(task, changed):
                return self._block_now(snap, Stage.SPEC, marker, comment,
                                       f"the agent's credential appears in {path}; nothing "
                                       "was pushed")
            self.workspace.commit_and_push(task, commit_message(
                result, f"Spec for #{number}: {issue.title}", number, marker.attempt,
                self.project.config_sha))
            pr = snap.spec_pr if snap.spec_pr and snap.spec_pr.is_open else self.gh.create_pull(
                self.repo, head=branch, base=self.project.default_branch, title=title, body=body)
            self.write_marker(number, comment,
                              marker.evolve(spec_pr=pr.number, last_failure=None),
                              f"spec pushed to PR #{pr.number}")
            return f"spec pushed to PR #{pr.number}"
        finally:
            self.workspace.cleanup(task)

    def _attempts(self, marker: StateMarker) -> dict[str, object]:
        """The PR's earlier check failures with each tested commit's diff, and the commit
        that already failed like the latest one, if any (see implement_prompt)."""
        attempts = []
        for entry in marker.failures:
            sha = str(entry.get("sha", ""))
            try:
                diff = self.workspace.commit_diff(sha)
            except WorkspaceError:
                diff = "(diff unavailable)"
            attempts.append((sha, str(entry.get("summary", "")), diff))
        repeated = None
        if marker.failures and marker.failures[-1].get("fp"):
            latest = marker.failures[-1]
            repeated = next((str(e.get("sha")) for e in reversed(marker.failures[:-1])
                             if e.get("fp") == latest["fp"]), None)
        return {"attempts": tuple(attempts), "repeated": repeated}

    def _code_pr_texts(self, snap: Snapshot, marker: StateMarker) -> tuple[str, str]:
        number = snap.issue.number
        spec = spec_path(self.project.spec_directory, number)
        approval = ("Merging requires human review; it does not deploy." if not marker.fast_track
                    else f"Small task: this PR also adds the spec `{spec}`. Merging approves "
                         "the spec and the code; it does not deploy.")
        body = (f"Refs #{number}\n\nImplements the "
                f"{'' if marker.fast_track else 'approved '}spec `{spec}`.\n\n"
                f"Opened by {SIGNATURE}. {approval}")
        if self.project.pr_body_template:
            body = (f"{_render(self.project.pr_body_template, issue=f'#{number}', spec=spec)}"
                    f"\n\n---\nRefs #{number}. Opened by {SIGNATURE}. {approval}")
        return f"{snap.issue.title} (#{number})", body

    def run_implement(self, snap: Snapshot, decision: Decision, comment: Comment | None) -> str:
        number, issue = snap.issue.number, snap.issue
        branch = code_branch(number)
        spec = spec_path(self.project.spec_directory, number)
        marker = decision.marker
        assert marker is not None
        title, body = self._code_pr_texts(snap, marker)
        self._fresh_check(snap)
        if snap.code_pr is None and self._recover_pushed_branch(branch, title, body):
            return "recovered code PR"
        agent_cfg = self.project.agent
        assert agent_cfg is not None
        comment = self.write_marker(number, comment, marker,
                                    f"implementing (attempt {marker.attempt})")
        merge = snap.code_pr is not None and snap.code_pr.conflicting
        task = self.workspace.prepare(branch, self.project.default_branch, merge_base=merge)
        try:
            if merge and not task.conflicts:
                return self._commit_merge(snap, task, marker, comment)
            prompt = implement_prompt(agent_cfg.implementation_prompt, issue,
                                      self._discussion(snap, snap.code_pr), spec,
                                      marker.last_failure,
                                      self._feedback(snap.code_pr, marker.rework_base),
                                      agent_cfg.instructions,
                                      triage=snap.triage_notes if marker.fast_track else (),
                                      write_spec=marker.fast_track and not task.merging,
                                      conflicts=task.conflicts,
                                      base=self.project.default_branch,
                                      **({} if task.merging else self._attempts(marker)))
            result = self.agent.run(prompt, cwd=task.agent_dir,
                                    allowed_tools=agent_cfg.implementation_allowed_tools,
                                    image=agent_cfg.image)
            log.info("implementation agent finished", extra={
                "issue": number, "status": result.status, "cost_usd": result.cost_usd})
            self._recheck(snap, snap.code_pr)
            if result.status == "needs_input":
                return self._ask(snap, Stage.IMPLEMENT, marker, comment, result)
            if result.status != "done":
                self.write_marker(number, comment, marker.evolve(last_failure=result.summary),
                                  "implementation attempt failed")
                return f"implementation attempt failed: {result.summary[:200]}"
            changed = self.workspace.collect(task)
            unresolved = self.workspace.unresolved(task) if task.merging else []
            if unresolved:
                failure = f"conflict markers remain in {', '.join(unresolved[:10])}"
                self.write_marker(number, comment, marker.evolve(last_failure=failure),
                                  "merge conflicts not resolved")
                return f"merge conflicts not resolved: {failure}"
            if marker.fast_track and snap.code_pr is None and spec not in changed:
                self.write_marker(number, comment, marker.evolve(
                    last_failure=f"small task: the agent did not write the spec {spec}"),
                    "implementation attempt wrote no spec")
                return "implementation attempt wrote no spec"
            own = [c for c in changed if not (marker.fast_track and c == spec)]
            bad = violations(own, self._never_agent_paths(number))
            held_paths = [p for p in violations(own, self._approvable_paths()) if p not in bad]
            if bad or (held_paths and task.merging):
                bad = bad or held_paths
                return self._block_now(snap, Stage.IMPLEMENT, marker, comment,
                                       f"agent changed protected paths: {', '.join(bad[:10])}")
            held = ""
            if held_paths:
                # The project's own protected paths: hold the change for a maintainer.
                held = self.workspace.hold_back(task, held_paths)
                if "GIT binary patch" in held or "~~~~" in held or len(held) > MAX_HELD_PATCH:
                    return self._block_now(snap, Stage.IMPLEMENT, marker, comment,
                                           f"agent changed protected paths: "
                                           f"{', '.join(held_paths[:10])} (binary or too large "
                                           "to hold for approval)")
                changed = [c for c in changed if c not in held_paths]
            leaked = self._leaks(task, changed) + [
                p for p in held_paths if any(s and s in held for s in self.agent.secrets())]
            if leaked:
                return self._block_now(snap, Stage.IMPLEMENT, marker, comment,
                                       "the agent's credential appears in "
                                       f"{', '.join(leaked[:10])}; nothing was pushed")
            if not changed and not task.merging and not held:
                self.write_marker(number, comment,
                                  marker.evolve(last_failure=_no_changes(result)),
                                  "implementation attempt produced no changes")
                return "implementation attempt produced no changes"
            pr = snap.code_pr if snap.code_pr and snap.code_pr.is_open else None
            if changed or task.merging:
                fallback = (f"Merge {self.project.default_branch} into {branch} and resolve "
                            "conflicts" if task.merging
                            else f"Implement #{number}: {issue.title}")
                self.workspace.commit_and_push(task, commit_message(
                    result, fallback, number, marker.attempt, self.project.config_sha))
                summary = f"### Agent summary\n{result.summary}"
                if "{{summary}}" in self.project.pr_body_template:
                    body, summary = body.replace("{{summary}}", result.summary), ""
                pr = pr or self.gh.create_pull(
                    self.repo, head=branch, base=self.project.default_branch, title=title,
                    body=f"{body}\n\n{summary}".strip())
            if pr is not None:
                marker = marker.evolve(code_pr=pr.number)
            if held:
                return self._hold(number, comment, marker, held, held_paths, pr)
            assert pr is not None
            self.write_marker(number, comment, marker,
                              f"implementation pushed to PR #{pr.number}")
            return f"implementation pushed to PR #{pr.number}"
        finally:
            self.workspace.cleanup(task)

    def _never_agent_paths(self, number: int) -> tuple[str, ...]:
        """Paths no agent change may touch, even with approval: CI, the factory's own
        configuration, and the issue's own approved spec."""
        return (*BASELINE_PROTECTED, spec_path(self.project.spec_directory, number))

    def _approvable_paths(self) -> tuple[str, ...]:
        """Paths an agent change reaches only with a maintainer's approval of the exact diff:
        the project's protected paths, and other issues' specs (records of earlier
        decisions that a later issue may need to correct)."""
        assert self.project.agent is not None
        return (*self.project.agent.protected_paths, f"{self.project.spec_directory}/**")

    def _hold(self, number: int, comment: Comment | None, marker: StateMarker, patch: str,
              paths: list[str], pr: PullRequest | None) -> str:
        """Post the held protected change on the issue and wait for a maintainer."""
        patch = patch.rstrip("\n") + "\n"
        digest = held_digest(patch)
        files = ", ".join(f"`{p}`" for p in paths)
        pushed = (f"The rest of the implementation is on PR #{pr.number}. " if pr else "")
        self.gh.create_comment(self.repo, number, (
            f"{held_tag(digest)}\n**{SIGNATURE}:** the implementation also changes protected "
            f"paths: {files}. {pushed}The factory has not pushed this part:\n\n"
            f"- To let it push exactly this diff, comment `{APPROVE_PROTECTED}` on this "
            "issue.\n- To refuse, comment what to do instead and relabel the issue to "
            f"`{self.project.labels[Stage.IMPLEMENT]}`.\n\n~~~~diff\n{patch}~~~~"))
        note = f"protected change to {', '.join(paths[:5])} held for approval"
        self.write_marker(number, comment, marker.evolve(held_patch=digest), note)
        return note

    def apply_protected(self, snap: Snapshot, decision: Decision,
                        comment: Comment | None) -> str:
        """Push the held protected change a maintainer approved, exactly as posted."""
        number, marker, patch = snap.issue.number, decision.marker, snap.held_patch
        assert marker is not None and patch is not None and self.project.agent is not None
        self._fresh_check(snap)
        branch = code_branch(number)
        task = self.workspace.prepare(branch, self.project.default_branch)
        try:
            try:
                paths = self.workspace.apply_patch(task, patch)
            except WorkspaceError as exc:
                return self._block_now(snap, Stage.IMPLEMENT, marker, comment,
                                       f"the approved protected change no longer applies: {exc}")
            outside = [p for p in paths if p in violations(paths, self._never_agent_paths(number))
                       or p not in violations(paths, self._approvable_paths())]
            if outside or not paths:
                return self._block_now(snap, Stage.IMPLEMENT, marker, comment,
                                       "the approved protected change touches other paths: "
                                       f"{', '.join(outside[:10]) or 'none'}")
            who = snap.held_approved_by
            trailers = f"Refs: #{number}"
            if self.project.config_sha:
                trailers += f"\nDev-Factory-Config: {self.project.config_sha[:12]}"
            self.workspace.commit_and_push(task, f"Apply the protected change approved by "
                                                 f"{who}\n\n{', '.join(paths)}\n\n{trailers}")
            pr = snap.code_pr if snap.code_pr and snap.code_pr.is_open else None
            if pr is None:
                title, body = self._code_pr_texts(snap, marker)
                pr = self.gh.create_pull(self.repo, head=branch,
                                         base=self.project.default_branch, title=title, body=body)
            note = f"pushed the protected change approved by {who} to PR #{pr.number}"
            self.write_marker(number, comment,
                              marker.evolve(held_patch=None, code_pr=pr.number), note)
            return note
        finally:
            self.workspace.cleanup(task)

    def run_review(self, snap: Snapshot, decision: Decision, comment: Comment | None) -> str:
        """Automated read-only review of the stage's PR head, posted as a COMMENT review.

        Blocking findings reach the authoring agent as review feedback on that commit.
        """
        number, issue = snap.issue.number, snap.issue
        kind = "spec" if decision.stage is Stage.SPEC else "code"
        pr = snap.spec_pr if kind == "spec" else snap.code_pr
        marker, agent_cfg = decision.marker, self.project.agent
        assert pr is not None and marker is not None and agent_cfg is not None
        assert agent_cfg.review_prompt is not None
        self._fresh_check(snap)
        fresh = self.gh.get_pull(self.repo, pr.number)
        if fresh.head_sha != pr.head_sha:
            raise StaleSnapshot(f"head of PR #{pr.number} changed since observation")
        comment = self.write_marker(number, comment, marker,
                                    f"reviewing PR #{pr.number} (round {marker.review_round})")
        task = self.workspace.prepare(pr.head_ref, self.project.default_branch)
        try:
            if task.base_sha != pr.head_sha:
                raise StaleSnapshot(f"branch of PR #{pr.number} moved during checkout")
            diff = self.gh.compare_diff(self.repo, self.project.default_branch, pr.head_sha)
            prompt = review_prompt(agent_cfg.review_prompt, kind, issue,
                                   self._discussion(snap, pr),
                                   spec_path(self.project.spec_directory, number), diff,
                                   agent_cfg.instructions, self.project.review_checklist,
                                   spec_in_pr=kind == "code" and marker.fast_track)
            result = self.agent.run(prompt, cwd=task.agent_dir,
                                    allowed_tools=agent_cfg.review_allowed_tools,
                                    image=agent_cfg.image, schema=REVIEW_SCHEMA)
            log.info("review agent finished", extra={"issue": number, "status": result.status,
                                                     "cost_usd": result.cost_usd})
            self._recheck(snap, pr)
            if result.status != "done":
                # Advisory: after max_review_rounds the PR goes to the humans without it.
                self.write_marker(number, comment, marker, f"review attempt failed: "
                                                           f"{result.summary[:300]}")
                return f"review attempt failed: {result.summary[:200]}"
            body, review = review_body(result, pr.head_sha)
            self.gh.create_review(self.repo, pr.number, pr.head_sha, body)
            note = (f"review of PR #{pr.number}: {review.blocking} blocking, "
                    f"{review.suggestions} suggestion(s)")
            self.write_marker(number, comment, marker, note)
            return note
        finally:
            self.workspace.cleanup(task)

    def run_triage(self, snap: Snapshot, decision: Decision, comment: Comment | None) -> str:
        """Read-only discussion of the issue before the spec, posted as an issue comment.

        Open questions move the issue to needs_input; a maintainer's answer resumes spec and
        the next round triages again with the answers. No open questions: the spec starts.
        """
        number, issue = snap.issue.number, snap.issue
        marker, agent_cfg = decision.marker, self.project.agent
        assert marker is not None and agent_cfg is not None
        assert agent_cfg.triage_prompt is not None
        self._fresh_check(snap)
        comment = self.write_marker(number, comment, marker,
                                    f"triaging the issue (round {marker.triage_round})")
        task = self.workspace.prepare(f"factory/triage/{number}", self.project.default_branch)
        try:
            prompt = triage_prompt(agent_cfg.triage_prompt, issue, snap.authorized_comments,
                                   snap.triage_notes, marker.triage_round,
                                   self.policy.max_triage_rounds, agent_cfg.instructions)
            result = self.agent.run(prompt, cwd=task.agent_dir,
                                    allowed_tools=agent_cfg.review_allowed_tools,
                                    image=agent_cfg.image, schema=TRIAGE_SCHEMA)
            log.info("triage agent finished", extra={"issue": number, "status": result.status,
                                                     "cost_usd": result.cost_usd})
            self._recheck(snap, None)
        finally:
            self.workspace.cleanup(task)
        if result.status != "done":
            # The round counts: after max_triage_rounds the spec starts without triage.
            self.write_marker(number, comment, marker.evolve(last_failure=result.summary),
                              "triage attempt failed")
            return f"triage attempt failed: {result.summary[:200]}"
        fast_track = agent_cfg.fast_track and result.output.get("size") == "small"
        marker = marker.evolve(fast_track=fast_track)
        body, questions = triage_body(result, marker.triage_round,
                                      self.policy.max_triage_rounds, fast_track,
                                      self._overlaps(number, result.output.get("files")))
        posted = self.gh.create_comment(self.repo, number, body)
        if not questions:
            self.write_marker(number, comment, marker.evolve(triaged=True, last_failure=None),
                              "triage complete: no open questions")
            return "triage complete: no open questions"
        decision = Decision(
            Action.TRANSITION, f"triage posted {questions} question(s)", stage=Stage.SPEC,
            target=Stage.NEEDS_INPUT,
            marker=marker.evolve(stage=Stage.NEEDS_INPUT, resume_stage=Stage.SPEC,
                                 asked_at=posted.created_at.isoformat(), last_failure=None),
        )
        return self.transition(snap, decision, comment)

    # -- verification ------------------------------------------------------------------

    def run_verify(self, snap: Snapshot, decision: Decision, comment: Comment | None) -> str:
        """Run the project's commands on the PR head in a container; report a commit status.

        A pending status is posted first, so a run that never finishes ends in the checks
        timeout instead of being retried forever.
        """
        config = self.project.verification
        pr = snap.code_pr
        assert pr is not None and config.image is not None
        if self.runner is None:
            raise StaleSnapshot("container verification needs a DockerRunner")
        self._fresh_check(snap)
        if self.gh.get_pull(self.repo, pr.number).head_sha != pr.head_sha:
            raise StaleSnapshot("code PR head moved since observation")
        sha = pr.head_sha
        self.gh.create_status(self.repo, sha, state="pending", context=VERIFY_CONTEXT,
                              description=f"{SIGNATURE} verification running")
        task = self.workspace.prepare(pr.head_ref, self.project.default_branch)
        try:
            if task.base_sha != sha:
                raise StaleSnapshot("checked-out head differs from the PR head")
            passed, failed_command, killed, log = True, None, False, []
            for command in config.commands:
                try:
                    result = self.runner.run(config.image, ["sh", "-c", command],
                                             mount=task.agent_dir,
                                             timeout=config.timeout_seconds)
                except ContainerTimeout:
                    log.append(f"$ {command}\n(timed out after {config.timeout_seconds}s)")
                    passed, failed_command = False, command
                    break
                output = (result.stdout + result.stderr)[-4000:]
                log.append(f"$ {command}\n(exit {result.returncode})\n{output}")
                if result.killed:
                    killed, failed_command = True, command
                    break
                if result.returncode != 0:
                    passed, failed_command = False, command
                    break
        finally:
            self.workspace.cleanup(task)
        text = "\n\n".join(log)[-6000:].replace("~~~~", "~ ~ ~ ~")
        if killed:
            # An infrastructure limit, not a verdict on the code: no attempt is consumed.
            # The status stays pending, so the checks timeout blocks the issue for a human.
            self.gh.create_comment(
                self.repo, pr.number,
                f"**{SIGNATURE} verification** was killed at `{failed_command}` for `{sha}`, "
                f"most likely by the container memory limit ({self.runner.config.memory}). "
                "Raise `docker.memory` or run tests in CI.\n\n"
                f"<details><summary>Output</summary>\n\n~~~~text\n{text}\n~~~~\n</details>")
            return f"verification killed on {sha[:12]} (memory limit?)"
        verdict = "passed" if passed else f"failed at `{failed_command}`"
        self.gh.create_comment(
            self.repo, pr.number,
            f"{verification_log_tag(sha)}\n**{SIGNATURE} verification** {verdict} for "
            f"`{sha}` in `{config.image}`.\n\n<details><summary>Output</summary>\n\n"
            f"~~~~text\n{text}\n~~~~\n</details>")
        description = (f"{len(config.commands)} commands passed" if passed
                       else f"failed: {failed_command}")
        self.gh.create_status(self.repo, sha, state="success" if passed else "failure",
                              context=VERIFY_CONTEXT, description=description,
                              target_url=pr.url or None)
        return f"verification {'passed' if passed else 'failed'} on {sha[:12]}"

    # -- release -----------------------------------------------------------------------

    def announce_candidate(
        self, snap: Snapshot, decision: Decision, comment: Comment | None
    ) -> str:
        assert snap.release is not None and decision.marker is not None
        self._fresh_check(snap)
        self.gh.create_comment(
            self.repo, snap.issue.number,
            f"**{SIGNATURE}:** release candidate `{snap.release.candidate}` is ready.\n\n"
            "Production deployment requires explicit human approval through the project's "
            "deployment process. The factory never deploys.")
        self.write_marker(snap.issue.number, comment, decision.marker,
                          f"release candidate {snap.release.candidate} announced")
        return "release candidate announced"

    def rerun(self, snap: Snapshot, decision: Decision, comment: Comment | None) -> str:
        """Re-runs the failed jobs of runs that failed for a temporary reason. Once: GitHub
        counts the attempt, and a run past its first is never re-run."""
        rerun = snap.rerun or (snap.release.rerun if snap.release else None)
        assert rerun is not None and decision.marker is not None and decision.stage is not None
        self._fresh_check(snap)
        number = snap.issue.number
        try:
            for run_id in rerun.run_ids:
                self.gh.rerun_failed_jobs(self.repo, run_id)
        except GitHubCLIError as exc:
            reason = f"{decision.reason}, but the re-run failed: {exc}"[:2000]
            return self.transition(snap, Decision(
                Action.TRANSITION, reason, stage=decision.stage, target=Stage.BLOCKED,
                marker=decision.marker.evolve(stage=Stage.BLOCKED, last_failure=reason)),
                comment)
        self.write_marker(number, comment, decision.marker, decision.reason)
        self.gh.create_comment(self.repo, number, f"**{SIGNATURE}:** {decision.reason}.")
        return f"re-ran {len(rerun.run_ids)} run(s)"

    def close(self, snap: Snapshot, decision: Decision, comment: Comment | None) -> str:
        assert decision.marker is not None
        self._fresh_check(snap)
        self.gh.create_comment(self.repo, snap.issue.number,
                               f"**{SIGNATURE}:** {decision.reason}. Closing.")
        self.write_marker(snap.issue.number, comment, decision.marker, decision.reason)
        self.gh.close_issue(self.repo, snap.issue.number)
        return "closed"


def _no_changes(result: AgentResult) -> str:
    """Why the agent changed nothing, in its own words: the human needs it to unblock."""
    summary = result.summary.strip()
    return f"agent produced no changes: {summary}" if summary else "agent produced no changes"


def demo_files(directory: Path) -> list[Path]:
    """The publishable demo videos in a downloaded artifact: known types with a matching
    header, within the size limit, plainly named, at most _DEMO_MAX_FILES."""
    found = []
    for file in sorted(directory.rglob("*")):
        rule = _DEMO_TYPES.get(file.suffix.lower())
        if rule is None or file.is_symlink() or not file.is_file():
            continue
        magic, offset, limit = rule
        if not _DEMO_NAME.fullmatch(file.name) or file.stat().st_size > limit:
            continue
        with file.open("rb") as handle:
            if handle.read(offset + len(magic))[offset:] != magic:
                continue
        found.append(file)
    return found[:_DEMO_MAX_FILES]


def demo_body(tag: str, pr: PullRequest, links: list[tuple[str, str]]) -> str:
    """One section per scenario: the GIF plays inline, the mp4 is a link."""
    scenarios: dict[str, dict[str, str]] = {}
    for name, url in links:
        stem, _, suffix = name.rpartition(".")
        scenarios.setdefault(stem, {})[suffix.lower()] = url
    parts = [tag, f"**{SIGNATURE} demo** of PR #{pr.number} at `{pr.head_sha[:12]}`, "
                  "recorded by CI on the emulator"]
    for stem, urls in scenarios.items():
        parts += ["", f"#### {stem}"]
        if "gif" in urls:
            parts.append(f"![{stem}]({urls['gif']})")
        if "mp4" in urls:
            parts.append(f"[Full video (mp4)]({urls['mp4']})")
    return "\n".join(parts)


def triage_body(
    result: AgentResult, round_: int, max_rounds: int, fast_track: bool = False,
    overlaps: list[str] | None = None,
) -> tuple[str, int]:
    """The triage comment, and how many open questions it asks."""
    out = result.output

    def items(key: str) -> list[str]:
        return [str(i).strip() for i in out.get(key) or [] if str(i).strip()]

    def finding(f: dict) -> str:
        where = str(f.get("path") or "")
        if where and f.get("line"):
            where += f":{f['line']}"
        return f"- {f'`{where}`: ' if where else ''}{str(f.get('finding', '')).strip()}"

    questions = [q for q in out.get("open_questions") or []
                 if isinstance(q, dict) and str(q.get("question", "")).strip()]
    parts = [TRIAGE_TAG, f"**{SIGNATURE} triage** (round {round_} of {max_rounds})", "",
             "### Understanding", result.summary.strip()]
    next_step = "specification"
    if fast_track:
        next_step = "implementation"
        parts += ["", "**Small task:** no spec PR. The code PR carries a short spec, and "
                      "merging it approves both."]
    for key, title in (("in_scope", "In scope"), ("out_of_scope", "Out of scope"),
                       ("assumptions", "Assumptions (reply to reject one)")):
        if values := items(key):
            parts += ["", f"### {title}", *(f"- {v}" for v in values)]
    findings = [f for f in out.get("code_findings") or [] if isinstance(f, dict)]
    if findings:
        parts += ["", "### Found in the code", *map(finding, findings)]
    if overlaps:
        parts += ["", "### Overlaps with open PRs",
                  "These change files this issue will likely edit. Merging them first spares "
                  "a conflict round (the factory resolves conflicts either way):",
                  *(f"- {o}" for o in overlaps)]
    if questions:
        parts += ["", f"### Questions ({len(questions)})"]
        for i, q in enumerate(questions, 1):
            parts.append(f"{i}. {str(q['question']).strip()}\n   *Suggested:* "
                         f"{str(q.get('suggested_answer', '')).strip()}")
        parts += ["", "Reply in a comment, for example \"1 yes, 2 as suggested\". A "
                      f"maintainer's reply starts the {next_step}."]
    else:
        parts += ["", f"No open questions: the {next_step} starts with these assumptions. "
                      "Comment to correct them, or request changes on the PR."]
    return "\n".join(parts), len(questions)


def _status_summary(marker: StateMarker, note: str) -> str:
    rows = [("Stage", f"`{marker.stage.value}`"), ("Last update", note)]
    if marker.attempt:
        rows.append(("Attempt", str(marker.attempt)))
    if marker.triage_round:
        rows.append(("Triage round", str(marker.triage_round)))
    if marker.spec_pr:
        rows.append(("Spec PR", f"#{marker.spec_pr}"))
    if marker.code_pr:
        rows.append(("Code PR", f"#{marker.code_pr}"))
    if marker.merge_sha:
        rows.append(("Merge commit", f"`{marker.merge_sha[:12]}`"))
    if marker.last_failure:
        rows.append(("Last failure",
                     marker.last_failure[:300].replace("\n", " ").replace("|", "\\|")))
    table = "\n".join(f"| {k} | {v} |" for k, v in rows)
    return (f"**{SIGNATURE} status** (maintained automatically; edits are overwritten)\n\n"
            f"| | |\n|---|---|\n{table}")


_CO_AUTHOR = re.compile(r"\s*co-authored-by:", re.IGNORECASE)
_TRAILER = re.compile(r"^[A-Za-z][A-Za-z0-9-]*: .+$")


def _render(template: str, **values: str) -> str:
    """{{name}} placeholders; {{summary}} is left for after the agent run."""
    for name, value in values.items():
        template = template.replace(f"{{{{{name}}}}}", value)
    return template


def commit_message(
    result: AgentResult, fallback: str, issue: int, attempt: int, config_sha: str | None = None,
) -> str:
    """The agent's what-and-why message (fallback: a generic subject), plus git trailers.

    Co-Authored-By lines are dropped: the factory's trailers say where a commit came from.
    The trailers join any other trailer block the agent's message ends with, so
    `git interpret-trailers` sees a single block.
    """
    message = str(result.output.get("commit_message") or "")[:4000]
    message = "\n".join(line for line in message.splitlines()
                        if not _CO_AUTHOR.match(line)).strip()
    if not message:
        message = f"{fallback}\n\n{result.summary.strip()}".strip()
    trailers = f"Refs: #{issue}\nDev-Factory-Attempt: {attempt}"
    if config_sha:
        trailers += f"\nDev-Factory-Config: {config_sha[:12]}"
    paragraphs = message.split("\n\n")
    last = paragraphs[-1].splitlines()
    if len(paragraphs) > 1 and last and all(_TRAILER.match(line) for line in last):
        return f"{message}\n{trailers}"
    return f"{message}\n\n{trailers}"


# The parts of a review finding (REVIEW_SCHEMA), in the order the comment shows them.
_FINDING_FIELDS = (("problem", "Problem"), ("evidence", "Evidence"),
                   ("impact", "Why it matters"), ("fix", "Fix"))


def review_body(result: AgentResult, head_sha: str) -> tuple[str, AIReview]:
    findings = [f for f in result.output.get("findings") or [] if isinstance(f, dict)]
    blocking = [f for f in findings if f.get("severity") == "blocking"]
    suggestions = [f for f in findings if f.get("severity") != "blocking"]
    review = AIReview(head_sha, len(blocking), len(suggestions))

    def render(f: dict) -> str:
        where = str(f.get("path") or "")
        if where and f.get("line"):
            where += f":{f['line']}"
        where = f" (`{where}`)" if where else ""
        head = f"- **{f.get('title', '')}**{where}"
        fields = [(label, str(f.get(key) or "").strip()) for key, label in _FINDING_FIELDS]
        if not any(text for _, text in fields):  # an older result: one free-text detail
            return f"{head}\n  {str(f.get('detail', '')).strip()}"
        lines = [head]
        for label, text in fields:
            if text:
                lines.append(f"  - **{label}:** " + text.replace("\n", "\n    "))
        return "\n".join(lines)

    parts = [review.tag(), f"**{SIGNATURE} automated review** of `{head_sha[:12]}`",
             "", result.summary.strip()]
    if blocking:
        parts += ["", f"### Blocking ({len(blocking)})", *map(render, blocking)]
    if suggestions:
        parts += ["", f"### Suggestions ({len(suggestions)})", *map(render, suggestions)]
    if not findings:
        parts += ["", "No findings."]
    parts += ["", "Advisory only: blocking findings go back to the authoring agent; a human "
                  "still approves and merges."]
    return "\n".join(parts), review
