"""A fast track: a person of the fast-track team skips every test of one pull request. The E2E check of the commit says
who and why, the CI workflow is stopped and run again, and the merge queue entry of that pull request is not tested."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

import pytest

from osac_ci import cli, e2e_check, fast_mark, fast_track
from osac_ci.e2e_check import Write
from osac_ci.github.api import GitHubError, Response
from osac_ci.policy import PolicyError, parse_policy

pytestmark = pytest.mark.unit
HEAD = "a" * 40
OTHER = "b" * 40
BASE = "d" * 40
REASON = "Production is down, the fix was reviewed in chat"
POLICY_CI = parse_policy("""
version: 1
repo: o/r
fast_track: {team: ci-duty, ci_check: CI}
jobs:
  vmaas: {kind: e2e, check: "E2E / VMaaS", suite: vmaas}
""")
POLICY = parse_policy("""
version: 1
repo: o/r
fast_track: {team: ci-duty}
jobs:
  vmaas: {kind: e2e, check: "E2E / VMaaS", suite: vmaas}
""")


class Gh:
    """One pull request (#7), the members of the team, check runs, and the workflow runs of the commit."""

    def __init__(self, author: str = "dev", files: tuple[str, ...] = ("src/a.go",), state: str = "open") -> None:
        self.author, self.files, self.state, self.head = author, files, state, HEAD
        self.team = {"duty-person"}
        self.checks: list[dict[str, Any]] = []
        self.runs: list[dict[str, Any]] = []  # suites: workflow_dispatch runs
        self.ci_runs: list[dict[str, Any]] = []  # the CI workflow runs of the commit
        self.cancelled: list[int] = []
        self.rerun: list[int] = []
        self.cancel_status = 202
        self.rerun_status = 201
        self.check_status = 201  # what writing the E2E check answers
        self.ci_check_app = "github-actions"  # who a check that is not E2E is attributed to (the token used)
        self.ci_write_status = 201  # what writing a check that is not E2E answers
        self.list_after_write_fails = False  # listing the open pull requests fails once the check is written
        self.withdraw_status = 201  # what writing the withdrawing check answers
        self.withdraw_failures = 0  # how many times it fails first
        self.others_after_write: list[dict[str, Any]] = []  # open pull requests that appear when the check is written
        self.others: list[dict[str, Any]] = []  # other open pull requests, of any branch: {number, sha}
        self.compared: list[str] = []  # what was compared: "<base>...<head>"
        self.reported_files: int | None = None  # changed_files of the pull request; -1: not given
        self.renames: dict[str, str] = {}  # new name -> old name
        self.list_status = 200  # what listing the workflow runs answers
        self.ends_when_cancelled = True

    def request(self, method: str, path: str, *, params: Mapping[str, str] | None = None, body: Any = None) -> Response:
        if method == "GET" and path in ("/repos/o/r/pulls/7", "/repos/o/r/pulls/8"):  # #8: same head commit
            pull: dict[str, Any] = {
                "state": self.state,
                "head": {"sha": self.head, "label": "dev:feature"},
                "base": {"sha": BASE, "ref": "main"},
                "user": {"login": self.author},
            }
            if self.reported_files is not None:
                pull["changed_files"] = self.reported_files if self.reported_files >= 0 else None
            else:
                pull["changed_files"] = len(self.files)
            if pull["changed_files"] is None:
                del pull["changed_files"]
            return Response(200, pull, {})
        if method == "GET" and path.startswith("/repos/o/r/compare/"):
            self.compared.append(path.removeprefix("/repos/o/r/compare/"))
            entries: list[dict[str, str]] = [{"filename": f} for f in self.files]
            for new, old in self.renames.items():
                entries.append({"filename": new, "previous_filename": old})
            assert not params, "one read, no paging"
            return Response(200, {"files": entries[:300]}, {})  # GitHub puts 300 files at most in a comparison
        if method == "GET" and path == "/repos/o/r/pulls":
            assert (params or {}).get("state") == "open" and "head" not in (params or {}), "every open pull request"
            if self.list_after_write_fails and any(c["name"] == "E2E" for c in self.checks):
                return Response(502, {"message": "no"}, {})
            return Response(
                200,
                [{"number": 7, "head": {"sha": self.head}}]
                + [{"number": o["number"], "head": {"sha": o["sha"]}} for o in self.others],
                {},
            )
        if method == "GET" and path.startswith("/orgs/o/teams/ci-duty/memberships/"):
            return (
                Response(200, {"state": "active"}, {}) if path.rsplit("/", 1)[1] in self.team else Response(404, {}, {})
            )
        if method == "GET" and path.endswith("/check-runs"):
            sha = path.split("/commits/")[1].split("/")[0]
            name = (params or {}).get("check_name")
            return Response(
                200, {"check_runs": [c for c in self.checks if c["head_sha"] == sha and name in (None, c["name"])]}, {}
            )
        if method == "POST" and path == "/repos/o/r/check-runs":
            if body["name"] != "E2E" and self.ci_write_status != 201:
                return Response(self.ci_write_status, {"message": "no"}, {})
            if body["name"] == "E2E" and self.check_status != 201:
                return Response(self.check_status, {"message": "no"}, {})
            if body["conclusion"] == "failure" and (self.withdraw_failures or self.withdraw_status != 201):
                self.withdraw_failures = max(0, self.withdraw_failures - 1)
                return Response(self.withdraw_status if self.withdraw_status != 201 else 502, {"message": "no"}, {})
            slug = "osac-ci" if body["name"] == "E2E" else self.ci_check_app
            made = {**body, "id": len(self.checks) + 1, "app": {"slug": slug}}
            self.checks.append(made)
            self.others += self.others_after_write
            self.others_after_write = []
            return Response(201, made, {})
        if method == "GET" and path == "/repos/o/r/actions/runs":
            status = (params or {}).get("status")
            if self.list_status != 200:
                return Response(self.list_status, {"message": "no"}, {})
            return Response(200, {"workflow_runs": [r for r in self.runs if r["status"] == status]}, {})
        if method == "GET" and path == "/repos/o/r/actions/workflows/ci.yml/runs":
            if self.list_status != 200:
                return Response(self.list_status, {"message": "no"}, {})
            return Response(200, {"workflow_runs": self.ci_runs}, {})
        if method == "GET" and path.startswith("/repos/o/r/actions/runs/"):
            rid = int(path.rsplit("/", 1)[1])
            return Response(200, next(r for r in [*self.runs, *self.ci_runs] if r["id"] == rid), {})
        if method == "POST" and path.endswith("/cancel"):
            rid = int(path.split("/")[-2])
            self.cancelled.append(rid)
            if self.cancel_status == 202 and self.ends_when_cancelled:
                for r in [*self.runs, *self.ci_runs]:
                    if r["id"] == rid:
                        r["status"] = "completed"
            return Response(self.cancel_status, {}, {})
        if method == "POST" and path.endswith("/rerun"):
            self.rerun.append(int(path.split("/")[-2]))
            return Response(self.rerun_status, {}, {})
        raise AssertionError(f"unexpected request {method} {path}")

    def line(self, name: str, sha: str = HEAD, app: str = "osac-ci") -> None:
        self.checks.append(
            {"id": len(self.checks) + 1, "name": name, "status": "completed", "conclusion": "failure",
             "app": {"slug": app}, "head_sha": sha, "output": {"title": "Failed", "text": ""}}
        )  # fmt: skip


def go(gh: Gh, actor: str = "duty-person", reason: str = REASON) -> str:
    return fast_track.apply(gh, "o/r", 7, actor, reason, POLICY, "https://x/run", lambda _s: None)  # type: ignore[arg-type]


def e2e(gh: Gh, sha: str = HEAD) -> dict[str, Any]:
    return [c for c in gh.checks if c["name"] == "E2E" and c["head_sha"] == sha][-1]


# who may ------------------------------------------------------------------------------------------------------------


def refused(**changes: Any) -> str | None:
    base: dict[str, Any] = {
        "actor": "duty-person", "in_team": True, "author": "dev", "files": ["src/a.go"], "reason": REASON,
        "state": "open", "team": "ci-duty", "allow_author": False, "protected": [".github/**", "CODEOWNERS"],
    }  # fmt: skip
    return fast_track.refusal(**{**base, **changes})


def test_a_member_of_the_team_may_fast_track_an_ordinary_change() -> None:
    assert refused() is None


@pytest.mark.parametrize(
    ("changes", "words"),
    [
        ({"state": "closed"}, "not open"),
        ({"reason": "no"}, "say why"),
        ({"in_team": False}, "not in the ci-duty team"),
        ({"author": "duty-person"}, "own pull request"),
        ({"files": ["src/a.go", ".github/workflows/ci.yml"]}, ".github/workflows/ci.yml"),
        ({"files": ["CODEOWNERS"]}, "CODEOWNERS"),
    ],
)
def test_the_refusals(changes: dict[str, Any], words: str) -> None:
    assert words in (refused(**changes) or "")


def test_a_commit_that_is_the_head_of_two_open_pull_requests_is_refused() -> None:  # on any branch or base
    """The E2E check belongs to the commit: it would pass for the other pull request (another base branch) too."""
    gh = Gh()
    gh.others = [{"number": 9, "sha": HEAD}, {"number": 10, "sha": OTHER}]  # #10 moved on: its head is another commit
    with pytest.raises(ValueError, match="head of #9 too"):
        go(gh)
    assert gh.checks == [] and gh.cancelled == []
    gh.others = [{"number": 10, "sha": OTHER}]
    assert "Fast track: skipped" in go(gh)


def test_a_pull_request_that_takes_the_commit_while_the_check_is_written_withdraws_the_fast_track() -> None:
    gh = Gh()
    gh.others_after_write = [{"number": 9, "sha": HEAD}]
    gh.ci_runs.append({"id": 31, "status": "completed"})
    with pytest.raises(ValueError, match="withdrawn: #9"):
        go(gh)
    assert e2e(gh)["conclusion"] == "failure", "the newest check of the commit is not a pass"
    assert e2e_check.fast_track_on(gh, "o/r", HEAD) is None  # type: ignore[arg-type]
    assert gh.cancelled == [] and gh.rerun == [], "nothing was stopped or run again for a fast track that is withdrawn"


def test_a_comparison_with_more_files_than_github_returns_is_refused() -> None:
    gh = Gh(files=tuple(f"src/f{i}.go" for i in range(301)))  # the comparison holds 300 of them
    with pytest.raises(ValueError, match="not complete"):
        go(gh)
    assert gh.checks == [] and gh.cancelled == []


def test_a_failing_lookup_after_the_write_withdraws_the_fast_track() -> None:
    gh = Gh()
    gh.list_after_write_fails = True
    with pytest.raises(ValueError, match="withdrawn: the other pull requests could not be read"):
        go(gh)
    assert e2e(gh)["conclusion"] == "failure" and e2e_check.fast_track_on(gh, "o/r", HEAD) is None  # type: ignore[arg-type]


def test_a_withdrawal_that_is_not_written_says_that_the_mark_is_active() -> None:
    gh = Gh()
    gh.others_after_write = [{"number": 9, "sha": HEAD}]
    gh.withdraw_status = 502
    with pytest.raises(ValueError, match="NOT withdrawn.*still passes") as raised:
        go(gh)
    assert str(raised.value).startswith("fast track NOT withdrawn") and "refused" not in str(raised.value)
    assert e2e_check.fast_track_on(gh, "o/r", HEAD) is not None, "the pass is still there"  # type: ignore[arg-type]


def test_a_withdrawal_that_fails_once_is_tried_again() -> None:
    gh = Gh()
    gh.others_after_write = [{"number": 9, "sha": HEAD}]
    gh.withdraw_failures = 2
    with pytest.raises(ValueError, match="refused: Fast track withdrawn: #9"):
        go(gh)
    assert e2e(gh)["conclusion"] == "failure"


def test_a_ci_run_that_already_passed_is_not_run_again() -> None:
    gh = Gh()
    gh.ci_runs.append({"id": 31, "status": "completed", "conclusion": "success"})
    said = go(gh)
    assert gh.rerun == [] and gh.cancelled == []
    assert "ci.yml had already passed, not run again" in said and e2e(gh)["conclusion"] == "success"


@pytest.mark.parametrize("conclusion", ["failure", "cancelled", "skipped", "timed_out", None])
def test_a_ci_run_that_did_not_pass_is_run_again(conclusion: str | None) -> None:
    gh = Gh()
    gh.ci_runs.append({"id": 31, "status": "completed", "conclusion": conclusion})
    assert "ran ci.yml again" in go(gh) and gh.rerun == [31]


def test_the_newest_ci_run_decides_whether_it_passed() -> None:
    gh = Gh()
    gh.ci_runs += [
        {"id": 31, "status": "completed", "conclusion": "success"},
        {"id": 32, "status": "completed", "conclusion": "failure"},  # a later push to the same commit's branch
    ]
    assert "ran ci.yml again" in go(gh) and gh.rerun == [32]


def test_a_protected_path_in_the_comparison_is_found() -> None:
    gh = Gh(files=tuple(f"src/f{i}.go" for i in range(130)) + (".github/workflows/ci.yml",))
    with pytest.raises(ValueError, match="ci.yml"):
        go(gh)
    ok = Gh(files=tuple(f"src/f{i}.go" for i in range(131)))
    assert "Fast track: skipped" in go(ok)


def test_the_files_are_those_of_the_commit_the_fast_track_is_for() -> None:
    """The files come from a comparison of the base with the head commit that was read, so a push to the pull request
    meanwhile cannot make the protected paths of one commit count for the mark of another."""
    gh = Gh()
    go(gh)
    assert gh.compared == [f"{BASE}...{HEAD}"]
    assert e2e(gh)["head_sha"] == HEAD


def test_the_mark_is_for_one_pull_request_and_not_for_another_with_the_same_head_commit() -> None:
    gh = Gh()
    go(gh)
    assert e2e_check.fast_track_on(gh, "o/r", HEAD, 7) is not None  # type: ignore[arg-type]
    assert e2e_check.fast_track_on(gh, "o/r", HEAD, 8) is None  # type: ignore[arg-type]
    assert e2e_check.fast_track_on(gh, "o/r", HEAD) is not None  # type: ignore[arg-type]
    assert fast_track.current(gh, "o/r", 7) is not None  # type: ignore[arg-type]
    assert fast_track.current(gh, "o/r", 8) is None, "#8 has the same head commit and is not fast-tracked"  # type: ignore[arg-type]
    assert queue(gh, f"gh-readonly-queue/release-0.4/pr-8-{'c' * 40}") is None
    text = e2e(gh)["output"]["text"]
    assert fast_mark.decode(text, HEAD, 8) is None and fast_mark.decode(text, HEAD, 7) is not None
    # a mark without the pull request (or with a wrong one) is no mark
    import base64
    import json

    def mark(**fields: Any) -> str:
        body = {"sha": HEAD, "number": 7, "login": "duty-person", "reason": REASON, **fields}
        raw = base64.urlsafe_b64encode(json.dumps(body).encode()).decode().rstrip("=")
        return f"<!-- fast-track:{raw} -->"

    assert fast_mark.decode(mark(), HEAD, 7) is not None
    for bad in (None, 0, -1, True, "7", 7.5):
        assert fast_mark.decode(mark(number=bad), HEAD) is None, bad


def test_a_list_of_files_that_is_not_the_whole_list_is_refused() -> None:
    """GitHub lists at most 3000 files: a protected path may be among those left out."""
    assert "not complete" in (refused(files_known=False) or "")


@pytest.mark.parametrize("reported", [5000, -1])  # more than listed, and no total at all
def test_a_pull_request_whose_listed_files_do_not_add_up_to_its_total_is_refused(reported: int) -> None:
    gh = Gh()
    gh.reported_files = reported
    with pytest.raises(ValueError, match="not complete"):
        go(gh)
    assert gh.checks == [] and gh.cancelled == []


def test_a_renamed_file_counts_once_in_the_total_but_both_names_are_checked() -> None:
    gh = Gh(files=("src/a.go",))
    gh.renames = {"src/b.go": ".github/workflows/old.yml"}  # moved out of a protected path
    gh.reported_files = 2  # two entries, three names
    with pytest.raises(ValueError, match="old.yml"):
        go(gh)
    ok = Gh(files=("src/a.go",))
    ok.renames = {"src/b.go": "src/old.go"}
    ok.reported_files = 2
    assert "Fast track: skipped" in go(ok)


def test_the_author_may_when_the_policy_allows_it_and_a_long_list_of_files_is_cut() -> None:
    assert refused(author="duty-person", allow_author=True) is None
    assert "and 3 more" in (refused(files=[f".github/f{i}" for i in range(6)]) or "")


# the E2E check ------------------------------------------------------------------------------------------------------


def test_a_fast_track_passes_the_e2e_check_and_says_who_and_why() -> None:
    gh = Gh()
    said = go(gh)
    assert said == f"Fast track: skipped by duty-person: {REASON} (commit aaaaaaa)"
    check = e2e(gh)
    assert (check["status"], check["conclusion"]) == ("completed", "success")
    assert check["output"]["title"] == f"Fast track: skipped by duty-person: {REASON}"
    assert "> **Fast track** by @duty-person" in check["output"]["summary"]
    assert fast_mark.decode(check["output"]["text"], HEAD) == fast_mark.FastTrack(HEAD, 7, "duty-person", REASON)
    assert e2e_check.fast_track_on(gh, "o/r", HEAD) is not None  # type: ignore[arg-type]
    assert e2e_check.fast_track_on(gh, "o/r", OTHER) is None  # type: ignore[arg-type]


def test_nothing_written_afterwards_replaces_the_fast_track() -> None:
    gh = Gh()
    go(gh)
    for state in ("pending", "success", "failure", "error"):
        e2e_check.write_status(gh, "o/r", HEAD, Write(state, "Cancelled"), "https://x/run", "checks")  # type: ignore[arg-type]
    assert len([c for c in gh.checks if c["name"] == "E2E"]) == 1, "the suites it stopped end as Cancelled: not written"
    e2e_check.write_status(gh, "o/r", OTHER, Write("success", "Passed: x"), "", "checks")  # type: ignore[arg-type]
    assert len([c for c in gh.checks if c["name"] == "E2E"]) == 2, "another commit is written as always"


def test_a_check_of_another_app_is_no_fast_track() -> None:
    gh = Gh()
    go(gh)
    e2e(gh)["app"] = {"slug": "github-actions"}
    assert e2e_check.fast_track_on(gh, "o/r", HEAD) is None  # type: ignore[arg-type]


def test_a_new_commit_has_no_fast_track() -> None:
    gh = Gh()
    go(gh)
    gh.head = OTHER
    assert fast_track.current(gh, "o/r", 7) is None  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("make", "words"),
    [
        (lambda: (Gh(), "somebody", REASON), "not in the ci-duty team"),
        (lambda: (Gh(author="duty-person"), "duty-person", REASON), "own pull request"),
        (lambda: (Gh(files=(".github/workflows/x.yml",)), "duty-person", REASON), "never fast-tracked"),
        (lambda: (Gh(state="closed"), "duty-person", REASON), "not open"),
        (lambda: (Gh(), "duty-person", "ok"), "say why"),
        (lambda: (Gh(), "not a login!", REASON), "not a login"),
    ],
)
def test_a_refused_fast_track_writes_and_stops_nothing(make: Any, words: str) -> None:
    gh, actor, reason = make()
    gh.runs.append({"id": 11, "status": "in_progress", "display_title": f"E2E suite · vmaas · #7 · {HEAD}"})
    with pytest.raises(ValueError, match=words):
        go(gh, actor, reason)
    assert gh.checks == [] and gh.cancelled == [] and gh.rerun == []


