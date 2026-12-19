"""One look at one pull request: read its whole state from GitHub, decide, and say what should be on it.

This is the only place the service decides, and it decides from the state alone (never from the event that woke it), so
calling it twice, late, or after a restart gives the same answer. The E2E decision is osac-ci's own (``e2e_start``); the
CI state is read from the jobs of the one CI run of the head commit, and the E2E state from the jobs of the one E2E run
the service started for that commit (once there is one, it is the truth, whatever the decision would say now). The
answer is a ``Plan``: the check runs that should be on the commit and the E2E run to start, which ``apply`` writes (or
the server only logs, in a dry run).
"""

from __future__ import annotations

import base64
import json
import re
import tempfile
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import quote

from osac_ci import yamlio
from osac_ci.e2e_start import Action, Decision, Inputs, decide, fetch_inputs, line_state, suites_of
from osac_ci.github.api import DEFAULT_PER_PAGE, MAX_PAGES, GitHubClient, GitHubError, check_repo, get, paginate
from osac_ci.planner import latest_checks
from osac_ci.policy import E2E_CHECK, GATE_CHECK, JiraReference, Policy, load_policy
from osac_ci.service.config import Repo
from osac_ci.service.panel import ci_detail, render
from osac_ci.service.writer import Check, Existing, dispatch, own_checks, put_check
from osac_ci.title_rule import check_title

FAILED = frozenset({"failure", "timed_out", "cancelled", "action_required", "startup_failure", "stale"})
POLICY_TTL = 60.0  # seconds a policy read from the default branch is kept before it is read again
GATE = GATE_CHECK  # the one check a repository can require
E2E_SUM = E2E_CHECK
E2E_TITLE = "Autopilot E2E · #{number} · {sha}"  # the name of the E2E run, which webhook.RUN_TITLE reads back
STARTED = "started:"  # external id of the E2E check once the service started the run: "started:<epoch seconds>"
START_WINDOW = 600  # seconds a started run may take to show up before it counts as lost and is started again
VERIFY_JOB = "verify"  # the job of the E2E run that checks the approval itself before any suite runs


@dataclass(frozen=True)
class JobEnd:
    """A job that has ended, as the history records it: GitHub keeps it too, but not across pull requests and not for
    long, and the flake verdicts need the same job over many of them."""

    id: int
    name: str
    run_id: int
    attempt: int
    conclusion: str
    started_at: str
    completed_at: str
    failed_step: str = ""  # the first step that did not succeed ("" when the job does not list its steps)


def ended_jobs(jobs: Sequence[Mapping[str, Any]], run_id: int, skip: str = "") -> tuple[JobEnd, ...]:
    """The jobs of a run that have ended: the ones the run lists, or the check runs of GitHub Actions (no steps)."""
    found: list[JobEnd] = []
    for job in jobs:
        name, job_id = str(job.get("name") or ""), job.get("id")
        if job.get("status") != "completed" or name == skip or not isinstance(job_id, int):
            continue
        listed = job.get("steps")
        steps: list[Any] = listed if isinstance(listed, list) else []
        step = next(
            (str(s.get("name") or "") for s in steps if isinstance(s, Mapping) and s.get("conclusion") in FAILED), ""
        )
        attempt = job.get("run_attempt")
        found.append(
            JobEnd(
                job_id,
                name,
                run_id,
                attempt if isinstance(attempt, int) else 1,
                str(job.get("conclusion") or ""),
                str(job.get("started_at") or ""),
                str(job.get("completed_at") or ""),
                step,
            )  # fmt: skip
        )
    return tuple(sorted(found, key=lambda j: j.id))


@dataclass(frozen=True)
class CiState:
    """The jobs of the newest CI run of the commit: ``state`` is none (no run), running, failed or passed."""

    state: str
    run_id: int = 0
    passed: int = 0
    failed: tuple[str, ...] = ()
    running: tuple[str, ...] = ()
    ended: tuple[JobEnd, ...] = ()


@dataclass(frozen=True)
class Plan:
    repo: str
    number: int
    head_sha: str
    open: bool
    draft: bool
    ci: CiState
    e2e: str  # none | pending | running | failed | passed
    e2e_why: str
    gate: str  # pending | failed | passed (never neutral: a required check counts neutral as passed)
    gate_why: str
    decision: str  # the E2E decision's action
    start: tuple[str, ...]  # the suites the E2E run would start
    actions: tuple[str, ...]  # what the service would write or start, in words
    checks: tuple[Check, ...] = ()  # the check runs that should be on the head commit
    cancel: tuple[int, ...] = ()  # E2E runs of older commits of this pull request that still go: a push made them stale
    ended: tuple[JobEnd, ...] = ()  # the jobs of the CI run and of the E2E run that have ended, for the history
    comment: str = ""  # the panel, for the comment of the pull request (the same text as the gate's summary)

    def as_dict(self) -> dict[str, Any]:
        return {
            "repo": self.repo,
            "pr": self.number,
            "sha": self.head_sha[:12],
            "open": self.open,
            "draft": self.draft,
            "ci": {"state": self.ci.state, "run": self.ci.run_id, "passed": self.ci.passed,
                   "failed": list(self.ci.failed), "running": list(self.ci.running)},
            "e2e": self.e2e, "e2e_why": self.e2e_why, "gate": self.gate, "gate_why": self.gate_why,
            "decision": self.decision, "start": list(self.start), "actions": list(self.actions),
        }  # fmt: skip


