"""Say that a merge queue entry failed: what failed, why, and a Slack message for the people who run the queue.

An entry fails when a required job of its CI run or of its E2E run ends badly (the gate then fails at once, see
queue.py). That is what is told, once for each entry. What is not told: an entry that leaves the queue for another
reason (a merge conflict, someone removing it, the queue rebuilding it), because nothing in it failed.

The failure is also the data of the service: the same facts go to the history, the log and ``/metrics`` (the numbers by
repository and kind of job), whether or not Slack is set up. The message is one post to an incoming webhook. A failed
post is counted and logged and never stops the look: the queue does not depend on it.

Two things keep the channel quiet. Only the kinds of failure the configuration asks for are sent (by default the tests:
unit, integration and e2e; a lint or a build failure is the author's to fix and stays in the log and the numbers), and
when the same job fails on several entries in a short time (a broken main or a broken runner fails every entry that
is built on it) one message says so and the rest of that failure is not sent until it has stopped.

The text of a job name or a step is written by the repository, so it is escaped for Slack before it is sent.
"""

from __future__ import annotations

import http.client
import json
import re
import threading
import urllib.error
import urllib.request
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from osac_ci.service.queue import EntryPlan

WEBHOOK_PREFIX = "https://hooks.slack.com/"
BOT_URL = "https://slack.com/api/chat.postMessage"
BOT_TOKEN_PREFIX = "xoxb-"  # a bot token of a Slack app starts so
BOT_TOKEN = re.compile(re.escape(BOT_TOKEN_PREFIX) + r"[A-Za-z0-9-]{10,}")
SLACK_ID = re.compile(r"[A-Z][A-Z0-9]{5,}")  # a channel or a member: C0123ABCD, U0123ABCD
SLACK_ERROR = re.compile(r"[a-z_]{1,40}")  # what Slack says went wrong is a code like channel_not_found
FAILED = frozenset(
    {"failure", "timed_out", "startup_failure"}
)  # "cancelled" is what the service itself does to the rest
SEND_TIMEOUT = 10.0
KINDS = ("unit", "integration", "e2e", "other", "unknown")  # every kind a failure can have: /metrics lists each at 0
WANTED = ("unit", "integration", "e2e", "unknown")  # sent by default: the tests, and a failure that names no job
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


class SlackBot:
    """A Slack app's bot token: posts a message and replies in its thread (``chat.postMessage``), which a webhook cannot
    because it answers with no message id. The reply is where chai-bot is asked to look at the failure. The token is the
    secret and is never logged; nothing but Slack's own address is called."""

    def __init__(
        self,
        token: str,
        channel: str,
        chai_user: str,
        opener: Callable[..., Any] = urllib.request.urlopen,
        timeout: float = SEND_TIMEOUT,
    ) -> None:
        if not BOT_TOKEN.fullmatch(token):
            raise ValueError("a Slack bot token starts with xoxb-")
        if not SLACK_ID.fullmatch(channel):
            raise ValueError("the channel is a Slack channel id, like C0123ABCD")
        if not SLACK_ID.fullmatch(chai_user):
            raise ValueError("chai-bot is a Slack member id, like U0123ABCD")
        self._token, self._channel, self.mention = token, channel, f"<@{chai_user}>"
        self._opener, self._timeout = opener, timeout

    def _post(self, body: dict[str, Any]) -> tuple[str, str]:
        """(the id of the message, ``""``) when Slack took it, else (``""``, what went wrong: never the token)."""
        request = urllib.request.Request(  # noqa: S310 - the address is the constant above
            BOT_URL,
            data=json.dumps({**body, "channel": self._channel}).encode(),
            headers={"Content-Type": "application/json; charset=utf-8", "Authorization": f"Bearer {self._token}"},
            method="POST",
        )
        try:
            with self._opener(request, timeout=self._timeout) as answer:
                if not 200 <= answer.status < 300:
                    return "", f"Slack answered HTTP {answer.status}"
                data = json.loads(answer.read())
        except urllib.error.HTTPError as exc:
            return "", f"Slack answered HTTP {exc.code}"
        except (OSError, ValueError, http.client.HTTPException) as exc:
            return "", f"{type(exc).__name__}: could not reach Slack"
        if not isinstance(data, dict) or data.get("ok") is not True:
            code = data.get("error") if isinstance(data, dict) else None
            return (
                "",
                f"Slack refused: {code if isinstance(code, str) and SLACK_ERROR.fullmatch(code) else 'unknown error'}",
            )
        ts = data.get("ts")
        return (ts, "") if isinstance(ts, str) and ts else ("", "Slack gave no message id")

    def post(self, body: dict[str, Any]) -> tuple[str, str]:
        return self._post(body)

    def reply(self, ts: str, text: str) -> str:
        """Reply in the thread of the message ``ts``. Returns ``""`` when Slack took it, else what went wrong."""
        return self._post({"text": text, "thread_ts": ts})[1]


ASK = (
    "A merge queue entry is built on top of the entries ahead of it, so a failure on it can come from a pull request "
    "ahead of it, or from main, and not from the pull request itself. Please:\n"
    "1. Check the failure reason: is it known? Look for a ticket or issue for it, and for the same failure on other "
    "entries, on main and in the scheduled runs.\n"
    "2. If it comes only from other pull requests or from main, and it is not a flaky test, add the :ignore: reaction "
    "to the alert above (the first message of this thread) and say why here.\n"
    "3. If it is a real failure of a test (a flake or a regression): find the ticket for it, or create one if there "
    "is none; diagnose the cause; and if the test is flaky, suggest an entry for quarantine/quarantine.yml of "
    "osac-test-infra (suite, test, ticket, owner = a wg- team, reason) in this thread. Do not open the quarantine "
    "change yourself."
)


