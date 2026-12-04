"""Merges: who merged a pull request, when, and whether it was merged past a rule (a force merge).

A look at a pull request that is merged reads how it was merged and writes one record to the history (once: the key is
the pull request and its merge commit). The facts are GitHub's: ``merged_by`` and ``merged_at`` of the pull request. A
merge is

- ``queue`` when the merge queue made it (its checks passed on the queue's own commit),
- ``forced`` when a person merged it while a check the base branch requires had not passed on the head commit (a
  missing, failed or still running check): an administrator merging past the rules does exactly that,
- ``clean`` when every required check had passed, and
- ``unknown`` when the required checks could not be read (the merge is still recorded, with who and when).

Not seen from here: an approval bypassed while every check passed. GitHub records that as a ruleset bypass (rule
insights), which needs the app to have read access to the repository's administration; it is not used.
"""

from __future__ import annotations

import threading
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

from osac_ci.github.api import GitHubClient, GitHubError, check_repo, paginate

QUEUE_BOT = "github-merge-queue[bot]"
PASSING = frozenset({"success", "neutral", "skipped"})
QUEUE, FORCED, CLEAN, UNKNOWN = "queue", "forced", "clean", "unknown"


@dataclass(frozen=True)
class Merge:
    number: int
    sha: str  # the merge commit
    head: str  # the head commit of the pull request
    by: str
    at: str
    base: str
    verdict: str
    missing: tuple[str, ...] = ()

    @property
    def key(self) -> str:
        return f"merge:{self.number}:{self.sha}"

    def as_data(self) -> dict[str, Any]:
        return {"by": self.by, "at": self.at, "base": self.base, "head": self.head, "verdict": self.verdict,
                "missing": list(self.missing)}  # fmt: skip


def required_contexts(client: GitHubClient, repo: str, base: str) -> tuple[str, ...] | None:
    """The checks the base branch requires (from its rules), or ``None`` when they could not be read."""
    answer = client.request("GET", f"/repos/{check_repo(repo)}/rules/branches/{quote(base, safe='')}")
    if not 200 <= answer.status < 300 or not isinstance(answer.data, list):
        return None
    names: list[str] = []
    for rule in answer.data:
        if not isinstance(rule, Mapping) or rule.get("type") != "required_status_checks":
            continue
        parameters = rule.get("parameters")
        for item in (parameters.get("required_status_checks") or []) if isinstance(parameters, Mapping) else []:
            if isinstance(item, Mapping) and item.get("context"):
                names.append(str(item["context"]))
    return tuple(dict.fromkeys(names))


def results_on(client: GitHubClient, repo: str, sha: str) -> dict[str, str]:
    """What each check says about a commit (check runs and commit statuses): ``success`` or something that is not."""
    repo = check_repo(repo)
    found: dict[str, str] = {}
    for run in paginate(client, f"/repos/{repo}/commits/{sha}/check-runs", key="check_runs",
                        params={"filter": "latest"}):  # fmt: skip
        if isinstance(run, Mapping):
            done = run.get("status") == "completed"
            found[str(run.get("name"))] = str(run.get("conclusion") or "") if done else "pending"
    answer = client.request("GET", f"/repos/{repo}/commits/{sha}/status", params={"per_page": "100"})
    if 200 <= answer.status < 300 and isinstance(answer.data, Mapping):
        for status in answer.data.get("statuses") or []:
            if isinstance(status, Mapping) and found.get(str(status.get("context"))) not in PASSING:
                found[str(status.get("context"))] = "success" if status.get("state") == "success" else "failure"
    return found


def read_merge(client: GitHubClient, repo: str, pull: Mapping[str, Any]) -> Merge | None:
    """How a pull request was merged, or ``None`` when it was not merged (open, or closed without a merge)."""
    sha = str(pull.get("merge_commit_sha") or "")
    if not pull.get("merged") or not sha:
        return None
    merger = pull.get("merged_by")
    by = str(merger.get("login") or "") if isinstance(merger, Mapping) else ""
    head = pull.get("head")
    base = pull.get("base")
    head_sha = str(head.get("sha") or "") if isinstance(head, Mapping) else ""
    base_ref = str(base.get("ref") or "") if isinstance(base, Mapping) else ""
    made = Merge(int(pull.get("number") or 0), sha, head_sha, by, str(pull.get("merged_at") or ""), base_ref, UNKNOWN)
    if by == QUEUE_BOT:
        return Merge(**{**made.__dict__, "verdict": QUEUE})
    if not head_sha or not base_ref:
        return made
    try:
        required = required_contexts(client, repo, base_ref)
        if required is None:
            return made
        seen = results_on(client, repo, head_sha)
    except GitHubError:
        return made  # the merge is recorded with who and when; the verdict stays unknown
    missing = tuple(name for name in required if seen.get(name) not in PASSING)
    return Merge(**{**made.__dict__, "verdict": FORCED if missing else CLEAN, "missing": missing})


VERDICTS = (QUEUE, CLEAN, FORCED, UNKNOWN)
KEPT_DAYS = 31  # how long a merge stays in the log of the last merges (the longest window asked for is 30 days)


@dataclass(frozen=True)
class Merged:
    at: float  # when it was merged (epoch seconds)
    repo: str
    verdict: str
    by: str
    pr: int = 0
    missing: tuple[str, ...] = ()


class MergeLog:
    """The merges of the last month, for the numbers of ``/metrics``. They are counted from the log, not with a counter:
    a counter that starts at 1 has no value before it, so ``increase()`` reads 0 for the first merge, and a restart
    would reset it. The log is filled from the history when the service starts, so a restart loses nothing."""

    def __init__(self) -> None:
        self._rows: list[Merged] = []
        self._lock = threading.Lock()

    def add(self, row: Merged) -> None:
        with self._lock:
            self._rows.append(row)

    def counts(self, now: float, seconds: float) -> Counter[tuple[str, str]]:
        """The merges of the last ``seconds``, by (repository, verdict)."""
        return Counter((r.repo, r.verdict) for r in self.since(now, seconds))

    def since(self, now: float, seconds: float) -> list[Merged]:
        """The merges of the last ``seconds``, oldest first."""
        with self._lock:
            self._rows = [r for r in self._rows if r.at >= now - KEPT_DAYS * 86400]
            return sorted((r for r in self._rows if r.at >= now - seconds), key=lambda r: r.at)

    def forced(self, now: float, seconds: float) -> list[Merged]:
        return [r for r in self.since(now, seconds) if r.verdict == FORCED]