ACTIONS_APP_ID = "15368"  # GitHub Actions: the app of the check runs that are the jobs of a workflow run
_RUN_OF_JOB = re.compile(r"/actions/runs/(?P<id>[0-9]+)/")
GITHUB_FAILING = frozenset({500, 502, 503, 504})  # GitHub failing to answer, not saying no


def read_run(client: GitHubClient, repo: str, run_id: int) -> Mapping[str, Any] | None:
    """A workflow run by its id, or ``None`` when it is gone (GitHub deletes the runs of a merge queue entry that went
    away, while the check runs of the commit still name them)."""
    answer = client.request("GET", f"/repos/{check_repo(repo)}/actions/runs/{int(run_id)}")
    if answer.status == 404:
        return None
    if not 200 <= answer.status < 300 or not isinstance(answer.data, Mapping):
        raise GitHubError(answer.status, f"GET /repos/{repo}/actions/runs/{int(run_id)}")
    return answer.data


def run_jobs(client: GitHubClient, repo: str, sha: str, run_id: int) -> list[Mapping[str, Any]] | None:
    """The latest jobs of a run, or ``None`` when the run is gone (it can still be listed after it was deleted). When
    GitHub fails to answer for the run's jobs (some runs get a 502 on every try), the same jobs are read as the check
    runs of GitHub Actions on the commit that name the run: they carry the name, status, conclusion and link of each
    job, which is all the state needs (no steps)."""
    repo = check_repo(repo)
    try:
        return list(
            paginate(client, f"/repos/{repo}/actions/runs/{int(run_id)}/jobs", key="jobs", params={"filter": "latest"})
        )
    except GitHubError as exc:
        if exc.status == 404:
            return None
        if exc.status not in GITHUB_FAILING or not sha:
            raise
        failing = exc.status
    checks = paginate(
        client, f"/repos/{repo}/commits/{sha}/check-runs", key="check_runs",
        params={"app_id": ACTIONS_APP_ID, "filter": "latest"},
    )  # fmt: skip
    named = [
        c
        for c in checks
        if (found := _RUN_OF_JOB.search(str(c.get("html_url") or c.get("details_url") or "")))
        and int(found["id"]) == int(run_id)
    ]
    if not named:
        # Neither way shows a job of the run. An empty list would read as a run with nothing failing and nothing
        # running, which is a pass: no evidence is not a pass, so the look fails and is made again.
        raise GitHubError(failing, f"the jobs of run {int(run_id)} cannot be read, and no check of the commit names it")
    return named


CHECKS_WINDOW = 3600  # how far back the check runs of a commit are read for a run the list of runs does not show yet


def _started_before(check: Mapping[str, Any], moment: float) -> bool:
    try:
        return datetime.fromisoformat(str(check.get("started_at")).replace("Z", "+00:00")).timestamp() < moment
    except ValueError:
        return False  # no start time: it is not known to be old


def recent_checks(
    client: GitHubClient, repo: str, sha: str, now: Callable[[], float] = time.time
) -> list[Mapping[str, Any]]:
    """The check runs of GitHub Actions on a commit, newest first (GitHub's order), as far back as ``CHECKS_WINDOW``.

    For the lookups that stand in for a list of runs that is behind: what they look for is minutes old. The tip of the
    default branch collects the checks of every workflow that runs on it, thousands on a busy day, so the list is not
    read to its end, and reaching the page limit is not an error."""
    path = f"/repos/{check_repo(repo)}/commits/{sha}/check-runs"
    since = now() - CHECKS_WINDOW
    found: list[Mapping[str, Any]] = []
    for page in range(1, MAX_PAGES + 1):
        params = {"app_id": ACTIONS_APP_ID, "filter": "latest", "per_page": str(DEFAULT_PER_PAGE), "page": str(page)}
        items = get(client, path, params)["check_runs"]
        found.extend(c for c in items if isinstance(c, Mapping))
        if len(items) < DEFAULT_PER_PAGE or all(_started_before(c, since) for c in items):
            break
    return found


