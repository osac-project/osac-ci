"""Policy: the reviewable YAML that says which jobs exist, when they block, and which labels gate a merge.

Editing a policy changes merge behavior, so `policy/` and this schema are owned by the infra group (CODEOWNERS).
The model rejects unknown keys, so a typo is an error, not a silently ignored rule.
"""

from __future__ import annotations

import importlib
import re
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from osac_ci import yamlio
from osac_ci.flow import FlowError, extend, flow
from osac_ci.paths import any_match
from osac_ci.rules.labels import QUEUE_BLOCKING_LABELS, REQUIRED_LABELS

_JOB_ID = re.compile(r"^[a-z0-9][a-z0-9-]*$")
_TIER = re.compile(r"^[a-z][a-z0-9-]{0,19}$")
_WORKFLOW_FILE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*\.ya?ml")  # a file name of .github/workflows, never a path


# The names of the two lines the service writes whatever a policy says: the gate a repository requires, and the sum of
# its E2E suites. Another line of a policy (the Jira reference) may not take either name: both are one check of the
# commit, and the last write would decide which line a person sees.
GATE_CHECK = "CI Autopilot"
E2E_CHECK = "E2E"


def _nests_unbounded_repeat(pattern: str) -> bool:
    """Whether a regular expression repeats something that already repeats without a bound, as ``(a+)+`` does: on a
    near match such a pattern takes time that grows exponentially with the length of the text. Python's ``re`` has no
    time limit, so a pattern like that is refused when the policy loads, which keeps a reviewed pattern from holding a
    worker. (Ambiguity that is only polynomial is bounded by the cut of the title, see title_rule.)"""
    # The parse tree is the only way to look inside a pattern; the modules are private to ``re`` (3.11 and later).
    constants = importlib.import_module("re._constants")
    parser = importlib.import_module("re._parser")

    repeats = {constants.MAX_REPEAT, constants.MIN_REPEAT, getattr(constants, "POSSESSIVE_REPEAT", None)}

    def walk(items: Any, inside: bool) -> bool:
        for op, arguments in items:
            if op in repeats:
                _low, high, body = arguments
                unbounded = high == constants.MAXREPEAT
                if unbounded and inside:
                    return True
                if walk(body, inside or unbounded):
                    return True
            else:
                for part in arguments if isinstance(arguments, (tuple, list)) else (arguments,):
                    if isinstance(part, parser.SubPattern) and walk(part, inside):
                        return True
                    if isinstance(part, (tuple, list)):
                        for sub in part:
                            if isinstance(sub, parser.SubPattern) and walk(sub, inside):
                                return True
        return False

    return walk(parser.parse(pattern), False)


class PolicyError(ValueError):
    """The policy file is missing, unreadable or invalid. The planner turns this into `planner-error`."""


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


LockSignal = Literal[
    "org-member",
    "trusted-bot",
    "authorized-commit",
    "legacy-readiness",
    "human-approval",
    "coderabbit-approval",
    "lgtm-label",
    "e2e-ready-label",
]
# Signals about who the author is and whether a member vouched for the commit (see rules/fork.py). Every other signal
# is about reviews and labels (see rules/e2e_unlock.py and rules/readiness.py).
MEMBERSHIP_SIGNALS: frozenset[str] = frozenset({"org-member", "trusted-bot", "authorized-commit"})


