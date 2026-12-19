"""The work of the service: a set of pull requests to look at again, and the workers that do it.

Because ``reconcile`` reads the whole state each time, ten events about one pull request need one look, not ten: an
event only marks the pull request dirty. A pull request is looked at by one worker at a time (two looks at once could
both act on the same state), and one marked again while it is being looked at is looked at once more afterwards, so the
last event is never lost.

A key is not given out at once: it waits ``delay`` seconds after the first event that marked it, so that a burst of
events (a pull request with six jobs sends about twenty) becomes one look. The wait is counted from the first event and
is not extended by later ones, so a pull request that never stops sending events is still looked at every ``delay``.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Hashable
from typing import Generic, TypeVar

K = TypeVar("K", bound=Hashable)


class Dirty(Generic[K]):
    """Keys waiting for a look, each one held by at most one worker, each one due ``delay`` seconds after it was first
    marked."""

    def __init__(self, delay: float = 0.0, clock: Callable[[], float] = time.monotonic) -> None:
        self._delay, self._clock = delay, clock
        self._due: dict[K, float] = {}  # in the order first marked
        self._busy: set[K] = set()
        self._busy_since: dict[K, float] = {}
        self._again: dict[K, float] = {}  # keys marked while a worker held them, and when they are due
        self._progress = clock()  # when a look last ended, or the start: a queue that is long is not one that is stuck
        self._closed = False
        self._cond = threading.Condition()

    def mark(self, key: K, delay: float | None = None) -> None:
        """Ask for a look. ``delay`` replaces the default wait for this mark (0: as soon as a worker is free); a key
        that is already waiting keeps the earlier of its two times."""
        with self._cond:
            due = self._clock() + (self._delay if delay is None else delay)
            waiting = self._again if key in self._busy else self._due
            if key not in waiting or due < waiting[key]:
                waiting[key] = due
                self._cond.notify()

    def take(self, timeout: float | None = None) -> K | None:
        """The first key that is due and no worker holds, now held by the caller until ``done``; None when closed or
        after ``timeout``."""
        with self._cond:
            deadline = None if timeout is None else self._clock() + timeout
            while not self._closed:
                now = self._clock()
                ready = next((key for key, due in self._due.items() if due <= now), None)
                if ready is not None:
                    del self._due[ready]
                    self._busy.add(ready)
                    self._busy_since[ready] = now
                    return ready
                left = None if deadline is None else deadline - now
                if left is not None and left <= 0:
                    return None
                until_due = min(self._due.values()) - now if self._due else None
                waits = [w for w in (left, until_due) if w is not None]
                self._cond.wait(min(waits) if waits else None)
            return None

    def done(self, key: K) -> None:
        with self._cond:
            self._progress = self._clock()
            self._busy.discard(key)
            self._busy_since.pop(key, None)
            if key in self._again:
                due = self._again.pop(key)
                self._due[key] = min(due, self._due.get(key, due))
                self._cond.notify()

    def close(self) -> None:
        with self._cond:
            self._closed = True
            self._cond.notify_all()

    def oldest_wait(self) -> float:
        """How long the key that has waited longest has been due without a worker taking it: 0 when nothing is due. It
        grows when the workers are stuck or too few."""
        with self._cond:
            now = self._clock()
            due = [d for d in self._due.values() if d <= now]
            return now - min(due) if due else 0.0

    def quiet_for(self) -> float:
        """How long since a look last ended (since the start when none has): the workers are alive while it is short,
        however many keys wait."""
        with self._cond:
            return self._clock() - self._progress

    def longest_busy(self) -> float:
        """How long the look that has gone on longest has been going: a look is seconds, so minutes means stuck."""
        with self._cond:
            now = self._clock()
            return max((now - since for since in self._busy_since.values()), default=0.0)

    def pending(self) -> int:
        """How many keys wait for a look (due or not)."""
        with self._cond:
            return len(self._due)


def run_worker(dirty: Dirty[K], handle: Callable[[K], None], on_error: Callable[[K, Exception], None]) -> None:
    """Take keys until the set is closed. A failure is reported and the key is let go: the next event or the sweep
    brings it back, which is the only retry there is."""
    while (key := dirty.take()) is not None:
        try:
            handle(key)
        except Exception as exc:  # noqa: BLE001 - one pull request's failure must not stop the worker
            on_error(key, exc)
        finally:
            dirty.done(key)


def start_workers(
    dirty: Dirty[K], count: int, handle: Callable[[K], None], on_error: Callable[[K, Exception], None]
) -> list[threading.Thread]:
    threads = [
        threading.Thread(target=run_worker, args=(dirty, handle, on_error), name=f"reconcile-{i}", daemon=True)
        for i in range(count)
    ]
    for thread in threads:
        thread.start()
    return threads