def ci_runs(
    client: GitHubClient, repo: str, sha: str, workflow: str
) -> list[tuple[Mapping[str, Any], list[Mapping[str, Any]]]]:
    """The runs of ``workflow`` for the commit (pull request or merge queue), newest first, each with its latest jobs.

    The list of a workflow's runs can be minutes behind: a merge queue entry's run is not in it while its jobs are
    already running. The jobs are check runs of GitHub Actions on the commit, and those are there at once, so when the
    list has no run they are read instead (each names its run in its link; the run is then read by its id)."""
    path = f"/repos/{check_repo(repo)}/actions/workflows/{quote(workflow, safe='')}/runs"
    listed = [
        r for r in paginate(client, path, key="workflow_runs", params={"head_sha": sha}) if isinstance(r, Mapping)
    ]
    runs = [r for r in listed if r.get("event") in ("pull_request", "merge_group") and isinstance(r.get("id"), int)]
    for run in sorted(runs, key=lambda r: int(r["id"]), reverse=True)[:RUNS_LOOKED_AT]:
        jobs = run_jobs(client, repo, sha, int(run["id"]))
        if jobs is not None:
            if not jobs and run.get("status") == "completed":
                # A finished run has jobs: an empty answer is a read that told nothing, and an empty list reads as
                # nothing failing and nothing running, which is a pass. An unfinished run with none is just starting.
                raise GitHubError(200, f"the jobs of run {int(run['id'])} came back empty for a completed run")
            return [(run, jobs)]
    by_run: dict[int, list[Mapping[str, Any]]] = {}
    for check in recent_checks(client, repo, sha):
        found = _RUN_OF_JOB.search(str(check.get("html_url") or check.get("details_url") or ""))
        if found:
            by_run.setdefault(int(found["id"]), []).append(check)
    out: list[tuple[Mapping[str, Any], list[Mapping[str, Any]]]] = []
    for run_id in sorted(by_run, reverse=True):
        run = read_run(client, repo, run_id)  # None: the run is gone, and so is what it said
        if (
            run is not None
            and str(run.get("path") or "").endswith(f"/{workflow}")
            and run.get("event") in ("pull_request", "merge_group")
        ):
            out.append((run, by_run[run_id]))
    return out[:1]


def ci_state(client: GitHubClient, repo: str, sha: str, workflow: str, sum_job: str = "") -> CiState:
    """The newest run of ``workflow`` for the commit, and its latest jobs. ``sum_job`` is a job that only adds the
    others up: it is not one of them."""
    found = ci_runs(client, repo, sha, workflow)
    if not found:
        return CiState("none")
    run, jobs = found[0]
    passed, failed, running = 0, [], []
    for job in jobs:
        name = str(job.get("name") or "")
        if sum_job and name == sum_job:
            continue
        if job.get("status") != "completed":
            running.append(name)
        elif job.get("conclusion") in FAILED:
            failed.append(name)
        elif job.get("conclusion") == "success":
            passed += 1
    # A failed job fails CI at once, while the others still run: a queue entry is let go without waiting for them.
    state = "failed" if failed else "running" if running else "passed"
    if run.get("status") != "completed" and state == "passed":
        state = "running"  # the run has jobs still to come (a matrix or a later stage not created yet)
    return CiState(
        state, int(run["id"]), passed, tuple(sorted(failed)), tuple(sorted(running)),
        ended_jobs(jobs, int(run["id"]), sum_job),
    )  # fmt: skip


_E2E_STATE = {
    Action.START: ("pending", "would start"),
    Action.WAIT_APPROVAL: ("pending", "waiting for an approval of the head commit"),
    Action.BLOCKED_CHANGES_REQUESTED: ("pending", "changes were requested"),
    Action.BLOCKED_CHEAP_FAILED: ("pending", "waiting for CI to pass"),
    Action.SKIP_DRAFT: ("pending", "a draft"),
    Action.SKIP_CLOSED: ("none", "the pull request is closed"),
    Action.ALREADY_PASSED: ("passed", "every suite the change needs passed"),
    Action.SKIP_NOT_APPLICABLE: ("passed", "not affected by this change"),
    Action.SKIP_FAST_TRACKED: ("passed", "fast-tracked"),
    Action.RUNNING_BY_HAND: ("running", "suites run by hand"),
}


def e2e_state(decision: Decision, inputs: Inputs) -> tuple[str, str]:
    """What the E2E sum should say: a suite line that failed or still runs comes first, then the decision."""
    latest = latest_checks(inputs.check_runs)
    lines = {suite: line_state(latest, check) for suite, check in decision.selected_checks}
    if failed := sorted(s for s, state in lines.items() if state == "failed"):
        return "failed", f"failed: {', '.join(failed)}"
    if running := sorted(s for s, state in lines.items() if state == "active"):
        return "running", f"running: {', '.join(running)}"
    state, why = _E2E_STATE.get(decision.action, ("pending", decision.action.value))
    if decision.action is Action.START:
        why = f"would start: {', '.join(decision.suites)}"
    return state, why


TITLE_MAX = 300