def test_a_policy_without_the_key_lets_nobody_fast_track() -> None:
    plain = parse_policy("version: 1\nrepo: o/r\njobs: {a: {kind: cheap, check: x}}\n")
    with pytest.raises(ValueError, match="nobody may"):
        fast_track.apply(Gh(), "o/r", 7, "duty-person", REASON, plain)  # type: ignore[arg-type]


def test_the_policy_key_is_checked_when_it_loads() -> None:
    jobs = "jobs: {a: {kind: cheap, check: x}}\n"
    for bad in (
        "{team: 'a b'}",
        "{team: t, other: 1}",
        "{team: t, ci_workflow: 'ci'}",
        "{team: t, ci_workflow: '../x.yml'}",
    ):
        with pytest.raises(PolicyError):
            parse_policy(f"version: 1\nrepo: o/r\nfast_track: {bad}\n" + jobs)
    rule = parse_policy("version: 1\nrepo: o/r\nfast_track: {team: t}\n" + jobs).fast_track
    assert rule is not None and rule.protected_paths[0] == ".github/**" and rule.ci_workflow == "ci.yml"


# what still runs ----------------------------------------------------------------------------------------------------


def test_the_suites_that_run_are_cancelled_and_the_check_says_so() -> None:
    gh = Gh()
    gh.runs += [
        {"id": 11, "status": "in_progress", "display_title": f"E2E suite · vmaas · #7 · {HEAD}"},
        {"id": 12, "status": "queued", "display_title": f"E2E suite · caas · #7 · {HEAD}"},
        {"id": 21, "status": "in_progress", "display_title": f"E2E suite · vmaas · #7 · {OTHER}"},  # an older commit
        {
            "id": 22,
            "status": "in_progress",
            "display_title": f"E2E suite · vmaas · #8 · {HEAD}",
        },  # another pull request
        {"id": 23, "status": "in_progress", "display_title": "Some other workflow"},
    ]
    said = go(gh)
    assert sorted(gh.cancelled) == [11, 12] and "stopped caas, vmaas" in said


