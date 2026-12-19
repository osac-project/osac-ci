"""The service on a repository with hundreds of open pull requests: the hourly request budget of the app is what limits
it, not the deliveries. Every behaviour here exists to spend fewer requests without looking at a pull request later than
before: a burst of events is one look, the sweep looks only at what changed, a lookup that never changes is made once,
and when the budget runs low the sweeps wait before the events do."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import pytest
from test_service import CONFIG, FAKE_WEBHOOK_SECRET, SHA, deliver, repo

from osac_ci.github.api import GitHubError, Response
from osac_ci.service import server, work
from osac_ci.service.config import parse_config
from osac_ci.service.meter import Meter, Metered

pytestmark = pytest.mark.unit

NOW = 1_780_000_000.0


class Clock:
    def __init__(self, now: float = NOW) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def stamp(clock: Clock, seconds_ago: float) -> str:
    from datetime import UTC, datetime

    return datetime.fromtimestamp(clock.now - seconds_ago, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


# the wait before a look ----------------------------------------------------------------------------------------------


def test_a_key_is_given_out_when_it_is_due_and_not_before() -> None:
    clock = Clock()
    dirty: work.Dirty[str] = work.Dirty(5.0, clock)
    dirty.mark("a")
    assert dirty.pending() == 1 and dirty.take(0) is None, "waits its 5 seconds"
    clock.advance(4.9)
    assert dirty.take(0) is None
    clock.advance(0.2)
    assert dirty.take(0) == "a" and dirty.pending() == 0


def test_more_events_do_not_push_the_look_back_and_an_earlier_one_pulls_it_forward() -> None:
    clock = Clock()
    dirty: work.Dirty[str] = work.Dirty(5.0, clock)
    dirty.mark("a")
    clock.advance(4)
    dirty.mark("a")  # a pull request that never stops sending events is still looked at every 5 seconds
    clock.advance(1.1)
    assert dirty.take(0) == "a"
    dirty.done("a")
    dirty.mark("b")
    dirty.mark("b", 0)
    assert dirty.take(0) == "b", "a mark with no wait takes the key's time forward"


def test_an_event_during_a_look_brings_one_more_look_after_the_wait() -> None:
    clock = Clock()
    dirty: work.Dirty[str] = work.Dirty(5.0, clock)
    dirty.mark("a", 0)
    assert dirty.take(0) == "a"
    dirty.mark("a")
    dirty.mark("a")
    dirty.done("a")
    assert dirty.take(0) is None
    clock.advance(5)
    assert dirty.take(0) == "a" and dirty.take(0) is None


def test_a_key_marked_for_later_while_a_worker_holds_it_is_not_given_out_before_then() -> None:
    """A look put off (the budget is out) marks its own key while it is still held: the wait must survive ``done``, or
    the worker would take the key again at once and never stop."""
    clock = Clock()
    dirty: work.Dirty[str] = work.Dirty(0.0, clock)
    dirty.mark("a")
    assert dirty.take(0) == "a"
    dirty.mark("a", 60)
    dirty.done("a")
    assert dirty.take(0) is None
    clock.advance(61)
    assert dirty.take(0) == "a"


def test_the_key_that_is_due_is_given_out_before_one_that_is_not() -> None:
    clock = Clock()
    dirty: work.Dirty[str] = work.Dirty(5.0, clock)
    dirty.mark("later")
    clock.advance(3)
    dirty.mark("now", 0)
    assert dirty.take(0) == "now" and dirty.take(0) is None


# the meter -----------------------------------------------------------------------------------------------------------


def answer(remaining: int, reset: float, status: int = 200, **more: str) -> Response:
    headers = {"x-ratelimit-remaining": str(remaining), "x-ratelimit-reset": str(int(reset)), **more}
    return Response(status, {}, headers)


def test_the_meter_keeps_the_budget_github_reports_for_each_bucket_and_counts_requests() -> None:
    clock = Clock()
    meter = Meter(clock)
    meter.note("o", "GET", answer(4000, NOW + 600))
    meter.note("o", "POST", answer(4999, NOW + 600, **{"x-ratelimit-resource": "graphql"}))
    meter.note("o", "GET", Response(200, {}, {}))  # an answer without the headers changes nothing
    assert meter.remaining("o") == 4000 and meter.remaining("o", "graphql") == 4999
    assert meter.remaining("other") is None and meter.total() == 3
    clock.advance(601)
    assert meter.remaining("o") is None, "the budget was given back: the old figure says nothing"


def test_the_meter_says_to_wait_until_the_budget_comes_back_or_for_as_long_as_github_asks() -> None:
    clock = Clock()
    meter = Meter(clock)
    assert meter.pause("o") == 0
    meter.note("o", "GET", answer(40, NOW + 600))
    assert meter.pause("o", floor=50) == 600 and meter.pause("o", floor=10) == 0
    clock.advance(600)
    assert meter.pause("o", floor=50) == 0
    meter.note("o", "GET", Response(403, {}, {"retry-after": "30"}))
    assert meter.pause("o") == 30, "a secondary limit: GitHub names the wait"
    assert meter.pause("another-owner") == 0


def test_a_retry_after_on_an_answer_that_worked_does_not_stop_anything() -> None:
    meter = Meter(Clock())
    meter.note("o", "GET", Response(200, {}, {"retry-after": "30"}))
    assert meter.pause("o") == 0


def test_a_header_that_is_not_a_number_is_ignored() -> None:
    meter = Meter(Clock())
    meter.note("o", "GET", Response(200, {}, {"x-ratelimit-remaining": "²", "x-ratelimit-reset": "x"}))
    assert meter.remaining("o") is None


def test_every_request_of_a_client_is_counted_for_its_owner() -> None:
    class Inner:
        def request(self, method: str, path: str, **kw: Any) -> Response:
            return answer(10, NOW + 100)

    class Clients:
        def client_for(self, name: str) -> Any:
            return Inner()

    meter = Meter(Clock())
    clients = Metered(Clients(), meter)  # type: ignore[arg-type]
    clients.client_for("acme/one").request("GET", "/x")
    clients.client_for("acme/two").request("GET", "/y")
    assert meter.requests["GET acme"] == 2 and meter.remaining("acme") == 10
    with pytest.raises(ValueError):
        clients.client_for("not a repository")


# the service ---------------------------------------------------------------------------------------------------------


class Gh:
    """GitHub, as far as the sweeps and lookups of the service go, counting what it was asked."""

    def __init__(self, clock: Clock) -> None:
        self.clock = clock
        self.pulls: list[dict[str, Any]] = []
        self.runs: dict[int, dict[str, Any]] = {}
        self.calls: list[str] = []
        self.left: int | None = None  # the budget to report on every answer

    def headers(self) -> dict[str, str]:
        if self.left is None:
            return {}
        return {"x-ratelimit-remaining": str(self.left), "x-ratelimit-reset": str(int(self.clock.now + 1800))}

    def request(self, method: str, path: str, *, params: Mapping[str, str] | None = None, body: Any = None) -> Response:
        self.calls.append(f"{method} {path}")
        head = self.headers()
        if method == "GET" and path == "/repos/o/r/pulls":
            return Response(200, self.pulls, head)
        if method == "GET" and path == "/repos/o/r":
            return Response(200, {"default_branch": "main"}, head)
        if method == "GET" and path.startswith("/repos/o/r/commits/"):
            sha = path.split("/")[5]
            found = [
                {"number": p["number"], "state": "open", "base": {"repo": {"full_name": "o/r"}}}
                for p in self.pulls
                if p["head"]["sha"] == sha
            ]
            return Response(200, found, head)
        if method == "GET" and path.startswith("/repos/o/r/actions/runs/"):
            return Response(200, self.runs[int(path.rsplit("/", 1)[1])], head)
        if method == "POST" and path == "/graphql":
            return Response(200, {"data": {"repository": {"mergeQueue": {"entries": {"nodes": []}}}}}, head)
        raise AssertionError(f"unexpected {method} {path}")

    def client_for(self, name: str) -> Any:
        return self


class Plan:
    def __init__(self, number: int, sha: str, ci: str, e2e: str) -> None:
        self.number, self.head_sha, self.e2e, self.start, self.open = number, sha, e2e, (), True
        self.ci = type("Ci", (), {"state": ci})()

    def as_dict(self) -> dict[str, Any]:
        return {"pr": self.number}


class NoPolicies:
    """The policy the service reads, reduced to what a look asks of it: the flakes setting."""

    def __init__(self, flakes: Any = None) -> None:
        self.flakes = flakes

    def get(self, *_args: Any) -> Any:
        return self


class World:
    def __init__(self, debounce: float = 0, extra: str = "", comment: bool = False, flakes: Any = None) -> None:
        self.clock = Clock()
        self.gh = Gh(self.clock)
        self.said: list[dict[str, Any]] = []
        self.looks: list[int] = []
        self.states: dict[int, tuple[str, str]] = {}  # number -> (ci, e2e) the fake look reports
        self.service = server.Service(
            parse_config(
                CONFIG.replace("\ndebounce_seconds: 0\n", f"\ndebounce_seconds: {debounce}\n").replace(
                    "o/r: {}", "o/r: {comment: true}" if comment else "o/r: {}"
                )
                + extra
            ),
            FAKE_WEBHOOK_SECRET,
            self.gh,  # type: ignore[arg-type]
            policies=NoPolicies(flakes),  # type: ignore[arg-type]
            reconcile_fn=self.reconcile,
            apply_fn=lambda *a, **k: (),
            say=lambda kind, **f: self.said.append({"kind": kind, **f}),
            clock=self.clock,
        )

    def reconcile(self, _client: Any, name: str, number: int, *_a: Any, **_k: Any) -> Plan:
        self.looks.append(number)
        sha = next((p["head"]["sha"] for p in self.gh.pulls if p["number"] == number), SHA)
        return Plan(number, sha, *self.states.get(number, ("passed", "pending")))

    def pull(self, number: int, sha: str, updated_ago: float = 10_000) -> None:
        self.gh.pulls.append({"number": number, "head": {"sha": sha}, "updated_at": stamp(self.clock, updated_ago)})

    def work(self) -> None:
        """What the workers do: look at every key that is due."""
        while (key := self.service.dirty.take(0)) is not None:
            try:
                self.service.handle(key)
            finally:
                self.service.dirty.done(key)

    def settle(self, seconds: float = 400) -> None:
        for _ in range(int(seconds / 5)):
            self.work()
            self.clock.advance(5)
        self.work()


def sha_of(n: int) -> str:
    return f"{n:040x}"


def test_a_restart_looks_at_every_open_pull_request_once_spread_over_the_sweep() -> None:
    world = World()
    for n in range(1, 11):
        world.pull(n, sha_of(n))
    world.service.sweep()
    world.work()
    assert len(world.looks) == 1, "only the first is due at once"
    world.settle(160)
    assert sorted(world.looks) == list(range(1, 11)), "each one once, within half a sweep"


def test_a_pull_request_that_has_not_changed_is_not_looked_at_again_by_the_sweeps() -> None:
    world = World()
    world.pull(1, sha_of(1))
    world.service.sweep()
    world.settle()
    assert world.looks == [1]
    for _ in range(11):  # an hour of sweeps
        world.clock.advance(300)
        world.service.sweep()
        world.work()
    assert world.looks == [1], "nothing changed, nothing is in flight: no look"
    listing = [c for c in world.gh.calls if c == "GET /repos/o/r/pulls"]
    assert len(listing) == 12, "a sweep is one list request for a hundred pull requests"


@pytest.mark.parametrize(
    ("what", "change"),
    [
        ("a push", lambda w: w.gh.pulls[0].update(head={"sha": sha_of(99)})),
        ("a change after the look", lambda w: w.gh.pulls[0].update(updated_at=stamp(w.clock, 1))),
    ],
)
def test_a_pull_request_that_changed_since_its_look_is_looked_at_again(what: str, change: Any) -> None:
    world = World()
    world.pull(1, sha_of(1))
    world.service.sweep()
    world.settle()
    world.clock.advance(300)
    change(world)
    world.service.sweep()
    world.settle()
    assert world.looks == [1, 1], what


def test_a_pull_request_updated_before_its_look_is_covered_by_it() -> None:
    """The look read the pull request after the update: looking again would only repeat it. An event that arrived
    during the 5 seconds between them is looked at once more, since the clocks of GitHub and the service may differ."""
    world = World()
    world.pull(1, sha_of(1), updated_ago=60)
    world.service.sweep()
    world.settle()
    world.gh.pulls[0]["updated_at"] = stamp(world.clock, 600)  # before the look, which started 400 seconds ago
    world.clock.advance(300)
    world.service.sweep()
    world.settle()
    assert world.looks == [1]


def test_a_pull_request_with_work_in_flight_is_looked_at_every_quarter_hour_and_others_every_six_hours() -> None:
    world = World()
    world.pull(1, sha_of(1))
    world.pull(2, sha_of(2))
    world.states = {1: ("running", "pending"), 2: ("passed", "pending")}
    world.service.sweep()
    world.settle()
    world.looks.clear()
    for _ in range(12):  # an hour, a sweep every five minutes
        world.clock.advance(300)
        world.service.sweep()
        world.work()
    assert world.looks.count(1) == 4 and world.looks.count(2) == 0, "every 15 minutes, only the one in flight"
    world.clock.advance(6 * 3600)
    world.service.sweep()
    world.settle(160)
    assert world.looks.count(2) == 1, "the net under everything"


def test_a_closed_pull_request_is_forgotten_by_the_sweep() -> None:
    world = World()
    world.pull(1, sha_of(1))
    world.service.sweep()
    world.settle()
    world.gh.pulls.clear()
    world.service.sweep()
    assert world.service._looked == {}


def test_a_look_that_an_event_asked_for_goes_on_when_the_budget_is_low_and_a_sweep_look_waits() -> None:
    world = World()
    world.gh.left = 900  # under the reserve of 1,000
    world.service.open_pulls("o/r")  # any answer tells the meter how much is left
    world.service._mark(("pr", "o/r", 1), background=True)
    world.service._mark(("pr", "o/r", 2))
    world.work()
    assert world.looks == [2], "the event's look goes on, the sweep's waits for the next sweep"
    assert any(s["kind"] == "held" and s["key"] == ["pr", "o/r", 1] for s in world.said)


def test_nothing_is_looked_at_below_the_floor_until_the_budget_is_given_back() -> None:
    world = World()
    world.gh.left = 10  # under the floor of 50
    world.service.open_pulls("o/r")
    world.service._mark(("pr", "o/r", 2))
    world.work()
    assert world.looks == [], "held back"
    assert world.service.dirty.pending() == 1, "and asked for again, after the reset"
    world.gh.left = None
    world.clock.advance(1801)
    world.work()
    assert world.looks == [2], "the budget is back: the look is made, as the event's own"


def test_a_refusal_for_asking_too_much_asks_again_after_the_wait_github_names() -> None:
    world = World()
    world.service.meter.note("o", "GET", Response(403, {}, {"retry-after": "120"}))
    world.service.failed(("pr", "o/r", 5), GitHubError(403, "GET /repos/o/r/pulls/5"))
    assert world.service.dirty.pending() == 1
    world.work()
    assert world.looks == []
    world.clock.advance(125)
    world.service.meter.note("o", "GET", answer(5000, world.clock.now + 3000))
    world.work()
    assert world.looks == [5]
    world.service.failed(("pr", "o/r", 6), GitHubError(500, "boom"))
    assert world.service.dirty.pending() == 0, "another failure is left to the next event or sweep"


def test_a_run_is_named_once_and_its_later_jobs_cost_nothing() -> None:
    world = World()
    world.gh.runs[7] = {"display_title": "Autopilot E2E · #5 · " + SHA, "head_sha": SHA}
    job = {**repo(workflow_job={"head_sha": SHA, "run_id": 7}), "action": "completed"}
    assert deliver(world.service, "workflow_job", job, "d1") == 202
    world.work()
    assert [c for c in world.gh.calls if "/actions/runs/7" in c] == ["GET /repos/o/r/actions/runs/7"]
    assert world.looks == [5]
    world.settle(10)
    assert deliver(world.service, "workflow_job", job, "d2") == 202
    assert world.service.dirty.pending() == 1
    world.work()
    assert len([c for c in world.gh.calls if "/actions/runs/7" in c]) == 1, "the run is not read again"
    assert world.looks == [5, 5]


def test_the_pull_requests_of_a_commit_are_one_request_and_then_none() -> None:
    world = World()
    world.pull(4, SHA)
    job = {**repo(workflow_job={"head_sha": SHA}), "action": "completed"}
    assert deliver(world.service, "workflow_job", job, "d1") == 202
    world.work()
    assert [c for c in world.gh.calls if "/commits/" in c] == [f"GET /repos/o/r/commits/{SHA}/pulls"]
    assert "GET /repos/o/r/pulls" not in world.gh.calls, "not a listing of every open pull request"
    assert world.looks == [4]
    assert deliver(world.service, "workflow_job", job, "d2") == 202
    world.work()
    assert len([c for c in world.gh.calls if "/commits/" in c]) == 1, "remembered"
    assert world.looks == [4, 4]


def test_a_commit_the_sweep_has_seen_needs_no_request_at_all() -> None:
    world = World()
    world.pull(4, SHA)
    world.service.sweep()
    world.settle(160)
    world.gh.calls.clear()
    job = {**repo(workflow_job={"head_sha": SHA}), "action": "completed"}
    assert deliver(world.service, "workflow_job", job, "d1") == 202
    world.work()
    assert not [c for c in world.gh.calls if "/commits/" in c]


def test_the_default_branch_is_read_once_in_ten_minutes() -> None:
    world = World()
    for _ in range(5):
        assert world.service.default_branch("o/r") == "main"
    assert world.gh.calls.count("GET /repos/o/r") == 1
    world.clock.advance(601)
    world.service.default_branch("o/r")
    assert world.gh.calls.count("GET /repos/o/r") == 2


def test_the_lookups_that_are_kept_are_bounded() -> None:
    world = World()
    for n in range(server.LOOKUPS_KEPT + 10):
        world.service._remember(world.service._run_keys, ("o/r", n), ("pr", "o/r", 1))
    assert len(world.service._run_keys) == server.LOOKUPS_KEPT
    assert ("o/r", 0) not in world.service._run_keys and ("o/r", server.LOOKUPS_KEPT + 9) in world.service._run_keys


def test_a_burst_of_events_for_one_pull_request_is_one_look() -> None:
    world = World(debounce=2)
    for i in range(20):
        deliver(world.service, "pull_request", repo(pull_request={"number": 7}), f"d{i}")
    world.work()
    assert world.looks == [], "the burst waits its 2 seconds"
    world.clock.advance(2)
    world.work()
    assert world.looks == [7], "and is one look"


@pytest.mark.parametrize("event", ["workflow_job", "check_run", "check_suite"])
def test_only_the_end_of_a_job_or_check_starts_a_look_unless_the_settings_say_all(event: str) -> None:
    started = {
        **repo(**{event: {"head_sha": SHA, "run_id": 7, "pull_requests": [{"number": 4}]}}),
        "action": "in_progress",
    }
    ended = {**started, "action": "completed"}
    world = World()
    assert deliver(world.service, event, started, "d1") == 202
    assert world.service.dirty.pending() == 0 and world.said[-1]["kind"] == "ignored"
    assert deliver(world.service, event, ended, "d2") == 202
    assert world.service.dirty.pending() == 1
    every = World()
    every.service.config = every.service.config.model_copy(update={"job_events": "all"})
    assert deliver(every.service, event, started, "d3") == 202
    assert every.service.dirty.pending() == 1


def test_a_pull_request_event_is_not_filtered_by_the_job_setting() -> None:
    world = World()
    assert deliver(world.service, "pull_request", {**repo(pull_request={"number": 4}), "action": "opened"}) == 202
    assert world.service.dirty.pending() == 1


def completed_job(run_id: int, conclusion: str, sha: str = SHA) -> dict[str, Any]:
    job = {"head_sha": sha, "run_id": run_id, "conclusion": conclusion}
    return {**repo(workflow_job=job), "action": "completed"}


def test_a_plain_ci_job_that_succeeds_waits_for_the_end_of_its_run_but_a_failure_does_not() -> None:
    world = World()
    world.gh.runs[7] = {"display_title": "CI", "head_sha": SHA}
    world.pull(4, SHA)
    assert deliver(world.service, "workflow_job", completed_job(7, "success"), "d1") == 202
    assert world.service.dirty.pending() == 1, "the first job of a run is looked at: it is how the run is learned"
    world.work()
    for i, outcome in enumerate(("success", "success", "skipped")):
        assert deliver(world.service, "workflow_job", completed_job(7, outcome), f"s{i}") == 202
    assert world.service.dirty.pending() == 0, "the run is known to be plain CI: its jobs that succeed decide nothing"
    assert deliver(world.service, "workflow_job", completed_job(7, "failure"), "f1") == 202
    assert world.service.dirty.pending() == 1, "a failure is decisive: fail fast"
    assert deliver(world.service, "workflow_job", completed_job(7, "cancelled"), "c1") == 202


def test_the_jobs_of_an_e2e_run_of_the_service_always_start_a_look() -> None:
    world = World()
    world.gh.runs[8] = {"display_title": "Autopilot E2E · #5 · " + SHA, "head_sha": SHA}
    assert deliver(world.service, "workflow_job", completed_job(8, "success"), "d1") == 202
    world.work()
    assert deliver(world.service, "workflow_job", completed_job(8, "success"), "d2") == 202
    assert world.service.dirty.pending() == 1, "each suite's line is written as its job ends"


def test_the_settings_all_and_completed_look_at_every_end() -> None:
    for mode, expected in (("all", 1), ("completed", 1)):
        world = World()
        world.service.config = world.service.config.model_copy(update={"job_events": mode})
        world.gh.runs[7] = {"display_title": "CI", "head_sha": SHA}
        world.pull(4, SHA)
        deliver(world.service, "workflow_job", completed_job(7, "success"), "d1")
        world.work()
        deliver(world.service, "workflow_job", completed_job(7, "success"), "d2")
        assert world.service.dirty.pending() == expected, mode


def test_job_events_wait_longer_than_what_people_do() -> None:
    world = World()
    world.service.config = world.service.config.model_copy(update={"job_debounce_seconds": 20, "debounce_seconds": 2})
    world.service.dirty._delay = 2  # what the service built from the settings above
    deliver(world.service, "workflow_job", completed_job(7, "failure"), "j1")
    deliver(world.service, "pull_request", {**repo(pull_request={"number": 9}), "action": "opened"}, "p1")
    world.clock.advance(3)
    taken = world.service.dirty.take(0)
    assert taken == ("pr", "o/r", 9), "the review or push is looked at after 2 seconds"
    assert world.service.dirty.take(0) is None
    world.clock.advance(18)
    assert world.service.dirty.take(0) is not None, "the job after 20"


def test_after_a_start_what_changed_in_the_last_day_is_looked_at_first_and_the_rest_over_the_full_sweep() -> None:
    world = World()
    world.pull(1, sha_of(1), updated_ago=3600)  # changed an hour ago
    world.pull(2, sha_of(2), updated_ago=10 * 86_400)  # ten days ago
    world.pull(3, sha_of(3), updated_ago=10 * 86_400)
    world.service.sweep()
    world.settle(160)
    assert world.looks == [1], "the recent one at once, the old ones when their time in the six hours comes"
    world.clock.advance(6 * 3600)
    world.service.sweep()
    world.settle(160)
    assert sorted(set(world.looks)) == [1, 2, 3], "within the full sweep, every one has had its look"