def jira_state(pull: Mapping[str, Any], rule: JiraReference) -> tuple[str, str]:
    """(state, what the line says) of the Jira reference: ``passed``, ``failed`` or ``pending`` (a label that Prow has
    not set yet: it may still come)."""
    if rule.release_prefix:
        base = pull.get("base")
        base_ref = str(base.get("ref") or "") if isinstance(base, Mapping) else ""
        if not base_ref:
            return "pending", "the branch of the pull request cannot be read"  # no verdict is better than a wrong one
        verdict = check_title(base_ref, str(pull.get("title") or ""))
        if not verdict.ok:
            return "failed", verdict.why
        if verdict.reference_in_title:  # Prow does not label a title with a prefix: the title is all there is to read
            return "passed", "Valid branch prefix and reference"
    if rule.mode == "label":
        labels = pull.get("labels")
        names = {str(x.get("name")) for x in labels if isinstance(x, Mapping)} if isinstance(labels, list) else set()
        if rule.label in names:
            return "passed", "Valid reference"
        return "pending", f"waiting for the label {rule.label} (the title starts with OSAC-1234: or NO-ISSUE:)"
    title = str(pull.get("title") or "")[:TITLE_MAX]
    if re.match(rule.title_pattern, title):
        return "passed", "Valid reference"
    return "failed", "No Jira reference: start the title with OSAC-1234: or NO-ISSUE:"


_WORST_FIRST = ("failed", "pending", "passed")


def jira_line(client: GitHubClient, repo: str, sha: str, number: int, rule: JiraReference) -> tuple[str, str]:
    """The Jira line of the commit. A check run belongs to a commit, not to a pull request, and two open pull requests
    can share a head commit (one branch against ``main`` and against ``release-0.5``): each judges its own title and
    base, and whichever wrote last would decide what the other shows. So the line says the worst verdict of the open
    pull requests of the commit, naming them, and both write the same."""
    pull = get(client, f"/repos/{repo}/pulls/{number}")  # the title and the labels are not in the E2E decision's inputs
    verdicts = {number: jira_state(pull if isinstance(pull, Mapping) else {}, rule)}
    # Every page, and only the open pull requests whose head is this commit: the endpoint also names pull requests that
    # merely contain it. (For a commit that is on the default branch GitHub lists the merged pull request that brought
    # it, not the open ones: such a commit is shared by no open pull request that this can see.)
    for other in paginate(client, f"/repos/{repo}/commits/{sha}/pulls"):
        head = other.get("head") if isinstance(other, Mapping) else None
        if (
            isinstance(other, Mapping)
            and other.get("state") == "open"
            and isinstance(other.get("number"), int)
            and isinstance(head, Mapping)
            and head.get("sha") == sha
        ):
            verdicts.setdefault(int(other["number"]), jira_state(other, rule))
    if len(verdicts) == 1:
        return verdicts[number]
    state = min((v[0] for v in verdicts.values()), key=_WORST_FIRST.index)
    why = "; ".join(f"#{n}: {text}" for n, (st, text) in sorted(verdicts.items()) if st == state)
    return state, f"pull requests of this commit: {why}"


def gate(ci: CiState, e2e: str, draft: bool, jira: str | None = None, jira_why: str = "") -> tuple[str, str]:
    """The one required check: failed as soon as anything failed, passed only when everything passed. ``jira`` is the
    state of the Jira reference line when the policy has one (None: the policy has none), ``jira_why`` what it says."""
    if ci.state == "failed":
        return "failed", f"CI failed: {', '.join(ci.failed)}"
    if e2e == "failed":
        return "failed", "E2E failed"
    if jira == "failed":
        return "failed", jira_why or "no Jira reference in the title"
    if draft:
        return "pending", "a draft"
    parts = [("CI", ci.state), ("E2E", e2e)] + ([("Jira reference", jira)] if jira is not None else [])
    if all(state == "passed" for _, state in parts):
        return "passed", f"{' and '.join(name for name, _ in parts)} passed"
    waiting = [name for name, state in parts if state != "passed"]
    return "pending", f"waiting for {' and '.join(waiting)}"


@dataclass(frozen=True)
class E2eRun:
    """The E2E run the service started for a commit, and the state of each of its jobs (by job name)."""

    id: int
    status: str
    conclusion: str
    url: str
    jobs: Mapping[str, tuple[str, str, str]]  # name -> (status, conclusion, link of the job)
    ended: tuple[JobEnd, ...] = ()


def e2e_run(
    client: GitHubClient, repo: str, number: int, sha: str, workflow: str, required: Sequence[str] = ()
) -> E2eRun | None:
    """The newest run of the E2E workflow named for this pull request and commit. A run of ``workflow_dispatch`` is on
    the default branch, so it is found by its name, which the service chose when it started it."""
    title = E2E_TITLE.format(number=number, sha=sha)
    return find_run(client, repo, workflow, lambda name: name == title, required)


RUNS_LOOKED_AT = 5  # how many runs of one name are read to find one that covers the required suites


def covers(run: E2eRun, required: Sequence[str]) -> bool:
    """The run has a job that ran (not skipped) for every required suite."""
    return all(name in run.jobs and run.jobs[name][1] != "skipped" for name in required)


COMMITS_LOOKED_AT = 3  # how many of the newest commits of the default branch are searched for a run just dispatched
_TIP = re.compile(r"[0-9a-f]{40}")


