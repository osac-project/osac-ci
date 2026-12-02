"""The work of the service: a set of pull requests to look at again, and the workers that do it.

Because ``reconcile`` reads the whole state each time, ten events about one pull request need one look, not ten: an
event only marks the pull request dirty. A pull request is looked at by one worker at a time (two looks at once could
both act on the same state), and one marked again while it is being looked at is looked at once more afterwards, so the
last event is never lost.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Hashable
from typing import Generic, TypeVar

K = TypeVar("K", bound=Hashable)


class Dirty(Generic[K]):
    """Keys waiting for a look, in the order they were first marked, each one held by at most one worker."""

    def __init__(self) -> None:
        self._order: list[K] = []
        self._busy: set[K] = set()
        self._again: set[K] = set()
        self._closed = False
        self._cond = threading.Condition()

    def mark(self, key: K) -> None:
        with self._cond:
            if key in self._busy:
                self._again.add(key)
            elif key not in self._order:
                self._order.append(key)
                self._cond.notify()

    def take(self, timeout: float | None = None) -> K | None:
        """The first key no worker holds, now held by the caller until ``done``; None when closed or after
        ``timeout``."""
        with self._cond:
            while not self._closed:
                if self._order:
                    key = self._order.pop(0)
                    self._busy.add(key)
                    return key
                if not self._cond.wait(timeout):
                    return None
            return None

    def done(self, key: K) -> None:
        with self._cond:
            self._busy.discard(key)
            if key in self._again:
                self._again.discard(key)
                self._order.append(key)
                self._cond.notify()

    def close(self) -> None:
        with self._cond:
            self._closed = True
            self._cond.notify_all()

    def pending(self) -> int:
        with self._cond:
            return len(self._order)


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
