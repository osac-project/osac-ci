"""What the service asks GitHub for, and how much of its hourly budget is left.

An app's installation token may make a fixed number of requests per hour (5,000, more for a big installation), shared by
everything the app does in that organisation. The service is only as fast as that budget allows, so every request goes
through a ``Meter``: it counts them, reads GitHub's own ``x-ratelimit-*`` headers from every answer, and tells the
service when to hold back. The state is only a measure of the present; losing it (a restart) costs nothing, since the
next answer from GitHub brings it back.
"""

from __future__ import annotations

import threading
import time
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from osac_ci.github.api import GitHubClient, Response, check_repo
from osac_ci.service.auth import Clients

CORE = "core"  # the REST bucket; the merge queue read (GraphQL) has its own


@dataclass(frozen=True)
class Budget:
    remaining: int
    resets_at: float  # when GitHub gives the whole budget back (epoch seconds)


class Meter:
    """Counts requests per organisation and keeps the last budget GitHub reported for each of its buckets."""

    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._budget: dict[tuple[str, str], Budget] = {}
        self._blocked: dict[str, float] = {}  # owner -> until when GitHub asked us to stop (a secondary limit)
        self.requests: Counter[str] = Counter()

    def note(self, owner: str, method: str, response: Response) -> None:
        headers = response.headers
        with self._lock:
            self.requests[f"{method} {owner}"] += 1
            left, reset = headers.get("x-ratelimit-remaining", ""), headers.get("x-ratelimit-reset", "")
            if left.isascii() and left.isdigit() and reset.isascii() and reset.isdigit():
                self._budget[(owner, headers.get("x-ratelimit-resource", CORE))] = Budget(int(left), float(reset))
            wait = headers.get("retry-after", "")
            if response.status in (403, 429) and wait.isascii() and wait.isdigit():
                self._blocked[owner] = self._clock() + int(wait)

    def remaining(self, owner: str, resource: str = CORE) -> int | None:
        """Requests left in a bucket as of the last answer, or None when GitHub has not said yet (or the bucket has been
        given back since)."""
        with self._lock:
            kept = self._budget.get((owner, resource))
            if kept is None:
                return None
            return kept.remaining if kept.resets_at > self._clock() else None

    def pause(self, owner: str, floor: int = 0) -> float:
        """Seconds to wait before asking GitHub for anything: until the budget is given back when it has fallen to
        ``floor`` or less, or as long as GitHub asked us to stop. 0 when there is no reason to wait."""
        with self._lock:
            now = self._clock()
            wait = max(0.0, self._blocked.get(owner, 0.0) - now)
            kept = self._budget.get((owner, CORE))
            if kept is not None and kept.remaining <= floor and kept.resets_at > now:
                wait = max(wait, kept.resets_at - now)
            return wait

    def total(self) -> int:
        with self._lock:
            return sum(self.requests.values())


class MeteredClient:
    def __init__(self, inner: GitHubClient, owner: str, meter: Meter) -> None:
        self._inner, self._owner, self._meter = inner, owner, meter

    def request(self, method: str, path: str, *, params: Mapping[str, str] | None = None, body: Any = None) -> Response:
        response = self._inner.request(method, path, params=params, body=body)
        self._meter.note(self._owner, method, response)
        return response


class Metered:
    """The clients of the service, each one counting its requests in ``meter``."""

    def __init__(self, inner: Clients, meter: Meter) -> None:
        self._inner, self.meter = inner, meter

    def client_for(self, repo: str) -> GitHubClient:
        return MeteredClient(self._inner.client_for(repo), check_repo(repo).split("/")[0], self.meter)