def _run_from_checks(
    client: GitHubClient, repo: str, workflow: str, named: Callable[[str], bool], required: Sequence[str] = ()
) -> E2eRun | None:
    """A run the list of runs does not show yet (it can be minutes behind, also for a run just dispatched). A run of
    ``workflow_dispatch`` is on the default branch, so its jobs are check runs of GitHub Actions on the commit that was
    the head of that branch when it was dispatched, which are there at once: each names its run, and the run is read by
    its id. A merge can have moved the head since, so the newest few commits are searched, the newest first. As in
    ``find_run``, the newest run that covers the ``required`` suites wins over a newer one that does not."""
    repo = check_repo(repo)
    branch = str(get(client, f"/repos/{repo}").get("default_branch") or "main")
    tips = get(client, f"/repos/{repo}/commits", {"sha": branch, "per_page": str(COMMITS_LOOKED_AT)})
    shas = [str(c.get("sha") or "") for c in tips if isinstance(c, Mapping)] if isinstance(tips, list) else []
    first: E2eRun | None = None
    for sha in [s for s in shas if _TIP.fullmatch(s)]:
        for found in _dispatched_on(client, repo, sha, workflow, named):  # one at a time: a covering run ends it
            if not required or covers(found, required):
                return found
            first = first or found
    return first


def _dispatched_on(
    client: GitHubClient, repo: str, sha: str, workflow: str, named: Callable[[str], bool]
) -> Iterator[E2eRun]:
    """The runs of ``workflow`` named by ``named`` whose jobs are check runs on ``sha``, newest first, each read only
    when the caller asks for the next: the first that covers what is required is enough, and an older run that cannot
    be read then does not matter."""
    by_run: dict[int, list[Mapping[str, Any]]] = {}
    for check in recent_checks(client, repo, sha):
        found = _RUN_OF_JOB.search(str(check.get("html_url") or check.get("details_url") or ""))
        if found:
            by_run.setdefault(int(found["id"]), []).append(check)
    for run_id in sorted(by_run, reverse=True)[: RUNS_LOOKED_AT * 2]:
        run = read_run(client, repo, run_id)
        if run is None or not named(str(run.get("display_title") or "")):
            continue
        if run.get("event") != "workflow_dispatch" or not str(run.get("path") or "").endswith(f"/{workflow}"):
            continue
        jobs = {
            str(c.get("name") or ""): (
                str(c.get("status") or ""),
                str(c.get("conclusion") or ""),
                str(c.get("html_url") or ""),
            )
            for c in by_run[run_id]
        }
        yield E2eRun(run_id, str(run.get("status") or ""), str(run.get("conclusion") or ""),
                     str(run.get("html_url") or ""), jobs, ended_jobs(by_run[run_id], run_id))  # fmt: skip


def find_run(
    client: GitHubClient, repo: str, workflow: str, named: Callable[[str], bool], required: Sequence[str] = ()
) -> E2eRun | None:
    """The run of ``workflow`` whose name ``named`` accepts, with its jobs: the newest one that covers the ``required``
    suites, or the newest one when none does. A later dispatch with the same name and fewer suites (by hand, or a
    mistake) must not replace the run that has them all."""
    path = f"/repos/{check_repo(repo)}/actions/workflows/{quote(workflow, safe='')}/runs"
    answer = client.request("GET", path, params={"event": "workflow_dispatch", "per_page": "100"})
    if answer.status == 404:
        return None  # the repository has no E2E workflow (yet): no run
    if answer.status != 200 or not isinstance(answer.data, Mapping):
        raise GitHubError(answer.status, f"GET {path}")
    page = answer.data
    runs = [
        r
        for r in page.get("workflow_runs") or []
        if isinstance(r, Mapping) and named(str(r.get("display_title") or ""))
    ]
    if not runs:
        return _run_from_checks(client, repo, workflow, named, required)
    newest_first = sorted(runs, key=lambda r: int(r["id"]), reverse=True)[:RUNS_LOOKED_AT]
    first: E2eRun | None = None
    for run in newest_first:
        listed = run_jobs(client, repo, str(run.get("head_sha") or ""), int(run["id"]))
        if listed is None:
            continue  # deleted since it was listed
        jobs = {
            str(j.get("name") or ""): (
                str(j.get("status") or ""),
                str(j.get("conclusion") or ""),
                str(j.get("html_url") or ""),
            )
            for j in listed
        }
        found = E2eRun(int(run["id"]), str(run.get("status") or ""), str(run.get("conclusion") or ""),
                       str(run.get("html_url") or ""), jobs, ended_jobs(listed, int(run["id"])))  # fmt: skip
        if not required or covers(found, required):
            return found
        first = first or found
    return first


