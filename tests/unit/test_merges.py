"""Who merged a pull request, when, and whether a rule was passed: recorded once, and counted for /metrics."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
from test_history import FullPlan
from test_scale import CONFIG, SECRET, SHA, Clock, Gh, NoPolicies

from osac_ci.github.api import Response
from osac_ci.service import merges, server
from osac_ci.service.config import parse_config

pytestmark = pytest.mark.unit

MERGE_SHA = "f" * 40
HEAD = "a" * 40


def pull(by: str | None = "dev", merged: bool = True, **extra: Any) -> dict[str, Any]:
    return {
        "number": 7, "merged": merged, "merge_commit_sha": MERGE_SHA if merged else None,
        "merged_at": "2026-12-04T02:00:00Z", "merged_by": {"login": by} if by else None,
        "head": {"sha": HEAD}, "base": {"ref": "main"}, **extra,
    }  # fmt: skip


class Api:
    """GitHub, as far as a merge goes: the rules of the base branch and what the checks say about the head commit."""

    def __init__(self, required: list[str] | None, runs: dict[str, tuple[str, str | None]] | None = None) -> None:
        self.required, self.runs = required, runs or {}
        self.statuses: dict[str, str] = {}
        self.rules_status = 200
        self.checks_status = 200
        self.asked: list[str] = []

    def request(self, method: str, path: str, *, params: Mapping[str, str] | None = None, body: Any = None) -> Response:
        self.asked.append(path)
        if path == "/repos/o/r/rules/branches/main":
            rules = [] if self.required is None else [
                {"type": "pull_request"},
                {"type": "required_status_checks",
                 "parameters": {"required_status_checks": [{"context": c} for c in self.required]}},
            ]  # fmt: skip
            return Response(self.rules_status, rules if self.rules_status == 200 else {}, {})
        if path == f"/repos/o/r/commits/{HEAD}/check-runs":
            if self.checks_status != 200:
                return Response(self.checks_status, {}, {})
            return Response(200, {"check_runs": [{"name": n, "status": s, "conclusion": c}
                                                 for n, (s, c) in self.runs.items()]}, {})  # fmt: skip
        if path == f"/repos/o/r/commits/{HEAD}/status":
            return Response(200, {"statuses": [{"context": c, "state": s} for c, s in self.statuses.items()]}, {})
        raise AssertionError(path)


def test_a_merge_by_the_queue_is_the_queues_and_asks_nothing() -> None:
    api = Api(["x"])
    found = merges.read_merge(api, "o/r", pull(by=merges.QUEUE_BOT))  # type: ignore[arg-type]
    assert found is not None and (found.verdict, found.by) == ("queue", merges.QUEUE_BOT)
    assert api.asked == []


def test_a_pull_request_that_is_not_merged_has_no_merge() -> None:
    assert merges.read_merge(Api([]), "o/r", pull(merged=False)) is None  # type: ignore[arg-type]
    assert merges.read_merge(Api([]), "o/r", {"merged": True}) is None  # type: ignore[arg-type]


def test_a_merge_with_every_required_check_passed_is_clean() -> None:
    api = Api(["lint", "unit", "E2E"], {"lint": ("completed", "success"), "unit": ("completed", "skipped")})
    api.statuses["E2E"] = "success"  # a commit status counts as well as a check run
    found = merges.read_merge(api, "o/r", pull())  # type: ignore[arg-type]
    assert found is not None and (found.verdict, found.missing, found.by) == ("clean", (), "dev")
    assert found.at == "2026-12-04T02:00:00Z" and found.sha == MERGE_SHA


@pytest.mark.parametrize(
    ("runs", "missing"),
    [
        ({"lint": ("completed", "success")}, ("unit",)),  # never ran
        ({"lint": ("completed", "success"), "unit": ("completed", "failure")}, ("unit",)),
        ({"lint": ("completed", "success"), "unit": ("in_progress", None)}, ("unit",)),  # still running
        ({"lint": ("completed", "cancelled"), "unit": ("completed", "timed_out")}, ("lint", "unit")),
    ],
)
def test_a_merge_while_a_required_check_has_not_passed_is_forced_and_says_which(
    runs: dict[str, tuple[str, str | None]], missing: tuple[str, ...]
) -> None:
    found = merges.read_merge(Api(["lint", "unit"], runs), "o/r", pull(by="admin"))  # type: ignore[arg-type]
    assert found is not None and found.verdict == "forced" and found.missing == missing and found.by == "admin"


def test_a_failed_status_does_not_make_up_for_a_check_run_that_did_not_pass() -> None:
    api = Api(["unit"], {"unit": ("completed", "failure")})
    api.statuses["unit"] = "success"
    found = merges.read_merge(api, "o/r", pull())  # type: ignore[arg-type]
    assert found is not None and found.verdict == "clean", "the later word of a status is a pass: it counts"
    api = Api(["unit"], {})
    api.statuses["unit"] = "pending"
    found = merges.read_merge(api, "o/r", pull())  # type: ignore[arg-type]
    assert found is not None and found.verdict == "forced"


def test_the_merge_is_recorded_with_who_and_when_when_the_rules_cannot_be_read() -> None:
    api = Api(["unit"])
    api.rules_status = 404
    found = merges.read_merge(api, "o/r", pull())  # type: ignore[arg-type]
    assert found is not None and (found.verdict, found.by) == ("unknown", "dev")
    api = Api(["unit"])
    api.checks_status = 502
    found = merges.read_merge(api, "o/r", pull())  # type: ignore[arg-type]
    assert found is not None and found.verdict == "unknown"
    assert merges.read_merge(Api([]), "o/r", pull(by=None)) is not None, "a merge by no one is still a merge"  # type: ignore[arg-type]


def test_a_branch_without_required_checks_cannot_be_merged_past_them() -> None:
    found = merges.read_merge(Api([]), "o/r", pull())  # type: ignore[arg-type]
    assert found is not None and found.verdict == "clean"


# the service --------------------------------------------------------------------------------------------------------


class MergedGh(Gh):
    """The Gh of the scale tests, with a pull request that is merged, and the reads of its merge."""

    def __init__(self, clock: Clock, api: Api, merged: dict[int, dict[str, Any]]) -> None:
        super().__init__(clock)
        self.api, self.merged = api, merged

    def request(self, method: str, path: str, *, params: Mapping[str, str] | None = None, body: Any = None) -> Response:
        self.calls.append(f"{method} {path}")
        found = path.removeprefix("/repos/o/r/pulls/")
        if method == "GET" and found.isdigit():
            return Response(200, self.merged[int(found)], {})
        return self.api.request(method, path, params=params, body=body)


def service(tmp_path: Path | None, api: Api, merged: dict[int, dict[str, Any]]) -> tuple[server.Service, list[Any]]:
    said: list[dict[str, Any]] = []
    gh = MergedGh(Clock(), api, merged)

    def reconcile(client: Any, repo: str, number: int, *_a: Any, **_k: Any) -> FullPlan:
        client.request("GET", f"/repos/{repo}/pulls/{number}")  # what the real look reads first
        return FullPlan(number, SHA, ())

    extra = f"history: {{path: {tmp_path}}}\n" if tmp_path else ""
    made = server.Service(
        parse_config(CONFIG + extra), SECRET, gh,  # type: ignore[arg-type]
        policies=NoPolicies(),  # type: ignore[arg-type]
        reconcile_fn=reconcile, apply_fn=lambda *a, **k: (),
        say=lambda kind, **f: said.append({"kind": kind, **f}), clock=gh.clock,
    )  # fmt: skip
    return made, said


def counted(made: server.Service, verdict: str, repo: str = "o/r") -> int:
    """The merges of the last 30 days with this verdict, as /metrics says them."""
    wanted = f'autopilot_merges_recent{{repo="{repo}",verdict="{verdict}",window="30d"}} '
    return int(next(x for x in made.metrics().splitlines() if x.startswith(wanted)).removeprefix(wanted))


def look(made: server.Service, number: int = 7) -> None:
    made.handle(("pr", "o/r", number))


def test_a_look_at_a_merged_pull_request_says_who_merged_it_and_counts_a_forced_one(tmp_path: Path) -> None:
    api = Api(["unit"], {})
    made, said = service(tmp_path, api, {7: pull(by="admin")})
    look(made)
    event = next(s for s in said if s["kind"] == "merge")
    assert (event["pr"], event["by"], event["verdict"], event["missing"]) == (7, "admin", "forced", ["unit"])
    text = made.metrics()
    assert 'autopilot_merges_recent{repo="o/r",verdict="forced",window="30d"} 1' in text
    assert 'autopilot_merges_recent{repo="o/r",verdict="clean",window="30d"} 0' in text, "every verdict has a line"
    forced = [x for x in text.splitlines() if x.startswith("autopilot_forced_merge_timestamp_seconds{")]
    assert forced == [
        'autopilot_forced_merge_timestamp_seconds{repo="o/r",pr="7",by="admin",missing="unit"} 1796349600'
    ], "the pull request, who, the missing checks, and when (the value)"
    records = [json.loads(line) for f in tmp_path.rglob("*.jsonl") for line in f.read_text().splitlines()]
    merged = [r for r in records if r["kind"] == "merge"]
    assert len(merged) == 1 and merged[0]["pr"] == 7 and merged[0]["data"]["by"] == "admin"
    assert merged[0]["data"]["at"] == "2026-12-04T02:00:00Z"


def test_a_merge_is_recorded_and_counted_once_however_often_it_is_looked_at_and_across_a_restart(
    tmp_path: Path,
) -> None:
    made, _ = service(tmp_path, Api(["unit"], {}), {7: pull(by="admin")})
    look(made)
    look(made)
    assert counted(made, "forced") == 1
    again, said = service(tmp_path, Api(["unit"], {}), {7: pull(by="admin")})  # a new task, the same history
    look(again)
    assert counted(again, "forced") == 1, "the merge is read back from the history: a restart loses nothing"
    assert not any(s["kind"] == "merge" for s in said), "and it is not recorded again"
    without, _ = service(None, Api(["unit"], {}), {7: pull(by="admin")})  # no history: remembered in memory
    look(without)
    look(without)
    assert counted(without, "forced") == 1


def test_a_clean_and_a_queue_merge_are_counted_but_not_as_forced(tmp_path: Path) -> None:
    made, _ = service(
        tmp_path, Api(["unit"], {"unit": ("completed", "success")}), {7: pull(), 8: pull(by=merges.QUEUE_BOT)}
    )
    look(made, 7)
    look(made, 8)
    assert counted(made, "clean") == 1 and counted(made, "queue") == 0
    text = made.metrics()
    assert "autopilot_forced_merge_timestamp_seconds{" not in text, "only a forced merge is listed"


def test_a_pull_request_that_is_not_merged_adds_no_request_and_no_merge(tmp_path: Path) -> None:
    api = Api(["unit"], {})
    made, said = service(tmp_path, api, {7: pull(merged=False)})
    look(made)
    assert api.asked == [] and counted(made, "forced") == 0 and not any(s["kind"] == "merge" for s in said)


def test_the_merge_of_a_pull_request_the_look_did_not_read_costs_nothing() -> None:
    """The merge is read from what the look read: it never asks GitHub for the pull request itself."""
    api = Api(["unit"], {})
    made, _ = service(None, api, {7: pull(by="admin")})
    made._reconcile = lambda *a, **k: FullPlan(7, SHA, ())  # type: ignore[assignment]
    look(made)
    assert api.asked == [] and counted(made, "forced") == 0


def test_a_failure_to_read_a_merge_does_not_stop_the_look() -> None:
    api = Api(["unit"], {})
    api.rules_status = 502
    made, said = service(None, api, {7: pull(by="admin")})
    look(made)
    assert counted(made, "unknown") == 1, "recorded with who and when; the verdict is unknown"
    assert any(s["kind"] == "plan" or s["kind"] == "merge" for s in said)


def test_a_login_with_a_quote_cannot_break_the_metrics_text() -> None:
    assert server._label('a"b\\c\nd') == 'a\\"b\\\\c\\nd'


# the log behind the numbers -----------------------------------------------------------------------------------------

DAY = 86400.0


def test_the_log_counts_the_last_day_and_the_last_month_and_lists_the_forced_ones_oldest_first() -> None:
    now = 100 * DAY
    log = merges.MergeLog()
    log.add(merges.Merged(now - 40 * DAY, "o/r", "forced", "old", 1))  # beyond the month: forgotten
    log.add(merges.Merged(now - 20 * DAY, "o/r", "forced", "a", 2, ("E2E",)))
    log.add(merges.Merged(now - 2 * 3600, "o/r", "forced", "b", 3, ("CI", "E2E")))
    log.add(merges.Merged(now - 1 * 3600, "o/r", "clean", "c", 4))
    assert log.counts(now, DAY) == {("o/r", "forced"): 1, ("o/r", "clean"): 1}
    assert log.counts(now, 30 * DAY) == {("o/r", "forced"): 2, ("o/r", "clean"): 1}
    assert [(m.pr, m.by, m.missing) for m in log.forced(now, 30 * DAY)] == [(2, "a", ("E2E",)), (3, "b", ("CI", "E2E"))]


def test_the_log_is_filled_from_the_history_so_a_restart_loses_nothing(tmp_path: Path) -> None:
    first, _ = service(tmp_path, Api(["unit"], {}), {7: pull(by="admin")})
    look(first)
    second, _ = service(tmp_path, Api(["unit"], {}), {})  # a new task: it only reads the history back
    assert second.history is not None and second.history.load("o/r") > 0
    assert counted(second, "forced") == 1
    line = next(x for x in second.metrics().splitlines() if x.startswith("autopilot_forced_merge_timestamp_seconds{"))
    assert 'pr="7"' in line and 'by="admin"' in line and 'missing="unit"' in line


def test_a_series_per_repository_and_verdict_exists_before_any_merge() -> None:
    made, _ = service(None, Api([]), {})
    lines = [x for x in made.metrics().splitlines() if x.startswith("autopilot_merges_recent{")]
    assert len(lines) == 4 * 2 and all(x.endswith(" 0") for x in lines), "four verdicts, two windows, all at 0"
