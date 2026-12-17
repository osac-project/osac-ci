"""Watch the list of quarantined flaky tests: is it readable and valid, what is on it, and how old is each entry.

The list is one reviewed file in osac-test-infra (``quarantine/quarantine.yml``). The osac CI fetches it when a Go suite
fails and when the Python E2E tests start, and lets a listed test fail without failing the check. If the file cannot be
fetched or does not validate, nothing is quarantined and the flaky failures come back without a word: that is the first
thing to watch. The second is that a quarantine is meant to be temporary (every entry names a ticket and the team that
fixes it), so the age of each entry is shown.

This only reads: one request every few minutes, and numbers for ``/metrics``. The schema is the one of the osac gate
(``quarantine_gate.py``), checked here too so that a list the gate would refuse is seen as such.
"""

from __future__ import annotations

import base64
import datetime
import hashlib
import re
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

import yaml

from osac_ci import yamlio
from osac_ci.github.api import GitHubClient, GitHubError, check_repo, get

TICKET = re.compile(r"^OSAC-\d+$")
REQUIRED = ("suite", "test", "ticket", "owner", "since")
MAX_BYTES = 256 * 1024  # the gate refuses a bigger file too


class QuarantineError(ValueError):
    """The list is there but cannot be used."""


@dataclass(frozen=True)
class Entry:
    suite: str
    test: str
    ticket: str
    owner: str
    since: datetime.date
    reason: str = ""

    @property
    def ident(self) -> str:
        """A short name that tells two entries of one suite and ticket apart, without the (long) test name."""
        return hashlib.sha1(f"{self.suite}\0{self.test}".encode(), usedforsecurity=False).hexdigest()[:7]

    def age_days(self, today: datetime.date) -> int:
        return max((today - self.since).days, 0)


def parse(text: str) -> tuple[Entry, ...]:
    """The entries of a list, by the rules of the osac gate: ``version: 1``, a ``tests`` list, each entry with a suite,
    a test, a ticket (OSAC-1234), an owner and a date, no unknown key, no entry twice. Raises ``QuarantineError``."""
    if len(text.encode()) > MAX_BYTES:
        raise QuarantineError("the list is bigger than 256 KiB")
    try:
        document = yamlio.load(text)
    except yaml.YAMLError as exc:
        raise QuarantineError(f"the list is not valid YAML: {type(exc).__name__}") from exc
    if not isinstance(document, dict) or document.get("version") != 1:
        raise QuarantineError("the list must be a mapping with `version: 1`")
    raw = document.get("tests") or []
    if not isinstance(raw, list):
        raise QuarantineError("`tests` must be a list")
    entries: list[Entry] = []
    seen: set[tuple[str, str]] = set()
    for index, item in enumerate(raw, 1):
        where = f"tests[{index}]"
        if not isinstance(item, dict):
            raise QuarantineError(f"{where} must be a mapping")
        unknown = set(item) - {*REQUIRED, "reason"}
        if unknown:
            raise QuarantineError(f"{where} has unknown keys: {', '.join(sorted(str(k) for k in unknown))}")
        missing = [key for key in REQUIRED if not item.get(key)]
        if missing:
            raise QuarantineError(f"{where} is missing: {', '.join(missing)}")
        if not TICKET.match(str(item["ticket"])):
            raise QuarantineError(f"{where} ticket must look like OSAC-1234")
        since = item["since"]
        if isinstance(since, str):
            try:
                since = datetime.date.fromisoformat(since)
            except ValueError:
                raise QuarantineError(f"{where} since must be a YYYY-MM-DD date") from None
        if not isinstance(since, datetime.date) or isinstance(since, datetime.datetime):
            raise QuarantineError(f"{where} since must be a YYYY-MM-DD date")
        key = (str(item["suite"]), str(item["test"]))
        if key in seen:
            raise QuarantineError(f"{where} repeats suite {key[0]!r} and the same test")
        seen.add(key)
        entries.append(
            Entry(key[0], key[1], str(item["ticket"]), str(item["owner"]), since, str(item.get("reason") or ""))
        )
    return tuple(entries)


def read(client: GitHubClient, repo: str, path: str, ref: str) -> tuple[str, str]:
    """(the text of the list, the id of the file as GitHub has it). Raises ``GitHubError`` when it cannot be read."""
    data: Any = get(client, f"/repos/{check_repo(repo)}/contents/{quote(path)}", {"ref": ref})
    if not isinstance(data, Mapping) or data.get("encoding") != "base64":
        raise GitHubError(0, f"{path} is not a file of {repo}")
    try:
        return base64.b64decode(str(data.get("content") or "")).decode("utf-8"), str(data.get("sha") or "")
    except (ValueError, UnicodeDecodeError) as exc:
        raise GitHubError(0, f"{path} cannot be decoded") from exc