def test_nothing_is_stopped_when_the_e2e_check_cannot_be_written() -> None:
    gh = Gh()
    gh.runs.append({"id": 11, "status": "in_progress", "display_title": f"E2E suite · vmaas · #7 · {HEAD}"})
    gh.ci_runs.append({"id": 31, "status": "completed"})
    gh.check_status = 403
    with pytest.raises(GitHubError):
        go(gh)
    assert gh.cancelled == [] and gh.rerun == [], "a fast track that failed leaves the suites and the CI as they were"


def test_a_failure_to_list_the_runs_after_the_check_was_written_is_said_and_does_not_fail_the_fast_track() -> None:
    gh = Gh()
    gh.ci_runs.append({"id": 31, "status": "completed"})
    gh.list_status = 502
    said = go(gh)
    assert "could not look for suites that still run" in said and "could not run ci.yml again" in said
    assert e2e(gh)["conclusion"] == "success" and gh.cancelled == [] and gh.rerun == []


def test_the_ci_workflow_of_the_commit_is_run_again_after_the_check_is_written() -> None:
    gh = Gh()
    gh.ci_runs.append({"id": 31, "status": "completed", "conclusion": "failure"})
    said = go(gh)
    assert gh.rerun == [31] and gh.cancelled == [] and "ran ci.yml again" in said


