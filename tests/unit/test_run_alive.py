"""A run that GitHub leaves in the queue for hours must not hold the E2E check for ever. Found on osac #2819: the
decision run that started the suites was `queued` for hours (and could not be cancelled), so every suite that ended
found its claim "alive" and left the check at "Running" after all three suites had passed."""

from __future__ import annotations

import re
from datetime import UTC, datetime

import pytest
from test_suite_lines import BASE, CA, REPO, RUN_URL, SHA, VM, Hub

from osac_ci import e2e_check
from osac_ci.github.api import GitHubError, Response

pytestmark = pytest.mark.unit
NOW = 1_780_000_000.0  # one clock for the whole file: every run is dated relative to it


def iso(seconds_ago: float) -> str:
    return datetime.fromtimestamp(NOW - seconds_ago, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class Run:
    def __init__(self, status: int = 200, data: object = None) -> None:
        self.status, self.data = status, data

    def request(self, method: str, path: str, **_: object) -> Response:
        assert (method, path) == ("GET", "/repos/o/r/actions/runs/7")
        return Response(self.status, self.data if self.data is not None else {})


def alive(status: str, started_ago: float | None, **extra: object) -> bool:
    data: dict[str, object] = {"status": status, **extra}
    if started_ago is not None:
        data["run_started_at"] = iso(started_ago)
    return e2e_check.run_is_alive(Run(200, data), "o/r", 7, now=lambda: NOW)  # type: ignore[arg-type]


@pytest.fixture(autouse=True)
def the_clock_of_the_file(monkeypatch: pytest.MonkeyPatch) -> None:
    """``sum_from_lines`` calls ``run_is_alive`` with its default clock, which is bound when the function is defined:
    patching ``time.time`` would not reach it, so the name the callers look up is replaced by one that passes NOW."""
    real = e2e_check.run_is_alive

    def with_the_clock(
        client: object,
        repo: str,
        run_id: int,
        now: object = lambda: NOW,
        queued_limit: float | None = e2e_check.QUEUED_TOO_LONG,
    ) -> bool:
        return real(client, repo, run_id, now=now, queued_limit=queued_limit)  # type: ignore[arg-type]

    monkeypatch.setattr(e2e_check, "run_is_alive", with_the_clock)


@pytest.mark.parametrize("status", ["queued", "waiting", "pending"])
def test_a_run_that_waits_in_the_queue_counts_until_it_has_waited_too_long(status: str) -> None:
    assert alive(status, 60)
    assert alive(status, e2e_check.QUEUED_TOO_LONG)
    assert not alive(status, e2e_check.QUEUED_TOO_LONG + 1)
    assert not alive(status, 4 * 3600), "found on osac #2819: queued since 13:05, still queued at 17:42"


def test_a_run_that_is_run_again_is_measured_from_its_new_start_and_not_from_its_creation() -> None:
    """GitHub sets run_started_at again for a re-run: the creation of an old run says nothing about this wait."""
    assert alive("queued", 60, created_at=iso(3 * 24 * 3600))
    assert not alive("queued", 4 * 3600, created_at=iso(60))


def test_a_run_that_is_going_counts_however_long_it_has_gone_and_a_finished_or_missing_one_does_not() -> None:
    assert alive("in_progress", 6 * 3600), "an E2E run takes hours: only the queue is limited"
    assert not alive("completed", 60)
    assert not e2e_check.run_is_alive(Run(404), "o/r", 7)  # type: ignore[arg-type]


@pytest.mark.parametrize("started", [None, "", "yesterday", 5])
def test_a_run_whose_start_is_not_known_counts_as_before(started: object) -> None:
    """Without run_started_at nothing says how long the run has waited (created_at would blame a re-run)."""
    data: dict[str, object] = {"status": "queued", "created_at": iso(4 * 3600)}
    if started is not None:
        data["run_started_at"] = started
    assert e2e_check.run_is_alive(Run(200, data), "o/r", 7, now=lambda: NOW)  # type: ignore[arg-type]


def test_an_answer_that_is_not_a_run_is_an_error_and_not_a_guess() -> None:
    for answer in (Run(500, {}), Run(200, ["not", "a", "run"])):
        with pytest.raises(GitHubError):
            e2e_check.run_is_alive(answer, "o/r", 7)  # type: ignore[arg-type]


CLAIM = 800


class Claim(Hub):
    """The hub, where the run that holds the E2E check's claim has been queued for ``waited`` seconds."""

    waited = 0.0

    def request(self, method: str, path: str, **kw: object) -> Response:
        found = re.fullmatch(rf"{BASE}/actions/runs/(\d+)", path)
        if method == "GET" and found and int(found.group(1)) == CLAIM:
            return Response(200, {"status": "queued", "run_started_at": iso(self.waited)})
        return super().request(method, path, **kw)  # type: ignore[arg-type]


def total_after_the_last_suite(waited: float) -> tuple[str, str]:
    hub = Claim()
    hub.waited = waited
    hub.status(VM, "success", url="https://example.invalid/o/r/actions/runs/501/job/1", text="Passed")
    hub.status(CA, "success", url="https://example.invalid/o/r/actions/runs/502/job/1", text="Passed")
    hub.check("E2E", None, link=f"https://example.invalid/o/r/actions/runs/{CLAIM}", title="Running: vmaas, caas")
    result = e2e_check.sum_from_lines(hub, REPO, SHA, {"vmaas": VM, "caas": CA}, RUN_URL)  # type: ignore[arg-type]
    last = [c for c in hub.check_runs if c["name"] == "E2E"][-1]
    return result, str(last["conclusion"] or last["status"])


def test_the_end_of_the_last_suite_writes_the_total_when_the_claim_is_held_by_a_run_stuck_in_the_queue() -> None:
    assert total_after_the_last_suite(4 * 3600) == ("passed", "success")


def test_a_claim_held_by_a_run_that_only_just_queued_is_still_left_alone() -> None:
    result, state = total_after_the_last_suite(120)
    assert result != "passed" and state == "in_progress"


class QueuedSuite(Hub):
    """The hub, where the run of the caas suite has been queued for four hours (the runners of its suite are busy)."""

    def request(self, method: str, path: str, **kw: object) -> Response:
        found = re.fullmatch(rf"{BASE}/actions/runs/(\d+)", path)
        if method == "GET" and found and int(found.group(1)) == 502:
            return Response(200, {"status": "queued", "run_started_at": iso(4 * 3600)})
        return super().request(method, path, **kw)  # type: ignore[arg-type]


def test_a_suite_run_that_waits_for_a_runner_keeps_the_check_waiting_however_long_it_has_waited() -> None:
    """The limit is for the run that holds the claim. A suite that has queued for hours is still going to answer: when
    another suite fails meanwhile, the total waits for it and does not say Failed."""
    hub = QueuedSuite()
    hub.status(VM, "failure", url="https://example.invalid/o/r/actions/runs/501/job/1", text="Failed")
    hub.status(CA, "pending", url="https://example.invalid/o/r/actions/runs/502/job/1", text="Waiting for a runner")
    result = e2e_check.sum_from_lines(hub, REPO, SHA, {"vmaas": VM, "caas": CA}, RUN_URL)  # type: ignore[arg-type]
    assert result == "waiting"
    last = [c for c in hub.check_runs if c["name"] == "E2E"][-1]
    assert last["status"] == "in_progress" and "caas" in last["output"]["title"]
