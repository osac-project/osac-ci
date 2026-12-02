"""A run that GitHub leaves in the queue for hours must not hold the E2E check for ever. Found on osac #2819: the
decision run that started the suites was `queued` for four hours (and could not be cancelled), so every suite that
ended found its claim "alive" and left the check at "Running" after all three suites had passed."""

from __future__ import annotations

import re

import pytest
from test_suite_lines import BASE, CA, REPO, RUN_URL, SHA, VM, Hub

from osac_ci import e2e_check
from osac_ci.github.api import GitHubError, Response

pytestmark = pytest.mark.unit
NOW = 1_780_000_000.0  # any moment; the runs are dated relative to it


def iso(seconds_ago: float) -> str:
    from datetime import UTC, datetime

    return datetime.fromtimestamp(NOW - seconds_ago, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class Run:
    def __init__(self, status: int = 200, data: object = None) -> None:
        self.status, self.data = status, data

    def request(self, method: str, path: str, **_: object) -> Response:
        assert (method, path) == ("GET", "/repos/o/r/actions/runs/7")
        return Response(self.status, self.data if self.data is not None else {})


def alive(status: str, created_ago: float | None, **extra: object) -> bool:
    data: dict[str, object] = {"status": status, **extra}
    if created_ago is not None:
        data["created_at"] = iso(created_ago)
    return e2e_check.run_is_alive(Run(200, data), "o/r", 7, now=lambda: NOW)  # type: ignore[arg-type]


@pytest.mark.parametrize("status", ["queued", "waiting", "pending"])
def test_a_run_that_waits_in_the_queue_counts_until_it_has_waited_too_long(status: str) -> None:
    assert alive(status, 60)
    assert alive(status, e2e_check.QUEUED_TOO_LONG)
    assert not alive(status, e2e_check.QUEUED_TOO_LONG + 1)
    assert not alive(status, 4 * 3600), "found on osac #2819: queued since 13:05, still queued at 17:42"


def test_a_run_that_is_going_counts_however_long_it_has_gone_and_a_finished_or_missing_one_does_not() -> None:
    assert alive("in_progress", 6 * 3600), "an E2E run takes hours: only the queue is limited"
    assert not alive("completed", 60)
    assert not e2e_check.run_is_alive(Run(404), "o/r", 7)  # type: ignore[arg-type]


@pytest.mark.parametrize("created", [None, "", "yesterday", 5])
def test_a_run_whose_age_is_not_known_counts_as_before(created: object) -> None:
    data = {"status": "queued", "created_at": created} if created is not None else {"status": "queued"}
    assert e2e_check.run_is_alive(Run(200, data), "o/r", 7, now=lambda: NOW)  # type: ignore[arg-type]


def test_an_answer_that_is_not_a_run_is_an_error_and_not_a_guess() -> None:
    for answer in (Run(500, {}), Run(200, ["not", "a", "run"])):
        with pytest.raises(GitHubError):
            e2e_check.run_is_alive(answer, "o/r", 7)  # type: ignore[arg-type]


CLAIM = 800


class StuckClaim(Hub):
    """The hub, where the run that holds the E2E check's claim is queued since long ago, and every other run goes."""

    def request(self, method: str, path: str, **kw: object) -> Response:
        found = re.fullmatch(rf"{BASE}/actions/runs/(\d+)", path)
        if method == "GET" and found and int(found.group(1)) == CLAIM:
            return Response(200, {"status": "queued", "created_at": iso(4 * 3600)})
        return super().request(method, path, **kw)  # type: ignore[arg-type]


def test_the_end_of_the_last_suite_writes_the_total_when_the_claim_is_held_by_a_run_stuck_in_the_queue() -> None:
    hub = StuckClaim()
    hub.status(VM, "success", url="https://example.invalid/o/r/actions/runs/501/job/1", text="Passed")
    hub.status(CA, "success", url="https://example.invalid/o/r/actions/runs/502/job/1", text="Passed")
    hub.check("E2E", None, link=f"https://example.invalid/o/r/actions/runs/{CLAIM}", title="Running: vmaas, caas")
    result = e2e_check.sum_from_lines(hub, REPO, SHA, {"vmaas": VM, "caas": CA}, RUN_URL)  # type: ignore[arg-type]
    assert result == "passed"
    last = [c for c in hub.check_runs if c["name"] == "E2E"][-1]
    assert (last["conclusion"], last["output"]["title"]) == ("success", "Passed: vmaas, caas")


def test_a_claim_held_by_a_run_that_only_just_queued_is_still_left_alone() -> None:
    class JustQueued(StuckClaim):
        def request(self, method: str, path: str, **kw: object) -> Response:
            found = re.fullmatch(rf"{BASE}/actions/runs/(\d+)", path)
            if method == "GET" and found and int(found.group(1)) == CLAIM:
                from datetime import UTC, datetime, timedelta

                made = (datetime.now(UTC) - timedelta(minutes=2)).strftime("%Y-%m-%dT%H:%M:%SZ")  # the real clock
                return Response(200, {"status": "queued", "created_at": made})
            return Hub.request(self, method, path, **kw)  # type: ignore[arg-type]

    hub = JustQueued()
    hub.status(VM, "success", url="https://example.invalid/o/r/actions/runs/501/job/1", text="Passed")
    hub.status(CA, "success", url="https://example.invalid/o/r/actions/runs/502/job/1", text="Passed")
    hub.check("E2E", None, link=f"https://example.invalid/o/r/actions/runs/{CLAIM}", title="Running: vmaas, caas")
    assert e2e_check.sum_from_lines(hub, REPO, SHA, {"vmaas": VM, "caas": CA}, RUN_URL) != "passed"  # type: ignore[arg-type]
    assert [c for c in hub.check_runs if c["name"] == "E2E"][-1]["status"] == "in_progress"