def test_a_ci_run_that_still_goes_is_cancelled_first_and_the_newest_run_is_the_one_run_again() -> None:
    gh = Gh()
    gh.ci_runs += [{"id": 31, "status": "completed"}, {"id": 32, "status": "in_progress"}]
    assert "ran ci.yml again" in go(gh)
    assert gh.cancelled == [32] and gh.rerun == [32]


def test_a_ci_run_that_does_not_end_is_named_and_the_fast_track_stands() -> None:
    gh = Gh()
    gh.ci_runs.append({"id": 32, "status": "in_progress"})
    gh.ends_when_cancelled = False
    said = fast_track.apply(
        gh,
        "o/r",
        7,
        "duty-person",
        REASON,
        POLICY,
        "",
        lambda _s: None,
    )  # type: ignore[arg-type]
    assert "could not run ci.yml again" in said and gh.rerun == []
    assert e2e(gh)["conclusion"] == "success"


def test_a_workflow_with_no_run_for_the_commit_is_left_alone() -> None:
    gh = Gh()
    assert "ci.yml" not in go(gh) and gh.rerun == []


def test_a_run_that_cannot_be_cancelled_or_run_again_is_named_and_does_not_undo_the_fast_track() -> None:
    gh = Gh()
    gh.runs.append({"id": 11, "status": "in_progress", "display_title": f"E2E suite · vmaas · #7 · {HEAD}"})
    gh.ci_runs.append({"id": 31, "status": "completed"})
    gh.cancel_status, gh.rerun_status = 403, 403
    said = go(gh)
    assert "could not stop vmaas" in said and "could not run ci.yml again" in said
    assert e2e(gh)["conclusion"] == "success"