def run_state(run: E2eRun, required: Sequence[str] = ()) -> tuple[str, str]:
    """The E2E sum of a run: the verify job first (a run that refused the commit ran nothing), then the suites. With
    ``required`` (the suites the change needs, by its path filters) the run passes only when every one of them ran and
    passed: a run started with fewer suites cannot make the gate green."""
    verify = run.jobs.get(VERIFY_JOB)
    if verify and verify[0] == "completed" and verify[1] != "success":
        return "failed", "the E2E run refused the commit (no approval of it, or it is not the head)"
    suites = {name: job for name, job in run.jobs.items() if name != VERIFY_JOB and job[1] != "skipped"}
    if failed := sorted(
        n for n, (status, conclusion, _) in suites.items() if status == "completed" and conclusion in FAILED
    ):
        return "failed", f"failed: {', '.join(failed)}"
    if running := sorted(n for n, (status, _, _) in suites.items() if status != "completed"):
        return "running", f"running: {', '.join(running)}"
    if unsuccessful := sorted(n for n, (_, conclusion, _) in suites.items() if conclusion != "success"):
        # Completed and not a failure of GitHub's list (neutral, for one): the line shows it as failed, and only a
        # suite that succeeded can pass the sum.
        return "failed", f"did not succeed: {', '.join(unsuccessful)}"
    missing = sorted(name for name in required if name not in suites)
    if run.status != "completed":
        return "running", "starting" if not missing else f"waiting for {', '.join(missing)}"
    if not suites:
        return "failed", f"the E2E run ended ({run.conclusion or 'unknown'}) without running a suite"
    if missing:
        return "failed", f"the E2E run did not run: {', '.join(missing)}"
    return "passed", f"passed: {', '.join(sorted(suites))}"


def check_of(name: str, state: str, why: str, url: str = "", external_id: str = "", summary: str = "") -> Check:
    if state == "passed":
        return Check(name, "completed", "success", why, summary, url, external_id)
    if state == "failed":
        return Check(name, "completed", "failure", why, summary, url, external_id)
    return Check(name, "in_progress", "", why, summary, url, external_id)


def _line(check: str, job: tuple[str, str, str]) -> Check:
    status, conclusion, url = job
    if status != "completed":
        return Check(
            check,
            "in_progress" if status == "in_progress" else "queued",
            "",
            status.replace("_", " ").capitalize(),
            url=url,
        )
    return Check(
        check, "completed", "success" if conclusion == "success" else "failure", conclusion.capitalize(), url=url
    )


def actions_of(checks: Sequence[Check], start: Sequence[str]) -> tuple[str, ...]:
    said = [f"{c.name}: {c.conclusion or c.status} ({c.title})" for c in checks]
    if start:
        said.append(f"start the E2E run: {', '.join(start)}")
    return tuple(said)


def closed_plan(repo: str, number: int, head_sha: str, draft: bool, action: str) -> Plan:
    closed = "the pull request is closed"
    return Plan(
        repo, number, head_sha, False, draft, CiState("none"), "none", closed, "pending", closed, action, (), (),
    )  # fmt: skip


def closed_without_branch(client: GitHubClient, repo: str, number: int) -> Plan | None:
    """The plan of a closed pull request whose base branch could not be read, or ``None`` when it is open."""
    pull = get(client, f"/repos/{repo}/pulls/{number}")
    if pull.get("state") == "open":
        return None
    head = pull.get("head")
    sha = str(head.get("sha", "")) if isinstance(head, Mapping) else ""
    return closed_plan(repo, number, sha, bool(pull.get("draft")), Action.SKIP_CLOSED.value)


