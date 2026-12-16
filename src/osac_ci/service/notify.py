"""Say that a merge queue entry failed: what failed, why, and a Slack message for the people who run the queue.

An entry fails when a required job of its CI run or of its E2E run ends badly (the gate then fails at once, see
queue.py). That is what is told, once for each entry. What is not told: an entry that leaves the queue for another
reason (a merge conflict, someone removing it, the queue rebuilding it), because nothing in it failed.

The failure is also the data of the service: the same facts go to the history, the log and ``/metrics`` (the numbers by
repository and kind of job), whether or not Slack is set up. The message is one post to an incoming webhook. A failed
post is counted and logged and never stops the look: the queue does not depend on it.

The text of a job name or a step is written by the repository, so it is escaped for Slack before it is sent.
"""

from __future__ import annotations

import http.client
import json
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from osac_ci.service.queue import EntryPlan

WEBHOOK_PREFIX = "https://hooks.slack.com/"
FAILED = frozenset(
    {"failure", "timed_out", "startup_failure"}
)  # "cancelled" is what the service itself does to the rest
SEND_TIMEOUT = 10.0
KINDS = ("unit", "integration", "e2e", "other", "unknown")  # every kind a failure can have: /metrics lists each at 0
JOBS_SHOWN = 8  # more than this in one message is "and N more"; all of them are in the log


@dataclass(frozen=True)
class FailedJob:
    name: str
    kind: str  # unit | integration | e2e | other
    step: str  # the first step that failed, "" when the job does not list its steps
    url: str


@dataclass(frozen=True)
class Failure:
    repo: str
    pr: int
    sha: str
    why: str  # what the gate says
    jobs: tuple[FailedJob, ...]

    @property
    def kinds(self) -> tuple[str, ...]:
        """The kinds of job that failed, each once; ``unknown`` when the failure names no job (the gate said so)."""
        return tuple(dict.fromkeys(j.kind for j in self.jobs)) or ("unknown",)

    def as_data(self) -> dict[str, Any]:
        return {
            "scope": "entry",  # as the other records of the history say what they are about
            "why": self.why,
            "kinds": list(self.kinds),
            "jobs": [{"name": j.name, "kind": j.kind, "step": j.step, "url": j.url} for j in self.jobs],
        }


def kind_of(name: str, in_e2e: bool) -> str:
    """The kind of a failed job. The suites of the E2E run are told by the run they belong to; the cheap jobs of the CI
    run by their names, which say it (the repository names its jobs after what they run)."""
    if in_e2e:
        return "e2e"
    lowered = name.lower()
    if "integration" in lowered:
        return "integration"
    if "unit" in lowered:
        return "unit"
    return "other"


def failure_of(plan: EntryPlan, repo: str) -> Failure | None:
    """The failure of a queue entry, or ``None`` when it did not fail: still going, passed, or not in the queue."""
    if not plan.present or plan.gate != "failed":
        return None
    jobs = [
        FailedJob(
            job.name,
            kind_of(job.name, job.run_id != plan.ci.run_id),
            job.failed_step,
            f"https://github.com/{repo}/actions/runs/{job.run_id}/job/{job.id}",
        )
        for job in plan.ended
        if job.conclusion in FAILED
    ]
    # The gate can know a CI job failed before the ended jobs list has it (the two are read apart): the names it
    # holds are told too, each once, with the link of the run.
    named = {job.name for job in jobs}
    run = f"https://github.com/{repo}/actions/runs/{plan.ci.run_id}"
    jobs += [FailedJob(name, kind_of(name, False), "", run) for name in plan.ci.failed if name not in named]
    return Failure(repo, plan.number, plan.sha, plan.gate_why, tuple(jobs))


def _escape(text: str) -> str:
    """Slack reads ``&``, ``<`` and ``>`` as markup in a message."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def message(failure: Failure) -> dict[str, Any]:
    pull = f"https://github.com/{failure.repo}/pull/{failure.pr}"
    lines = [f":x: *Merge queue failure* in {failure.repo}: <{pull}|#{failure.pr}>"]
    for job in failure.jobs[:JOBS_SHOWN]:
        step = f" (step: {_escape(job.step)})" if job.step else ""
        lines.append(f"• *{job.kind}*: <{job.url}|{_escape(job.name)}>{step}")
    if len(failure.jobs) > JOBS_SHOWN:
        lines.append(f"• and {len(failure.jobs) - JOBS_SHOWN} more")
    if not failure.jobs:
        lines.append(f"• {_escape(failure.why)}")
    return {"text": "\n".join(lines)}


class Slack:
    """One incoming webhook. The address is the secret: it is never logged, and only Slack's own host is accepted."""

    def __init__(
        self, url: str, opener: Callable[..., Any] = urllib.request.urlopen, timeout: float = SEND_TIMEOUT
    ) -> None:
        if not url.startswith(WEBHOOK_PREFIX):
            raise ValueError(f"a Slack webhook starts with {WEBHOOK_PREFIX}")
        self._url, self._opener, self._timeout = url, opener, timeout

    def send(self, body: dict[str, Any]) -> str:
        """Post a message. Returns ``""`` when Slack took it, else what went wrong (never the address)."""
        request = urllib.request.Request(  # noqa: S310 - the prefix was checked above
            self._url,
            data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with self._opener(request, timeout=self._timeout) as answer:
                return "" if 200 <= answer.status < 300 else f"Slack answered HTTP {answer.status}"
        except urllib.error.HTTPError as exc:
            return f"Slack answered HTTP {exc.code}"
        except (OSError, ValueError, http.client.HTTPException) as exc:  # a refused or dropped connection, a timeout
            return f"{type(exc).__name__}: could not reach Slack"
