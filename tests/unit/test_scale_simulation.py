"""A repository the size of osac, for two simulated hours: 294 open pull requests, about 105 workflow runs an hour
(measured on osac: 2,500 a day) of 6 jobs each, and the review and push events of people. GitHub is a fake that counts
every request and reports what is left of the app's 5,000 an hour, so the service runs with its real wait, sweeps,
caches and budget guard.

What it answers: how many requests an hour the service asks for, stage by stage, from the first version (every pull
request looked at every sweep, every job event a look, no wait, no caches) to the settings it ships with.

A look is 15 reads, as measured on osac (12 to 17): 10 of the pull request itself, its reviews, its files, the policy
and the teams (they change only when the pull request does), 3 of the checks and jobs of its commit (they change when a
job ends), and 2 of the E2E workflow's runs, which GitHub sends without an ETag (the service reads them once a look)."""

from __future__ import annotations

import random
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import pytest
from test_service import CONFIG, FAKE_WEBHOOK_SECRET, deliver, repo

from osac_ci.github.api import Response
from osac_ci.service import server
from osac_ci.service.config import parse_config
from osac_ci.service.etag import ConditionalClient, EtagCache

pytestmark = pytest.mark.unit

HOUR = 3600
BUDGET = 5000  # requests an hour of the app's installation token
SLOW, FAST, UNCACHEABLE = 10, 3, 1  # the reads of a look, by what changes them
PULLS = 294
ACTIVE = 40  # pull requests that have runs in an hour
RUNS_PER_HOUR = 105
JOBS_PER_RUN = 6
PEOPLE_EVENTS_PER_HOUR = 60  # reviews, pushes, comments on pull requests


def sha_of(n: int) -> str:
    return f"{n * 1000:040x}"


class Clock:
    def __init__(self) -> None:
        self.now = 1_780_000_000.0

    def __call__(self) -> float:
        return self.now


def iso(clock: Clock, ago: float = 0) -> str:
    return datetime.fromtimestamp(clock.now - ago, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class SimGh:
    """GitHub, counting. Every answer carries the budget left in the hour, as GitHub's own do, and a read that is asked
    again with the ETag it was given and has not changed is answered 304, which costs nothing."""

    def __init__(self, clock: Clock, budget: int) -> None:
        self.clock, self.budget = clock, budget
        self.started = clock.now
        self.pulls: dict[int, dict[str, Any]] = {}
        self.pr_version: dict[int, int] = {}  # changes when the pull request does
        self.job_version: dict[int, int] = {}  # changes when a job of its commit ends
        self.by_kind: dict[str, int] = {}
        self.per_hour: dict[int, int] = {}

    def hour(self) -> int:
        return int((self.clock.now - self.started) // HOUR)

    def headers(self) -> dict[str, str]:
        hour = self.hour()
        left = max(0, self.budget - self.per_hour.get(hour, 0))
        reset = self.started + (hour + 1) * HOUR
        return {
            "x-ratelimit-remaining": str(left),
            "x-ratelimit-reset": str(int(reset)),
            "x-ratelimit-resource": "core",
        }

    def request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, str] | None = None,
        body: Any = None,
        headers: Mapping[str, str] | None = None,
    ) -> Response:
        if path == "/graphql":
            empty = {"data": {"repository": {"mergeQueue": {"entries": {"nodes": []}}}}}
            return Response(200, empty, {"x-ratelimit-resource": "graphql"})
        etag = ""
        look = re.fullmatch(r"/repos/o/r/pulls/(\d+)/([sfu])(\d+)", path)
        if look:
            number, kind = int(look[1]), look[2]
            versions = {"s": self.pr_version, "f": self.job_version}
            etag = f'"{kind}{versions[kind].get(number, 0)}"' if kind in versions else ""
        name = (
            "list open pull requests" if path == "/repos/o/r/pulls"
            else "pulls of a commit" if "/commits/" in path
            else "read a run" if "/actions/runs/" in path
            else "repository" if path == "/repos/o/r"
            else "reads of a look"
        )  # fmt: skip
        if etag and (headers or {}).get("If-None-Match") == etag:
            return Response(304, None, {"etag": etag, **self.headers()})  # not modified: free
        self.by_kind[name] = self.by_kind.get(name, 0) + 1
        hour = self.hour()
        self.per_hour[hour] = self.per_hour.get(hour, 0) + 1
        head = {**self.headers(), **({"etag": etag} if etag else {})}
        if path == "/repos/o/r/pulls":
            pulls = sorted(self.pulls.values(), key=lambda p: p["number"])
            page = int((params or {}).get("page", 1))
            return Response(200, pulls[(page - 1) * 100 : page * 100], head)
        if path == "/repos/o/r":
            return Response(200, {"default_branch": "main"}, head)
        if "/commits/" in path:
            sha = path.split("/")[5]
            found = [
                {"number": p["number"], "state": "open", "base": {"repo": {"full_name": "o/r"}}}
                for p in self.pulls.values()
                if p["head"]["sha"] == sha
            ]
            return Response(200, found, head)
        if "/actions/runs/" in path:
            number = int(path.rsplit("/", 1)[1]) // 1000
            return Response(200, {"display_title": "CI", "head_sha": self.pulls[number]["head"]["sha"]}, head)
        return Response(200, {"path": path}, head)

    def client_for(self, name: str) -> Any:
        return self


