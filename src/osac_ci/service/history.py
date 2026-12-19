"""The history of what the service saw and did: an append-only log, one JSON object per line.

GitHub keeps the facts of a pull request (reviews, comments, pushes, the runs and their logs), so none of that is
copied.
What it does not keep in one place, or for long, or across pull requests, is what the CI of a pull request did over
time: when each job ended and how, which step failed, how the gate moved and why, what the service started, wrote or
stopped. Those are the records, and the flake verdicts of a later step read them across pull requests.

The log is never read to decide anything now. It is written after a look, and a failure to write it is reported and does
not stop the look: the pull request does not depend on it. Records are idempotent: a job that has ended is recorded once
(its key is the job id and its attempt), and a state is recorded when it changes, so a look repeated, a restart or a
second delivery add nothing. The keys and last states are read back from the newest files when the service starts.

Layout: ``<path>/<owner>__<repo>/<YYYY-MM>.jsonl``, one file per repository and month, readable with ``jq``.
"""

from __future__ import annotations

import json
import re
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from osac_ci.github.api import check_repo
from osac_ci.service.flakes import JobIndex, Seen
from osac_ci.service.merges import Merged, MergeLog

VERSION = 1
KINDS = ("jobs", "states", "actions", "merges", "observations")
KEPT = 200_000  # keys and last states remembered, oldest forgotten (a forgotten one is recorded once more at most)
RELOAD_FILES = 2  # the newest files of a repository read back at the first record after a start
_MONTH = re.compile(r"(?P<year>[0-9]{4})-(?P<month>[0-9]{2})\.jsonl")


class Sink(Protocol):
    def append(self, repo: str, when: float, lines: Sequence[str]) -> None: ...

    def recent(self, repo: str) -> Iterator[Mapping[str, Any]]: ...


