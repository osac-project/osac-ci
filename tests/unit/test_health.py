"""A service that is stuck must say so, so that whatever supervises it replaces it: the load balancer's health check
fails and ECS starts another task, or the container's health check restarts it. A crash is the easy case (the process is
gone); the one to catch is the process that is up, answers `/healthz`, and does nothing."""

from __future__ import annotations

import http.client
import json
import threading
from http.server import ThreadingHTTPServer
from typing import Any

import pytest
from test_scale import World

from osac_ci.service import server, work

pytestmark = pytest.mark.unit


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def test_the_queue_knows_how_long_a_key_has_waited_and_how_long_a_look_has_gone_on() -> None:
    clock = Clock()
    dirty: work.Dirty[str] = work.Dirty(0.0, clock)
    assert dirty.oldest_wait() == 0.0 and dirty.longest_busy() == 0.0
    dirty.mark("a")
    clock.now += 30
    dirty.mark("b")
    assert dirty.oldest_wait() == 30.0, "a has waited since it was marked"
    assert dirty.take(0) == "a"
    clock.now += 10
    assert dirty.longest_busy() == 10.0 and dirty.oldest_wait() == 10.0, "b is next, due 10 s ago"
    dirty.done("a")
    assert dirty.longest_busy() == 0.0


def test_a_key_that_is_not_due_yet_has_not_waited() -> None:
    clock = Clock()
    dirty: work.Dirty[str] = work.Dirty(0.0, clock)
    dirty.mark("later", 60)
    clock.now += 30
    assert dirty.oldest_wait() == 0.0
    clock.now += 40
    assert dirty.oldest_wait() == 10.0


def test_the_service_is_healthy_while_looks_are_short_and_the_queue_is_short() -> None:
    world = World()
    ok, state = world.service.health()
    assert ok and state["why"] == [] and state["pending"] == 0


def test_a_look_that_never_ends_makes_the_service_unhealthy() -> None:
    world = World()
    clock = world.clock
    world.service.dirty._clock = clock
    world.service.dirty.mark(("pr", "o/r", 4))
    assert world.service.dirty.take(0) == ("pr", "o/r", 4)  # a worker takes it and never comes back
    clock.advance(299)
    assert world.service.health()[0] is True
    clock.advance(2)
    ok, state = world.service.health()
    assert not ok and any("a look has gone on for 301s" in w for w in state["why"])
    world.service.dirty.done(("pr", "o/r", 4))
    world.service._swept = clock.now
    assert world.service.health()[0] is True


def test_a_pull_request_that_waits_for_a_worker_for_minutes_makes_it_unhealthy() -> None:
    world = World()
    clock = world.clock
    world.service.dirty._clock = clock
    world.service.dirty.mark(("pr", "o/r", 4))
    clock.advance(301)
    world.service._swept = clock.now
    ok, state = world.service.health()
    assert not ok and any("has waited 301s for a look and none has ended for 301s" in w for w in state["why"])


def test_a_long_queue_that_the_workers_are_working_through_is_not_stuck() -> None:
    """After a start the pull requests of the last day are all due at once: the oldest waits many minutes while the
    workers go through them. The load balancer must not replace a task for that, or it never gets through them."""
    world = World()
    clock = world.clock
    dirty = world.service.dirty
    dirty._clock = clock
    for number in range(100):
        dirty.mark(("pr", "o/r", number))
    for _ in range(40):  # a look ends every 10 s: 400 s, longer than the limit, and the oldest still waits
        key = dirty.take(0)
        assert key is not None
        clock.advance(10)
        dirty.done(key)
        world.service._swept = clock.now
    ok, state = world.service.health()
    assert ok and state["pending"] == 60 and state["oldest_wait"] > 300, state
    clock.advance(301)  # the workers stop ending looks: now it is stuck
    world.service._swept = clock.now
    ok, state = world.service.health()
    assert not ok and any("none has ended for 301s" in w for w in state["why"])


def test_a_sweep_that_has_not_ended_for_several_rounds_makes_it_unhealthy() -> None:
    world = World()
    limit = 3 * world.service.config.sweep_seconds + world.service.config.stuck_seconds
    world.clock.advance(limit - 1)
    assert world.service.health()[0] is True
    world.clock.advance(2)
    ok, state = world.service.health()
    assert not ok and any("the sweep has not ended" in w for w in state["why"])
    world.service.sweep()
    assert world.service.health()[0] is True, "a sweep that ends is a service that is alive"


def test_the_metrics_are_prometheus_text_with_the_counts_of_what_was_logged() -> None:
    world = World()
    world.service._say("held", key=["pr"])
    world.service._say("held", key=["pr"])
    world.service._say("error", key=["pr"], error="x")
    text = world.service.metrics()
    assert "autopilot_healthy 1\n" in text and "autopilot_pending 0\n" in text
    assert 'autopilot_events_total{kind="held"} 2\n' in text and 'autopilot_events_total{kind="error"} 1\n' in text
    assert "# TYPE autopilot_github_requests_total counter" in text and text.endswith("\n")
    assert all(line.startswith(("#", "autopilot_")) for line in text.splitlines())


def test_the_budget_shows_in_the_metrics_once_github_has_said_it() -> None:
    from osac_ci.github.api import Response

    world = World()
    assert "autopilot_rate_remaining" not in world.service.metrics().replace(
        "# TYPE autopilot_rate_remaining gauge", ""
    )
    world.service.meter.note(
        "o",
        "GET",
        Response(200, {}, {"x-ratelimit-remaining": "4321", "x-ratelimit-reset": str(int(world.clock.now + 600))}),
    )
    assert 'autopilot_rate_remaining{owner="o"} 4321' in world.service.metrics()


def test_the_endpoints_answer_200_when_healthy_503_when_stuck_and_metrics_as_text() -> None:
    world = World()
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.handler_for(world.service))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    port = httpd.server_address[1]

    def get(path: str) -> tuple[int, str, str]:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request("GET", path)
        answer = conn.getresponse()
        out = (answer.status, answer.getheader("Content-Type") or "", answer.read().decode())
        conn.close()
        return out

    try:
        status, _, body = get("/healthz")
        assert status == 200 and json.loads(body)["healthy"] is True
        status, kind, body = get("/metrics")
        assert status == 200 and kind.startswith("text/plain") and "autopilot_healthy 1" in body
        world.clock.advance(10_000)  # nothing swept for far too long
        status, _, body = get("/healthz")
        assert status == 503 and json.loads(body)["healthy"] is False
        assert get("/nothing")[0] == 404
    finally:
        httpd.shutdown()


def test_a_round_of_work_that_fails_does_not_end_the_rounds() -> None:
    stop = threading.Event()
    said: list[tuple[Any, ...]] = []
    calls = {"n": 0}

    def work_once() -> None:
        calls["n"] += 1
        if calls["n"] == 1:
            raise KeyError("boom")
        if calls["n"] == 3:
            stop.set()

    server.repeat(stop, "sweep", 0.001, work_once, lambda kind, **f: said.append((kind, f)))
    assert calls["n"] == 3, "the failed round was followed by two more"
    assert said == [("error", {"key": ["sweep"], "error": "KeyError: 'boom'"})]