class Conditional:
    """The clients of the service with their reads made conditional, as the service itself runs."""

    def __init__(self, gh: SimGh) -> None:
        self.gh, self.cache = gh, EtagCache()

    def client_for(self, name: str) -> Any:
        return ConditionalClient(self.gh, self.cache)


class NoPolicies:
    flakes = None

    def get(self, *_args: Any) -> Any:
        return self


@dataclass
class Result:
    first_hour: int
    second_hour: int
    looks: int
    by_kind: dict[str, int]
    held: int
    deliveries: int


class Plan:
    def __init__(self, number: int, sha: str, in_flight: bool) -> None:
        self.number, self.head_sha, self.e2e, self.start, self.open = number, sha, "pending", (), True
        self.ci = type("Ci", (), {"state": "running" if in_flight else "passed"})()

    def as_dict(self) -> dict[str, Any]:
        return {"pr": self.number}


def simulate(settings: str, *, conditional: bool, scale: int = 1, seed: int = 7, budget: int = BUDGET) -> Result:
    rng = random.Random(seed)
    clock = Clock()
    gh = SimGh(clock, budget)
    for n in range(1, PULLS + 1):
        gh.pulls[n] = {"number": n, "head": {"sha": sha_of(n)}, "updated_at": iso(clock, 86_400)}
    said: list[dict[str, Any]] = []
    in_flight: dict[int, float] = {}  # number -> until when its jobs are still reporting
    looks: list[int] = []

    def reconcile(client: Any, name: str, number: int, *_a: Any, **_k: Any) -> Plan:
        looks.append(number)
        for kind, count in (("s", SLOW), ("f", FAST), ("u", UNCACHEABLE)):
            for k in range(count):
                client.request("GET", f"/repos/o/r/pulls/{number}/{kind}{k}")
        return Plan(number, gh.pulls[number]["head"]["sha"], in_flight.get(number, 0) > clock.now)

    config = parse_config(CONFIG.replace("debounce_seconds: 0\njob_debounce_seconds: 0\n", settings))
    service = server.Service(
        config,
        FAKE_WEBHOOK_SECRET,
        Conditional(gh) if conditional else gh,  # type: ignore[arg-type]
        policies=NoPolicies(),  # type: ignore[arg-type]
        reconcile_fn=reconcile,
        apply_fn=lambda *a, **k: (),
        say=lambda kind, **f: said.append({"kind": kind, **f}),
        clock=clock,
    )
    # The events of two hours, each at a second of its own.
    events: dict[int, list[tuple[str, dict[str, Any]]]] = {}
    active = rng.sample(range(1, PULLS + 1), ACTIVE)
    for run in range(RUNS_PER_HOUR * 2 * scale):
        number = rng.choice(active)
        begin = rng.randrange(0, 2 * HOUR - 1300)
        run_id = number * 1000 + run % 1000
        for _ in range(JOBS_PER_RUN):
            job_start = begin + rng.randrange(0, 600)
            for step, action in ((0, "queued"), (5, "in_progress"), (rng.randrange(60, 700), "completed")):
                sha = gh.pulls[number]["head"]["sha"]
                job = repo(workflow_job={"head_sha": sha, "run_id": run_id, "conclusion": "success"})
                events.setdefault(job_start + step, []).append(("workflow_job", {**job, "action": action}))
        sha = gh.pulls[number]["head"]["sha"]
        run_done = repo(
            workflow_run={"id": run_id, "head_sha": sha, "display_title": "CI", "pull_requests": [{"number": number}]}
        )
        events.setdefault(begin + 1250, []).append(("workflow_run", {**run_done, "action": "completed"}))
        in_flight[number] = max(in_flight.get(number, 0), clock.now + begin + 1300)
    for _ in range(PEOPLE_EVENTS_PER_HOUR * 2 * scale):
        number = rng.choice(active)
        events.setdefault(rng.randrange(0, 2 * HOUR), []).append(
            ("pull_request", repo(pull_request={"number": number}))
        )
    delivered = 0
    for second in range(2 * HOUR):
        for event, payload in events.get(second, []):
            delivered += 1
            if event == "pull_request":
                number = payload["pull_request"]["number"]
                gh.pulls[number]["updated_at"] = iso(clock)
                gh.pr_version[number] = gh.pr_version.get(number, 0) + 1
            elif payload.get("action") == "completed" and event == "workflow_job":
                sha = payload["workflow_job"]["head_sha"]
                number = next(n for n, p in gh.pulls.items() if p["head"]["sha"] == sha)
                gh.job_version[number] = gh.job_version.get(number, 0) + 1
            deliver(service, event, payload, f"d{delivered}")
        if second % config.sweep_seconds == 0:
            service.sweep()
        elif second % config.queue_sweep_seconds == 0:
            service.sweep_queue()
        while (key := service.dirty.take(0)) is not None:
            try:
                service.handle(key)
            finally:
                service.dirty.done(key)
        clock.now += 1
    return Result(
        gh.per_hour.get(0, 0),
        gh.per_hour.get(1, 0),
        len(looks),
        gh.by_kind,
        sum(1 for s in said if s["kind"] == "held"),
        delivered,
    )