def reconcile(
    client: GitHubClient,
    repo: str,
    number: int,
    policy: Policy,
    settings: Repo,
    *,
    app_id: str = "",
    now: Callable[[], float] = time.time,
    fetch: Callable[..., Inputs] = fetch_inputs,
    decide_fn: Callable[[Inputs], Decision] = decide,
) -> Plan:
    repo = check_repo(repo)
    try:
        inputs = fetch(client, policy, repo, number, org_client=client)
    except GitHubError as error:
        # Reading the pull request needs its base branch, and a closed pull request can outlive that branch (a release
        # branch taken down): there is nothing to judge then, so it is not an error. An open one still is.
        gone = closed_without_branch(client, repo, number) if error.status == 404 else None
        if gone is None:
            raise
        return gone
    # The checks the service writes itself are not requirements to wait for: the E2E would wait for the gate, which
    # waits for the E2E (and a failed gate would block a re-run for good).
    inputs = replace(inputs, cheap=tuple(r for r in inputs.cheap if r.context not in (GATE, E2E_SUM)))
    decision = decide_fn(inputs)
    if inputs.state != "open":
        return closed_plan(repo, number, inputs.head_sha, inputs.draft, decision.action.value)
    sha = inputs.head_sha
    ci = ci_state(client, repo, sha, settings.ci_workflow, settings.ci_sum_job)
    own: Mapping[str, Existing] = own_checks(client, repo, sha, app_id) if app_id else {}
    lines = {s.name: s.check for s in suites_of(policy)}
    required = tuple(name for name, _ in decision.selected_checks) or decision.suites
    run = e2e_run(client, repo, number, sha, settings.e2e_workflow, required)
    start: tuple[str, ...] = ()
    marker = ""
    line_checks: list[Check] = []
    if run is not None:
        e2e, e2e_why = run_state(run, required)
        line_checks = [
            _line(lines[name], job) for name, job in sorted(run.jobs.items()) if name in lines and job[1] != "skipped"
        ]
    else:
        e2e, e2e_why = e2e_state(decision, inputs)
        started = own.get(E2E_SUM)
        started_at = (
            started.external_id.removeprefix(STARTED) if started and started.external_id.startswith(STARTED) else ""
        )
        if started_at.isdigit() and now() - int(started_at) < START_WINDOW:
            e2e, e2e_why, marker = "running", "starting the E2E run", started.external_id if started else ""
        elif (recent := _recent_dispatch(repo, number, sha, now())) is not None:
            # GitHub accepted a dispatch a moment ago in this process, and its marker was not written (or is not
            # readable yet): the run is on its way, and starting another would double it. The marker is written again.
            e2e, e2e_why, marker = "running", "starting the E2E run", f"{STARTED}{int(recent)}"
        elif decision.starts:
            start = decision.suites
            marker = f"{STARTED}{int(now())}"
            e2e, e2e_why = "running", f"starting: {', '.join(start)}"
            line_checks = [Check(lines[s], "queued", "", "Waiting for a runner") for s in start if s in lines]
    jira_checks: tuple[Check, ...] = ()
    jira: str | None = None
    jira_why = ""
    if policy.jira_reference is not None:
        jira, jira_why = jira_line(client, repo, sha, number, policy.jira_reference)
        jira_checks = (check_of(policy.jira_reference.check, jira, jira_why),)
    gate_state, gate_why = gate(ci, e2e, inputs.draft, jira, jira_why)
    rows = [(policy.jira_reference.check, jira, jira_why)] if policy.jira_reference is not None and jira else []
    rows += [("CI", ci.state, ci_detail(ci.passed, ci.failed, ci.running)), ("E2E", e2e, e2e_why)]
    rows += [("  " + c.name.rsplit(" / ", 1)[-1], c.conclusion or c.status, c.title) for c in line_checks]
    panel = render(gate_state, gate_why, rows, sha, "pull request", number, run.url if run else "")
    checks = (check_of(E2E_SUM, e2e, e2e_why, run.url if run else "", marker),
              check_of(GATE, gate_state, gate_why, summary=panel), *jira_checks, *line_checks)  # fmt: skip
    stale = stale_runs(client, repo, number, sha, settings.e2e_workflow)
    return Plan(repo, number, sha, True, inputs.draft, ci, e2e, e2e_why, gate_state, gate_why, decision.action.value,
                start, actions_of(checks, start), checks, stale, ci.ended + (run.ended if run else ()),
                panel)  # fmt: skip


STALE_RUN = re.compile(r"Autopilot E2E · #(?P<number>[0-9]+) · (?P<sha>[0-9a-f]{40})")


def stale_runs(client: GitHubClient, repo: str, number: int, sha: str, workflow: str) -> tuple[int, ...]:
    """The runs of the E2E workflow for an older commit of this pull request that have not ended: after a push they
    test a commit that is no longer the head, and hold runners for nothing. Read from the list of runs, which can be
    behind: one it does not show yet is found by a later look."""
    path = f"/repos/{check_repo(repo)}/actions/workflows/{quote(workflow, safe='')}/runs"
    answer = client.request("GET", path, params={"event": "workflow_dispatch", "per_page": "100"})
    if answer.status != 200 or not isinstance(answer.data, Mapping):
        return ()  # no workflow, or a list that cannot be read now: nothing is stopped on a guess
    found: list[int] = []
    for run in answer.data.get("workflow_runs") or []:
        title = STALE_RUN.fullmatch(str(run.get("display_title") or "")) if isinstance(run, Mapping) else None
        if title and int(title["number"]) == number and title["sha"] != sha and run.get("status") != "completed":
            found.append(int(run["id"]))
    return tuple(sorted(found))


DISPATCH_WRITE_ATTEMPTS = 3  # tries of the check that records a run that was started: the run cannot be taken back
DISPATCH_WRITE_PAUSE = 1.0  # seconds between them
_DISPATCHED: OrderedDict[tuple[str, int, str], float] = OrderedDict()  # (repo, pull request, commit) -> when started
_DISPATCHED_KEPT = 512
_DISPATCHED_LOCK = threading.Lock()


def _note_dispatch(repo: str, number: int, sha: str, at: float) -> None:
    """Remember in this process that GitHub accepted the dispatch of an E2E run, whatever happens to the checks that
    say so: the list of runs is minutes behind and a check that failed to be written leaves no marker, so without
    this the next look would start the run again."""
    with _DISPATCHED_LOCK:
        _DISPATCHED[(repo, number, sha)] = at
        while len(_DISPATCHED) > _DISPATCHED_KEPT:
            _DISPATCHED.popitem(last=False)