# the decision, the merge queue and the commands ---------------------------------------------------------------------


def queue(gh: Gh, ref: str = f"gh-readonly-queue/main/pr-7-{'c' * 40}") -> fast_mark.FastTrack | None:
    return fast_track.for_queue(gh, "o/r", ref)  # type: ignore[arg-type]


def test_a_queue_entry_of_a_fast_tracked_pull_request_is_fast_tracked() -> None:
    gh = Gh()
    assert queue(gh) is None, "no check at all"
    go(gh)
    assert queue(gh) == fast_mark.FastTrack(HEAD, 7, "duty-person", REASON)
    assert queue(gh, f"refs/heads/gh-readonly-queue/main/pr-7-{'c' * 40}") is not None
    assert fast_track.outputs(queue(gh)) == {"fast": True, "login": "duty-person", "reason": REASON}
    assert fast_track.outputs(None)["fast"] is False


def test_a_queue_entry_is_tested_when_the_fast_track_does_not_hold() -> None:
    gh = Gh()
    go(gh)
    assert queue(gh, "main") is None and queue(gh, "gh-readonly-queue/main/pr-x-" + "c" * 40) is None
    gh.head = OTHER
    assert queue(gh) is None, "the pull request moved on: the fast track was for the older commit"
    gh.head, gh.state = HEAD, "closed"
    assert queue(gh) is None