# The stages, from the first version to what ships. Each setting is a line of the service's configuration.
NO_GUARD = "budget_reserve: 0\nbudget_floor: 0\n"
FIRST = (
    "debounce_seconds: 0\njob_debounce_seconds: 0\njob_events: all\nfull_sweep_seconds: 300\nunsettled_seconds: 60\n"
)
STAGES: list[tuple[str, str, bool]] = [
    ("first version", FIRST + NO_GUARD, False),
    (
        "+ cheap sweep, 2 s wait, caches",
        "debounce_seconds: 2\njob_debounce_seconds: 2\njob_events: all\n" + NO_GUARD,
        False,
    ),
    (
        "+ only the end of a job",
        "debounce_seconds: 2\njob_debounce_seconds: 2\njob_events: completed\n" + NO_GUARD,
        False,
    ),
    ("+ 20 s wait for jobs", "debounce_seconds: 2\njob_events: completed\n" + NO_GUARD, False),
    ("+ a plain job that succeeds waits", "debounce_seconds: 2\n" + NO_GUARD, False),
    ("+ conditional reads (ships)", "debounce_seconds: 2\n" + NO_GUARD, True),
]
SHIPPED = "debounce_seconds: 2\n"  # with the budget guard on, as it runs
UNLIMITED = 10**9


def test_what_each_step_saves_on_a_repository_the_size_of_osac() -> None:
    print(f"\n{'demand, with no limit':34}{'requests, 1st hour':>20}{'2nd hour':>12}{'looks':>8}")
    results = {}
    for name, settings, conditional in STAGES:
        r = simulate(settings, conditional=conditional, budget=UNLIMITED)
        results[name] = r
        print(f"{name:34}{r.first_hour:>20,}{r.second_hour:>12,}{r.looks:>8,}")
    shipped = results["+ conditional reads (ships)"]
    print(f"budget of the app: {BUDGET:,} an hour; deliveries in the two hours: {shipped.deliveries:,}")
    print("shipped, by kind of request:", dict(sorted(shipped.by_kind.items(), key=lambda kv: -kv[1])))
    assert results["first version"].second_hour > 3 * BUDGET, "the first version asked for several times the budget"
    assert shipped.second_hour < BUDGET * 0.6, "what ships leaves the budget free for the workflows and for people"
    assert shipped.first_hour < BUDGET * 0.8, "even a start from nothing, with every pull request looked at once"


def test_with_the_budget_guard_on_the_service_never_goes_over_what_github_allows_at_ten_times_the_traffic() -> None:
    heavy = simulate(SHIPPED, conditional=True, scale=10)
    normal = simulate(SHIPPED, conditional=True)
    print(f"\nas it runs: {normal.second_hour:,} requests in the second hour, {normal.held:,} looks held back")
    print(f"ten times the traffic: {heavy.second_hour:,} requests, {heavy.held:,} looks held back")
    assert normal.held == 0, "at osac's load the guard never has to hold anything back"
    assert heavy.second_hour <= BUDGET, "never over what GitHub allows"
    assert heavy.held > 0, "it waits instead of failing"
