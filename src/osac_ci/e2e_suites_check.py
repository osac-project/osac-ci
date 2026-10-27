"""One line per E2E suite on the pull request, next to the single ``E2E`` line.

The suites run in a workflow of the default branch, so their jobs are not on the pull request. Each suite that runs
gets a line on the pull request's head commit that follows its job: waiting for a runner, running, then the result,
with a link straight to the job's logs. The required line stays ``E2E`` (see ``e2e_check``); these are for the person
looking at the pull request, who sees which suite is running or failed and gets to the log in one click.

Which suites exist, and what their lines are called, is the repository's policy and not this program's: the decision
(``e2e_start``) carries, for each suite it picks, the ``check`` name of its job in the policy, and ``track`` and
``settle`` take that mapping (suite id -> line name). A new suite is a policy entry and a workflow; nothing changes
here. The job of a suite in the workflow run is found by its id: the calling job is named after the suite
(``vmaas``), so the job that does the work is listed as ``vmaas / ... / e2e``.

``track`` writes the lines when the suites are about to start and keeps them current until every job has a runner.
``settle`` completes them with the result of each suite's job, read from the jobs of the run; the workflow must run
it after ``track`` has ended (a job that needs the tracking job), or a late tracking write could reopen a finished
suite. A line that belongs to a newer run is never overwritten. A suite that does not run has no line.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from osac_ci.e2e_check import (
    check_sha,
    newest_status,
    post_status,
    run_of_url,
    tier_of,
    tiered,
    validate_lines,
)
from osac_ci.github.api import GitHubClient, GitHubError, TransportError, check_repo, get, paginate


@dataclass(frozen=True)
class Job:
    url: str
    status: str  # queued | in_progress | completed
    conclusion: str = ""  # "" until completed


def parse_runs(text: str) -> dict[str, tuple[int, str]]:
    """The suites that run as a run of their own, as the command line gives them: a JSON object, suite id ->
    {run, check} (what ``e2e-dispatch`` wrote). Each part is checked: it ends up in an API path and in a line name."""
    try:
        raw = json.loads(text)
    except ValueError as exc:
        raise ValueError(f"the runs must be a JSON object: {exc}") from exc
    if not isinstance(raw, dict):
        raise ValueError("the runs must be an object of suite id to {run, check}")
    out: dict[str, tuple[int, str]] = {}
    for suite, item in raw.items():
        run = item.get("run") if isinstance(item, dict) else None
        if not isinstance(run, int) or isinstance(run, bool) or run < 1:
            raise ValueError(f"invalid run for {suite!r}: {item!r}")
        out[suite] = (run, validate_lines({suite: str(item.get("check", ""))})[suite])
    return out


def parse_lines(text: str) -> dict[str, str]:
    """The suite -> line mapping, as the command line gives it: a JSON object."""
    try:
        raw = json.loads(text)
    except ValueError as exc:
        raise ValueError(f"the suite checks must be a JSON object: {exc}") from exc
    return validate_lines(raw)


def deepest_jobs(jobs: Iterable[Mapping[str, Any]], suites: list[str]) -> dict[str, Job]:
    """The job that does the work of each suite, from the jobs of a run: of the jobs whose name is the suite's id or
    starts with ``<id> / `` (the calling job and what it calls, one level per ``/``), the deepest one that did not get
    skipped. A calling workflow can hold jobs for other suites that are skipped for this one; those do not count."""
    best: dict[str, tuple[int, Job]] = {}
    for job in jobs:
        name = str(job.get("name", ""))
        if job.get("conclusion") == "skipped":
            continue
        for suite in suites:
            if name == suite or name.startswith(f"{suite} / "):
                depth = name.count(" / ")
                if suite not in best or depth > best[suite][0]:
                    best[suite] = (
                        depth,
                        Job(
                            str(job.get("html_url", "")),
                            str(job.get("status", "")),
                            str(job.get("conclusion") or ""),
                        ),
                    )
    return {suite: job for suite, (_, job) in best.items()}


def leaf_jobs(jobs: Iterable[Mapping[str, Any]], suites: list[str]) -> dict[str, list[Job]]:
    """Every job at the greatest depth that did not get skipped, for each suite (``deepest_jobs`` keeps one of them).
    A suite whose called workflow has two jobs at the same level has not passed until both have."""
    best: dict[str, tuple[int, list[Job]]] = {}
    for job in jobs:
        name = str(job.get("name", ""))
        if job.get("conclusion") == "skipped":
            continue
        for suite in suites:
            if name == suite or name.startswith(f"{suite} / "):
                depth = name.count(" / ")
                this = Job(str(job.get("html_url", "")), str(job.get("status", "")), str(job.get("conclusion") or ""))
                if suite not in best or depth > best[suite][0]:
                    best[suite] = (depth, [this])
                elif depth == best[suite][0]:
                    best[suite][1].append(this)
    return {suite: found for suite, (_, found) in best.items()}


def find_jobs(client: GitHubClient, repo: str, run_id: int, suites: list[str]) -> dict[str, Job]:
    """``deepest_jobs`` for the jobs of a workflow run, read from GitHub."""
    jobs = paginate(
        client, f"/repos/{check_repo(repo)}/actions/runs/{int(run_id)}/jobs", key="jobs", params={"filter": "latest"}
    )
    return deepest_jobs(jobs, suites)


def _state(job: Job | None, *, final: bool = False) -> tuple[str, str]:
    """The line for a job: waiting or running. With ``final`` a job that has ended gets its result."""
    if job is None or job.status == "queued":
        return "Waiting for a runner", "waiting"
    if final and job.status == "completed":
        result = _result(job)
        return RESULT_TITLES[result], RESULT_STATES[result]
    return "Running", "pending"


TRANSIENT = frozenset({500, 502, 503, 504})  # statuses of GitHub failing (a failure in transit is a TransportError)
TOLERATED_FAILURES = 5  # polls in a row that may fail this way (about two and a half minutes) before the follower stops
RESULT_TITLES = {"success": "Passed", "failure": "Failed", "cancelled": "Cancelled"}
RESULT_STATES = {"success": "success", "failure": "failure", "cancelled": "error"}


def _result(job: Job | None) -> str:
    """How a suite ended, from its job: success, failure or cancelled (also with no job, or when the run stopped)."""
    if job is None or job.status != "completed":
        return "cancelled"
    return {"success": "success", "cancelled": "cancelled"}.get(job.conclusion, "failure")


def run_state(client: GitHubClient, repo: str, run_id: int, prefer: str = "") -> tuple[str, str, str, bool]:
    """Where a suite that is a run of its own stands: (what its line says, the state of the line, where the line links,
    whether the run is over). Waiting for a runner until a job of it runs, running until it ends, then its result by how
    the run ended (a cancel and a crash count: the run is over and the suite did not pass)."""
    repo = check_repo(repo)
    run = get(client, f"/repos/{repo}/actions/runs/{int(run_id)}")
    run_url = f"https://github.com/{repo}/actions/runs/{int(run_id)}"
    jobs = [
        j
        for j in paginate(
            client, f"/repos/{repo}/actions/runs/{int(run_id)}/jobs", key="jobs", params={"filter": "latest"}
        )
        if isinstance(j, Mapping)
    ]
    # the deepest job that ran, the one a person wants the logs of; the run when none is there yet
    ran = [j for j in jobs if j.get("conclusion") != "skipped"]
    best = max(ran, key=lambda j: (str(j.get("name", "")).count(" / "), str(j.get("started_at") or "")), default=None)
    # a run whose own job is named (a cheap job: ``prefer``) links to that job, not to the deeper job that verified it
    best = next((j for j in ran if prefer and j.get("name") == prefer), best)
    url = str(best.get("html_url") or run_url) if best else run_url
    if run.get("status") == "completed":
        result = {"success": "success", "cancelled": "cancelled"}.get(str(run.get("conclusion")), "failure")
        return RESULT_TITLES[result], RESULT_STATES[result], url, True
    if any(j.get("status") == "in_progress" for j in jobs):
        return "Running", "pending", url, False
    return "Waiting for a runner", "waiting", url, False


def track(
    client: GitHubClient,
    repo: str,
    sha: str,
    run_id: int,
    run_url: str,
    lines: Mapping[str, str],
    *,
    timeout: float = 7200,
    interval: float = 30,
    kind: str = "statuses",
    follow: bool = False,
    runs: Mapping[str, tuple[int, str]] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> list[str]:
    """Write a line for each suite and update it until every suite's job is running (or the time is up). Returns the
    suites it wrote a line for. With ``follow`` it goes on until every job has ended, and each suite's line gets its
    result as soon as that suite's job ends, so a suite that passed shows as passed while the others still run.

    ``runs`` (suite -> (run id, line name)) are the suites that run as a run of their own: their lines follow that run
    instead of a job of this one, in the same loop, and end as the jobs do: running, or over with ``follow``.

    A read of a poll that fails in transit (no answer, or a gateway error) is tried again on the next tick, up to
    ``TOLERATED_FAILURES`` in a row, so a dropped connection does not end the follower of a run that lasts an hour."""
    sha = check_sha(sha)
    own = {suite: (rid, validate_lines({suite: line})[suite]) for suite, (rid, line) in (runs or {}).items()}
    lines = validate_lines(lines)
    suites = list(lines)
    shown: dict[str, tuple[str, str]] = {}
    newer: set[str] = set()  # suites whose line a newer run has taken over: this run leaves them alone
    deadline = clock() + timeout
    writing = (
        False  # a failed write is not tried again by the loop: it may have gone through, and would be written twice
    )

    def write(line: str, state: str, says: str, url: str) -> None:
        nonlocal writing
        writing = True
        post_status(client, repo, sha, line, state, says, url, kind)
        writing = False

    def poll() -> bool:
        jobs = find_jobs(client, repo, run_id, suites)
        for suite in suites:
            job = jobs.get(suite)
            description, state = _state(job, final=follow)
            url = job.url if job else run_url
            if suite in newer or shown.get(suite) == (description, url):
                continue
            current = newest_status(client, repo, sha, lines[suite], kind)
            owner = run_of_url(str(current.get("target_url") or "")) if current is not None else None
            if owner is not None and owner != run_id:
                newer.add(suite)
                continue
            says = tiered(description, tier_of(str(current.get("description") or "")) if current else "")
            write(lines[suite], state, says, url)
            shown[suite] = (description, url)
        over = True
        for suite, (rid, line) in own.items():
            description, state, url, done = run_state(client, repo, rid)
            over = over and (done if follow else state != "waiting")  # like the jobs of this run: running, or over
            if suite in newer or shown.get(suite) == (description, url):
                continue
            current = newest_status(client, repo, sha, line, kind)
            owner = run_of_url(str(current.get("target_url") or "")) if current is not None else None
            if owner is not None and owner != rid:
                newer.add(suite)  # a newer run of the suite has the line (it was run again): this run leaves it alone
                continue
            says = tiered(description, tier_of(str(current.get("description") or "")) if current else "")
            write(line, state, says, url)
            shown[suite] = (description, url)
        if follow:
            finished = all(s in jobs and jobs[s].status == "completed" for s in suites)
        else:
            finished = all(s in jobs and jobs[s].status != "queued" for s in suites)
        return finished and over

    failures = 0
    while True:
        try:
            ended = poll()
        except GitHubError as exc:
            # One read that fails in transit is no reason to stop following a run that lasts an hour (the client has
            # already tried it again); a refusal (a status below 500) is an answer, and the same on every try. A write
            # that failed is not repeated by going round again, and a failure at the deadline gives way to its return.
            failures += 1
            transient = isinstance(exc, TransportError) or exc.status in TRANSIENT  # not too many pages: it stays so
            if writing or not transient or failures > TOLERATED_FAILURES:
                raise
        else:
            failures = 0
            if ended:
                return list(shown)
        if clock() >= deadline:
            return list(shown)
        sleep(interval)


def settle(
    client: GitHubClient,
    repo: str,
    sha: str,
    run_id: int,
    run_url: str,
    lines: Mapping[str, str],
    kind: str = "statuses",
) -> list[str]:
    """Complete each suite's line with the result of its job. A line that belongs to a newer run is left alone (the
    newest line of a name is what the page shows). Returns the suites it wrote."""
    sha = check_sha(sha)
    lines = validate_lines(lines)
    jobs = find_jobs(client, repo, run_id, list(lines))
    written: list[str] = []
    for suite, name in lines.items():
        newest = newest_status(client, repo, sha, name, kind)
        owner = run_of_url(str(newest.get("target_url") or "")) if newest is not None else None
        if owner is not None and owner != run_id:
            continue
        job = jobs.get(suite)
        result = _result(job)
        says = tiered(RESULT_TITLES[result], tier_of(str(newest.get("description") or "")) if newest else "")
        post_status(client, repo, sha, name, RESULT_STATES[result], says, job.url if job else run_url, kind)
        written.append(suite)
    return written


# where the suites of a merge queue run are ------------------------------------------------------------------------

PASSED_CONCLUSIONS = frozenset({"success", "neutral", "skipped", "cancelled"})  # none of these is a failed suite


def suite_progress(client: GitHubClient, repo: str, run_id: int, suites: list[str]) -> dict[str, str]:
    """Where each suite is in the run: ``waiting`` (no job of it yet), ``skipped`` (every job of it was skipped, so it
    is not run), ``running`` (a job has not ended), ``passed``, ``cancelled`` or ``failed`` (the deepest job that ran
    ended in any other way: failure, timed out, startup failure, action required). One read of the run's jobs."""
    jobs = list(
        paginate(
            client,
            f"/repos/{check_repo(repo)}/actions/runs/{int(run_id)}/jobs",
            key="jobs",
            params={"filter": "latest"},
        )
    )
    names = [(str(j.get("name", "")), j) for j in jobs]
    found = leaf_jobs(jobs, suites)
    out: dict[str, str] = {}
    for suite in suites:
        mine = [j for n, j in names if n == suite or n.startswith(f"{suite} / ")]
        if not mine:
            out[suite] = "waiting"
        elif suite not in found:  # ``find_jobs`` leaves out the skipped jobs, so these are all skipped
            out[suite] = "skipped"
        elif any(job.status == "completed" and job.conclusion not in PASSED_CONCLUSIONS for job in found[suite]):
            out[suite] = "failed"  # one failed leaf is enough, whatever the others are doing
        elif any(job.status != "completed" for job in found[suite]):
            out[suite] = "running"
        elif any(job.conclusion == "cancelled" for job in found[suite]):
            out[suite] = "cancelled"
        else:
            out[suite] = "passed"
    return out
