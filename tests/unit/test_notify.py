"""A failed merge queue entry: what is told about it, once, and who is told."""

from __future__ import annotations

import urllib.error
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from osac_ci.github.api import Response
from osac_ci.service import notify, server
from osac_ci.service.config import ConfigError, parse_config
from osac_ci.service.queue import EntryPlan
from osac_ci.service.reconcile import CiState, JobEnd

HOOK = "https://hooks.slack.com/services/T0/B0/secretsecret"
SHA = "e" * 40
CI_RUN, E2E_RUN = 500, 600


def job(ident: int, name: str, conclusion: str, run: int = CI_RUN, step: str = "") -> JobEnd:
    return JobEnd(ident, name, run, 1, conclusion, "2026-12-16T10:00:00Z", "2026-12-16T10:05:00Z", step)


def entry(
    gate: str = "failed",
    ended: tuple[JobEnd, ...] = (),
    present: bool = True,
    sha: str = SHA,
    repo: str = "o/r",
    named: tuple[str, ...] = (),
) -> EntryPlan:
    """``named`` is what the gate's own list of failed CI jobs holds, which is read apart from the ended jobs."""
    ci = CiState("failed", CI_RUN, 3, named, (), ended)
    return EntryPlan(repo, sha, 7, present, ci, "running", "", gate, "CI failed: unit", (), (), (), ended)


FAILED = (
    job(1, "fulfillment-service unit tests", "failure", step="Run the unit tests"),
    job(2, "osac-operator integration tests", "timed_out"),
    job(3, "lint", "success"),
    job(4, "helm", "cancelled"),
    job(5, "bmaas-netbox", "failure", run=E2E_RUN),
)


# --- what failed ------------------------------------------------------------------------------------------------------


def test_a_failed_entry_names_its_failed_jobs_by_kind() -> None:
    failure = notify.failure_of(entry(ended=FAILED), "o/r")
    assert failure is not None
    assert [(j.name, j.kind) for j in failure.jobs] == [
        ("fulfillment-service unit tests", "unit"),
        ("osac-operator integration tests", "integration"),
        ("bmaas-netbox", "e2e"),
    ], "a job that passed or was cancelled by the service is not a failure"
    assert failure.kinds == ("unit", "integration", "e2e")
    assert failure.jobs[0].step == "Run the unit tests"
    assert failure.jobs[2].url == f"https://github.com/o/r/actions/runs/{E2E_RUN}/job/5"


def test_a_job_the_gate_names_but_the_ended_jobs_do_not_have_is_told_too() -> None:
    """The real case (a pull request of 2026-12-16): six CI jobs failed and the message named none of them."""
    both = ("fulfillment-service unit tests", "Integration test (CaaS) / it-caas")
    failure = notify.failure_of(
        entry(ended=(job(1, "fulfillment-service unit tests", "failure", step="Run"),), named=both), "o/r"
    )
    assert failure is not None
    assert [(j.name, j.kind) for j in failure.jobs] == [
        ("fulfillment-service unit tests", "unit"),
        ("Integration test (CaaS) / it-caas", "integration"),
    ], "the job the list has is not told twice"
    assert failure.jobs[0].step == "Run" and failure.jobs[1].url == f"https://github.com/o/r/actions/runs/{CI_RUN}"
    assert failure.kinds == ("unit", "integration")
    bare = notify.failure_of(entry(ended=(), named=("lint",)), "o/r")
    assert bare is not None and [(j.name, j.kind) for j in bare.jobs] == [("lint", "other")]


def test_a_failed_job_of_another_name_is_other_and_a_failure_with_no_job_is_unknown() -> None:
    failure = notify.failure_of(entry(ended=(job(9, "Check generated code", "failure"),)), "o/r")
    assert failure is not None and failure.kinds == ("other",)
    nothing = EntryPlan(
        "o/r", SHA, 7, True, CiState("failed", CI_RUN), "running", "", "failed", "E2E failed", (), (), (), ()
    )
    bare = notify.failure_of(nothing, "o/r")
    assert bare is not None and bare.kinds == ("unknown",) and bare.why == "E2E failed"


@pytest.mark.parametrize("gate", ["pending", "passed"])
def test_an_entry_that_has_not_failed_is_no_failure(gate: str) -> None:
    assert notify.failure_of(entry(gate=gate, ended=FAILED), "o/r") is None


def test_an_entry_that_left_the_queue_is_no_failure_whatever_ran_before() -> None:
    """A merge conflict, a removal, a rebuild: nothing in the entry failed, so nothing is told."""
    assert notify.failure_of(entry(present=False, ended=FAILED), "o/r") is None


# --- the message ------------------------------------------------------------------------------------------------------


def test_the_message_links_the_pull_request_and_each_job_and_escapes_what_a_repository_wrote() -> None:
    failure = notify.failure_of(entry(ended=(job(1, "unit <a> & b", "failure", step="Run <it>"),)), "o/r")
    assert failure is not None
    text = notify.message(failure)["text"]
    assert "<https://github.com/o/r/pull/7|#7>" in text
    assert "<https://github.com/o/r/actions/runs/500/job/1|unit &lt;a&gt; &amp; b> (step: Run &lt;it&gt;)" in text


