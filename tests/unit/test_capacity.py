"""What the task has and uses and how many tasks the service runs, as /metrics says them."""

from __future__ import annotations

import datetime as dt
import http.client
import io
import json
import urllib.error
import urllib.request
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
from test_merges import Api, service

from osac_ci.service import capacity, cost

pytestmark = pytest.mark.unit

ENV = {
    "ECS_CONTAINER_METADATA_URI_V4": "http://169.254.170.2/v4/abc",
    "AUTOPILOT_ECS_CLUSTER": "autopilot-trial",
    "AUTOPILOT_ECS_SERVICE": "autopilot",
}
NOW = dt.datetime(2026, 12, 7, 20, 0, tzinfo=dt.UTC)

# the shapes of the task metadata endpoint, version 4
TASK = {
    "Revision": "18",
    "Limits": {"CPU": 0.5, "Memory": 2048},
    "Containers": [
        {"Name": "prepare", "Image": "reg/autopilot:old"},
        {"Name": "autopilot", "Image": "reg/osac-ci-autopilot:1efea8689522", "StartedAt": "2026-12-07T19:24:37.2771Z"},
    ],
}
STATS = {
    "one": {
        "cpu_stats": {"cpu_usage": {"total_usage": 90_500_000_000}},
        "memory_stats": {"usage": 200_000_000, "stats": {"inactive_file": 50_000_000}},
    },
    "ended": None,
}
SERVICE = {
    "services": [
        {
            "desiredCount": 1,
            "runningCount": 2,
            "pendingCount": 0,
            "deployments": [
                {"status": "PRIMARY", "rolloutState": "IN_PROGRESS"},
                {"status": "ACTIVE", "rolloutState": "COMPLETED"},
            ],
        }
    ]
}


class Raw(io.BytesIO):
    def __enter__(self) -> Raw:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


class Ecs:
    def __init__(self, answers: Mapping[str, Any] | None = None) -> None:
        self.answers = {"/task": TASK, "/task/stats": STATS, "/": SERVICE, **(answers or {})}
        self.asked: list[urllib.request.Request] = []

    def __call__(self, request: urllib.request.Request, timeout: float) -> Raw:
        self.asked.append(request)
        path = request.full_url.split("/v4/abc")[-1] if "/v4/abc" in request.full_url else "/"
        answer = self.answers[path]
        if isinstance(answer, int):
            raise urllib.error.HTTPError(request.full_url, answer, "no", {}, io.BytesIO(b""))  # type: ignore[arg-type]
        return Raw(json.dumps(answer).encode())


def credentials() -> cost.Credentials:
    return cost.Credentials("AKIDEXAMPLE", "secret", "session")


def ask(ecs: Ecs, environ: Mapping[str, str] = ENV) -> capacity.ServiceState | None:
    return capacity.service(environ, get_credentials=credentials, opener=ecs, clock=lambda: NOW)


def test_the_task_says_what_it_has_and_what_its_containers_use_of_it() -> None:
    use = capacity.task(ENV, Ecs())
    assert use is not None
    assert (use.cpu_limit, use.memory_limit) == (0.5, 2048 * 1024 * 1024)
    assert use.cpu_seconds == 90.5
    assert use.memory_used == 150_000_000, "the file cache that can be dropped is not counted"
    assert (use.revision, use.image) == ("18", "1efea8689522")
    assert use.started == dt.datetime(2026, 12, 7, 19, 24, 37, tzinfo=dt.UTC).timestamp()


def test_an_answer_cut_off_is_a_capacity_error_like_any_other_unreadable_answer() -> None:
    class Cut(Raw):
        def read(self, *_a: Any) -> bytes:
            raise http.client.IncompleteRead(b"{", 100)

    def cut(*_a: Any, **_k: Any) -> Raw:
        return Cut()

    with pytest.raises(capacity.CapacityError, match="could not be read .IncompleteRead"):
        capacity.task(ENV, cut)
    with pytest.raises(capacity.CapacityError, match="could not be read .IncompleteRead"):
        capacity.service(ENV, get_credentials=credentials, opener=cut, clock=lambda: NOW)