def test_the_e2e_check_of_a_fast_tracked_entry_passes_and_says_why() -> None:
    gh = Gh()
    fast_track.entry_check(gh, "o/r", "c" * 40, f"duty-person: {REASON}", "https://x/run")  # type: ignore[arg-type]
    check = e2e(gh, "c" * 40)
    assert (check["status"], check["conclusion"]) == ("completed", "success")
    assert check["output"]["title"] == f"Fast track: skipped by duty-person: {REASON}"


def test_the_commands(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    gh = Gh()
    monkeypatch.setattr(cli, "build_client", lambda **_: gh)
    monkeypatch.setattr(cli, "load_policy", lambda _p: POLICY)
    args = ["fast-track", "--policy", "p", "--repo", "o/r", "--number", "7", "--reason", REASON]
    assert cli.main([*args, "--actor", "somebody"]) == 3
    assert "not in the ci-duty team" in capsys.readouterr().err and gh.checks == []
    assert cli.main([*args, "--actor", "duty-person"]) == 0
    assert "Fast track: Fast track: skipped by duty-person" in capsys.readouterr().out
    assert cli.main(["fast-track-check", "--repo", "o/r", "--number", "7"]) == 0
    assert '"fast": true' in capsys.readouterr().out
    assert cli.main(["fast-track-check", "--repo", "o/r", "--head-ref", f"gh-readonly-queue/main/pr-7-{'c' * 40}"]) == 0
    assert '"login": "duty-person"' in capsys.readouterr().out
    assert cli.main(["fast-track-entry", "--repo", "o/r", "--sha", "c" * 40, "--detail", "duty-person: x y z w"]) == 0
    assert "Fast track: skipped by duty-person: x y z w" in capsys.readouterr().out


def test_the_person_is_the_one_who_started_or_ran_the_workflow_again() -> None:
    """A re-run keeps github.actor as the first person: a member who did not re-run it must not authorise the one who
    did, so the team check reads the triggering actor."""
    import yaml
    from helpers import ROOT

    workflow = yaml.safe_load((ROOT / ".github/workflows/fast-track.yml").read_text(encoding="utf-8"))
    steps = [s for job in workflow["jobs"].values() for s in job.get("steps", [])]
    given = [s["with"]["actor"] for s in steps if "actor" in s.get("with", {})]
    assert given == ["${{ github.triggering_actor }}"]


# the CI check, written by the workflow's own token -----------------------------------------------------------------


def go_ci(gh: Gh, number: int = 7, policy: Any = POLICY_CI, wait: float = 6.0) -> str:
    return fast_track.write_ci(gh, "o/r", number, policy, "https://x/run", lambda _s: None, wait)  # type: ignore[arg-type]


def ci_checks(gh: Gh) -> list[dict[str, Any]]:
    return [c for c in gh.checks if c["name"] == "CI"]


def fast_with_ci(gh: Gh) -> str:
    return fast_track.apply(gh, "o/r", 7, "duty-person", REASON, POLICY_CI, "https://x/run", lambda _s: None)  # type: ignore[arg-type]


def test_with_a_ci_check_the_fast_track_does_not_run_the_ci_workflow_again() -> None:
    gh = Gh()
    gh.ci_runs.append({"id": 31, "status": "completed", "conclusion": "failure"})
    said = fast_with_ci(gh)
    assert gh.rerun == [] and "the CI check is written next" in said and ci_checks(gh) == []


def test_the_ci_check_is_written_as_passed_with_the_person_and_the_reason() -> None:
    gh = Gh()
    fast_with_ci(gh)
    said = go_ci(gh)
    (check,) = ci_checks(gh)
    assert said == "CI written as passed on commit aaaaaaa (by github-actions)"
    assert (check["head_sha"], check["status"], check["conclusion"]) == (HEAD, "completed", "success")
    assert check["output"]["title"] == f"Fast track: skipped by duty-person: {REASON}"
    assert "> **Fast track** by @duty-person" in check["output"]["summary"] and check["details_url"] == "https://x/run"


def test_nothing_is_written_for_a_commit_that_has_no_fast_track() -> None:
    gh = Gh()
    with pytest.raises(ValueError, match="has no fast track for #7"):
        go_ci(gh)
    assert ci_checks(gh) == []


def test_the_fast_track_of_another_pull_request_does_not_pass_this_one() -> None:
    gh = Gh()
    fast_with_ci(gh)  # for #7; #8 has the same head commit
    with pytest.raises(ValueError, match="has no fast track for #8"):
        go_ci(gh, number=8)
    assert ci_checks(gh) == []


def test_a_closed_pull_request_gets_no_ci_check() -> None:
    gh = Gh()
    fast_with_ci(gh)
    gh.state = "closed"
    with pytest.raises(ValueError, match="not open"):
        go_ci(gh)
    assert ci_checks(gh) == []


def test_a_run_that_still_goes_is_stopped_and_waited_for_before_the_check_is_written() -> None:
    gh = Gh()
    fast_with_ci(gh)
    gh.ci_runs.append({"id": 32, "status": "in_progress"})
    go_ci(gh)
    assert gh.cancelled == [32] and gh.rerun == []
    assert len(ci_checks(gh)) == 1, "written once the run is over, so its own result cannot replace it"


def test_a_run_that_does_not_end_leaves_nothing_written() -> None:
    gh = Gh()
    fast_with_ci(gh)
    gh.ci_runs.append({"id": 32, "status": "in_progress"})
    gh.ends_when_cancelled = False
    with pytest.raises(ValueError, match="did not end in 6 s"):
        go_ci(gh)
    assert ci_checks(gh) == []


def test_a_run_that_cannot_be_stopped_leaves_nothing_written() -> None:
    gh = Gh()
    fast_with_ci(gh)
    gh.ci_runs.append({"id": 32, "status": "in_progress"})
    gh.cancel_status = 403
    with pytest.raises(ValueError, match="could not stop the run 32"):
        go_ci(gh)
    assert ci_checks(gh) == []


def test_a_ci_run_that_already_passed_is_left_alone() -> None:
    gh = Gh()
    fast_with_ci(gh)
    gh.ci_runs.append({"id": 31, "status": "completed", "conclusion": "success"})
    assert go_ci(gh) == "CI had already passed on commit aaaaaaa"
    assert ci_checks(gh) == [] and gh.cancelled == []


def test_a_policy_without_a_ci_check_writes_nothing() -> None:
    gh = Gh()
    go(gh)
    no_fast_track = parse_policy(
        'version: 1\nrepo: o/r\njobs:\n  vmaas: {kind: e2e, check: "E2E / VMaaS", suite: vmaas}\n'
    )
    for policy in (POLICY, no_fast_track):
        with pytest.raises(ValueError, match="no fast_track.ci_check"):
            go_ci(gh, policy=policy)
    assert ci_checks(gh) == []


@pytest.mark.parametrize("app", ["osac-ci", "some-other-app", ""])
def test_a_ci_check_that_is_not_made_by_github_actions_is_reported_as_one_that_does_not_count(app: str) -> None:
    """The ruleset takes CI from GitHub Actions only: written with an app's or a person's token it would not count."""
    gh = Gh()
    fast_with_ci(gh)
    gh.ci_check_app = app
    with pytest.raises(ValueError, match="not by github-actions.*must use its own github.token"):
        go_ci(gh)


def test_a_failed_write_of_the_ci_check_is_an_error() -> None:
    gh = Gh()
    fast_with_ci(gh)
    gh.ci_write_status = 403
    with pytest.raises(GitHubError):
        go_ci(gh)


def policy_with_ci_check(name: str) -> Any:
    return parse_policy(
        f"version: 1\nrepo: o/r\nfast_track: {{team: ci-duty, ci_check: {json.dumps(name)}}}\n"
        'jobs:\n  vmaas: {kind: e2e, check: "E2E / VMaaS", suite: vmaas}\n'
    )


@pytest.mark.parametrize("name", ["CI", "Required CI", "ci/build-1.2"])
def test_a_ci_check_name_is_accepted(name: str) -> None:
    assert policy_with_ci_check(name).fast_track.ci_check == name


@pytest.mark.parametrize("name", ["", "-CI", "CI\nx", "a" * 101, "CI;rm", " CI"])
def test_a_ci_check_name_that_is_not_a_check_name_is_refused(name: str) -> None:
    with pytest.raises(PolicyError):
        policy_with_ci_check(name)


def test_the_workflow_writes_the_ci_check_after_the_fast_track_with_its_own_token() -> None:
    import yaml
    from helpers import ROOT

    workflow = yaml.safe_load((ROOT / ".github/workflows/fast-track.yml").read_text(encoding="utf-8"))
    job = workflow["jobs"]["fast-track"]
    assert job["permissions"] == {"contents": "read", "checks": "write", "actions": "write"}
    uses = [s.get("uses", "") for s in job["steps"]]
    first = next(i for i, u in enumerate(uses) if u.endswith("/actions/fast-track"))
    second = next(i for i, u in enumerate(uses) if u.endswith("/actions/fast-track-ci"))
    assert second == first + 1, "right after the fast track: a refusal there stops the job before this step"
    step = job["steps"][second]
    assert step["with"]["github-token"] == "${{ github.token }}", "a check of an app would not count for the ruleset"
    assert "if" not in step


def test_the_ci_check_command(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    gh = Gh()
    monkeypatch.setattr(cli, "build_client", lambda **_: gh)
    args = ["fast-track-ci", "--policy", "p.yml", "--repo", "o/r", "--number", "7", "--run-url", "https://x/run"]
    monkeypatch.setattr(cli, "load_policy", lambda _p: POLICY)  # no fast_track.ci_check: nothing to do, and no error
    assert cli.main(args) == 0 and "CI workflow runs again instead" in capsys.readouterr().out
    assert ci_checks(gh) == []
    monkeypatch.setattr(cli, "load_policy", lambda _p: POLICY_CI)
    assert cli.main(args) == 3, "a commit without a fast track gets nothing"
    assert "has no fast track for #7" in capsys.readouterr().err and ci_checks(gh) == []
    fast_with_ci(gh)
    assert (
        cli.main(args) == 0 and "CI written as passed on commit aaaaaaa (by github-actions)" in capsys.readouterr().out
    )
    assert len(ci_checks(gh)) == 1