def test_a_long_list_of_failed_jobs_is_cut_and_a_failure_with_no_job_says_why() -> None:
    many = tuple(job(i, f"unit {i}", "failure") for i in range(1, notify.JOBS_SHOWN + 4))
    failure = notify.failure_of(entry(ended=many), "o/r")
    assert failure is not None
    text = notify.message(failure)["text"]
    assert text.count("• *unit*") == notify.JOBS_SHOWN and "and 3 more" in text
    bare = notify.failure_of(entry(ended=()), "o/r")
    assert bare is not None and "CI failed: unit" in notify.message(bare)["text"]


# --- the post ---------------------------------------------------------------------------------------------------------


def test_only_slack_is_a_webhook_address() -> None:
    with pytest.raises(ValueError, match="hooks.slack.com"):
        notify.Slack("https://example.com/hook")
    with pytest.raises(ValueError, match="hooks.slack.com"):
        notify.Slack("http://hooks.slack.com/services/x")


class Answer:
    def __init__(self, status: int) -> None:
        self.status = status

    def __enter__(self) -> Answer:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None


def test_a_post_says_what_went_wrong_and_never_the_address() -> None:
    sent: list[Any] = []

    def ok(request: Any, timeout: float) -> Answer:
        sent.append((request.full_url, request.get_method(), request.data, timeout))
        return Answer(200)

    assert notify.Slack(HOOK, ok).send({"text": "hi"}) == ""
    assert sent == [(HOOK, "POST", b'{"text": "hi"}', notify.SEND_TIMEOUT)]

    def refused(request: Any, timeout: float) -> Answer:
        raise urllib.error.HTTPError(request.full_url, 403, "no", {}, None)  # type: ignore[arg-type]

    def dropped(request: Any, timeout: float) -> Answer:
        raise ConnectionResetError(f"reset talking to {request.full_url}")

    for opener, expected in ((refused, "HTTP 403"), (dropped, "ConnectionResetError")):
        problem = notify.Slack(HOOK, opener).send({"text": "hi"})
        assert expected in problem and "secretsecret" not in problem and HOOK not in problem


# --- the service ------------------------------------------------------------------------------------------------------

CONFIG = """
webhook_secret_file: /run/secret
app: {id: "123", key_file: /run/key.pem, login: "autopilot-poc[bot]"}
debounce_seconds: 0
repos:
  o/r: {}
  o/other: {}
history: {path: %s}
notify: {slack_webhook_file: /run/slack, repos: [o/r]}
"""


class Slackish:
    def __init__(self, problem: str = "") -> None:
        self.sent: list[dict[str, Any]] = []
        self.problem = problem

    def send(self, body: dict[str, Any]) -> str:
        self.sent.append(body)
        return self.problem


class Gh:
    def request(self, method: str, path: str, *, params: Mapping[str, str] | None = None, body: Any = None) -> Response:
        assert (method, path) == ("GET", "/repos/o/r") or path == "/repos/o/other"
        return Response(200, {"default_branch": "trunk"}, {})


class Clients:
    def client_for(self, repo: str) -> Any:
        return Gh()


class Policies:
    flakes = None

    def get(self, *_args: Any) -> Any:
        return self


def start(
    tmp_path: Path, plan: EntryPlan, slack: Slackish | None, said: list[dict[str, Any]], config: str = CONFIG
) -> server.Service:
    return server.Service(
        parse_config(config.replace("%s", str(tmp_path))),
        b"s",
        Clients(),  # type: ignore[arg-type]
        policies=Policies(),  # type: ignore[arg-type]
        reconcile_entry_fn=lambda *_a, **_k: plan,
        apply_entry_fn=lambda *_a, **_k: (),
        say=lambda kind, **fields: said.append({"kind": kind, **fields}),
        slack=slack,  # type: ignore[arg-type]
    )


def look(service: server.Service, repo: str = "o/r") -> None:
    service.handle(("entry", repo, SHA))


def test_a_failed_entry_is_told_once_however_often_it_is_looked_at(tmp_path: Path) -> None:
    said: list[dict[str, Any]] = []
    slack = Slackish()
    service = start(tmp_path, entry(ended=FAILED), slack, said)
    for _ in range(3):
        look(service)
    assert len(slack.sent) == 1 and "#7" in slack.sent[0]["text"]
    failures = [s for s in said if s["kind"] == "queue-failure"]
    assert len(failures) == 1
    assert failures[0]["pr"] == 7 and failures[0]["kinds"] == ["unit", "integration", "e2e"]
    assert failures[0]["jobs"][0]["step"] == "Run the unit tests"
    assert service.queue_failures == {("o/r", "unit"): 1, ("o/r", "integration"): 1, ("o/r", "e2e"): 1}
    assert dict(service.slack_posts) == {"sent": 1}