class Quarantine:
    """What was last seen of the list. ``refresh`` reads it; ``lines`` are the numbers for ``/metrics``."""

    def __init__(self, repo: str, path: str, ref: str, old_days: int) -> None:
        self.repo, self.path, self.ref, self.old_days = repo, path, ref, old_days
        self._lock = threading.Lock()
        self._entries: tuple[Entry, ...] = ()
        self._sha = ""
        self._read_at = 0.0  # when the list was last read and valid
        self._changed_at = 0.0  # when the file was first seen as it is
        self._problem = ""  # "" while it reads and validates
        self._known = False  # whether it has been read once

    def refresh(self, client: GitHubClient, now: float) -> tuple[str, tuple[Entry, ...], tuple[Entry, ...]]:
        """Read the list once. Returns (the problem or "", the entries added, the entries removed) since the last good
        reading. A list that cannot be read or does not validate keeps the last good entries and is a problem: the osac
        gate has quarantined nothing meanwhile, so the entries shown are what it should have had."""
        try:
            text, sha = read(client, self.repo, self.path, self.ref)
            found = parse(text)
        except (GitHubError, QuarantineError) as exc:
            with self._lock:
                self._problem = f"{'unreadable' if isinstance(exc, GitHubError) else 'invalid'}: {exc}"[:300]
                return self._problem, (), ()
        with self._lock:
            before = {(e.suite, e.test): e for e in self._entries}
            after = {(e.suite, e.test): e for e in found}
            first = not self._known
            if first or sha != self._sha:
                self._changed_at = now
            self._entries, self._sha, self._read_at, self._problem, self._known = found, sha, now, "", True
            added = () if first else tuple(e for k, e in after.items() if k not in before)
            removed = () if first else tuple(e for k, e in before.items() if k not in after)
            return "", added, removed

    @property
    def problem(self) -> str:
        with self._lock:
            return self._problem

    def entries(self) -> tuple[Entry, ...]:
        with self._lock:
            return self._entries

    def lines(self, today: datetime.date, now: float) -> list[str]:
        """The gauges: whether the list is fine, when it was last read and changed, the entries by suite and owner, and
        the age of each entry (a series for each, which is as many as the list has: it is a short list)."""
        with self._lock:
            entries, problem, known = self._entries, self._problem, self._known
            read_at, changed_at = self._read_at, self._changed_at
        ages = [e.age_days(today) for e in entries]
        lines = [
            "# TYPE autopilot_quarantine_list_ok gauge",
            f"autopilot_quarantine_list_ok {int(known and not problem)}",
            "# TYPE autopilot_quarantine_list_read_timestamp_seconds gauge",
            f"autopilot_quarantine_list_read_timestamp_seconds {int(read_at)}",
            "# TYPE autopilot_quarantine_list_changed_timestamp_seconds gauge",
            f"autopilot_quarantine_list_changed_timestamp_seconds {int(changed_at)}",
            "# TYPE autopilot_quarantine_tests gauge",
        ]
        counted: dict[tuple[str, str], int] = {}
        for entry in entries:
            counted[(entry.suite, entry.owner)] = counted.get((entry.suite, entry.owner), 0) + 1
        lines += [
            f'autopilot_quarantine_tests{{suite="{_label(s)}",owner="{_label(o)}"}} {n}'
            for (s, o), n in sorted(counted.items())
        ]
        lines += ["# TYPE autopilot_quarantine_entry_age_days gauge"]
        lines += [
            f'autopilot_quarantine_entry_age_days{{suite="{_label(e.suite)}",ticket="{_label(e.ticket)}",'
            f'owner="{_label(e.owner)}",id="{e.ident}"}} {age}'
            for e, age in zip(entries, ages, strict=True)
        ]
        lines += [
            "# TYPE autopilot_quarantine_oldest_age_days gauge",
            f"autopilot_quarantine_oldest_age_days {max(ages, default=0)}",
            "# TYPE autopilot_quarantine_over_age gauge",
            f"autopilot_quarantine_over_age {sum(1 for a in ages if a > self.old_days)}",
            "# TYPE autopilot_quarantine_age_limit_days gauge",
            f"autopilot_quarantine_age_limit_days {self.old_days}",
        ]
        return lines


def _label(value: str) -> str:
    """A value as a Prometheus label: backslash, quote and newline escaped."""
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def describe(entries: Sequence[Entry]) -> list[dict[str, str]]:
    """The entries as the log says them (no test name: the ticket and the suite name it)."""
    return [{"suite": e.suite, "ticket": e.ticket, "owner": e.owner, "since": e.since.isoformat()} for e in entries]
