"""Webhook deliveries the service missed while it was down, asked for again when it starts.

GitHub does not send a delivery again that failed (the endpoint was down, or answered 5xx), but it keeps the last days
of them and lets the app list them and ask for one again. The sweep catches up on what changed on the pull requests;
this brings back the events themselves, such as a job that ended and a review. A delivery that was answered 2xx, by
this instance or another, is never asked for again, and what is asked for again carries its old delivery id, so a
delivery that turns out to have been handled is dropped by the service like any repeated one.

The client used here is the app's own (a signed token, not an installation's), and it may do two things only.
"""

from __future__ import annotations

import re
import threading
import time
from collections.abc import Callable, Mapping
from datetime import datetime
from typing import Any

from osac_ci.github.api import GitHubClient, GitHubError, Response

LIST = "/app/hook/deliveries"
_AGAIN = re.compile(r"/app/hook/deliveries/[0-9]+/attempts")
_NEXT = re.compile(r'<[^>]*[?&]cursor=([^&>]+)[^>]*>;\s*rel="next"')
PAGES_MAX = 20  # 100 deliveries a page: the last two thousand at most
AGAIN_MAX = 500  # deliveries asked for again at one start


class AppOnly:
    """The app's client, allowed to list its deliveries and to ask for one again, and nothing else."""

    def __init__(self, inner: GitHubClient) -> None:
        self._inner = inner

    def request(self, method: str, path: str, *, params: Mapping[str, str] | None = None, body: Any = None) -> Response:
        if not ((method == "GET" and path == LIST) or (method == "POST" and _AGAIN.fullmatch(path))):
            raise GitHubError(0, f"the replay may not {method} {path}")
        return self._inner.request(method, path, params=params, body=body)


def _epoch(value: object) -> float | None:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def missed(client: GitHubClient, since: float) -> list[Mapping[str, Any]]:
    """The deliveries since ``since`` that no attempt answered 2xx, oldest first, one per delivery id."""
    seen: dict[str, Mapping[str, Any]] = {}
    answered: set[str] = set()
    cursor = ""
    for _ in range(PAGES_MAX):
        params = {"per_page": "100", **({"cursor": cursor} if cursor else {})}
        answer = client.request("GET", LIST, params=params)
        if answer.status != 200 or not isinstance(answer.data, list):
            raise GitHubError(answer.status, f"GET {LIST}")
        oldest = None
        for item in answer.data:
            at = _epoch(item.get("delivered_at")) if isinstance(item, Mapping) else None
            if at is None or not isinstance(item.get("id"), int):
                continue
            oldest = at if oldest is None else min(oldest, at)
            if at < since:
                continue
            guid = str(item.get("guid") or item["id"])
            if isinstance(item.get("status_code"), int) and 200 <= item["status_code"] < 300:
                answered.add(guid)
            else:
                seen[guid] = item  # any attempt of the delivery asks for the same one again
        found = _NEXT.search(answer.headers.get("link", ""))
        if not found or oldest is None or oldest < since:
            break
        cursor = found.group(1)
    left = [item for guid, item in seen.items() if guid not in answered]
    return sorted(left, key=lambda i: _epoch(i.get("delivered_at")) or 0.0)


def replay_in_passes(
    stop: threading.Event,
    client: Callable[[], GitHubClient],
    hours: float,
    delay: float,
    say: Callable[..., None],
    now: Callable[[], float] = time.time,
    passes: int = 2,
) -> None:
    """Ask for the missed deliveries ``delay`` seconds after the start, and again ``2 * delay`` later. A task that has
    just started is not yet routed to by the load balancer (its health check needs a minute): what is sent again at
    once is refused again, and the second pass asks for those."""
    for n in range(passes):
        if stop.wait(delay if n == 0 else 2 * delay):
            return
        replay(client(), now() - hours * 3600, say)


def replay(client: GitHubClient, since: float, say: Callable[..., None]) -> int:
    """Ask GitHub to send again every delivery since ``since`` that failed. Returns how many it asked for."""
    try:
        todo = missed(client, since)[:AGAIN_MAX]
    except GitHubError as exc:
        say("replay-error", error=str(exc))
        return 0
    asked = 0
    for item in todo:
        try:
            answer = client.request("POST", f"{LIST}/{int(item['id'])}/attempts")
        except GitHubError as exc:
            say("replay-error", delivery=item.get("guid"), error=str(exc))
            continue
        if answer.status in (200, 202):
            asked += 1
        else:
            say("replay-error", delivery=item.get("guid"), status=answer.status)
    say("replayed", found=len(todo), asked=asked)
    return asked