class Lock(_Strict):
    """A condition that must hold before a job may start (see rules/locks.py).

    The lock is open when any one of ``open_when`` holds. ``legacy-readiness`` is today's osac-test-infra ladder as it
    is (including a sticky ``lgtm``), so a lock can describe the current behavior exactly before it is tightened."""

    open_when: tuple[LockSignal, ...] = Field(min_length=1)
    block_on_changes_requested: bool = Field(
        default=True, description="An outstanding human 'changes requested' closes the review and label signals"
    )

    @field_validator("open_when")
    @classmethod
    def _no_repeats(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if len(set(value)) != len(value):
            raise ValueError("signals must not repeat")
        if "legacy-readiness" in value and len(value) > 1:
            raise ValueError("legacy-readiness is a whole ladder of its own; list it alone, or list the signals")
        return value


class Job(_Strict):
    kind: Literal["cheap", "e2e"] = "cheap"
    check: str = Field(min_length=1, description="Name of the required context this job reports")
    required_at: tuple[Literal["pr", "queue"], ...] = ("pr", "queue")
    paths: tuple[str, ...] = Field(default=(), description="Include globs; empty means always applicable")
    exclude_paths: tuple[str, ...] = ()
    filters: tuple[str, ...] = Field(
        default=(), description="Named path filters that must ALL match some changed file (see path_filters)"
    )
    filters_any: tuple[str, ...] = Field(
        default=(), description="Named path filters of which at least ONE must match some changed file"
    )
    needs_readiness: bool = Field(default=False, description="Expensive job gated by the E2E unlock signals")
    locks: tuple[str, ...] | None = Field(
        default=None,
        description=(
            "Names of the locks that must be open before this job may start. Absent: the policy's default_locks. "
            "An empty list: no lock, whatever the default"
        ),
    )
    lock_overrides: dict[str, tuple[LockSignal, ...]] = Field(
        default_factory=dict, description="Signals that open one of this job's locks instead of the lock's own"
    )
    suite: str | None = None
    markers: str | None = None
    manual_only: bool = Field(
        default=False,
        description=(
            "A suite that is listed in the control comment of the pull request and started by hand, but never chosen "
            "by the decision and not part of the sum the required E2E check stands for"
        ),
    )

    workflow: str | None = Field(
        default=None,
        description=(
            "The file name of the suite's workflow in .github/workflows (for example e2e-vmaas-full-install.yml). "
            "With it the decision starts the suite as a run of its own (workflow_dispatch) instead of as a job of its "
            "own run, so a failed suite can be run again, by GitHub's own button or by /test, without waiting for the "
            "others. Absent: the suite is a job of the caller's workflow, as before"
        ),
    )
    variant_of: str | None = Field(
        default=None,
        description=(
            "The suite (its id) this job is a second way to start: it has its own box and `/test` name in the control "
            "comment, but starts that suite, on the same line, with `tier` passed to it. For a suite that can run more "
            "than its usual tests (CaaS with its regression tests), counted like the suite itself"
        ),
    )
    tier: str | None = Field(
        default=None, description="With variant_of: what the variant asks of the suite (a short lower-case word)"
    )
    label: str | None = Field(
        default=None, description="With variant_of: the name of the variant's box in the control comment"
    )

    @field_validator("required_at")
    @classmethod
    def _non_empty_unique(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if not value:
            raise ValueError("required_at must list at least one of: pr, queue")
        if len(set(value)) != len(value):
            raise ValueError("required_at must not repeat a value")
        return value

    @model_validator(mode="after")
    def _readiness_only_for_e2e(self) -> Job:
        if self.needs_readiness and self.kind != "e2e":
            raise ValueError("needs_readiness is only valid for kind: e2e")
        if self.manual_only and self.kind != "e2e":
            raise ValueError("manual_only is only valid for kind: e2e")
        return self

    @field_validator("workflow")
    @classmethod
    def _workflow_is_a_file_name(cls, value: str | None) -> str | None:
        if value is not None and not _WORKFLOW_FILE.fullmatch(value):
            raise ValueError(f"workflow must be a file name of .github/workflows ({_WORKFLOW_FILE.pattern})")
        return value

    @model_validator(mode="after")
    def _workflow_only_for_a_suite(self) -> Job:
        if self.workflow is not None and (self.kind != "e2e" or self.variant_of is not None):
            raise ValueError(
                "workflow is only valid for a kind: e2e suite that is not a variant (a variant uses its suite's)"
            )
        return self

    @model_validator(mode="after")
    def _variant_is_complete(self) -> Job:
        named = [k for k in ("variant_of", "tier", "label") if getattr(self, k) is not None]
        if named and self.variant_of is None:
            raise ValueError(f"{', '.join(named)} only make sense together with variant_of")
        if self.variant_of is None:
            return self
        if self.kind != "e2e" or not self.manual_only:
            raise ValueError("a variant is a kind: e2e job that is manual_only")
        if self.tier is None or not _TIER.fullmatch(self.tier):
            raise ValueError(f"a variant needs a tier that matches {_TIER.pattern}")
        if not self.label or len(self.label) > 80 or not self.label.isprintable():
            raise ValueError("a variant needs a label of one short line of printable text")
        return self


class Merge(_Strict):
    required_labels: tuple[str, ...] = REQUIRED_LABELS
    blocking_labels: tuple[str, ...] = QUEUE_BLOCKING_LABELS


class Approval(_Strict):
    """Native approval from code owners (see rules/approval.py). Absent from the policy means label-based approval."""

    min_approvals: int = Field(default=1, ge=1, description="Distinct people other than the author who must approve")
    require_code_owners: bool = Field(default=True, description="Every changed file with owners needs one of them")
    carry_over: Literal["never", "trivial-rebase"] = Field(
        default="trivial-rebase",
        description="Keep an approval after a rebase when the PR's own changes are unchanged",
    )


_HANDLE = re.compile(r"@[A-Za-z0-9][A-Za-z0-9-]*(/[A-Za-z0-9][A-Za-z0-9._-]*)?")


def _handles(value: tuple[str, ...]) -> tuple[str, ...]:
    if any(not _HANDLE.fullmatch(a) for a in value):
        raise ValueError("approvers must look like @login or @org/team")
    return value


class ProtectedPaths(_Strict):
    """Files whose change needs approval from named people, whatever the rest of the approval rules say.

    A pull request may change the very workflows and scripts that produce the checks it is judged by, so a check that
    reports success proves little for such a change. Changing a file that matches ``paths`` therefore needs an approval
    of the current changes from one of ``approvers`` (see rules/protected.py). The policy is not part of the pull
    request, so the PR cannot change who has to approve."""

    paths: tuple[str, ...] = Field(min_length=1, description="Globs of the protected files")
    exclude_paths: tuple[str, ...] = Field(
        default=(), description="Globs of files inside the protected ones that need no approval, for example docs"
    )
    approvers: tuple[str, ...] = Field(min_length=1, description="'@login' or '@org/team'; one of them must approve")
    approvers_from: tuple[str, ...] = Field(
        default=(),
        description=(
            "OWNERS files (Prow format) in the repository whose approvers may also approve, read from the base branch, "
            "for example a component's own maintainers"
        ),
    )
    carry_over: Literal["never", "trivial-rebase"] = Field(
        default="never", description="Keep an approval after a rebase that leaves the PR's own changes unchanged"
    )

    @field_validator("paths", "exclude_paths")
    @classmethod
    def _positive_globs(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if any(not p or p.startswith("!") for p in value):
            raise ValueError("globs must be non-empty and without a '!' prefix (list exclusions in exclude_paths)")
        return value

    def covers(self, path: str) -> bool:
        """Does a change to ``path`` need the approvers? It matches ``paths`` and is not an excluded file."""
        return any_match(self.paths, path) and not any_match(self.exclude_paths, path)

    @field_validator("approvers")
    @classmethod
    def _approver_handles(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        return _handles(value)

    @field_validator("approvers_from")
    @classmethod
    def _owner_files(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        for path in value:
            parts = path.split("/")
            if not path or path.startswith("/") or "\\" in path or "\0" in path or ".." in parts or "" in parts:
                raise ValueError(f"approvers_from must be repository-relative file paths, got {path!r}")
        return value


class Override(_Strict):
    """Who may waive the protected-path approval for one commit, with a written reason (see authorize.py).

    The waiver is a check run bound to the exact head commit, so a new push needs a new one; it names the person and
    the reason on the commit, which is the audit trail. The PR's author cannot waive their own PR."""

    approvers: tuple[str, ...] = Field(min_length=1, description="'@login' or '@org/team' who may override")
    check_name: str = Field(default="OSAC CI override", min_length=1)

    @field_validator("approvers")
    @classmethod
    def _approver_handles(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        return _handles(value)


Signal = Literal["human-approval", "coderabbit-approval", "lgtm-label", "e2e-ready-label"]


class E2EUnlock(_Strict):
    """What lets an expensive E2E job start (see rules/e2e_unlock.py).

    ``legacy`` reproduces today's rules exactly (the label and review rules ported from osac-test-infra). ``policy``
    unlocks when any one of the listed signals is present, per suite if configured. Unlike the legacy rules there is
    no sticky ``lgtm``: a signal must hold for the commit that is about to be tested."""

    mode: Literal["legacy", "policy"] = "legacy"
    any_of: tuple[Signal, ...] = Field(default=("human-approval", "coderabbit-approval"), min_length=1)
    per_suite: dict[str, tuple[Signal, ...]] = Field(default_factory=dict, description="Signals for one suite")
    block_on_changes_requested: bool = Field(
        default=True, description="An outstanding human 'changes requested' blocks every signal"
    )

    @field_validator("any_of")
    @classmethod
    def _unique(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if len(set(value)) != len(value):
            raise ValueError("signals must not repeat")
        return value

    @field_validator("per_suite")
    @classmethod
    def _non_empty_unique(cls, value: dict[str, tuple[str, ...]]) -> dict[str, tuple[str, ...]]:
        for suite, signals in value.items():
            if not signals or len(set(signals)) != len(signals):
                raise ValueError(f"suite {suite!r}: list at least one signal, without repeats")
        return value

    def signals_for(self, suite: str | None) -> tuple[str, ...]:
        return self.per_suite.get(suite or "", self.any_of)


class FastTrack(_Strict):
    """A way to skip every test of one pull request, for the people who may (see fast_track.py): one of ``team`` runs
    the repository's fast-track workflow with the number of the pull request and a reason, and the ``CI Autopilot``
    check of the commit passes with that said in its title. The merge queue entry of that commit is not tested either.

    The policy is read from the default branch, so a pull request cannot change who may do it or what is out of
    reach."""

    team: str = Field(min_length=1, max_length=100, description="Slug of the organization team that may fast-track")
    allow_author: bool = Field(
        default=False, description="Whether a member of the team may fast-track a pull request they wrote"
    )
    protected_paths: tuple[str, ...] = Field(
        default=(".github/**", "CODEOWNERS"),
        description="Globs of files a fast-tracked pull request cannot change: they decide how a change is judged",
    )
    ci_workflow: str = Field(
        default="ci.yml",
        description=(
            "The repository's own workflow that makes the CI check. A fast track stops its runs for the commit and "
            "runs it again, and its plan skips every test when it finds the fast track (see fast-track-check)"
        ),
    )

    ci_check: str | None = Field(
        default=None,
        max_length=100,
        description=(
            "Name of the repository's required CI check, made by a job of GitHub Actions. When set, the fast track "
            "writes that check itself, as passed, with the workflow's own token (fast-track-ci): the CI workflow does "
            "not have to run for the commit, which is what makes the pull request ready for the merge queue at once. "
            "Its runs for the commit are stopped, and are not run again. Absent: the CI workflow is run again"
        ),
    )

    @field_validator("team")
    @classmethod
    def _slug(cls, value: str) -> str:
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", value):
            raise ValueError("team must be a team slug (letters, digits, dot, dash, underscore)")
        return value

    @field_validator("ci_check")
    @classmethod
    def _check_name(cls, value: str | None) -> str | None:
        if value is not None and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 _./-]*", value):
            raise ValueError("ci_check must be the name of a check, such as CI")
        return value

    @field_validator("ci_workflow")
    @classmethod
    def _workflow_file(cls, value: str) -> str:
        if not re.fullmatch(r"[A-Za-z0-9_.-]+\.ya?ml", value):
            raise ValueError("ci_workflow must be the file name of a workflow, such as ci.yml")
        return value


class E2E(_Strict):
    unlock: E2EUnlock = E2EUnlock()


class Trust(_Strict):
    """Who may use secrets and start expensive jobs from a pull request (see rules/fork.py)."""

    authorization: Literal["label", "sha-bound"] = Field(
        default="label",
        description="label: the ok-to-test label (today). sha-bound: an org member authorizes one exact commit.",
    )
    trusted_bots: tuple[str, ...] = Field(default=(), description="Bot logins whose fork PRs need no authorization")
    check_name: str = Field(default="OSAC CI authorization", min_length=1)


class PathFilters(_Strict):
    """Named path filters in the format of osac's ``.github/filters/ci-filters.yml``.

    Each filter is a list of globs evaluated the way ``dorny/paths-filter`` does with ``predicate-quantifier: every``
    (see osac_ci/paths.py). A job names the filters its workflow gates on, and runs when every name in ``filters``
    and at least one name in ``filters_any`` holds, which is how the workflows combine them today.

    ``shadow`` (default) keeps trusting each check's own outcome and only reports where the filters and the outcome
    disagree: evidence for the mapping, with no effect on a verdict. ``enforce`` makes the filters decide: a job whose
    filters do not hold is not applicable, so nothing waits for it."""

    mode: Literal["shadow", "enforce"] = "shadow"
    skipped_applicable: Literal["pass", "fail"] = Field(
        default="pass",
        description=(
            "enforce only. What a skipped check means for a job that applies to the PR (its filters or globs match, or "
            "nothing narrows it): GitHub counts it as passed ('pass'); 'fail' reads it as a job that did not do its "
            "work, for example a workflow changed to skip itself"
        ),
    )
    file: str | None = Field(default=None, description="A ci-filters.yml-style file, relative to the policy file")
    filters: dict[str, tuple[str, ...]] = Field(default_factory=dict)


class JiraReference(_Strict):
    """The Jira reference of a pull request as a line of the controller (it replaces a workflow that makes it a check).

    ``label``: Prow's jira plugin checks that the title names an existing Jira issue (``OSAC-1234:``) or says
    ``NO-ISSUE:``, and sets a label on the pull request; the line is green when the label is there and waits for it
    until it is. ``title``: for a repository without Prow, the line is green when the title starts with a key or
    ``NO-ISSUE:``, and red when it does not. The line is part of the gate.

    ``release_prefix``: a pull request against a release branch (``release-0.5``) must start its title with that
    branch, ``[release-0.5] OSAC-1234: ...``, and one against any other branch must not start with such a prefix (see
    ``title_rule``). Prow does not read a title with a prefix, so for a release pull request the title decides the
    reference whatever the mode is. Off: the line judges the reference only."""

    check: str = Field(default="Jira reference", min_length=1, max_length=100, description="Name of the line")
    mode: Literal["label", "title"] = "label"
    label: str = Field(default="jira/valid-reference", min_length=1, max_length=100)
    title_pattern: str = Field(
        default=r"(NO-ISSUE|[A-Z][A-Z0-9]*-[0-9]+): ", description="With mode title: what the title must start with"
    )
    release_prefix: bool = Field(
        default=False, description="A release pull request names its branch in the title, any other has no such prefix"
    )

    @field_validator("title_pattern")
    @classmethod
    def _compiles(cls, value: str) -> str:
        try:
            re.compile(value)
        except re.error as exc:
            raise ValueError(f"title_pattern is not a regular expression: {exc}") from exc
        if _nests_unbounded_repeat(value):
            raise ValueError(
                "title_pattern repeats something that already repeats without a bound (such as (a+)+): on a title that "
                "almost matches it takes exponential time. Bound the inner repeat or take the outer one away"
            )
        return value


class Flakes(_Strict):
    """Whether a failed job is this pull request's fault, judged from what the history of the service recorded about
    the same job on other pull requests (see service/flakes.py). ``act: report`` only says it in the panel and the
    history."""

    window_days: int = Field(default=7, ge=1, le=14, description="How far back the history of the job is read")
    infra_steps: tuple[str, ...] = Field(
        default=(), description="Steps that set things up (an image build, a cluster install) rather than test"
    )
    min_runs: int = Field(default=5, ge=1, description="Runs of the job in the window below which there is no verdict")
    other_prs: int = Field(default=2, ge=1, description="Other pull requests with the same failure that make a flake")
    broken_prs: int = Field(default=3, ge=2, description="Other pull requests failing it, none passing: main broken")
    act: Literal["report"] = "report"


class Policy(_Strict):
    version: Literal[1]
    repo: str = Field(min_length=3)
    merge: Merge = Merge()
    approval: Approval | None = None
    trust: Trust = Trust()
    e2e: E2E = E2E()
    path_filters: PathFilters = PathFilters()
    protected_paths: tuple[ProtectedPaths, ...] = ()
    override: Override | None = None
    locks: dict[str, Lock] = Field(default_factory=dict)
    default_locks: tuple[str, ...] = ()
    jobs: dict[str, Job]
    # Who may skip every test of a pull request, and what a fast track may not touch (see FastTrack). Absent: nobody.
    fast_track: FastTrack | None = None
    # The Jira reference as a line of the service (see JiraReference). Absent: no such line.
    jira_reference: JiraReference | None = None
    # Flake verdicts on failed jobs (see Flakes); they need the service's history. Absent: none.
    flakes: Flakes | None = None
    # What the repository adds to the central rules of policy/flow.yml: only `checks.not_cheap_extra` (check names that
    # are not "cheap"). Anything else is refused when the policy loads.
    flow: dict[str, Any] | None = None

    @model_validator(mode="after")
    def _flow_extension_is_allowed(self) -> Policy:
        try:
            extend(flow(), self.flow)
        except FlowError as e:
            raise ValueError(str(e)) from e
        return self

    @model_validator(mode="after")
    def _e2e_unlock_is_consistent(self) -> Policy:
        unlock = self.e2e.unlock
        if unlock.mode != "policy":
            return self
        suites = {job.suite for job in self.jobs.values() if job.suite}
        unknown = sorted(set(unlock.per_suite) - suites)
        if unknown:
            raise ValueError(f"e2e.unlock.per_suite names suites no job has: {unknown}; jobs have {sorted(suites)}")
        used = set(unlock.any_of).union(*unlock.per_suite.values())
        if "human-approval" in used and self.approval is None:
            raise ValueError("e2e.unlock uses human-approval, which needs an approval: section")
        return self

    @model_validator(mode="after")
    def _skipped_rule_needs_enforce(self) -> Policy:
        if self.path_filters.skipped_applicable == "fail" and self.path_filters.mode != "enforce":
            raise ValueError("path_filters.skipped_applicable: fail needs path_filters.mode: enforce")
        return self

    @model_validator(mode="after")
    def _locks_are_consistent(self) -> Policy:
        for name in self.locks:
            if not _JOB_ID.match(name):
                raise ValueError(f"lock name {name!r} must match {_JOB_ID.pattern}")
        if len(set(self.default_locks)) != len(self.default_locks):
            raise ValueError("default_locks must not repeat a lock")
        unknown = sorted(set(self.default_locks) - set(self.locks))
        if unknown:
            raise ValueError(f"default_locks names locks that are not defined: {unknown}")
        for job_id, job in self.jobs.items():
            named = tuple(job.locks or ())
            if len(set(named)) != len(named):
                raise ValueError(f"job {job_id!r} repeats a lock")
            missing = sorted(set(named) - set(self.locks))
            if missing:
                raise ValueError(f"job {job_id!r} names locks that are not defined: {missing}")
            if job.needs_readiness and job.locks is not None:
                raise ValueError(f"job {job_id!r} uses both needs_readiness and locks; use locks")
            stray = sorted(set(job.lock_overrides) - set(self.effective_locks(job)))
            if stray:
                raise ValueError(f"job {job_id!r} overrides locks it does not have: {stray}")
        for job_id, job in self.jobs.items():
            for name, sigs in job.lock_overrides.items():
                if not sigs or len(set(sigs)) != len(sigs) or ("legacy-readiness" in sigs and len(sigs) > 1):
                    raise ValueError(f"job {job_id!r}: bad signals for lock {name!r}")
        used = {s for lock in self.locks.values() for s in lock.open_when}
        used |= {s for job in self.jobs.values() for sigs in job.lock_overrides.values() for s in sigs}
        if "human-approval" in used and self.approval is None:
            raise ValueError("a lock uses human-approval, which needs an approval: section")
        return self

    def effective_locks(self, job: Job) -> tuple[str, ...]:
        """The locks a job has: its own list, else the defaults. A job still on needs_readiness has the legacy gate and
        takes no default, so turning default_locks on cannot change a job nobody has migrated."""
        if job.locks is not None:
            return job.locks
        return () if job.needs_readiness else self.default_locks

    @model_validator(mode="after")
    def _the_jira_line_has_a_name_of_its_own(self) -> Policy:
        if self.jira_reference is None:
            return self
        taken = {GATE_CHECK, E2E_CHECK, *(job.check for job in self.jobs.values())}
        for extra in (self.override, self.trust):
            if extra is not None:
                taken.add(extra.check_name)
        if self.jira_reference.check in taken:
            raise ValueError(
                f"jira_reference.check {self.jira_reference.check!r} is the name of another check of the service "
                f"(the gate, the E2E sum, a job, the override or the authorization): it would overwrite that line "
                f"on the commit. Choose a name of its own"
            )
        return self

    @model_validator(mode="after")
    def _jobs_use_known_filters(self) -> Policy:
        known = set(self.path_filters.filters)
        for job_id, job in self.jobs.items():
            named = (*job.filters, *job.filters_any)
            unknown = sorted(set(named) - known)
            if unknown:
                raise ValueError(f"job {job_id!r} names path filters that are not defined: {unknown}")
            if named and (job.paths or job.exclude_paths):
                raise ValueError(f"job {job_id!r} uses both globs (paths) and named filters; use one")
        return self

    @field_validator("jobs")
    @classmethod
    def _valid_ids_and_unique_checks(cls, jobs: dict[str, Job]) -> dict[str, Job]:
        if not jobs:
            raise ValueError("jobs must not be empty")
        seen: dict[str, str] = {}
        for job_id, job in jobs.items():
            if not _JOB_ID.match(job_id):
                raise ValueError(f"job id {job_id!r} must match {_JOB_ID.pattern}")
            if job.variant_of is not None:
                continue  # it reports the line of the suite it is a variant of (checked below)
            if job.check in seen:
                raise ValueError(f"jobs {seen[job.check]!r} and {job_id!r} report the same check {job.check!r}")
            seen[job.check] = job_id
        suites = {job.suite or job_id: job for job_id, job in jobs.items()}
        tiers: dict[tuple[str, str | None], str] = {}
        for job_id, job in jobs.items():
            if job.variant_of is None:
                continue
            if (job.variant_of, job.tier) in tiers:
                raise ValueError(
                    f"jobs {tiers[(job.variant_of, job.tier)]!r} and {job_id!r} are variants of {job.variant_of!r} "
                    f"with the same tier {job.tier!r}"
                )
            tiers[(job.variant_of, job.tier)] = job_id
            base = suites.get(job.variant_of)
            if base is None or base.kind != "e2e" or base.manual_only or base.variant_of is not None:
                raise ValueError(
                    f"job {job_id!r} is a variant of {job.variant_of!r}, which is not a suite that the decision chooses"
                )
            if job.check != base.check:
                raise ValueError(f"job {job_id!r} must report the line of its suite {job.variant_of!r}: {base.check!r}")
        return jobs


def _inside(base: Path, name: str) -> Path:
    """``name`` resolved against ``base``, which it may not leave: no absolute path, no ``..`` out of the directory,
    no symlink pointing out of it (the path is resolved before the check)."""
    if Path(name).is_absolute():
        raise PolicyError(f"path_filters.file must be relative to the policy file, got {name!r}")
    resolved = (base / name).resolve()
    try:
        resolved.relative_to(base.resolve())
    except ValueError:
        raise PolicyError(f"path_filters.file {name!r} leaves the policy directory") from None
    return resolved


def _load_filters_file(path: Path) -> dict[str, tuple[str, ...]]:
    try:
        raw: Any = yamlio.load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise PolicyError(f"cannot read path filters file {path}: {exc}") from exc
    ok = isinstance(raw, dict) and all(
        isinstance(k, str) and isinstance(v, list) and v and all(isinstance(p, str) for p in v) for k, v in raw.items()
    )
    if not ok:
        raise PolicyError(f"{path}: expected a mapping of filter name to a non-empty list of patterns")
    return {k: tuple(v) for k, v in raw.items()}


def parse_policy(text: str, *, base: Path | None = None) -> Policy:
    """Parse and validate a policy. ``base`` is the directory of the policy file, for ``path_filters.file``."""
    try:
        raw = yamlio.load(text)
    except yaml.YAMLError as exc:
        raise PolicyError(f"policy is not valid YAML: {exc}") from exc
    if not isinstance(raw, dict):
        raise PolicyError("policy must be a YAML mapping")
    section = raw.get("path_filters")
    if isinstance(section, dict) and section.get("file"):
        if base is None:
            raise PolicyError("path_filters.file needs the policy to be loaded from a file (it is relative to it)")
        loaded = _load_filters_file(_inside(base, str(section["file"])))
        inline = section.get("filters") or {}
        clash = sorted(set(loaded) & set(inline))
        if clash:
            raise PolicyError(f"path filters defined both inline and in {section['file']}: {clash}")
        raw["path_filters"] = {**section, "filters": {**inline, **loaded}}
    try:
        return Policy.model_validate(raw)
    except ValidationError as exc:
        problems = "; ".join(f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in exc.errors())
        raise PolicyError(f"invalid policy: {problems}") from exc


def load_policy(path: Path) -> Policy:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise PolicyError(f"cannot read policy {path}: {exc}") from exc
    return parse_policy(text, base=path.parent)