def test_without_a_history_a_failed_entry_is_still_told_once(tmp_path: Path) -> None:
    slack = Slackish()
    service = start(tmp_path, entry(ended=FAILED), slack, [], CONFIG.replace("history: {path: %s}\n", ""))
    assert service.history is None
    for _ in range(3):
        look(service)
    assert len(slack.sent) == 1


def test_a_restart_does_not_tell_a_failure_again(tmp_path: Path) -> None:
    first = Slackish()
    look(start(tmp_path, entry(ended=FAILED), first, []))
    assert len(first.sent) == 1
    second = Slackish()
    again = start(tmp_path, entry(ended=FAILED), second, [])
    look(again)
    assert second.sent == [] and not again.queue_failures, "the history remembers what the last task told"


def test_the_failure_is_recorded_with_what_and_why(tmp_path: Path) -> None:
    from osac_ci.service.history import all_records

    look(start(tmp_path, entry(ended=FAILED), Slackish(), []))
    records = [r for r in all_records(tmp_path, "o/r") if r["kind"] == "queue-failure"]
    assert len(records) == 1 and records[0]["pr"] == 7 and records[0]["sha"] == SHA
    assert records[0]["data"]["why"] == "CI failed: unit"
    assert [j["name"] for j in records[0]["data"]["jobs"]][:2] == [
        "fulfillment-service unit tests",
        "osac-operator integration tests",
    ]


@pytest.mark.parametrize("plan", [entry(present=False, ended=FAILED), entry(gate="pending", ended=FAILED)])
def test_an_entry_that_left_the_queue_or_still_runs_tells_nothing(tmp_path: Path, plan: EntryPlan) -> None:
    slack = Slackish()
    service = start(tmp_path, plan, slack, [])
    look(service)
    assert slack.sent == [] and not service.queue_failures


def test_a_repository_that_is_not_in_the_notify_list_is_counted_but_not_told(tmp_path: Path) -> None:
    slack = Slackish()
    service = start(tmp_path, entry(repo="o/other", ended=FAILED), slack, [])
    look(service, "o/other")
    assert slack.sent == [] and service.queue_failures[("o/other", "unit")] == 1


def test_without_slack_the_failure_is_still_counted_and_logged(tmp_path: Path) -> None:
    said: list[dict[str, Any]] = []
    service = start(tmp_path, entry(ended=FAILED), None, said)
    look(service)
    assert service.queue_failures[("o/r", "unit")] == 1 and any(s["kind"] == "queue-failure" for s in said)
    assert not service.slack_posts


def test_a_slack_that_does_not_answer_is_said_and_stops_nothing(tmp_path: Path) -> None:
    said: list[dict[str, Any]] = []
    service = start(tmp_path, entry(ended=FAILED), Slackish("Slack answered HTTP 500"), said)
    look(service)
    assert dict(service.slack_posts) == {"failed": 1}
    error = next(s for s in said if s["kind"] == "slack-error")
    assert error["pr"] == 7 and error["error"] == "Slack answered HTTP 500"
    assert any(s["kind"] == "entry-plan" for s in said), "the look went on to the end"


def test_the_numbers_of_the_failures_are_in_the_metrics(tmp_path: Path) -> None:
    service = start(tmp_path, entry(ended=FAILED), Slackish(), [])
    look(service)
    text = service.metrics()
    assert 'autopilot_queue_failures_total{repo="o/r",kind="unit"} 1' in text
    assert 'autopilot_queue_failures_total{repo="o/r",kind="e2e"} 1' in text
    assert 'autopilot_slack_messages_total{result="sent"} 1' in text
    assert 'autopilot_slack_messages_total{result="failed"} 0' in text
    assert 'autopilot_queue_failed_entries_total{repo="o/r"} 1' in text, "one entry, though it failed in three kinds"
    assert 'autopilot_queue_failed_entries_total{repo="o/other"} 0' in text


def test_every_repository_and_kind_is_there_from_the_start_at_zero(tmp_path: Path) -> None:
    """A counter that appears at 1 has no 0 before it, so a graph of its increase misses the first failure."""
    text = start(tmp_path, entry(ended=()), None, []).metrics()
    for repo in ("o/r", "o/other"):
        for kind in notify.KINDS:
            assert f'autopilot_queue_failures_total{{repo="{repo}",kind="{kind}"}} 0' in text


def test_the_notify_section_names_only_repositories_the_service_serves() -> None:
    config = CONFIG.replace("%s", "/data")
    assert parse_config(config).notifies("o/r") and not parse_config(config).notifies("o/other")
    everywhere = config.replace("repos: [o/r]", "")
    assert parse_config(everywhere).notifies("o/other")
    with pytest.raises(ConfigError, match="x/y"):
        parse_config(config.replace("[o/r]", "[x/y]"))
    assert not parse_config(config.replace("notify:", "#notify:")).notifies("o/r")
