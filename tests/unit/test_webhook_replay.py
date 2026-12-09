"""Deliveries missed while the service was down are asked for again, once, oldest first, and only the missed ones."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import pytest

from osac_ci.github.api import GitHubError, Response
from osac_ci.service import replay

pytestmark = pytest.mark.unit
SINCE = 1_780_000_000.0


def at(seconds: float) -> str:
    from datetime import UTC, datetime

    return datetime.fromtimestamp(SINCE + seconds, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def item(i: int, seconds: float, code: int, guid: str | None = None) -> dict[str, Any]:
    return {"id": i, "guid": guid or f"g{i}", "delivered_at": at(seconds), "status_code": code, "event": "workflow_job"}


class Hooks:
    """GitHub's list of the app's deliveries, newest first, in pages of ``per`` with a cursor in the Link header."""

    def __init__(self, items: list[dict[str, Any]], per: int = 100, again_status: int = 202) -> None:
        self.items = sorted(items, key=lambda i: i["delivered_at"], reverse=True)
        self.per, self.again_status = per, again_status
        self.asked: list[int] = []
        self.calls: list[str] = []

    def request(self, method: str, path: str, *, params: Mapping[str, str] | None = None, body: Any = None) -> Response:
        self.calls.append(f"{method} {path}")
        if method == "GET":
            start = int((params or {}).get("cursor", "0"))
            page = self.items[start : start + self.per]
            nxt = start + self.per
            link = {
                "link": f'<https://api.github.com/app/hook/deliveries?per_page={self.per}&cursor={nxt}>; rel="next"'
            }
            return Response(200, page, link if nxt < len(self.items) else {})
        self.asked.append(int(path.split("/")[-2]))
        return Response(self.again_status, {}, {})


def run(hooks: Hooks, since: float = SINCE) -> tuple[int, list[tuple[Any, ...]]]:
    said: list[tuple[Any, ...]] = []
    asked = replay.replay(hooks, since, lambda kind, **f: said.append((kind, f)))  # type: ignore[arg-type]
    return asked, said


def test_a_delivery_that_failed_is_asked_for_again_and_one_that_was_answered_is_not() -> None:
    hooks = Hooks([item(1, 10, 502), item(2, 20, 200), item(3, 30, 0), item(4, 40, 202), item(5, 50, 404)])
    asked, said = run(hooks)
    assert hooks.asked == [1, 3, 5] and asked == 3, "oldest first: 502, a refused connection (0), 404"
    assert said[-1] == ("replayed", {"found": 3, "asked": 3})


def test_a_delivery_that_failed_and_was_sent_again_with_success_is_not_asked_for_again() -> None:
    hooks = Hooks([item(1, 10, 503, "same"), item(2, 70, 200, "same"), item(3, 20, 503, "other")])
    run(hooks)
    assert hooks.asked == [3], "the first attempt of `same` failed, its redelivery was answered"


def test_a_delivery_that_failed_on_several_attempts_is_asked_for_once() -> None:
    hooks = Hooks([item(1, 10, 503, "same"), item(2, 30, 503, "same")])
    run(hooks)
    assert hooks.asked == [1]


def test_deliveries_before_the_time_asked_are_left_alone_and_the_listing_stops_there() -> None:
    hooks = Hooks([item(i, -100 - i, 503) for i in range(1, 6)] + [item(9, 5, 503)], per=2)
    run(hooks)
    assert hooks.asked == [9]
    assert len([c for c in hooks.calls if c.startswith("GET")]) <= 2, "no page read past the time asked for"


def test_every_page_is_read_until_the_time_asked_for() -> None:
    hooks = Hooks([item(i, i, 503) for i in range(1, 8)], per=3)
    run(hooks)
    assert hooks.asked == [1, 2, 3, 4, 5, 6, 7] and len([c for c in hooks.calls if c.startswith("GET")]) == 3


def test_no_more_than_the_limit_is_asked_for_at_one_start(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(replay, "AGAIN_MAX", 2)
    hooks = Hooks([item(i, i, 503) for i in range(1, 6)])
    assert run(hooks)[0] == 2 and hooks.asked == [1, 2]


def test_a_refusal_to_send_again_is_said_and_the_others_go_on() -> None:
    hooks = Hooks([item(1, 1, 503), item(2, 2, 503)], again_status=403)
    asked, said = run(hooks)
    assert asked == 0 and [s[0] for s in said] == ["replay-error", "replay-error", "replayed"]


def test_a_list_that_cannot_be_read_is_said_and_nothing_is_asked_for() -> None:
    class Broken:
        def request(self, method: str, path: str, **_: Any) -> Response:
            return Response(401, {"message": "Bad credentials"}, {})

    said: list[tuple[Any, ...]] = []
    assert replay.replay(Broken(), SINCE, lambda kind, **f: said.append((kind, f))) == 0  # type: ignore[arg-type]
    assert said[0][0] == "replay-error"


def test_items_that_are_not_deliveries_are_skipped() -> None:
    hooks = Hooks([item(1, 1, 503)])
    hooks.items += [{"id": "x"}, {"delivered_at": "not a time", "id": 3}, "text"]  # type: ignore[list-item]
    run(hooks)
    assert hooks.asked == [1]


@pytest.mark.parametrize(
    ("method", "path", "allowed"),
    [
        ("GET", "/app/hook/deliveries", True),
        ("POST", "/app/hook/deliveries/123/attempts", True),
        ("GET", "/app/hook/config", False),
        ("PATCH", "/app/hook/config", False),
        ("POST", "/app/installations/1/access_tokens", False),
        ("DELETE", "/app/hook/deliveries/123/attempts", False),
        ("POST", "/repos/o/r/issues/1/comments", False),
        ("POST", "/app/hook/deliveries/12/attempts/../../config", False),
    ],
)
def test_the_replay_client_may_list_deliveries_and_ask_for_one_again_and_nothing_else(
    method: str, path: str, allowed: bool
) -> None:
    sent: list[str] = []

    class Any200:
        def request(self, m: str, p: str, **_: Any) -> Response:
            sent.append(f"{m} {p}")
            return Response(200, [], {})

    client = replay.AppOnly(Any200())  # type: ignore[arg-type]
    if allowed:
        client.request(method, path)
        assert sent == [f"{method} {path}"]
    else:
        with pytest.raises(GitHubError):
            client.request(method, path)
        assert sent == []


def test_the_app_client_of_the_token_source_signs_with_the_app_key() -> None:
    from pathlib import Path

    from osac_ci.service.auth import AppTokens

    made: list[str] = []
    tokens = AppTokens(
        "123",
        Path("/k.pem"),
        now=lambda: 1_780_000_000.0,
        sign=lambda _p, _d: b"sig",
        http=lambda t: made.append(t) or t,  # type: ignore[arg-type,return-value]
    )
    assert tokens.as_app() == made[0] and made[0].count(".") == 2 and made[0].endswith(".c2ln")


def test_a_request_that_fails_in_transit_is_said_and_the_others_are_still_asked_for() -> None:
    hooks = Hooks([item(1, 1, 503), item(2, 2, 503), item(3, 3, 503)])
    real = hooks.request

    def flaky(method: str, path: str, **kw: Any) -> Response:
        if method == "POST" and "/2/" in path:
            raise GitHubError(0, "connection reset")
        return real(method, path, **kw)

    hooks.request = flaky  # type: ignore[method-assign]
    asked, said = run(hooks)
    assert asked == 2 and hooks.asked == [1, 3]
    assert ("replay-error", {"delivery": "g2", "error": "GitHub API error (HTTP 0): connection reset"}) in said


def test_the_replay_waits_after_the_start_and_asks_again_later_for_what_was_refused() -> None:
    import threading

    stop = threading.Event()
    waits: list[float] = []
    asked: list[float] = []

    class Stop:
        """The event of the service: it records how long each wait was and never says stop."""

        def wait(self, seconds: float) -> bool:
            waits.append(seconds)
            return False

    def make() -> Hooks:
        asked.append(len(asked))
        return Hooks([item(1, 1, 503)])

    said: list[tuple[Any, ...]] = []
    replay.replay_in_passes(Stop(), make, 6, 75, lambda kind, **f: said.append((kind, f)), now=lambda: SINCE + 10)  # type: ignore[arg-type]
    assert waits == [75, 150], "75 s after the start, then 150 s after that"
    assert len(asked) == 2, "two passes, each with a new client"
    assert said == [("replayed", {"found": 1, "asked": 1})] * 2, "the delivery 9 s old is inside the 6 hours asked for"
    assert not stop.is_set()


def test_a_service_that_stops_during_the_wait_asks_for_nothing() -> None:
    class StopAtOnce:
        def wait(self, seconds: float) -> bool:
            return True

    made: list[int] = []
    replay.replay_in_passes(StopAtOnce(), lambda: made.append(1) or Hooks([]), 6, 75, lambda *a, **k: None)  # type: ignore[arg-type,return-value]
    assert made == []