def test_outside_ecs_nothing_is_asked() -> None:
    ecs = Ecs()
    assert capacity.task({}, ecs) is None and ask(ecs, {}) is None and ecs.asked == []


def test_the_service_is_asked_with_a_signed_request_for_its_own_name_only() -> None:
    ecs = Ecs()
    state = ask(ecs)
    assert state is not None
    assert (state.desired, state.running, state.pending, state.deployments, state.rollout) == (
        1,
        2,
        0,
        2,
        "IN_PROGRESS",
    )
    [request] = ecs.asked
    assert request.full_url == "https://ecs.us-east-1.amazonaws.com/" and request.get_method() == "POST"
    assert json.loads(request.data) == {"cluster": "autopilot-trial", "services": ["autopilot"]}  # type: ignore[arg-type]
    assert request.get_header("X-amz-target") == "AmazonEC2ContainerServiceV20141113.DescribeServices"
    assert "/us-east-1/ecs/aws4_request" in str(request.get_header("Authorization"))


@pytest.mark.parametrize("answer", [403, {"services": []}, ["not", "an", "object"]])
def test_an_answer_that_is_no_answer_is_an_error_and_not_zero_tasks(answer: Any) -> None:
    with pytest.raises(capacity.CapacityError):
        ask(Ecs({"/": answer}))


def made_service(tmp_path: Path) -> tuple[Any, list[dict[str, Any]]]:
    made, said = service(tmp_path, Api([]), {})
    made._now = lambda: NOW.timestamp()
    return made, said


def test_the_metrics_carry_the_room_of_the_task_and_the_tasks_of_the_service(tmp_path: Path) -> None:
    made, _ = made_service(tmp_path)
    made.task_use = lambda: capacity.task(ENV, Ecs())
    made.service_state = lambda: ask(Ecs())
    made.refresh_capacity()
    text = made.metrics()
    for line in (
        "autopilot_task_cpu_limit_vcpus 0.5",
        "autopilot_task_cpu_seconds_total 90.5",
        "autopilot_task_memory_limit_bytes 2147483648",
        "autopilot_task_memory_used_bytes 150000000",
        'autopilot_task_info{revision="18",image="1efea8689522"} 1',
        'autopilot_service_tasks{state="running"} 2',
        'autopilot_service_tasks{state="desired"} 1',
        "autopilot_service_deployments 2",
        'autopilot_service_rollout_info{state="IN_PROGRESS"} 1',
    ):
        assert line in text.splitlines(), line
    made._now = lambda: NOW.timestamp() + 600
    assert "autopilot_service_tasks" not in made.metrics(), "a count ten minutes old may no longer be true"


def test_a_refusal_is_said_once_leaves_the_numbers_out_and_does_not_touch_the_health(tmp_path: Path) -> None:
    made, said = made_service(tmp_path)
    made.task_use = lambda: None
    made.service_state = lambda: ask(Ecs({"/": 403}))
    healthy = made.health()
    made.refresh_capacity()
    made.refresh_capacity()
    assert [s["error"] for s in said if s["kind"] == "capacity-error"] == ["ECS answered HTTP 403"]
    assert "autopilot_service_tasks" not in made.metrics() and "autopilot_task_" not in made.metrics()
    assert made.health()[0] == healthy[0]


def test_each_read_says_its_own_failure_once_even_while_the_other_works(tmp_path: Path) -> None:
    made, said = made_service(tmp_path)
    made.task_use = lambda: capacity.task(ENV, Ecs({"/task": 500}))
    made.service_state = lambda: ask(Ecs())
    for _ in range(3):
        made.refresh_capacity()
        made.metrics()
    assert [(s["what"], s["error"]) for s in said if s["kind"] == "capacity-error"] == [
        ("task", "ECS answered HTTP 500")
    ]
    assert 'autopilot_service_tasks{state="running"} 2' in made.metrics()
