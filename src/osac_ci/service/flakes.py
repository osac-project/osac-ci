"""Flake verdicts: when a job fails, is it this pull request's fault, or not?

The verdict is built from what the history recorded about the same job across pull requests (see history.py), and every
verdict carries the signals behind it, so a person can check it and none is trusted alone. It is only a report: it says
"likely a flake" in the panel and in the history; it re-runs and labels nothing (``act: report``).

Signals, from the strongest:

1. The job failed on a commit and passed on a later attempt of the same commit: same code, different result.
2. The job failed in a setup step (an image build, a cluster install: ``infra_steps``), not in a test.
3. The same job failed in the same step on other pull requests in the window, and passed on others: a flake. Failed on
   every pull request that ran it and passed on none: the default branch (or the infrastructure) is broken.
4. The job passes on other pull requests and nobody else failed it like this: it is probably this change.
5. Too few runs of the job in the window to say: unknown.

Not used yet: the failing test from the JUnit output, and the files of the change against the files the job covers.
"""

from __future__ import annotations

import threading
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field

from osac_ci.service.panel import md

FAIL = frozenset({"failure", "timed_out", "startup_failure"})  # a cancelled job says nothing about the job
KEPT_DAYS = 14  # how long a record stays in the index, whatever a policy asks for
INDEX_MAX = 400_000  # records in the index at most
FLAKE, INFRA, BROKEN, RELATED, UNKNOWN = "flake", "infra", "main-broken", "pr-related", "unknown"
_WORDS = {
    FLAKE: "Likely a flake", INFRA: "Infrastructure", BROKEN: "Main may be broken", RELATED: "Likely this change",
    UNKNOWN: "Unknown",
}  # fmt: skip


@dataclass(frozen=True)
class Seen:
    """One job that ended, as the index keeps it."""

    at: float
    pr: int | None
    sha: str
    name: str
    attempt: int
    conclusion: str
    step: str
    repo: str = ""  # the repository the job ran in: one index serves them all, and a name is not unique across them


@dataclass(frozen=True)
class Verdict:
    job: str
    verdict: str
    why: tuple[str, ...] = field(default=())

    def text(self) -> str:
        return "; ".join(self.why)


class JobIndex:
    """The ended jobs of the last days by name: a view of the history, built again from the files after a restart."""

    def __init__(self) -> None:
        self._by_name: dict[str, list[Seen]] = defaultdict(list)
        self._count = 0
        self._lock = threading.Lock()

    def add(self, seen: Seen) -> None:
        with self._lock:
            self._by_name[seen.name].append(seen)
            self._count += 1
            if self._count > INDEX_MAX:
                self._drop_oldest()

    def _drop_oldest(self) -> None:
        cut = sorted(s.at for rows in self._by_name.values() for s in rows)[self._count // 10]
        for name in list(self._by_name):
            self._by_name[name] = [s for s in self._by_name[name] if s.at > cut]
            if not self._by_name[name]:
                del self._by_name[name]
        self._count = sum(len(rows) for rows in self._by_name.values())

    def of(self, name: str, since: float, repo: str = "") -> list[Seen]:
        """The jobs of this name since ``since``, of this repository (all of them when none is named)."""
        with self._lock:
            return [s for s in self._by_name.get(name, ()) if s.at >= since and (not repo or s.repo == repo)]

    def prune(self, now: float) -> None:
        limit = now - KEPT_DAYS * 86400
        with self._lock:
            for name in list(self._by_name):
                self._by_name[name] = [s for s in self._by_name[name] if s.at >= limit]
                if not self._by_name[name]:
                    del self._by_name[name]
            self._count = sum(len(rows) for rows in self._by_name.values())


def _prs(rows: Iterable[Seen], me: int | None) -> set[int]:
    return {s.pr for s in rows if s.pr is not None and s.pr != me}


def judge(
    index: JobIndex,
    *,
    name: str,
    step: str,
    pr: int | None,
    attempt: int,
    now: float,
    window_days: int,
    infra_steps: Iterable[str],
    min_runs: int,
    other_prs: int,
    broken_prs: int,
    repo: str = "",
) -> Verdict:
    """The verdict on a job that failed, with the signals behind it, from the same job in the same repository."""
    rows = [
        s for s in index.of(name, now - window_days * 86400, repo) if s.conclusion == "success" or s.conclusion in FAIL
    ]
    failed_same = [s for s in rows if s.conclusion in FAIL and (not step or not s.step or s.step == step)]
    failed_prs, passed_prs = _prs(failed_same, pr), _prs((s for s in rows if s.conclusion == "success"), pr)
    why: list[str] = []
    if attempt > 1:
        why.append(f"failed again on attempt {attempt} of the same commit")
    if step in set(infra_steps):
        why.append(f"failed in a setup step ({step})")
        if failed_prs:
            why.append(f"the same failure on {len(failed_prs)} other pull request(s)")
        return Verdict(name, INFRA, tuple(why))
    if len(failed_prs) >= broken_prs and not passed_prs:
        why.append(f"failed on {len(failed_prs)} other pull requests and passed on none in {window_days} days")
        return Verdict(name, BROKEN, tuple(why))
    if len(failed_prs) >= other_prs:
        why.append(f"the same failure on {len(failed_prs)} other pull requests; passed on {len(passed_prs)}")
        return Verdict(name, FLAKE, tuple(why))
    if len(rows) < min_runs:
        why.append(f"only {len(rows)} run(s) of this job in {window_days} days (fewer than {min_runs})")
        return Verdict(name, UNKNOWN, tuple(why))
    why.append(f"passed on {len(passed_prs)} other pull request(s); no other pull request failed it this way")
    return Verdict(name, RELATED, tuple(why))


def recovered(
    index: JobIndex, *, name: str, sha: str, attempt: int, now: float, window_days: int, repo: str = ""
) -> Verdict | None:
    """A job that passed on a later attempt of a commit it failed on: the strongest sign of a flake."""
    failures = [
        s
        for s in index.of(name, now - window_days * 86400, repo)
        if s.sha == sha and s.conclusion in FAIL and s.attempt < attempt
    ]
    if not failures:
        return None
    steps = sorted({s.step for s in failures if s.step})
    where = f" (failed in {', '.join(steps)})" if steps else ""
    return Verdict(
        name,
        FLAKE,
        (f"failed on attempt {failures[0].attempt}{where} and passed on attempt {attempt} of the same commit",),
    )


def section(verdicts: Iterable[Verdict]) -> str:
    """The verdicts as a table to add under the panel; nothing when there are none."""
    rows = [f"| {md(v.job, 60)} | {_WORDS.get(v.verdict, v.verdict)} | {md(v.text(), 200)} |" for v in verdicts]
    if not rows:
        return ""
    head = ["#### Failed or re-run jobs", "", "| Job | Verdict | Why |", "|---|---|---|"]
    note = "_A guess from the history of the same job on other pull requests; it changes nothing._"
    return "\n".join(["", *head, *rows, "", note])
