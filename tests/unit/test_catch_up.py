"""What makes the merge records trustworthy where the service only watches: a missed merge is picked up, and a queue
merge is judged by its queue entry, with the E2E the current flow ran on it."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
from test_merges import MERGE_SHA, Api, pull, service

from osac_ci.github.api import Response
from osac_ci.service import reconcile, server
from osac_ci.service.queue import EntryPlan
from osac_ci.service.reconcile import CiState

pytestmark = pytest.mark.unit

NOW = 1796356800.0  # 2026-12-04T04:00:00Z, two hours after the merge of pull()


class Queued(Api):
    """A queue merge, with what the current flow wrote as E2E on the commit of the entry."""

    def __init__(self, e2e: str | None = "success", closed: list[dict[str, Any]] | None = None) -> None:
        super().__init__(["unit"], {})
        self.queue_run = True
        self.e2e = e2e
        self.closed = closed or []

    def request(self, method: str, path: str, *, params: Mapping[str, str] | None = None, body: Any = None) -> Response:
        if path == "/repos/o/r/pulls":
            assert params and (params["state"], params["sort"]) == ("closed", "updated")
            return Response(200, self.closed, {})
        if path == f"/repos/o/r/commits/{MERGE_SHA}/check-runs":
            self.asked.append(path)
            runs = [] if self.e2e is None else [{"id": 9, "name": "E2E", "status": "completed", "conclusion": self.e2e}]
            return Response(200, {"check_runs": runs}, {})
        if path == f"/repos/o/r/commits/{MERGE_SHA}/status":
            return Response(200, {"statuses": []}, {})
        return super().request(method, path, params=params, body=body)


class LookClient:
    """What a look hands to the merge reading: the pull request it read, and GitHub for the rest."""

    def __init__(self, api: Api) -> None:
        self.api = api

    def cached(self, path: str) -> Response:
        return Response(200, pull(), {})

    def request(self, method: str, path: str, *, params: Mapping[str, str] | None = None, body: Any = None) -> Response:
        return self.api.request(method, path, params=params, body=body)


def entry(present: bool = True, ci: str = "passed", e2e: str = "running", gate: str = "pending") -> EntryPlan:
    number = 7 if present else 0  # an entry that is gone names no pull request
    return EntryPlan("o/r", MERGE_SHA, number, present, CiState(ci), e2e, "", gate, "", (), (), ())


def look_at_entry(made: server.Service, plan: EntryPlan) -> None:
    made._reconcile_entry = lambda *a, **k: plan  # type: ignore[assignment]
    made.default_branch = lambda repo: "main"  # type: ignore[method-assign]
    made.handle(("entry", "o/r", MERGE_SHA))


def merge_records(folder: Path) -> list[dict[str, Any]]:
    lines = [json.loads(line) for f in folder.rglob("*.jsonl") for line in f.read_text().splitlines()]
    return [r["data"] for r in lines if r["kind"] == "merge"]


@pytest.mark.parametrize(
    ("current", "ci", "e2e", "gate"),
    [
        ("success", "passed", "passed", "passed"),
        ("failure", "passed", "failed", "failed"),
        ("success", "failed", "passed", "failed"),  # the current flow merged what the gate would have refused
    ],
)
def test_a_watched_queue_merge_is_judged_by_its_entry_with_the_e2e_of_the_current_flow(
    tmp_path: Path, current: str, ci: str, e2e: str, gate: str
) -> None:
    made, _ = service(tmp_path, Queued(current), {7: pull()})
    assert made.config.is_dry("o/r")
    assert made.history is not None
    made.history.look("o/r", "pr", 7, "a" * 40, {"gate": ("pending", ""), "e2e": ("running", "")})
    look_at_entry(made, entry(ci=ci))  # waits for a run the service never starts
    look_at_entry(made, entry(present=False, ci="none", e2e="none"))  # gone: it takes nothing back
    made.handle(("pr", "o/r", 7))
    [merged] = merge_records(tmp_path)
    assert (merged["gate"], merged["ci"], merged["e2e"], merged["gate_of"]) == (gate, ci, e2e, "entry")
    assert merged["e2e_of"] == "current-flow"


def test_without_an_e2e_of_the_current_flow_the_entry_stays_as_it_was(tmp_path: Path) -> None:
    made, _ = service(tmp_path, Queued(None), {7: pull()})
    look_at_entry(made, entry())
    made.handle(("pr", "o/r", 7))
    [merged] = merge_records(tmp_path)
    assert (merged["gate"], merged["e2e"]) == ("pending", "running") and "e2e_of" not in merged


def test_a_queue_merge_whose_entry_was_never_seen_is_not_judged_by_the_head_commit(tmp_path: Path) -> None:
    made, _ = service(tmp_path, Queued(), {7: pull()})
    assert made.history is not None
    made.history.look("o/r", "pr", 7, "a" * 40, {"gate": ("passed", ""), "e2e": ("passed", "")})
    made.handle(("pr", "o/r", 7))
    [merged] = merge_records(tmp_path)
    assert merged["verdict"] == "queue" and "gate" not in merged and "e2e" not in merged
    assert 'verdict="queue",gate="unrecorded",window="30d"} 1' in made.metrics()


def test_an_old_record_that_took_the_head_commit_for_a_queue_merge_counts_as_unrecorded(tmp_path: Path) -> None:
    made, _ = service(tmp_path, Queued(), {})
    assert made.history is not None
    old = {"by": "dev", "at": "2026-12-04T02:00:00Z", "verdict": "queue", "gate": "pending", "rev": 2}
    made.history.merge("o/r", 7, MERGE_SHA, "merge:7:old:r2", old)
    clean = {**old, "verdict": "clean", "gate": "passed"}
    made.history.merge("o/r", 8, "e" * 40, "merge:8:old:r2", clean)
    again, _ = service(tmp_path, Queued(), {})
    assert again.history is not None
    again.history.load("o/r")
    again._now = lambda: NOW
    text = again.metrics()
    assert 'verdict="queue",gate="unrecorded",window="30d"} 1' in text
    assert 'verdict="clean",gate="passed",window="30d"} 1' in text, "a direct merge is judged by the head, as before"


def closed(number: int, merged_at: str | None) -> dict[str, Any]:
    return {"number": number, "merged_at": merged_at, "merge_commit_sha": MERGE_SHA}


def marked(made: server.Service) -> list[int]:
    seen: list[int] = []
    made._mark = lambda key, **k: seen.append(key[2])  # type: ignore[method-assign]
    made.catch_up()
    return seen


def test_catching_up_looks_at_the_merges_that_have_no_record_and_only_those(tmp_path: Path) -> None:
    listed = [
        closed(7, "2026-12-04T02:00:00Z"),
        closed(8, "2026-12-04T03:00:00Z"),
        closed(9, None),  # closed without a merge
        closed(10, "2026-12-01T03:00:00Z"),  # older than two days
    ]
    made, said = service(tmp_path, Queued(closed=listed), {7: pull()})
    made._now = lambda: NOW
    assert marked(made) == [7, 8]
    assert [s["prs"] for s in said if s["kind"] == "catch-up"] == [[7, 8]]
    del made._mark  # the real one again
    made.handle(("pr", "o/r", 7))
    assert marked(made) == [8], "once it is recorded it is not looked at again"


def test_a_catch_up_that_github_refuses_is_reported_and_raises_nothing(tmp_path: Path) -> None:
    api = Queued()
    api.closed = {"message": "Server Error"}  # type: ignore[assignment]  # not a list: not an answer
    made, said = service(tmp_path, api, {})
    assert marked(made) == []
    assert [s["key"] for s in said if s["kind"] == "error"] == [["catch-up", "o/r"]]


def test_where_the_service_acts_its_own_e2e_is_the_one_that_counts(tmp_path: Path) -> None:
    api = Queued("success")
    made, _ = service(tmp_path, api, {7: pull()})
    made.config = made.config.model_copy(update={"dry_run": False})
    assert not made.config.is_dry("o/r")
    assert made.history is not None
    made.history.look("o/r", "entry", 7, MERGE_SHA, {"gate": ("pending", ""), "e2e": ("running", "")})
    made._note_merge(LookClient(api), "o/r", 7)
    [merged] = merge_records(tmp_path)
    assert (merged["gate"], merged["e2e"]) == ("pending", "running") and "e2e_of" not in merged
    assert f"/repos/o/r/commits/{MERGE_SHA}/check-runs" not in api.asked


def test_the_memory_and_the_cache_are_in_the_metrics(tmp_path: Path) -> None:
    made, _ = service(tmp_path, Queued(), {})
    assert "autopilot_cache_bytes" not in made.metrics()
    made.etags = server.EtagCache()
    text = made.metrics()
    assert "autopilot_cache_entries 0" in text and "autopilot_cache_bytes 0" in text
    assert server.resident_bytes() > 1_000_000 and server.resident_bytes(tmp_path / "none") == 0


def test_an_e2e_run_whose_jobs_are_gone_is_passed_over(tmp_path: Path) -> None:
    class Runs:
        def request(self, method: str, path: str, *, params: Any = None, body: Any = None) -> Response:
            if path.endswith("/e2e.yml/runs"):
                listed = [{"id": i, "display_title": "wanted", "status": "completed"} for i in (3, 2)]
                return Response(200, {"workflow_runs": listed}, {})
            if path.endswith("/runs/3/jobs"):
                return Response(404, {"message": "Not Found"}, {})
            return Response(200, {"jobs": [{"name": "vmaas", "status": "completed", "conclusion": "success"}]}, {})

    run = reconcile.find_run(Runs(), "o/r", "e2e.yml", lambda name: name == "wanted")  # type: ignore[arg-type]
    assert run is not None and run.id == 2