def stamp(when: float) -> str:
    return datetime.fromtimestamp(when, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class FileSink:
    """Monthly files per repository under ``root``. Appends are one write per batch, so a record is never split."""

    def __init__(self, root: Path) -> None:
        self._root = root
        self._lock = threading.Lock()

    def directory(self, repo: str) -> Path:
        return self._root / check_repo(repo).replace("/", "__")

    def append(self, repo: str, when: float, lines: Sequence[str]) -> None:
        if not lines:
            return
        folder = self.directory(repo)
        with self._lock:
            folder.mkdir(parents=True, exist_ok=True)
            with (folder / f"{datetime.fromtimestamp(when, UTC):%Y-%m}.jsonl").open("a", encoding="utf-8") as out:
                out.write("".join(line + "\n" for line in lines))

    def files(self, repo: str) -> list[Path]:
        folder = self.directory(repo)
        found = sorted(p for p in folder.glob("*.jsonl") if _MONTH.fullmatch(p.name)) if folder.is_dir() else []
        return found

    def recent(self, repo: str) -> Iterator[Mapping[str, Any]]:
        for path in self.files(repo)[-RELOAD_FILES:]:
            yield from read_records(path)

    def prune(self, keep_months: int, now: float) -> list[Path]:
        """Delete the monthly files older than ``keep_months`` (the month of ``now`` counts as the first)."""
        today = datetime.fromtimestamp(now, UTC)
        limit = today.year * 12 + today.month - keep_months
        removed: list[Path] = []
        for folder in sorted(p for p in self._root.glob("*__*") if p.is_dir()):
            for path in folder.glob("*.jsonl"):
                found = _MONTH.fullmatch(path.name)
                if found and int(found["year"]) * 12 + int(found["month"]) <= limit:
                    path.unlink()
                    removed.append(path)
        return removed


def read_records(path: Path) -> Iterator[Mapping[str, Any]]:
    """The records of one file. A line that is not a record (a write cut short by a crash) is skipped."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return
    for line in text.splitlines():
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict) and record.get("v") == VERSION:
            yield record


def _line(record: Mapping[str, Any]) -> str:
    return json.dumps(record, separators=(",", ":"), sort_keys=False, ensure_ascii=False)


def _gate_of_record(data: Mapping[str, Any]) -> str:
    """What the gate said about a recorded merge. The queue tests its own commit, so for a queue merge only the word on
    the queue entry counts: records that took the head commit of the pull request instead say nothing."""
    if data.get("verdict") == "queue" and data.get("gate_of") != "entry":
        return ""
    return str(data.get("gate") or "")


class History:
    def __init__(
        self,
        sink: Sink,
        kinds: Iterable[str] = KINDS,
        clock: Callable[[], float] = time.time,
        say: Callable[..., None] = lambda *a, **k: None,
    ) -> None:
        self._sink, self._kinds, self._clock, self._say = sink, frozenset(kinds), clock, say
        self._lock = threading.Lock()
        self._keys: OrderedDict[str, None] = OrderedDict()
        self._last: OrderedDict[str, str] = OrderedDict()
        self._pending: set[str] = (
            set()
        )  # job keys of a write that is in flight: a duplicate waits, a failure frees them
        self._loaded: set[str] = set()
        self.index = JobIndex()  # the jobs that ended in the last days, for the flake verdicts
        self.merge_log = MergeLog()  # the merges of the last month, for the numbers of /metrics

    # --- what is remembered -----------------------------------------------------------------------------------------

    def load(self, repo: str) -> int:
        """Read back the newest files of a repository, once, so that a restart records nothing twice. Returns how many
        records were read (0 when they were read before)."""
        with self._lock:
            if repo in self._loaded:
                return 0
            self._loaded.add(repo)
        read = 0
        for record in self._sink.recent(repo):
            self._remember(record)
            read += 1
        self.index.prune(self._clock())
        return read

    def _remember(self, record: Mapping[str, Any]) -> None:
        with self._lock:
            if record.get("kind") in ("job", "merge", "request", "pr-event", "queue-failure", "command"):
                self._keys[str(record.get("key"))] = None
                if record.get("kind") == "job":
                    self._index(record)
                elif record.get("kind") == "merge":  # a request or a queue event is kept, but is no merge
                    self._merge(record)
            elif record.get("kind") == "state":
                data = record.get("data")
                if isinstance(data, Mapping):
                    # Built from the record's own fields, not read from its stored key: a record of an older form (a key
                    # without the repository) is then still found, and two repositories never share a state.
                    key = _state_key(
                        str(record.get("repo") or ""), str(data.get("scope")), record.get("pr"), str(record.get("sha")),
                        str(data.get("field")),
                    )  # fmt: skip
                    self._last[key] = str(data.get("to"))
            for held in (self._keys, self._last):
                while len(held) > KEPT:
                    held.popitem(last=False)

    def _merge(self, record: Mapping[str, Any]) -> None:
        data = record.get("data")
        if not isinstance(data, Mapping):
            return
        at = _epoch(str(data.get("at") or "")) or _epoch(str(record.get("ts") or ""))
        if at is not None:
            pr, missing, rev = record.get("pr"), data.get("missing"), data.get("rev")
            self.merge_log.add(
                Merged(
                    at,
                    str(record.get("repo") or ""),
                    str(data.get("verdict") or ""),
                    str(data.get("by") or ""),
                    pr if isinstance(pr, int) else 0,
                    tuple(str(m) for m in missing) if isinstance(missing, list) else (),
                    str(record.get("sha") or ""),
                    rev if isinstance(rev, int) else 0,
                    _gate_of_record(data),
                )
            )

    def _index(self, record: Mapping[str, Any]) -> None:
        data = record.get("data")
        at = _epoch(str(record.get("ts") or ""))
        if not isinstance(data, Mapping) or at is None:
            return
        pr = record.get("pr")
        self.index.add(
            Seen(at, pr if isinstance(pr, int) else None, str(record.get("sha") or ""), str(data.get("name") or ""),
                 int(data.get("attempt") or 1), str(data.get("conclusion") or ""), str(data.get("failed_step") or ""),
                 str(record.get("repo") or ""))
        )  # fmt: skip

    # --- records ----------------------------------------------------------------------------------------------------

    def last_state(self, repo: str, scope: str, pr: int | None, sha: str, field: str) -> str:
        """The last value recorded for a state of a pull request of a repository at a commit ("" when there is none)."""
        with self._lock:
            return self._last.get(_state_key(repo, scope, pr, sha, field), "")

    def has(self, repo: str, key: str) -> bool:
        """Whether a record with this key is there (written now or read back after a start)."""
        self.load(repo)
        with self._lock:
            return key in self._keys

    def keeps(self, kind: str) -> bool:
        """Whether records of this kind (as the configuration names it) are written."""
        return kind in self._kinds

    def observe(self, repo: str, kind: str, pr: int, sha: str, key: str, data: Mapping[str, Any]) -> bool:
        """Record something seen around a pull request (observe.py), once. Returns whether it was written now."""
        if "observations" not in self._kinds:
            return False
        self.load(repo)
        with self._lock:
            if key in self._keys:
                return False
        return self._write(repo, [self._record(repo, kind, key, pr, sha, data)]) > 0

    def merge(self, repo: str, pr: int, sha: str, key: str, data: Mapping[str, Any]) -> bool:
        """Record how a pull request was merged, once (``key`` names the pull request and its merge commit). Returns
        whether it was written now: False when it was already there, or merges are not recorded."""
        if "merges" not in self._kinds:
            return False
        self.load(repo)
        with self._lock:
            if key in self._keys:
                return False
        return self._write(repo, [self._record(repo, "merge", key, pr, sha, data)]) > 0

    def _record(
        self, repo: str, kind: str, key: str, pr: int | None, sha: str, data: Mapping[str, Any]
    ) -> dict[str, Any]:
        return {"v": VERSION, "ts": stamp(self._clock()), "repo": repo, "pr": pr, "sha": sha, "kind": kind, "key": key,
                "data": dict(data)}  # fmt: skip

    def _write(self, repo: str, records: list[dict[str, Any]]) -> int:
        if not records:
            return 0
        try:
            self._sink.append(repo, self._clock(), [_line(r) for r in records])
        except OSError as exc:  # the history is a record, not a dependency: say it and go on
            self._say("history-error", repo=repo, error=f"{type(exc).__name__}: {exc}")
            return 0
        for record in records:
            self._remember(record)
        return len(records)

    def _never_in_the_queue(
        self, repo: str, scope: str, pr: int | None, sha: str, states: Mapping[str, tuple[str, str]]
    ) -> bool:
        """A commit that is not (and was not) a merge queue entry: a look at a commit that turned out to be no entry's
        (a run on the default branch, a stray event) says nothing about the queue, so it leaves no state behind."""
        if scope != "entry" or states.get("present", ("yes", ""))[0] != "no":
            return False
        with self._lock:
            return self._last.get(_state_key(repo, scope, pr, sha, "present")) != "yes"

    def look(
        self,
        repo: str,
        scope: str,
        pr: int | None,
        sha: str,
        states: Mapping[str, tuple[str, str]],
        ended: Iterable[Any] = (),
        done: Sequence[str] = (),
        reasons: Mapping[str, str] | None = None,
    ) -> int:
        """Record what one look saw and did: the jobs that ended (once each), the states that changed, and the actions
        it took. ``states`` is field -> (value, why); ``scope`` is ``pr`` or ``entry``; ``reasons`` gives the why of an
        action by its first word. Returns how many records were written."""
        self.load(repo)
        records: list[dict[str, Any]] = []
        reserved: list[str] = []
        if "jobs" in self._kinds:
            for job in ended:
                key = f"job:{job.id}:{job.attempt}"
                with self._lock:
                    if key in self._keys or key in self._pending:
                        continue
                    self._pending.add(key)
                    reserved.append(key)
                started, finished = _epoch(job.started_at), _epoch(job.completed_at)
                records.append(
                    self._record(
                        repo,
                        "job",
                        key,
                        pr,
                        sha,
                        {
                            "scope": scope,
                            "name": job.name,
                            "run": job.run_id,
                            "job": job.id,
                            "attempt": job.attempt,
                            "conclusion": job.conclusion,
                            "started": job.started_at,
                            "ended": job.completed_at,
                            "seconds": round(finished - started)
                            if started is not None and finished is not None
                            else None,
                            "failed_step": job.failed_step,
                        },
                    )  # fmt: skip
                )
        if "states" in self._kinds and not self._never_in_the_queue(repo, scope, pr, sha, states):
            for field, (value, why) in states.items():
                key = _state_key(repo, scope, pr, sha, field)
                with self._lock:
                    before = self._last.get(key)
                if before == value:
                    continue
                change = {"scope": scope, "field": field, "from": before, "to": value, "why": why}
                records.append(self._record(repo, "state", key, pr, sha, change))
        if "actions" in self._kinds:
            for what in done:
                first = what.split(" ", 1)[0]
                did = {"scope": scope, "what": what, "why": (reasons or {}).get(first, "")}
                records.append(self._record(repo, "action", f"action:{scope}:{pr}:{sha}", pr, sha, did))
        try:
            return self._write(repo, records)
        finally:
            # A job is committed (in ``_keys``) only by a write that succeeded: a write that failed frees its jobs, so
            # that the next look records them once the file system is back.
            with self._lock:
                self._pending.difference_update(reserved)


def _state_key(repo: str, scope: str, pr: int | None, sha: str, field: str) -> str:
    """The key of a state: a pull request number and a commit are only unique within a repository, and one history
    serves them all."""
    return f"state:{repo}:{scope}:{pr}:{sha}:{field}"


def _epoch(value: str) -> float | None:
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


# --- reading it back --------------------------------------------------------------------------------------------------


def all_records(root: Path, repo: str | None = None) -> Iterator[Mapping[str, Any]]:
    sink = FileSink(root)
    repos = [repo] if repo else sorted(p.name.replace("__", "/", 1) for p in root.glob("*__*") if p.is_dir())
    for name in repos:
        for path in sink.files(name):
            yield from read_records(path)


def summary(records: Iterable[Mapping[str, Any]], since: str = "") -> dict[str, Any]:
    """Counts by kind, and for each job its runs, failures and middle duration: the first read of the history, and what
    the flake verdicts will build on."""
    kinds: dict[str, int] = {}
    jobs: dict[str, dict[str, Any]] = {}
    for record in records:
        if since and str(record.get("ts") or "") < since:
            continue
        kind = str(record.get("kind"))
        kinds[kind] = kinds.get(kind, 0) + 1
        data = record.get("data")
        if kind != "job" or not isinstance(data, Mapping):
            continue
        row = jobs.setdefault(str(data.get("name")), {"runs": 0, "failed": 0, "skipped": 0, "seconds": []})
        if data.get("conclusion") == "skipped":
            row["skipped"] += 1  # it did not run: it says nothing about how often the job fails, or how long it takes
            continue
        row["runs"] += 1
        row["failed"] += 1 if data.get("conclusion") not in ("success", "skipped") else 0
        if isinstance(data.get("seconds"), int):
            row["seconds"].append(data["seconds"])
    table = {
        name: {
            "runs": row["runs"],
            "failed": row["failed"],
            "skipped": row["skipped"],
            "median_seconds": sorted(row["seconds"])[len(row["seconds"]) // 2] if row["seconds"] else None,
        }
        for name, row in sorted(jobs.items())
    }
    return {"records": kinds, "jobs": table}
