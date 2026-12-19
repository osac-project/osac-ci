"""Flake verdicts: a failed job judged from what the history recorded about the same job on other pull requests."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from test_scale import World, sha_of

from osac_ci.policy import Flakes, PolicyError, parse_policy
from osac_ci.service import flakes
from osac_ci.service.flakes import Seen
from osac_ci.service.history import FileSink, History
from osac_ci.service.reconcile import GATE, CiState, JobEnd, Plan
from osac_ci.service.writer import Check

pytestmark = pytest.mark.unit
NOW = 1_780_000_000.0
DAY = 86400.0
SHA = sha_of(1)


def seen(pr: int | None, conclusion: str, *, name: str = "unit", step: str = "", ago_days: float = 1.0,
         attempt: int = 1, sha: str | None = None) -> Seen:  # fmt: skip
    return Seen(NOW - ago_days * DAY, pr, sha or sha_of(pr or 0), name, attempt, conclusion, step, "o/r")


def index(*rows: Seen) -> flakes.JobIndex:
    found = flakes.JobIndex()
    for row in rows:
        found.add(row)
    return found


def judge(idx: flakes.JobIndex, step: str = "", pr: int = 1, attempt: int = 1, **over: Any) -> flakes.Verdict:
    args: dict[str, Any] = {
        "name": "unit", "step": step, "pr": pr, "attempt": attempt, "now": NOW, "window_days": 7, "infra_steps": (),
        "min_runs": 5, "other_prs": 2, "broken_prs": 3,
    }  # fmt: skip
    return flakes.judge(idx, **{**args, **over})


def passes(n: int, first: int = 100) -> list[Seen]:
    return [seen(first + i, "success") for i in range(n)]


def test_a_job_that_passes_on_other_pull_requests_and_fails_on_none_is_this_changes() -> None:
    verdict = judge(index(*passes(8)))
    assert verdict.verdict == flakes.RELATED
    assert verdict.why == ("passed on 8 other pull request(s); no other pull request failed it this way",)


def test_the_same_failure_on_other_pull_requests_while_it_passes_elsewhere_is_a_flake() -> None:
    idx = index(*passes(4), seen(10, "failure", step="Run tests"), seen(11, "failure", step="Run tests"))
    verdict = judge(idx, step="Run tests")
    assert (
        verdict.verdict == flakes.FLAKE
        and "2 other pull requests" in verdict.text()
        and "passed on 4" in verdict.text()
    )


def test_one_other_failure_is_not_enough() -> None:
    idx = index(*passes(6), seen(10, "failure", step="Run tests"))
    assert judge(idx, step="Run tests").verdict == flakes.RELATED


def test_a_failure_in_another_step_does_not_count_as_the_same_failure() -> None:
    idx = index(*passes(6), seen(10, "failure", step="Lint"), seen(11, "failure", step="Lint"))
    assert judge(idx, step="Run tests").verdict == flakes.RELATED
    assert judge(idx, step="").verdict == flakes.FLAKE, "a job that does not list its steps is matched by its name"


def test_failing_everywhere_and_passing_nowhere_means_main_may_be_broken() -> None:
    idx = index(*[seen(10 + i, "failure", step="Run tests") for i in range(3)], seen(20, "success", ago_days=30))
    verdict = judge(idx, step="Run tests")
    assert verdict.verdict == flakes.BROKEN and "passed on none in 7 days" in verdict.text()
    assert judge(index(*[seen(10 + i, "failure") for i in range(3)], seen(20, "success")), "").verdict == flakes.FLAKE


def test_a_failure_in_a_setup_step_is_infrastructure_whatever_else_is_known() -> None:
    idx = index(*passes(8), seen(10, "failure", step="Build and load component images"))
    verdict = judge(idx, step="Build and load component images", infra_steps=("Build and load component images",))
    assert verdict.verdict == flakes.INFRA and "failed in a setup step" in verdict.text()
    assert "1 other pull request" in verdict.text()
    assert judge(idx, step="Run tests", infra_steps=("Build and load component images",)).verdict == flakes.RELATED


def test_too_few_runs_in_the_window_is_unknown_and_old_ones_do_not_count() -> None:
    assert judge(index(*passes(3))).verdict == flakes.UNKNOWN
    old = [seen(100 + i, "success", ago_days=20) for i in range(8)]
    verdict = judge(index(*old, *passes(2)))
    assert verdict.verdict == flakes.UNKNOWN and "only 2 run(s)" in verdict.text()
    assert judge(index(*passes(3)), min_runs=3).verdict == flakes.RELATED


def test_a_cancelled_or_skipped_job_is_no_evidence_either_way() -> None:
    idx = index(*passes(4), *[seen(50 + i, "cancelled") for i in range(5)], seen(60, "skipped"))
    assert judge(idx).verdict == flakes.UNKNOWN, "4 runs that count: below the 5"


def test_the_failures_of_the_pull_request_itself_are_not_other_pull_requests() -> None:
    idx = index(
        *passes(6), seen(1, "failure", step="x"), seen(1, "failure", step="x", attempt=2), seen(7, "failure", step="x")
    )
    assert judge(idx, step="x", pr=1).verdict == flakes.RELATED, "one other pull request failed it: not two"
    assert judge(idx, step="x", pr=9).verdict == flakes.FLAKE, "for another pull request, those two are other ones"
    assert judge(index(*passes(6), seen(None, "failure", step="x")), step="x", pr=1).verdict == flakes.RELATED


def test_failing_again_on_a_later_attempt_is_part_of_the_evidence() -> None:
    verdict = judge(index(*passes(6)), attempt=3)
    assert verdict.why[0] == "failed again on attempt 3 of the same commit" and verdict.verdict == flakes.RELATED


# the job that passed on a re-run -----------------------------------------------------------------------------------


def test_a_job_that_failed_and_then_passed_on_the_same_commit_is_a_flake_with_where_it_failed() -> None:
    idx = index(seen(1, "failure", step="Run tests", sha=SHA, attempt=1))
    found = flakes.recovered(idx, name="unit", sha=SHA, attempt=2, now=NOW, window_days=7)
    assert found is not None and found.verdict == flakes.FLAKE
    assert found.text() == "failed on attempt 1 (failed in Run tests) and passed on attempt 2 of the same commit"


def test_a_job_that_did_not_fail_before_on_this_commit_is_not_a_flake() -> None:
    idx = index(seen(1, "failure", sha=sha_of(9)), seen(1, "success", sha=SHA), seen(1, "failure", sha=SHA, attempt=2))
    assert flakes.recovered(idx, name="unit", sha=SHA, attempt=2, now=NOW, window_days=7) is None
    assert flakes.recovered(index(), name="unit", sha=SHA, attempt=2, now=NOW, window_days=7) is None


# the index and the section --------------------------------------------------------------------------------------------


def test_the_index_answers_by_name_and_by_how_far_back_and_forgets_what_is_too_old() -> None:
    idx = index(seen(1, "success"), seen(2, "success", ago_days=10), seen(3, "success", name="lint"))
    assert [s.pr for s in idx.of("unit", NOW - 7 * DAY)] == [1] and [s.pr for s in idx.of("lint", 0)] == [3]
    idx.add(seen(4, "success", ago_days=20))
    idx.prune(NOW)
    assert sorted(s.pr for s in idx.of("unit", 0) if s.pr) == [1, 2]


def test_the_index_is_bounded_and_drops_the_oldest(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(flakes, "INDEX_MAX", 20)
    idx = flakes.JobIndex()
    for i in range(40):
        idx.add(Seen(NOW + i, i, sha_of(i), "unit", 1, "success", ""))
    kept = idx.of("unit", 0)
    assert len(kept) < 40 and kept[-1].pr == 39, "the newest are kept"


def test_the_section_is_a_table_of_escaped_cells_and_nothing_when_there_is_nothing() -> None:
    assert flakes.section([]) == ""
    text = flakes.section([flakes.Verdict("a|b", flakes.FLAKE, ("x\n| y",)), flakes.Verdict("lint", flakes.BROKEN, ())])
    assert "| Job | Verdict | Why |" in text and "| a b | Likely a flake | x   y |" in text
    assert "| lint | Main may be broken |" in text and text.startswith("\n#### Failed or re-run jobs")
    assert all(
        line.count("|") in (0, 4) for line in text.splitlines() if line.startswith("| a") or line.startswith("| lint")
    )


# the history feeds the index ------------------------------------------------------------------------------------------


def job(i: int, conclusion: str, attempt: int = 1, step: str = "") -> JobEnd:
    return JobEnd(i, "unit", 500, attempt, conclusion, "2026-12-03T10:00:00Z", "2026-12-03T10:01:00Z", step)


def test_a_job_that_ended_is_in_the_index_and_so_is_one_read_back_after_a_restart(tmp_path: Path) -> None:
    clock = lambda: 1_780_000_000.0  # noqa: E731
    h = History(FileSink(tmp_path), clock=clock)
    h.look("o/r", "pr", 7, SHA, {}, [job(1, "failure", step="Run tests")])
    assert [(s.pr, s.conclusion, s.step) for s in h.index.of("unit", 0)] == [(7, "failure", "Run tests")]
    again = History(FileSink(tmp_path), clock=clock)
    assert again.index.of("unit", 0) == []
    again.load("o/r")
    assert [(s.pr, s.conclusion) for s in again.index.of("unit", 0)] == [(7, "failure")]


# in the service -------------------------------------------------------------------------------------------------------


def history_records(root: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for path in sorted(root.glob("*__*/*.jsonl")) for line in path.read_text().splitlines()]


def plan_with(ended: list[JobEnd], number: int = 4, open_: bool = True) -> Plan:
    gate = Check(GATE, "in_progress", "", "waiting", "### CI Autopilot: Waiting")
    return Plan(
        "o/r", number, sha_of(number), open_, False, CiState("failed", 500, 0, ("unit",)), "pending", "waiting",
        "pending", "waiting", "start", (), (), (gate,), (), tuple(ended), "### CI Autopilot: Waiting",
    )  # fmt: skip


def flake_world(tmp_path: Path, cfg: Flakes | None = None) -> World:
    world = World(extra=f"history: {{path: {tmp_path}}}\n", flakes=cfg or Flakes(min_runs=2))
    for i in range(6):  # six pull requests that passed the job, two that failed it the same way
        world.service.history.index.add(seen(100 + i, "success"))  # type: ignore[union-attr]
    world.service.history.index.add(seen(10, "failure", step="Run tests"))  # type: ignore[union-attr]
    world.service.history.index.add(seen(11, "failure", step="Run tests"))  # type: ignore[union-attr]
    return world


def test_a_failed_job_gets_a_verdict_in_the_gate_panel_the_comment_and_the_history(tmp_path: Path) -> None:
    world = flake_world(tmp_path)
    seen_plans: list[Plan] = []
    world.service._reconcile = lambda *a, **k: plan_with([job(7, "failure", step="Run tests")])
    world.service._apply = lambda _w, plan, *a: seen_plans.append(plan) or ()  # type: ignore[func-returns-value]
    world.service.config = world.service.config.model_copy(update={"dry_run": False})
    world.service.handle(("pr", "o/r", 4))
    (plan,) = seen_plans
    panel = next(c.summary for c in plan.checks if c.name == GATE)
    assert "| unit | Likely a flake | the same failure on 2 other pull requests; passed on 6 |" in panel
    assert plan.comment.endswith(panel[panel.index("\n#### Failed or re-run jobs") :])
    recorded = [r for r in world.service.history.index.of("unit", 0) if r.pr == 4]  # type: ignore[union-attr]
    assert [r.conclusion for r in recorded] == ["failure"], "recorded after it was judged, not before"
    states = [r["data"] for r in history_records(tmp_path) if r["kind"] == "state"]
    assert {
        "scope": "pr", "field": "flake:unit", "from": None, "to": "flake",
        "why": "the same failure on 2 other pull requests; passed on 6",
    } in states  # fmt: skip


def test_a_job_that_passed_on_a_re_run_is_reported_as_a_flake(tmp_path: Path) -> None:
    world = flake_world(tmp_path)
    world.service.history.index.add(seen(4, "failure", step="Run tests", sha=sha_of(4), attempt=1))  # type: ignore[union-attr]
    plans: list[Plan] = []
    world.service._reconcile = lambda *a, **k: plan_with([job(8, "success", attempt=2)])
    world.service._apply = lambda _w, plan, *a: plans.append(plan) or ()  # type: ignore[func-returns-value]
    world.service.config = world.service.config.model_copy(update={"dry_run": False})
    world.service.handle(("pr", "o/r", 4))
    panel = next(c.summary for c in plans[0].checks if c.name == GATE)
    assert "failed on attempt 1 (failed in Run tests) and passed on attempt 2 of the same commit" in panel


@pytest.mark.parametrize("why", ["no flakes setting", "closed pull request", "nothing ended", "no history"])
def test_no_verdict_without_what_it_needs(tmp_path: Path, why: str) -> None:
    world = flake_world(tmp_path)
    ended = [job(7, "failure", step="Run tests")]
    plan = plan_with([] if why == "nothing ended" else ended, open_=why != "closed pull request")
    if why == "no flakes setting":
        world.service._policies = type("P", (), {"get": lambda self, *a: type("X", (), {"flakes": None})()})()  # type: ignore[assignment]
    if why == "no history":
        world.service.history = None
    got, states = world.service._with_flakes("o/r", plan, Flakes(min_runs=2) if why != "no flakes setting" else None)
    assert got is plan and states == {}


def test_a_verdict_that_breaks_does_not_break_the_look(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    world = flake_world(tmp_path)
    monkeypatch.setattr("osac_ci.service.server.judge", lambda *a, **k: {}["no such key"])
    world.service._reconcile = lambda *a, **k: plan_with([job(7, "failure")])
    world.service.handle(("pr", "o/r", 4))
    assert any(s["kind"] == "flakes-error" for s in world.said) and world.service._looked


# the setting ------------------------------------------------------------------------------------------------------


def test_the_flakes_setting_of_a_policy() -> None:
    base = "version: 1\nrepo: o/r\njobs:\n  a: {kind: e2e, check: A, suite: a}\n"
    assert parse_policy(base).flakes is None
    got = parse_policy(base + "flakes: {infra_steps: [Install OSAC]}\n").flakes
    assert got == Flakes(infra_steps=("Install OSAC",)) and got.window_days == 7 and got.act == "report"
    for bad in ("act: retry", "window_days: 0", "window_days: 30", "broken_prs: 1", "min_runs: 0", "other: 2"):
        with pytest.raises(PolicyError):
            parse_policy(base + f"flakes: {{{bad}}}\n")


def test_what_is_older_than_the_index_keeps_is_not_read_back_into_it(tmp_path: Path) -> None:
    sink = FileSink(tmp_path)
    old = {"v": 1, "ts": "2026-11-01T10:00:00Z", "repo": "o/r", "pr": 3, "sha": SHA, "kind": "job", "key": "job:1:1",
           "data": {"name": "unit", "attempt": 1, "conclusion": "failure", "failed_step": "x"}}  # fmt: skip
    new = {**old, "ts": "2026-12-03T10:00:00Z", "key": "job:2:1", "pr": 4}
    sink.append("o/r", 1_780_000_000.0, [json.dumps(old), json.dumps(new)])
    h = History(sink, clock=lambda: 1_796_300_000.0)  # 2026-12-03
    h.load("o/r")
    assert [s.pr for s in h.index.of("unit", 0)] == [4]


# --- one index serves every repository, and a job name is not unique across them -------------------


def of_repo(rows: list[Seen], repo: str) -> list[Seen]:
    from dataclasses import replace

    return [replace(row, repo=repo) for row in rows]


def test_the_runs_of_a_job_of_another_repository_are_not_evidence() -> None:
    elsewhere = of_repo([seen(10 + i, "failure", step="Run tests") for i in range(3)] + passes(6), "o/other")
    mine = of_repo(passes(6, first=200), "o/r")
    idx = index(*elsewhere, *mine)
    assert judge(idx, step="Run tests").verdict == flakes.FLAKE, "unscoped: the other repository's failures count"
    scoped = judge(idx, step="Run tests", repo="o/r")
    assert scoped.verdict == flakes.RELATED, "scoped: nothing failed it here"
    assert "passed on 6 other pull request" in scoped.text()
    assert judge(idx, step="Run tests", repo="o/other").verdict == flakes.FLAKE


def test_a_job_that_passed_on_a_re_run_is_only_found_in_the_repository_it_ran_in() -> None:
    sha = sha_of(5)
    rows = of_repo([seen(5, "failure", attempt=1, sha=sha, step="Run tests")], "o/other")
    idx = index(*rows)
    args = {"name": "unit", "sha": sha, "attempt": 2, "now": NOW, "window_days": 7}
    assert flakes.recovered(idx, repo="o/r", **args) is None
    assert flakes.recovered(idx, repo="o/other", **args) is not None


def test_the_index_keeps_the_repository_of_the_record_it_was_built_from() -> None:
    from osac_ci.service.history import History

    record = {"ts": "2026-12-03T10:00:00Z", "repo": "o/a", "pr": 4, "sha": SHA, "kind": "job", "key": "job:1:1",
              "data": {"name": "unit", "attempt": 1, "conclusion": "failure", "failed_step": "Run"}}  # fmt: skip
    history = History.__new__(History)
    history.index = flakes.JobIndex()  # type: ignore[attr-defined]
    history._index(record)  # noqa: SLF001
    assert [s.repo for s in history.index.of("unit", 0.0)] == ["o/a"]  # type: ignore[attr-defined]
