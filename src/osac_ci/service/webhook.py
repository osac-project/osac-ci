"""A webhook delivery: whether it really comes from GitHub, and which pull requests it is about.

Nothing in a payload is trusted beyond that: an event only says "look at this pull request again", and ``reconcile``
reads everything it decides on from GitHub. So a forged or replayed delivery that passed the signature could at most
make the service look at a pull request one more time.
"""

from __future__ import annotations

import hashlib
import hmac
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

SIGNATURE_PREFIX = "sha256="
# A run the service starts is named so that its pull request can be found again: a run of `workflow_dispatch` is on the
# default branch, so GitHub links it to no pull request.
RUN_TITLE = re.compile(r"Autopilot [A-Za-z0-9 ]+ · #(?P<number>[0-9]+) · (?P<sha>[0-9a-f]{40})")
# The E2E run of a merge queue entry: named for the entry's commit (its pull request number is only for people).
QUEUE_RUN = re.compile(r"Autopilot E2E queue · #(?P<number>[0-9]+) · (?P<sha>[0-9a-f]{40})")
SHA = re.compile(r"[0-9a-f]{40}")
QUEUE_BRANCH = "gh-readonly-queue/"  # GitHub builds each merge queue entry on a branch of its own under this
EARLY = {"opened": "new", "reopened": "check", "ready_for_review": "check"}  # the actions that start the comment


def signature_ok(secret: bytes, body: bytes, header: str | None) -> bool:
    """The ``X-Hub-Signature-256`` header of a delivery is the HMAC-SHA256 of the raw body with the webhook secret. An
    empty secret accepts nothing (a service started without one must not take any delivery)."""
    if not secret or not header or not header.startswith(SIGNATURE_PREFIX):
        return False
    expected = hmac.new(secret, body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header[len(SIGNATURE_PREFIX) :])


@dataclass(frozen=True)
class Target:
    """What a delivery points at: pull requests by number, or a commit whose pull requests must be looked up (a run of a
    fork's pull request names no pull request in its payload)."""

    repo: str
    numbers: tuple[int, ...] = ()
    head_sha: str = ""
    run_id: int = 0  # a job's run: the E2E run the service started is on the default branch, found by its name
    entry: bool = False  # head_sha is the commit of a merge queue entry, not of a pull request
    # A pull request that was just opened ("new": no comment of the service can be there yet) or came back ("check": it
    # may have one). The service then makes its comment before anything else, because a comment cannot be moved and the
    # bots that comment on a pull request do it within seconds of it opening.
    early: str = ""


def _repo(payload: Mapping[str, Any]) -> str:
    repository = payload.get("repository")
    return str(repository.get("full_name") or "") if isinstance(repository, Mapping) else ""


def _numbers(items: object) -> tuple[int, ...]:
    if not isinstance(items, list):
        return ()
    found = [i.get("number") for i in items if isinstance(i, Mapping)]
    return tuple(sorted({n for n in found if isinstance(n, int) and not isinstance(n, bool) and n > 0}))


def _number(value: object) -> tuple[int, ...]:
    return (value,) if isinstance(value, int) and not isinstance(value, bool) and value > 0 else ()


def on_queue(item: object) -> bool:
    """The delivery's run, job or check suite is on a merge queue branch, so its commit is an entry's. Only this says
    so: a commit that merged was an entry too, and what later runs on it as the tip of the default branch is not about
    the queue."""
    return isinstance(item, Mapping) and str(item.get("head_branch") or "").startswith(QUEUE_BRANCH)


def _of_commit(repo: str, numbers: tuple[int, ...], sha: str, run_id: int, item: object) -> Target:
    """The target of a delivery about a commit: its pull requests when it names them; else the queue entry when it is on
    a queue branch; else the commit, whose pull requests are looked up."""
    sha = sha if not numbers and SHA.fullmatch(sha) else ""
    return Target(repo, numbers, sha, run_id, entry=bool(sha) and on_queue(item))


def _from_run(run: Mapping[str, Any], repo: str) -> Target:
    queued = QUEUE_RUN.fullmatch(str(run.get("display_title") or ""))
    if queued:
        return Target(repo, (), queued["sha"], entry=True)
    numbers = _numbers(run.get("pull_requests"))
    title = RUN_TITLE.fullmatch(str(run.get("display_title") or ""))
    if not numbers and title:
        numbers = (int(title["number"]),)
    return _of_commit(repo, numbers, str(run.get("head_sha") or ""), 0, run)


def target_of(event: str, payload: Mapping[str, Any], app_login: str = "") -> Target | None:
    """The pull requests a delivery is about, or None when it is about none that the service looks after. A check the
    app wrote itself (``app_login``, such as ``osac-ci[bot]``) is ignored, so that the service never wakes itself up
    with its own writes; the runs it starts are not, since their jobs are what it follows."""
    repo = _repo(payload)
    sender = payload.get("sender")
    own = app_login and isinstance(sender, Mapping) and sender.get("login") == app_login
    if not repo or (own and event in ("check_suite", "check_run")):
        return None
    if event in ("pull_request", "pull_request_review"):
        pr = payload.get("pull_request")
        numbers = _number(pr.get("number")) if isinstance(pr, Mapping) else ()
        early = EARLY.get(str(payload.get("action"))) if event == "pull_request" else None
        return Target(repo, numbers, early=early or "") if numbers else None
    if event == "issue_comment":
        issue = payload.get("issue")
        comment = payload.get("comment")
        # A comment on a pull request comes as a comment on its issue, which then has a `pull_request` object.
        if not isinstance(issue, Mapping) or not isinstance(issue.get("pull_request"), Mapping):
            return None
        if not isinstance(comment, Mapping):
            return None
        # Only a request (`/test ...`) means anything to the service; every other comment is a person talking.
        if not str(comment.get("body") or "").lstrip().startswith("/test"):
            return None
        numbers = _number(issue.get("number"))
        return Target(repo, numbers) if numbers else None
    if event == "workflow_run":
        run = payload.get("workflow_run")
        return _from_run(run, repo) if isinstance(run, Mapping) else None
    if event == "workflow_job":
        job = payload.get("workflow_job")
        if not isinstance(job, Mapping):
            return None
        sha = str(job.get("head_sha") or "")
        run_id = job.get("run_id")
        run_id = run_id if isinstance(run_id, int) and not isinstance(run_id, bool) and run_id > 0 else 0
        return _of_commit(repo, (), sha, run_id, job) if run_id or SHA.fullmatch(sha) else None
    if event in ("check_suite", "check_run"):
        item = payload.get(event)
        if not isinstance(item, Mapping):
            return None
        numbers = _numbers(item.get("pull_requests"))
        suite = item if event == "check_suite" else item.get("check_suite")
        return _of_commit(repo, numbers, str(item.get("head_sha") or ""), 0, suite)
    if event == "merge_group":
        group = payload.get("merge_group")
        sha = str(group.get("head_sha") or "") if isinstance(group, Mapping) else ""
        return Target(repo, (), sha, entry=True) if SHA.fullmatch(sha) else None
    return None


def resolve(target: Target, pulls_of_commit: Callable[[str, str], tuple[int, ...]]) -> tuple[int, ...]:
    """The pull request numbers of a target, looking a commit up when the payload named none."""
    if target.numbers:
        return target.numbers
    return pulls_of_commit(target.repo, target.head_sha) if target.head_sha else ()