def _recent_dispatch(repo: str, number: int, sha: str, moment: float) -> float | None:
    with _DISPATCHED_LOCK:
        at = _DISPATCHED.get((repo, number, sha))
    return at if at is not None and moment - at < START_WINDOW else None


def apply(client: GitHubClient, plan: Plan, settings: Repo, app_id: str, branch: str) -> tuple[str, ...]:
    """Write the plan: start the E2E run first (a check that says it started is written only once it did), then put
    every check run in its state. Returns what was done, for the log."""
    done: list[str] = []
    accepted = 0.0
    if not plan.open:
        return ()
    if plan.start:
        inputs = {"number": str(plan.number), "sha": plan.head_sha, "suites": json.dumps(list(plan.start))}
        dispatch(client, plan.repo, settings.e2e_workflow, branch, inputs)
        accepted = time.time()  # the window of "it is on its way" starts now, not when the plan was made
        _note_dispatch(plan.repo, plan.number, plan.head_sha, accepted)
        done.append(f"started the E2E run: {', '.join(plan.start)}")
    own = own_checks(client, plan.repo, plan.head_sha, app_id)
    for check in plan.checks:
        if plan.start and check.name == E2E_SUM and check.external_id.startswith(STARTED):
            check = replace(check, external_id=f"{STARTED}{int(accepted)}")  # the marker says when GitHub accepted it
        attempts = DISPATCH_WRITE_ATTEMPTS if plan.start and check.name == E2E_SUM else 1
        how = ""
        for attempt in range(1, attempts + 1):
            try:
                how = put_check(client, plan.repo, plan.head_sha, check, own.get(check.name))
                break
            except GitHubError:
                if attempt == attempts:
                    raise
                time.sleep(DISPATCH_WRITE_PAUSE)
        if how != "kept":
            done.append(f"{how} {check.name}: {check.conclusion or check.status} ({check.title})")
    for run_id in plan.cancel:
        answer = client.request("POST", f"/repos/{check_repo(plan.repo)}/actions/runs/{run_id}/cancel")
        done.append(
            f"cancelled the run {run_id} of an older commit"
            if answer.status in (202, 409)
            else f"could not cancel run {run_id}"
        )
    return tuple(done)


def _read_file(client: GitHubClient, repo: str, path: str, ref: str) -> str:
    data = get(client, f"/repos/{repo}/contents/{quote(path)}", {"ref": ref})
    if not isinstance(data, Mapping) or data.get("encoding") != "base64":
        raise GitHubError(0, f"{path} is not a file of {repo}")
    return base64.b64decode(str(data.get("content") or "")).decode("utf-8")


def read_policy(client: GitHubClient, repo: str, path: str) -> Policy:
    """The repository's policy from its default branch, with the path filters file it points at (relative to the
    policy). They are written to a private temporary directory only to reuse ``load_policy`` as it is."""
    repo = check_repo(repo)
    branch = str(get(client, f"/repos/{repo}").get("default_branch") or "main")
    # The policy and its filters file are two reads: both from the commit the branch is at now, so that a merge between
    # them cannot give a policy of one revision with the filters of another.
    tip = get(client, f"/repos/{repo}/branches/{quote(branch, safe='/')}")
    commit = tip.get("commit") if isinstance(tip, Mapping) else None
    ref = str(commit.get("sha") or "") if isinstance(commit, Mapping) else ""
    if not _TIP.fullmatch(ref):
        raise GitHubError(0, f"the tip of {branch} of {repo} cannot be read")
    text = _read_file(client, repo, path, ref)
    raw = yamlio.load(text)
    filters = raw.get("path_filters") if isinstance(raw, dict) else None
    with tempfile.TemporaryDirectory(prefix="osac-ci-policy-") as tmp:
        here = Path(tmp) / "policy"
        here.mkdir()
        (here / "policy.yml").write_text(text, encoding="utf-8")
        if isinstance(filters, dict) and isinstance(filters.get("file"), str):
            relative = PurePosixPath(filters["file"])
            if relative.is_absolute() or ".." in relative.parts:
                raise GitHubError(0, f"the policy of {repo} points outside its directory")
            source = str(PurePosixPath(path).parent / relative)
            target = here / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(_read_file(client, repo, source, ref), encoding="utf-8")
        return load_policy(here / "policy.yml")


class Policies:
    """The policy of each repository, read again at most every ``POLICY_TTL`` seconds."""

    def __init__(self, now: Callable[[], float] = time.monotonic, read: Callable[..., Policy] = read_policy) -> None:
        self._now, self._read = now, read
        self._kept: dict[str, tuple[Policy, float]] = {}
        self._lock = threading.Lock()

    def get(self, client: GitHubClient, repo: str, path: str) -> Policy:
        with self._lock:
            kept = self._kept.get(repo)
            if kept and self._now() - kept[1] < POLICY_TTL:
                return kept[0]
        policy = self._read(client, repo, path)
        with self._lock:
            self._kept[repo] = (policy, self._now())
        return policy
