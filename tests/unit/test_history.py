"""The history log: what the service saw and did, one JSON line each, recorded once however often it is looked at."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from test_scale import SHA, World, sha_of

from osac_ci.cli import main
from osac_ci.service import history
from osac_ci.service.config import ConfigError, parse_config
from osac_ci.service.history import FileSink, History
from osac_ci.service.reconcile import CiState, JobEnd, ended_jobs

pytestmark = pytest.mark.unit
NOW = 1_780_000_000.0  # 2026-05-28 in UTC
REPO = "o/r"


def job(i: int, conclusion: str = "success", attempt: int = 1, step: str = "") -> JobEnd:
    return JobEnd(i, f"job-{i}", 500, attempt, conclusion, "2026-12-03T10:00:00Z", "2026-12-03T10:02:30Z", step)


def make(tmp_path: Path, kinds: tuple[str, ...] = history.KINDS, said: list[Any] | None = None) -> History:
    return History(FileSink(tmp_path), kinds, lambda: NOW, lambda kind, **f: (said or []).append((kind, f)))


def records(tmp_path: Path) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for path in sorted(tmp_path.glob("*__*/*.jsonl")):
        out += [json.loads(line) for line in path.read_text().splitlines()]
    return out


# the jobs that ended --------------------------------------------------------------------------------------------------


def test_a_job_that_ended_is_recorded_once_with_its_duration_and_failed_step(tmp_path: Path) -> None:
    h = make(tmp_path)
    ended = [job(1), job(2, "failure", step="Build and load component images")]
    assert h.look(REPO, "pr", 7, SHA, {}, ended) == 2
    assert h.look(REPO, "pr", 7, SHA, {}, ended) == 0, "the same look again adds nothing"
    first, second = records(tmp_path)
    assert first["kind"] == "job" and first["pr"] == 7 and first["sha"] == SHA and first["repo"] == REPO
    assert first["data"] == {
        "scope": "pr", "name": "job-1", "run": 500, "job": 1, "attempt": 1, "conclusion": "success",
        "started": "2026-12-03T10:00:00Z", "ended": "2026-12-03T10:02:30Z", "seconds": 150, "failed_step": "",
    }  # fmt: skip
    assert second["data"]["failed_step"] == "Build and load component images"


def test_the_same_job_run_again_is_a_new_record_and_the_same_attempt_is_not(tmp_path: Path) -> None:
    h = make(tmp_path)
    h.look(REPO, "pr", 7, SHA, {}, [job(1, "failure")])
    assert h.look(REPO, "pr", 7, SHA, {}, [job(1, "failure")]) == 0
    assert h.look(REPO, "pr", 7, SHA, {}, [job(1, "success", attempt=2)]) == 1, "a re-run is the evidence flakes need"


def test_a_restart_reads_the_newest_files_back_and_records_nothing_twice(tmp_path: Path) -> None:
    h = make(tmp_path)
    h.look(REPO, "pr", 7, SHA, {"gate": ("pending", "waiting for E2E")}, [job(1)])
    after = make(tmp_path)  # a new process, the same directory
    assert after.look(REPO, "pr", 7, SHA, {"gate": ("pending", "waiting for E2E")}, [job(1)]) == 0
    assert after.look(REPO, "pr", 7, SHA, {"gate": ("passed", "CI and E2E passed")}, [job(1)]) == 1


def test_a_job_with_no_times_is_recorded_without_a_duration(tmp_path: Path) -> None:
    h = make(tmp_path)
    odd = JobEnd(9, "x", 1, 1, "success", "", "", "")
    h.look(REPO, "pr", 1, SHA, {}, [odd])
    assert records(tmp_path)[0]["data"]["seconds"] is None


# the states --------------------------------------------------------------------------------------------------------


def test_a_state_is_recorded_when_it_changes_with_where_it_came_from(tmp_path: Path) -> None:
    h = make(tmp_path)
    assert h.look(REPO, "pr", 7, SHA, {"ci": ("running", ""), "gate": ("pending", "waiting for CI")}) == 2
    assert h.look(REPO, "pr", 7, SHA, {"ci": ("running", ""), "gate": ("pending", "waiting for CI")}) == 0
    assert h.look(REPO, "pr", 7, SHA, {"ci": ("failed", "failed: unit"), "gate": ("failed", "CI failed: unit")}) == 2
    changes = [r["data"] for r in records(tmp_path) if r["kind"] == "state"]
    assert [(c["field"], c["from"], c["to"]) for c in changes] == [
        ("ci", None, "running"), ("gate", None, "pending"), ("ci", "running", "failed"), ("gate", "pending", "failed"),
    ]  # fmt: skip
    assert changes[-1]["why"] == "CI failed: unit"


def test_a_state_of_one_commit_does_not_hide_the_same_state_of_the_next(tmp_path: Path) -> None:
    h = make(tmp_path)
    h.look(REPO, "pr", 7, sha_of(1), {"gate": ("failed", "x")})
    assert h.look(REPO, "pr", 7, sha_of(2), {"gate": ("failed", "x")}) == 1, "a new commit starts again"


def test_the_same_state_of_a_pull_request_and_of_its_queue_entry_are_kept_apart(tmp_path: Path) -> None:
    h = make(tmp_path)
    h.look(REPO, "pr", 7, SHA, {"gate": ("passed", "")})
    assert h.look(REPO, "entry", 7, SHA, {"gate": ("passed", "")}) == 1


# the actions -------------------------------------------------------------------------------------------------------


def test_every_action_is_recorded_with_its_reason(tmp_path: Path) -> None:
    h = make(tmp_path)
    done = ["started the E2E run: alpha", "created E2E: pending (running)", "cancelled run 77"]
    reasons = {"started": "the decision was start", "created": "waiting for E2E", "cancelled": "a newer commit"}
    assert h.look(REPO, "pr", 7, SHA, {}, (), done, reasons) == 3
    assert [(r["data"]["what"], r["data"]["why"]) for r in records(tmp_path)] == [
        ("started the E2E run: alpha", "the decision was start"),
        ("created E2E: pending (running)", "waiting for E2E"),
        ("cancelled run 77", "a newer commit"),
    ]
    assert h.look(REPO, "pr", 7, SHA, {}, (), ["cancelled run 77"], reasons) == 1, "an action happened again: recorded"


def test_only_the_kinds_asked_for_are_recorded(tmp_path: Path) -> None:
    h = make(tmp_path, kinds=("jobs",))
    assert h.look(REPO, "pr", 7, SHA, {"gate": ("passed", "")}, [job(1)], ["cancelled run 1"]) == 1
    assert [r["kind"] for r in records(tmp_path)] == ["job"]


@pytest.mark.parametrize(("kinds", "expected"), [(("states",), ["state"]), (("actions",), ["action"]), ((), [])])
def test_a_kind_that_is_not_asked_for_is_not_recorded(
    tmp_path: Path, kinds: tuple[str, ...], expected: list[str]
) -> None:
    h = make(tmp_path, kinds=kinds)
    h.look(REPO, "pr", 7, SHA, {"gate": ("passed", "")}, [job(1)], ["cancelled run 1"])
    assert [r["kind"] for r in records(tmp_path)] == expected


# the files ----------------------------------------------------------------------------------------------------------


def test_the_files_are_one_per_repository_and_month_and_a_cut_line_is_skipped(tmp_path: Path) -> None:
    sink = FileSink(tmp_path)
    sink.append("o/r", NOW, ['{"v":1,"kind":"x"}'])
    sink.append("o/r", NOW + 40 * 86400, ['{"v":1,"kind":"y"}'])
    sink.append("o/other", NOW, ['{"v":1,"kind":"z"}'])
    assert sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*.jsonl")) == [
        "o__other/2026-05.jsonl", "o__r/2026-05.jsonl", "o__r/2026-07.jsonl",
    ]  # fmt: skip
    (tmp_path / "o__r" / "2026-05.jsonl").write_text(
        '{"v":1,"kind":"x"}\n{"v":1,"kind":"cut\n{"v":2,"kind":"future"}\n'
    )
    assert [r["kind"] for r in sink.recent("o/r")] == ["x", "y"]


def test_only_the_two_newest_files_are_read_back(tmp_path: Path) -> None:
    sink = FileSink(tmp_path)
    for month in range(4):
        sink.append("o/r", NOW + month * 31 * 86400, [json.dumps({"v": 1, "kind": f"m{month}"})])
    assert [r["kind"] for r in sink.recent("o/r")] == ["m2", "m3"]


def test_old_months_are_deleted_and_nothing_else(tmp_path: Path) -> None:
    sink = FileSink(tmp_path)
    for month in range(5):
        sink.append("o/r", NOW - month * 31 * 86400, ['{"v":1}'])
    (tmp_path / "o__r" / "notes.txt").write_text("keep")
    (tmp_path / "other-dir").mkdir()
    (tmp_path / "other-dir" / "2020-01.jsonl").write_text("{}")
    removed = sink.prune(keep_months=3, now=NOW)
    assert sorted(p.name for p in removed) == ["2026-01.jsonl", "2026-02.jsonl"]
    assert (tmp_path / "o__r" / "notes.txt").exists() and (tmp_path / "other-dir" / "2020-01.jsonl").exists()


def test_a_directory_that_cannot_be_written_is_said_and_does_not_stop_the_look(tmp_path: Path) -> None:
    said: list[Any] = []
    blocked = tmp_path / "file"
    blocked.write_text("a file where the directory should be")
    h = History(FileSink(blocked), history.KINDS, lambda: NOW, lambda kind, **f: said.append((kind, f)))
    assert h.look(REPO, "pr", 7, SHA, {"gate": ("passed", "")}, [job(1)]) == 0
    assert said and said[0][0] == "history-error"
    assert h.look(REPO, "pr", 7, SHA, {"gate": ("passed", "")}, [job(1)]) == 0, "tried again, not remembered as written"


# the jobs of GitHub ------------------------------------------------------------------------------------------------


def test_ended_jobs_come_from_the_jobs_of_a_run_and_from_the_check_runs_of_a_commit() -> None:
    jobs = [
        {"id": 5, "name": "unit", "status": "completed", "conclusion": "failure", "run_attempt": 2,
         "started_at": "a", "completed_at": "b",
         "steps": [{"name": "Set up", "conclusion": "success"}, {"name": "Run tests", "conclusion": "failure"}]},
        {"id": 4, "name": "lint", "status": "completed", "conclusion": "success"},  # a check run: no steps, no attempt
        {"id": 6, "name": "e2e", "status": "in_progress"},
        {"id": 7, "name": "CI", "status": "completed", "conclusion": "success"},
        {"name": "no id", "status": "completed"},
    ]  # fmt: skip
    ended = ended_jobs(jobs, 500, skip="CI")
    assert [(j.id, j.name, j.attempt, j.failed_step) for j in ended] == [
        (4, "lint", 1, ""),
        (5, "unit", 2, "Run tests"),
    ]


# the service --------------------------------------------------------------------------------------------------------


def hist_world(tmp_path: Path, events: str = "") -> World:
    world = World(extra=f"history: {{path: {tmp_path}{events}}}\n")
    world.pull(4, sha_of(4))
    return world


class FullPlan:
    def __init__(self, number: int, sha: str, ended: tuple[JobEnd, ...], gate: str = "pending") -> None:
        self.number, self.head_sha, self.open, self.start, self.e2e = number, sha, True, (), "pending"
        self.ci = CiState("running", 500, 1, ("unit",) if gate == "failed" else (), ("e2e",))
        self.e2e_why, self.gate, self.gate_why, self.decision, self.ended = (
            "waiting",
            gate,
            f"gate {gate}",
            "start",
            ended,
        )

    def as_dict(self) -> dict[str, Any]:
        return {"pr": self.number}


def test_a_look_at_a_pull_request_leaves_its_jobs_states_and_actions_in_the_history(tmp_path: Path) -> None:
    world = hist_world(tmp_path)
    plans = [FullPlan(4, sha_of(4), (job(1), job(2, "failure", step="Run")), "failed")]
    world.service._reconcile = lambda *a, **k: plans[0]
    world.service._apply = lambda *a, **k: ("updated gate: failure (gate failed)", "cancelled run 77")
    world.service.config = world.service.config.model_copy(update={"dry_run": False})
    world.service.handle(("pr", "o/r", 4))
    world.service.handle(("pr", "o/r", 4))  # looked at again: nothing new but the actions it took again
    kinds = [
        (r["kind"], r["data"].get("field") or r["data"].get("what") or r["data"]["name"]) for r in records(tmp_path)
    ]
    assert kinds[:5] == [("job", "job-1"), ("job", "job-2"), ("state", "ci"), ("state", "e2e"), ("state", "gate")]
    assert kinds[5:7] == [("action", "updated gate: failure (gate failed)"), ("action", "cancelled run 77")]
    cancel = next(r for r in records(tmp_path) if r["data"].get("what") == "cancelled run 77")
    assert cancel["data"]["why"] == "a newer commit made the run stale" and cancel["pr"] == 4
    ci = next(r for r in records(tmp_path) if r["data"].get("field") == "ci")
    assert ci["data"]["why"] == "failed: unit"


def test_a_dry_run_records_what_it_saw_and_no_action(tmp_path: Path) -> None:
    world = hist_world(tmp_path)
    world.service._reconcile = lambda *a, **k: FullPlan(4, sha_of(4), (job(1),))
    world.service.handle(("pr", "o/r", 4))
    assert sorted({r["kind"] for r in records(tmp_path)}) == ["job", "state"]


def test_a_history_that_breaks_does_not_break_the_look(tmp_path: Path) -> None:
    world = hist_world(tmp_path)
    world.service._reconcile = lambda *a, **k: object()  # a plan the history cannot read
    with pytest.raises(AttributeError):
        world.service.handle(("pr", "o/r", 4))  # the look itself fails here, as it always did
    world = hist_world(tmp_path)
    world.service._reconcile = lambda *a, **k: FullPlan(4, sha_of(4), (job(1),))
    assert world.service.history is not None
    world.service.history.look = lambda *a, **k: 1 / 0  # type: ignore[method-assign]
    world.service.handle(("pr", "o/r", 4))
    assert any(s["kind"] == "history-error" for s in world.said)


def test_no_history_block_means_nothing_is_recorded_and_no_directory_is_made(tmp_path: Path) -> None:
    world = World()
    assert world.service.history is None
    world.service.handle(("pr", "o/r", 4))
    assert list(tmp_path.iterdir()) == []


def test_a_queue_entry_is_recorded_with_its_scope_and_the_reason_for_a_cancel(tmp_path: Path) -> None:
    world = hist_world(tmp_path)

    class Entry(FullPlan):
        def __init__(self) -> None:
            super().__init__(4, SHA, (job(1, "failure"),), "failed")
            self.present, self.sha = True, SHA

    world.service._reconcile_entry = lambda *a, **k: Entry()
    world.service._apply_entry = lambda *a, **k: ("cancelled run 9",)
    world.service.config = world.service.config.model_copy(update={"dry_run": False})
    world.service._entry("o/r", SHA)
    recs = records(tmp_path)
    assert {r["data"]["scope"] for r in recs} == {"entry"} and all(r["pr"] == 4 for r in recs)
    assert [r["data"]["to"] for r in recs if r["data"].get("field") == "present"] == ["yes"]
    assert next(r for r in recs if r["kind"] == "action")["data"]["why"] == "the entry failed"


# the settings and reading it back ---------------------------------------------------------------------------------


def test_the_history_settings() -> None:
    base = "webhook_secret_file: /s\napp: {id: '1', key_file: /k, login: b}\nrepos: {o/r: {}}\n"
    assert parse_config(base).history is None
    got = parse_config(base + "history: {path: /data/h}\n").history
    assert (
        got is not None
        and got.events == ["jobs", "states", "actions", "merges", "observations"]
        and got.keep_months == 18
    )
    for bad in ("history: {path: /h, events: [labels]}", "history: {path: /h, keep_months: 0}", "history: {}"):
        with pytest.raises(ConfigError):
            parse_config(base + bad + "\n")


def test_the_summary_counts_runs_failures_and_the_middle_duration_per_job(tmp_path: Path) -> None:
    h = make(tmp_path)
    h.look(REPO, "pr", 1, SHA, {"gate": ("passed", "")}, [job(1), job(2, "failure"), job(3)])
    h.look(
        REPO,
        "pr",
        2,
        sha_of(2),
        {},
        [JobEnd(4, "job-1", 9, 1, "success", "2026-12-03T10:00:00Z", "2026-12-03T10:10:00Z")],
    )
    table = history.summary(history.all_records(tmp_path))
    assert table["records"] == {"job": 4, "state": 1}
    assert table["jobs"]["job-1"] == {"runs": 2, "failed": 0, "skipped": 0, "median_seconds": 600}
    assert table["jobs"]["job-2"] == {"runs": 1, "failed": 1, "skipped": 0, "median_seconds": 150}
    assert history.summary(history.all_records(tmp_path), since="2999")["records"] == {}


def test_the_history_command_shows_and_summarises(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    h = make(tmp_path)
    h.look(REPO, "pr", 1, SHA, {}, [job(1)])
    h.look(REPO, "pr", 2, sha_of(2), {}, [job(2, "failure")])
    assert main(["history", "--path", str(tmp_path), "show", "--pr", "2"]) == 0
    shown = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [r["pr"] for r in shown] == [2]
    assert main(["history", "--path", str(tmp_path), "summary", "--repo", REPO]) == 0
    assert json.loads(capsys.readouterr().out)["jobs"]["job-2"]["failed"] == 1


def test_a_job_that_was_skipped_is_counted_apart_and_does_not_pull_the_duration_down(tmp_path: Path) -> None:
    h = make(tmp_path)
    skipped = JobEnd(5, "docs", 1, 1, "skipped", "2026-12-03T10:00:00Z", "2026-12-03T10:00:00Z")
    h.look(
        REPO,
        "pr",
        1,
        SHA,
        {},
        [job(1), skipped, JobEnd(6, "docs", 2, 1, "success", "2026-12-03T10:00:00Z", "2026-12-03T10:01:00Z")],
    )
    docs = history.summary(history.all_records(tmp_path))["jobs"]["docs"]
    assert docs == {"runs": 1, "failed": 0, "skipped": 1, "median_seconds": 60}


def test_a_commit_that_was_never_a_queue_entry_leaves_no_state_but_one_that_left_the_queue_does(tmp_path: Path) -> None:
    h = make(tmp_path)
    gone = {"present": ("no", "not in the queue"), "ci": ("none", ""), "gate": ("pending", "not in the queue")}
    assert h.look(REPO, "entry", None, SHA, gone) == 0, "a stray look at a commit that is no entry"
    here = {"present": ("yes", ""), "ci": ("running", ""), "gate": ("pending", "waiting for CI")}
    assert h.look(REPO, "entry", 4, SHA, here) == 3
    left = {"present": ("no", "not in the queue"), "ci": ("none", ""), "gate": ("pending", "not in the queue")}
    assert h.look(REPO, "entry", 4, SHA, left) == 2, "it was an entry: that it left (and its CI is gone) is recorded"
    assert h.look(REPO, "pr", 4, SHA, {"present": ("no", "")}) == 1, "the rule is for entries only"


def test_the_history_is_read_back_at_start_and_the_count_is_said(tmp_path: Path) -> None:
    first = World(extra=f"history: {{path: {tmp_path}}}\n")
    first.service.preload_history()
    assert [s["records"] for s in first.said if s["kind"] == "history-loaded"] == [0]
    assert first.service.history is not None
    first.service.history.look("o/r", "pr", 4, SHA, {"gate": ("passed", "")}, [job(1, "success")])
    second = World(extra=f"history: {{path: {tmp_path}}}\n")
    second.service.preload_history()
    assert [s["records"] for s in second.said if s["kind"] == "history-loaded"] == [2]
    World().service.preload_history()  # no history configured: nothing to read, nothing said


def test_a_history_directory_that_cannot_be_read_is_said_at_start_and_does_not_stop_the_service(tmp_path: Path) -> None:
    world = World(extra=f"history: {{path: {tmp_path}}}\n")
    assert world.service.history is not None

    def broken(_repo: str) -> int:
        raise OSError("input/output error")

    world.service.history.load = broken  # type: ignore[method-assign]
    world.service.preload_history()
    assert any(s["kind"] == "history-error" and "input/output error" in s["error"] for s in world.said)


# a write that fails, and two repositories in one history ---------------------------------------------------


class FailingOnce:
    """A sink whose first append fails as a full or missing file system does, then works."""

    def __init__(self, inner: FileSink) -> None:
        self.inner, self.failures = inner, 1

    def append(self, repo: str, at: float, lines: list[str]) -> None:
        if self.failures:
            self.failures -= 1
            raise OSError("no space left on device")
        self.inner.append(repo, at, lines)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)


def test_a_job_whose_write_failed_is_recorded_by_the_next_look_once_the_file_system_is_back(tmp_path: Path) -> None:
    said: list[Any] = []
    sink: Any = FailingOnce(FileSink(tmp_path))
    h = History(sink, history.KINDS, lambda: NOW, lambda kind, **f: said.append((kind, f)))
    assert h.look(REPO, "pr", 7, SHA, {}, [job(1)]) == 0
    assert any(kind == "history-error" for kind, _ in said) and records(tmp_path) == []
    assert h.look(REPO, "pr", 7, SHA, {}, [job(1)]) == 1, "the failed reservation was released"
    assert h.look(REPO, "pr", 7, SHA, {}, [job(1)]) == 0, "and once written it is not written again"
    assert [r["data"]["job"] for r in records(tmp_path)] == [1]


def test_a_job_that_is_being_written_is_not_written_twice_by_a_look_at_the_same_time(tmp_path: Path) -> None:
    h = make(tmp_path)
    key = f"job:{job(1).id}:{job(1).attempt}"
    h._pending.add(key)  # noqa: SLF001 - another look has reserved it and is writing
    assert h.look(REPO, "pr", 7, SHA, {}, [job(1)]) == 0
    h._pending.discard(key)  # noqa: SLF001
    assert h.look(REPO, "pr", 7, SHA, {}, [job(1)]) == 1


def test_two_repositories_with_the_same_pull_request_and_commit_keep_their_states_apart(tmp_path: Path) -> None:
    h = make(tmp_path)
    assert h.look("o/a", "pr", 7, SHA, {"gate": ("failed", "ci")}) == 1
    assert h.look("o/b", "pr", 7, SHA, {"gate": ("passed", "ok")}) == 1, "not taken for a repeat of the other's"
    assert (h.last_state("o/a", "pr", 7, SHA, "gate"), h.last_state("o/b", "pr", 7, SHA, "gate")) == (
        "failed",
        "passed",
    )
    assert h.look("o/a", "pr", 7, SHA, {"gate": ("failed", "ci")}) == 0, "and a repeat in the same repository still is"
    restarted = make(tmp_path)
    restarted.load("o/a")
    restarted.load("o/b")
    assert restarted.last_state("o/a", "pr", 7, SHA, "gate") == "failed"
    assert restarted.last_state("o/b", "pr", 7, SHA, "gate") == "passed"
    assert restarted.last_state("o/c", "pr", 7, SHA, "gate") == ""


def test_a_record_of_the_older_form_with_a_key_without_the_repository_is_still_read_back(tmp_path: Path) -> None:
    h = make(tmp_path)
    data = {"scope": "pr", "field": "gate", "from": None, "to": "failed", "why": "x"}
    old = {"v": 1, "ts": "2026-12-03T10:00:00Z", "repo": "o/a", "pr": 7, "sha": SHA, "kind": "state",
           "key": f"state:pr:7:{SHA}:gate", "data": data}  # fmt: skip
    h._remember(old)  # noqa: SLF001
    assert h.last_state("o/a", "pr", 7, SHA, "gate") == "failed"
    assert h.last_state("o/b", "pr", 7, SHA, "gate") == ""