def chai_request(mention: str, failure: Failure) -> str:
    """The request to chai-bot for one failed entry: what failed, and what to decide about it. Same text every time, so
    that a change of wording is made here and nowhere else."""
    jobs = ", ".join(f"<{j.url}|{_escape(j.name)}>" for j in failure.jobs[:JOBS_SHOWN]) or _escape(failure.why)
    more = f" and {len(failure.jobs) - JOBS_SHOWN} more" if len(failure.jobs) > JOBS_SHOWN else ""
    pull = f"https://github.com/{failure.repo}/pull/{failure.pr}"
    what = f"<{pull}|#{failure.pr}> in {failure.repo}, failed: {jobs}{more}"
    return f"{mention} please look at this merge queue failure: {what}.\n{ASK}"


def chai_group_request(mention: str, repo: str, said: Said) -> str:
    """The request to chai-bot for a job that failed on several entries at once (see ``Cascade``)."""
    pulls = ", ".join(f"<https://github.com/{repo}/pull/{n}|#{n}>" for n in said.prs[:JOBS_SHOWN])
    more = f" and {len(said.prs) - JOBS_SHOWN} more" if len(said.prs) > JOBS_SHOWN else ""
    jobs = ", ".join(f"*{_escape(j)}*" for j in said.jobs)
    what = f"{jobs} failed on {len(said.prs)} merge queue entries of {repo}: {pulls}{more}"
    return f"{mention} please look at this failure: {what}.\n{ASK}"


def watched_names(failure: Failure, kinds: Sequence[str]) -> list[str]:
    """The jobs of a failure that are of a kind that is told. A failure that names no job is told by what the gate
    said, so the same cause on two entries is one name."""
    if not failure.jobs:
        return [f"gate: {failure.why[:80]}"] if "unknown" in kinds else []
    return list(dict.fromkeys(j.name for j in failure.jobs if j.kind in kinds))


@dataclass(frozen=True)
class Said:
    """What to do with one failure: ``send`` it, send the ``group`` message (``jobs`` and ``prs`` say which), or stay
    ``quiet`` (the cause was said already)."""

    what: str
    jobs: tuple[str, ...] = ()
    prs: tuple[int, ...] = ()
    seconds: float = 0.0  # how long the failures of the group have been going on


class Cascade:
    """The same job failing on many entries in a short time. Entries are built on the ones ahead of them, so a break in
    main, or in what the runners fetch, fails each of them in turn, and each would be a message of its own. A job that
    has failed on ``after`` different pull requests within ``window`` seconds is a cascade: the one message says so, and
    the failures of that job that follow are quiet until it has stopped for ``window``. The state is in memory: a
    restart forgets it and the first failures after it are told one by one again."""

    def __init__(self, after: int = 3, window: float = 1800.0) -> None:
        self._after, self._window = after, window
        self._lock = threading.Lock()
        self._seen: dict[tuple[str, str], deque[tuple[float, int]]] = {}  # (when, pull request), inside the window
        self._hot: dict[tuple[str, str], float] = {}  # the jobs in a cascade, and when they last failed

    def judge(self, repo: str, pr: int, names: Sequence[str], now: float) -> Said:
        fresh: list[str] = []  # jobs that became a cascade with this failure
        quiet: list[str] = []  # jobs that are in a cascade already
        prs: dict[str, list[int]] = {}
        first: dict[str, float] = {}
        with self._lock:
            for key in [k for k, v in self._hot.items() if now - v >= self._window]:
                del self._hot[key]  # it stopped for the whole window: the next failure starts from nothing
            for key in [k for k, v in self._seen.items() if not v or v[-1][0] <= now - self._window]:
                del self._seen[key]
            for name in names:
                key = (repo, name)
                if key in self._hot:
                    self._hot[key] = now
                    quiet.append(name)
                    continue
                seen = self._seen.setdefault(key, deque())
                while seen and seen[0][0] <= now - self._window:
                    seen.popleft()
                seen.append((now, pr))  # the same pull request again is one pull request: ``distinct`` counts them once
                distinct = list(dict.fromkeys(p for _, p in seen))
                if len(distinct) >= self._after:
                    self._hot[key] = now
                    del self._seen[key]
                    fresh.append(name)
                    prs[name], first[name] = distinct, seen[0][0]
        if fresh:
            joined = tuple(dict.fromkeys(p for n in fresh for p in prs[n]))
            return Said("group", tuple(fresh), joined, now - min(first[n] for n in fresh))
        if len(quiet) < len(names):
            return Said("send")
        return Said("quiet")


def group_message(repo: str, said: Said, window: float) -> dict[str, Any]:
    pulls = ", ".join(f"<https://github.com/{repo}/pull/{n}|#{n}>" for n in said.prs[:JOBS_SHOWN])
    more = f" and {len(said.prs) - JOBS_SHOWN} more" if len(said.prs) > JOBS_SHOWN else ""
    jobs = ", ".join(f"*{_escape(j)}*" for j in said.jobs)
    minutes = max(round(said.seconds / 60), 1)
    return {
        "text": (
            f":warning: *The same failure on {len(said.prs)} merge queue entries in {minutes} min* in {repo}: {jobs}\n"
            f"• {pulls}{more}\n"
            "• Unrelated pull requests failing the same job points at main or the infrastructure, not at them. "
            f"The next entries that fail this job are not sent until it has stopped for {round(window / 60)} min."
        )
    }
