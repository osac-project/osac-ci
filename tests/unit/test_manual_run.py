"""Run E2E suites by hand: the decision for a request, the E2E check around it, and the control comment."""

from __future__ import annotations

import base64
import re
from collections.abc import Mapping
from dataclasses import replace
from typing import Any

import pytest
from helpers import ROOT

from osac_ci import e2e_check, manual_run
from osac_ci.compare import Requirement
from osac_ci.e2e_start import NEEDED, Action, Inputs, Review, Suite, decide, to_json
from osac_ci.github.api import GitHubError, Response
from osac_ci.model import CheckRun

pytestmark = pytest.mark.unit
lead = manual_run.lead
PASSED, ERROR, WARNING, PENDING, NEUTRAL, CLOSED, MERGED, RUNNING = (
    manual_run.icon(n) for n in ("passed", "error", "warning", "pending", "neutral", "closed", "merged", "running")
)
HEAD = "a" * 40
APP = 15368
REPO = "o/r"
SUITES = (
    Suite("vmaas", "E2E / VMaaS Full Install", (), ("code",)),
    Suite("caas", "E2E / CaaS Full Install", (), ("code",)),
    Suite("netris", "E2E / Netris", (), (), manual_only=True),
)
FILTERS = {"code": ["**/*.go"]}


def line(name: str, conclusion: str | None = "success", app: str = "osac-ci") -> CheckRun:
    return CheckRun(
        name, "completed" if conclusion else "in_progress", conclusion, "2026-10-10T10:00:00Z", app=app, app_id=1
    )


def inputs(**changes: object) -> Inputs:
    base = Inputs(
        number=7,
        head_sha=HEAD,
        author="alice",
        state="open",
        draft=False,
        reviews=(),
        check_runs=(),
        changed_files=("svc/main.go",),
        changed_files_known=True,
        cheap=(Requirement("lint", APP),),
        suites=SUITES,
        filters=FILTERS,
    )
    return replace(base, **changes)  # type: ignore[arg-type]


# the decision for a request ----------------------------------------------------------------------------------------


def test_a_request_starts_the_suite_without_an_approval_and_on_a_draft() -> None:
    d = decide(inputs(requested=("vmaas",), requested_by="bob", draft=True))
    assert d.action is Action.START and d.manual and d.suites == ("vmaas",)
    assert d.suite_checks == (("vmaas", "E2E / VMaaS Full Install"),)
    assert d.notes == (("vmaas", "started by bob"),)


def test_a_request_can_start_a_suite_that_is_only_started_by_hand() -> None:
    d = decide(inputs(requested=("netris",), requested_by="bob"))
    assert d.starts and d.suites == ("netris",)


def test_the_sum_the_e2e_stands_for_is_the_suites_the_change_needs_not_the_hand_only_ones() -> None:
    d = decide(inputs(requested=("netris",), requested_by="bob"))
    assert [name for name, _ in d.selected_checks] == ["vmaas", "caas"]


def test_a_suite_that_is_running_is_not_started_again() -> None:
    running = line("E2E / VMaaS Full Install", None)
    d = decide(inputs(requested=("vmaas", "caas"), requested_by="bob", check_runs=(running,)))
    assert d.suites == ("caas",)
    assert ("vmaas", "is already running on this commit; it was not started again") in d.notes


def test_a_suite_asked_for_by_name_runs_again_after_it_passed() -> None:
    d = decide(
        inputs(requested=("vmaas",), requested_by="bob", check_runs=(line("E2E / VMaaS Full Install", "success"),))
    )
    assert d.starts and d.suites == ("vmaas",) and d.cancel == ()
    assert d.notes == (("vmaas", "started by bob"),)


def test_a_suite_that_failed_can_be_asked_for_again() -> None:
    d = decide(
        inputs(requested=("vmaas",), requested_by="bob", check_runs=(line("E2E / VMaaS Full Install", "failure"),))
    )
    assert d.starts and d.suites == ("vmaas",)


def test_an_unknown_suite_starts_nothing_and_the_note_lists_the_suites() -> None:
    d = decide(inputs(requested=("nope",), requested_by="bob"))
    assert d.action is Action.NOTHING_TO_START
    assert d.notes == (("nope", "is not a suite of this repository (suites: vmaas, caas, netris)"),)


def test_a_refused_request_starts_nothing_and_says_why() -> None:
    d = decide(inputs(request_refused="@eve is not a member of the o organization, so nothing was started"))
    assert d.action is Action.NOTHING_TO_START and not d.starts and "eve" in d.reason


def test_a_closed_pull_request_starts_nothing_even_when_asked() -> None:
    assert decide(inputs(requested=("vmaas",), requested_by="bob", state="closed")).action is Action.SKIP_CLOSED


def test_the_automatic_decision_never_chooses_a_hand_only_suite() -> None:
    d = decide(inputs(reviews=()))
    assert "netris" not in d.suites and "netris" not in [n for n, _ in d.selected_checks]


# suites that passed by hand are not run again by the approval ------------------------------------------------------


def approved() -> tuple[Review, ...]:
    return (Review("bob", "APPROVED", "MEMBER", HEAD, permission="write"),)


def test_the_approval_runs_only_what_has_not_passed() -> None:
    d = decide(inputs(reviews=approved(), check_runs=(line("E2E / VMaaS Full Install", "success"),)))
    assert d.starts and d.suites == ("caas",)


def test_when_every_needed_suite_passed_by_hand_the_e2e_is_done() -> None:
    both = (line("E2E / VMaaS Full Install"), line("E2E / CaaS Full Install"))
    d = decide(inputs(reviews=approved(), check_runs=both))
    assert d.action is Action.ALREADY_PASSED and not d.starts


def test_a_rerun_of_a_finished_run_still_runs_everything() -> None:
    both = (line("E2E / VMaaS Full Install"), line("E2E / CaaS Full Install"), line("E2E"))
    d = decide(inputs(reviews=approved(), check_runs=both))
    assert d.starts and d.suites == ("vmaas", "caas")


# the E2E check around a run started by hand ------------------------------------------------------------------------


def entry(**changes: Any) -> dict[str, Any]:
    d = decide(inputs(requested=("vmaas",), requested_by="bob"))
    import json

    return {**json.loads(to_json(d)), **changes}


def test_a_run_started_by_hand_does_not_claim_the_e2e_check() -> None:
    out = e2e_check.plan(entry(), None, 500, lambda rid: False)
    assert out.start and out.writes == () and out.state == "running"


def test_already_passed_writes_the_sum_when_the_e2e_still_waits() -> None:
    d = decide(
        inputs(reviews=approved(), check_runs=(line("E2E / VMaaS Full Install"), line("E2E / CaaS Full Install")))
    )
    import json

    out = e2e_check.plan(json.loads(to_json(d)), None, 500, lambda rid: False)
    assert [w.state for w in out.writes] == ["success"] and "vmaas, caas" in out.writes[0].description


class Fake:
    """A GitHub with check runs and the comments of one pull request."""

    def __init__(
        self, runs: list[dict[str, Any]], comments: list[dict[str, Any]] | None = None, pr: dict[str, Any] | None = None
    ):
        self.runs = runs
        self.comments = comments or []
        self.pr = pr or {"state": "open", "user": {"login": "alice"}, "head": {"sha": HEAD}}
        self.members = {"alice", "bob"}
        self.posted: list[tuple[str, str, Any]] = []
        self.next_id = 9
        self.early: dict[str, Any] | None = None  # a control comment another run posts while this one creates its own
        self.delete_status = 204
        self.patch_status = 200
        self.reviews: list[dict[str, Any]] = []
        self.statuses: list[dict[str, Any]] = []  # commit statuses of the head commit, newest first
        self.roles: dict[str, str] = {"carol": "write", "dave": "write"}
        self.roles_status = 200
        self.statuses_status = 200
        self.queue: dict[str, Any] | None = None  # the pull request as GraphQL gives it; None: the token may not ask

    def request(self, method: str, path: str, body: Mapping[str, Any] | None = None, **_: Any) -> Response:
        self.posted.append((method, path, body))
        if method == "GET" and path.startswith("/orgs/o/members/"):
            return Response(204 if path.rsplit("/", 1)[1] in self.members else 404, {}, {})
        if method == "GET" and path.endswith("/check-runs") or "/check-runs?" in path:
            return Response(200, {"check_runs": self.runs}, {})
        if method == "GET" and "/issues/" in path and "/comments" in path:
            return Response(200, self.comments, {})
        if method == "POST" and path == "/graphql":
            if self.queue is None:
                return Response(403, {"message": "Resource not accessible by integration"}, {})
            return Response(200, {"data": {"repository": {"pullRequest": self.queue}}}, {})
        if method == "GET" and path.endswith("/statuses") and "/commits/" in path:
            return Response(self.statuses_status, self.statuses if self.statuses_status == 200 else {}, {})
        if method == "GET" and path == f"/repos/{REPO}/pulls/7":
            return Response(200, self.pr, {})
        if method == "GET" and path == f"/repos/{REPO}/pulls/7/reviews":
            return Response(200, self.reviews, {})
        if method == "GET" and path.startswith(f"/repos/{REPO}/collaborators/") and path.endswith("/permission"):
            user = path.split("/")[-2]
            if self.roles_status != 200:
                return Response(self.roles_status, {}, {})
            return Response(200 if user in self.roles else 404, {"permission": self.roles.get(user, "none")}, {})
        if method == "POST" and path.endswith("/check-runs"):
            self.runs.append({"name": body["name"], "status": body.get("status"), "conclusion": body.get("conclusion")})  # type: ignore[index]
            return Response(201, {}, {})
        if method == "POST" and path.endswith("/comments"):
            if self.early is not None:
                self.comments.append(self.early)
                self.early = None
            created = self.next_id
            self.next_id += 1
            self.comments.append({"id": created, "user": {"login": "osac-ci[bot]"}, "body": body["body"]})  # type: ignore[index]
            return Response(201, {"id": created}, {})
        if method == "PATCH" and "/issues/comments/" in path:
            wanted = int(path.rsplit("/", 1)[1])
            if self.patch_status == 200:
                next(c for c in self.comments if c["id"] == wanted)["body"] = body["body"]  # type: ignore[index]
            return Response(self.patch_status, {}, {})
        if method == "DELETE" and "/issues/comments/" in path:
            wanted = int(path.rsplit("/", 1)[1])
            if self.delete_status == 204:
                self.comments = [c for c in self.comments if c["id"] != wanted]
            return Response(self.delete_status, {}, {})
        if method == "GET" and "/actions/runs/" in path:  # the run behind a line (is it a cheap job of the controller?)
            return Response(404, {"message": "Not Found"}, {})
        raise AssertionError(f"unexpected request {method} {path}")


def passed(name: str, app: str = "osac-ci") -> dict[str, Any]:
    return {
        "name": name, "status": "completed", "conclusion": "success", "started_at": "2026-10-10T10:00:00Z",
        "app": {"slug": app},
    }  # fmt: skip


def test_the_sum_is_written_only_when_every_needed_suite_passed() -> None:
    lines = {"vmaas": "E2E / VMaaS Full Install", "caas": "E2E / CaaS Full Install"}
    partial = Fake([passed("E2E / VMaaS Full Install")])
    note = e2e_check.finish_by_hand(partial, REPO, HEAD, lines, "", "checks")  # type: ignore[arg-type]
    assert "not turned green" in note and not [p for p in partial.posted if p[0] == "POST"]
    full = Fake([passed("E2E / VMaaS Full Install"), passed("E2E / CaaS Full Install")])
    note = e2e_check.finish_by_hand(full, REPO, HEAD, lines, "", "checks")  # type: ignore[arg-type]
    assert "green" in note
    assert any(p[0] == "POST" and p[2]["name"] == "E2E" and p[2]["conclusion"] == "success" for p in full.posted)


def test_the_sum_says_which_tier_a_suite_ran_with_and_nothing_for_the_suite_itself() -> None:
    lines = {"vmaas": "E2E / VMaaS Full Install", "caas": "E2E / CaaS Full Install"}
    ran_full = {**passed("E2E / CaaS Full Install"), "output": {"title": "Passed · full"}}
    ran_plain = {**passed("E2E / VMaaS Full Install"), "output": {"title": "Passed"}}
    fake = Fake([ran_plain, ran_full])
    assert "green" in e2e_check.finish_by_hand(fake, REPO, HEAD, lines, "", "checks")  # type: ignore[arg-type]
    written = next(p[2] for p in fake.posted if p[0] == "POST" and p[2]["name"] == "E2E")
    assert written["output"]["title"] == "Passed: vmaas, caas (full)"
    plain = Fake([ran_plain, {**passed("E2E / CaaS Full Install"), "output": {"title": "Passed"}}])
    e2e_check.finish_by_hand(plain, REPO, HEAD, lines, "", "checks")  # type: ignore[arg-type]
    written = next(p[2] for p in plain.posted if p[0] == "POST" and p[2]["name"] == "E2E")
    assert written["output"]["title"] == "Passed: vmaas, caas"


def test_a_failed_suite_never_turns_the_sum_green() -> None:
    lines = {"vmaas": "E2E / VMaaS Full Install"}
    fake = Fake([{**passed("E2E / VMaaS Full Install"), "conclusion": "failure"}])
    assert "not turned green" in e2e_check.finish_by_hand(fake, REPO, HEAD, lines, "", "checks")  # type: ignore[arg-type]


def test_runs_by_hand_need_check_runs() -> None:
    with pytest.raises(ValueError, match="check runs"):
        e2e_check.finish_by_hand(Fake([]), REPO, HEAD, {"vmaas": "E2E / V"}, "", "statuses")  # type: ignore[arg-type]


# the control comment -----------------------------------------------------------------------------------------------


def views() -> tuple[manual_run.SuiteView, ...]:
    return (
        manual_run.SuiteView("vmaas", "E2E / VMaaS Full Install", "passed", "https://x/run/1"),
        manual_run.SuiteView("caas", "E2E / CaaS Full Install", "none"),
    )


def test_the_comment_lists_every_suite_with_an_unchecked_box() -> None:
    body = manual_run.render_comment(HEAD, views())
    assert body.startswith(manual_run.MARKER) and "<details>" in body and "> [!TIP]" in body
    assert f"- [ ] <!-- suite:vmaas --> **VMaaS Full Install** · {PASSED} passed ([run](https://x/run/1))" in body
    assert manual_run.requested_suites(body) == ()


def test_the_e2e_section_names_both_ways_to_start_and_the_status_comes_first() -> None:
    body = manual_run.render_comment(HEAD, views())
    status, section = body.split("<details>")
    assert "## 🚦 CI status" in status and "## 🧪" not in status
    for part in ("**Who:**", "**How to start a suite:**", "**Good to know:**", "`/test`", "`/test <suite>`", HEAD[:7]):
        assert part in section
    assert (
        f"<summary><b>🧪 E2E tests</b> · {PASSED} 1 passed · {NEUTRAL} 1 not run · run them now (2 available)</summary>"
        in section
    )
    assert max(len(line) for line in body.splitlines() if line.startswith("> ")) < 200  # no wall of text


def test_checked_boxes_are_read_in_order() -> None:
    body = manual_run.render_comment(HEAD, views()).replace("- [ ] <!-- suite:caas", "- [x] <!-- suite:caas")
    body = body.replace("- [ ] <!-- suite:vmaas", "- [X] <!-- suite:vmaas")
    assert manual_run.requested_suites(body) == ("vmaas", "caas")


def test_a_box_written_by_hand_in_the_text_is_not_a_request() -> None:
    assert manual_run.requested_suites("- [x] caas\n- [x] <!-- suite:Caas -->") == ()


def test_the_last_answer_survives_a_refresh() -> None:
    body = manual_run.render_comment(HEAD, views(), "**Last request by @bob**\n- **vmaas** started by bob")
    assert manual_run.notes_of(body) == "**Last request by @bob**\n- **vmaas** started by bob"
    assert "> [!NOTE]" in body


def test_only_the_app_writes_the_control_comment() -> None:
    ok = {"user": {"login": "osac-ci[bot]"}, "body": manual_run.MARKER}
    assert manual_run.is_control_comment(ok)
    assert not manual_run.is_control_comment({"user": {"login": "eve"}, "body": manual_run.MARKER})
    assert not manual_run.is_control_comment({"user": {"login": "osac-ci[bot]"}, "body": "hello"})


def comment_api(body: str, comment_id: int = 9, issue: int = 7, author: str = "osac-ci[bot]") -> Fake:
    fake = Fake([])

    def request(method: str, path: str, body_: Any = None, **_: Any) -> Response:
        if method == "GET" and path == f"/repos/{REPO}/issues/comments/{comment_id}":
            return Response(
                200,
                {
                    "id": comment_id,
                    "user": {"login": author},
                    "body": body,
                    "issue_url": f"https://api/x/issues/{issue}",
                },
                {},
            )
        return Fake.request(fake, method, path, body_)

    fake.request = request  # type: ignore[method-assign]
    return fake


def checked(suite: str) -> str:
    return manual_run.render_comment(HEAD, views()).replace(f"- [ ] <!-- suite:{suite}", f"- [x] <!-- suite:{suite}")


def test_a_member_checking_a_box_asks_for_that_suite() -> None:
    got = manual_run.read_request(comment_api(checked("caas")), REPO, 7, 9, "bob")  # type: ignore[arg-type]
    assert got == (("caas",), "", HEAD)


def test_the_boxes_are_read_from_the_event_so_a_rewrite_of_the_comment_does_not_take_a_click_away() -> None:
    rewritten = comment_api(manual_run.render_comment(HEAD, views()))  # the app has cleared every box since the click
    got = manual_run.read_request(rewritten, REPO, 7, 9, "bob", event_body=checked("caas"))  # type: ignore[arg-type]
    assert got == (("caas",), "", HEAD)
    stale = manual_run.read_request(rewritten, REPO, 7, 9, "bob")  # type: ignore[arg-type]
    assert stale == ((), "", "")


def test_the_event_body_is_used_only_for_the_control_comment_and_the_person_is_still_checked() -> None:
    api = command_api("/test vmaas")
    assert manual_run.read_request(api, REPO, 7, 9, "bob", event_body=checked("caas")) == (("vmaas",), "", "")  # type: ignore[arg-type]
    asked, refused, _ = manual_run.read_request(
        comment_api(checked("vmaas")), REPO, 7, 9, "eve", event_body=checked("caas")
    )  # type: ignore[arg-type]
    assert asked == () and "not a member" in refused


def test_anyone_in_the_organization_may_ask_even_for_their_own_pull_request() -> None:
    fake = comment_api(checked("caas"))
    assert manual_run.read_request(fake, REPO, 7, 9, "alice") == (("caas",), "", HEAD)  # type: ignore[arg-type]


def test_someone_outside_the_organization_is_refused_and_nothing_starts() -> None:
    asked, refused, _ = manual_run.read_request(comment_api(checked("caas")), REPO, 7, 9, "eve")  # type: ignore[arg-type]
    assert asked == () and "not a member" in refused


@pytest.mark.parametrize(
    "api",
    [
        comment_api(checked("caas"), issue=8),  # the control comment of another pull request
        comment_api(checked("caas"), author="eve"),  # a comment of someone else with the marker
        comment_api("no marker here"),
    ],
)
def test_a_comment_that_is_not_this_pull_requests_control_comment_asks_for_nothing(api: Fake) -> None:
    assert manual_run.read_request(api, REPO, 7, 9, "bob") == ((), "", "")  # type: ignore[arg-type]


def test_an_edit_that_unchecks_a_box_asks_for_nothing() -> None:
    assert manual_run.read_request(comment_api(manual_run.render_comment(HEAD, views())), REPO, 7, 9, "bob") == (
        (),
        "",
        "",
    )  # type: ignore[arg-type]


# creating and refreshing the comment -------------------------------------------------------------------------------

from osac_ci.policy import parse_policy  # noqa: E402

POLICY_TEXT = """
version: 1
repo: o/r
path_filters:
  mode: enforce
  filters:
    code: ['**']
jobs:
  e2e-vmaas:
    kind: e2e
    check: "E2E / VMaaS Full Install"
    suite: vmaas
    filters_any: [code]
  e2e-netris:
    kind: e2e
    check: "E2E / Netris"
    suite: netris
    manual_only: true
"""
POLICY = parse_policy(POLICY_TEXT)


def test_the_comment_is_created_for_a_member_s_pull_request_and_lists_every_suite() -> None:
    fake = Fake([passed("E2E / VMaaS Full Install")])
    assert manual_run.refresh(fake, POLICY, REPO, 7) == "created"  # type: ignore[arg-type]
    body = fake.comments[0]["body"]
    assert "suite:vmaas" in body and "suite:netris" in body and f"VMaaS Full Install** · {PASSED} passed" in body


def test_a_second_refresh_with_nothing_new_writes_nothing() -> None:
    fake = Fake([])
    manual_run.refresh(fake, POLICY, REPO, 7)  # type: ignore[arg-type]
    before = len([p for p in fake.posted if p[0] in ("POST", "PATCH") and p[1] != "/graphql"])
    assert manual_run.refresh(fake, POLICY, REPO, 7) == "unchanged"  # type: ignore[arg-type]
    assert len([p for p in fake.posted if p[0] in ("POST", "PATCH") and p[1] != "/graphql"]) == before


def test_a_changed_line_updates_the_comment_and_keeps_the_last_answer() -> None:
    fake = Fake([])
    manual_run.refresh(fake, POLICY, REPO, 7, notes="Last request by @bob:\n- **vmaas** started by bob")  # type: ignore[arg-type]
    fake.runs.append(passed("E2E / VMaaS Full Install"))
    assert manual_run.refresh(fake, POLICY, REPO, 7) == "updated"  # type: ignore[arg-type]
    body = fake.comments[0]["body"]
    assert f"VMaaS Full Install** · {PASSED} passed" in body and "started by bob" in body


def test_an_answer_replaces_the_old_one() -> None:
    fake = Fake([])
    manual_run.refresh(fake, POLICY, REPO, 7, notes="old answer")  # type: ignore[arg-type]
    manual_run.refresh(fake, POLICY, REPO, 7, notes="new answer")  # type: ignore[arg-type]
    assert "new answer" in fake.comments[0]["body"] and "old answer" not in fake.comments[0]["body"]


def test_no_comment_is_made_for_a_pull_request_of_someone_outside_the_organization() -> None:
    fake = Fake([], pr={"state": "open", "user": {"login": "eve"}, "head": {"sha": HEAD}})
    assert manual_run.refresh(fake, POLICY, REPO, 7).startswith("skipped")  # type: ignore[arg-type]
    assert fake.comments == []


def test_no_comment_is_made_for_a_closed_pull_request() -> None:
    fake = Fake([], pr={"state": "closed", "user": {"login": "alice"}, "head": {"sha": HEAD}})
    assert manual_run.refresh(fake, POLICY, REPO, 7).startswith("skipped")  # type: ignore[arg-type]


def test_a_draft_pull_request_gets_the_comment_too() -> None:
    fake = Fake([], pr={"state": "open", "draft": True, "user": {"login": "alice"}, "head": {"sha": HEAD}})
    assert manual_run.refresh(fake, POLICY, REPO, 7) == "created"  # type: ignore[arg-type]


# the command line ---------------------------------------------------------------------------------------------------

from pathlib import Path  # noqa: E402

from osac_ci import cli  # noqa: E402


def test_the_comment_id_and_the_person_go_together(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    policy = tmp_path / "policy.yml"
    policy.write_text(POLICY_TEXT, encoding="utf-8")
    assert cli.main(["e2e-decide", "--policy", str(policy), "--repo", REPO, "--number", "7", "--manual-by", "bob"]) == 2
    assert "go together" in capsys.readouterr().err
    assert (
        cli.main(["e2e-decide", "--policy", str(policy), "--repo", REPO, "--number", "7", "--manual-comment-id", "9"])
        == 2
    )


def test_a_request_by_hand_needs_a_pull_request_number(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    policy = tmp_path / "policy.yml"
    policy.write_text(POLICY_TEXT, encoding="utf-8")
    argv = ["e2e-decide", "--policy", str(policy), "--repo", REPO, "--head-sha", HEAD]
    assert cli.main([*argv, "--manual-comment-id", "9", "--manual-by", "bob"]) == 2
    assert "--number" in capsys.readouterr().err


# the review findings -------------------------------------------------------------------------------------------------


def test_a_check_of_another_app_with_a_suite_s_name_does_not_make_it_passed_or_running() -> None:
    other = (line("E2E / VMaaS Full Install", "success", app="someone-else"),)
    d = decide(inputs(requested=("vmaas",), requested_by="bob", check_runs=other))
    assert d.starts and d.suites == ("vmaas",)
    d = decide(inputs(reviews=approved(), check_runs=(line("E2E / VMaaS Full Install", "success", app="x"),)))
    assert d.starts and d.suites == ("vmaas", "caas")  # not "already passed"


def test_a_check_of_another_app_does_not_make_the_sum_green() -> None:
    lines = {"vmaas": "E2E / VMaaS Full Install"}
    fake = Fake([passed("E2E / VMaaS Full Install", app="someone-else")])
    assert "not turned green" in e2e_check.finish_by_hand(fake, REPO, HEAD, lines, "", "checks")  # type: ignore[arg-type]


def test_the_comment_does_not_show_another_app_s_check_as_the_suite() -> None:
    runs = [passed("E2E / VMaaS Full Install", app="someone-else")]
    assert manual_run.views_for(SUITES, runs)[0].state == "none"
    assert manual_run.views_for(SUITES, [passed("E2E / VMaaS Full Install")])[0].state == "passed"


def existing(state: str, external_id: str = "") -> e2e_check.Existing:
    return e2e_check.Existing(state, "x", external_id)


@pytest.mark.parametrize(
    ("current", "ok"),
    [
        (None, True),
        (existing("pending", "waiting"), True),  # waiting
        (existing("failure"), True),  # a run that failed does not stop the suites passed by hand
        (existing("error"), True),
        (existing("success"), False),  # a pass stays
        (existing("pending", "run:500"), False),  # a run that is running stays
    ],
)
def test_the_sum_may_replace_a_wait_or_a_failure_but_not_a_pass_or_a_running_run(
    current: e2e_check.Existing | None, ok: bool
) -> None:
    assert e2e_check.replaceable(current) is ok
    entry = {"action": "already-passed", "selected_checks": {"vmaas": "E2E / VMaaS Full Install"}}
    assert bool(e2e_check.plan(entry, current, 1, lambda rid: True).writes) is ok


def test_a_failed_result_is_replaced_when_every_suite_has_passed_by_hand() -> None:
    lines = {"vmaas": "E2E / VMaaS Full Install"}
    fake = Fake(
        [
            passed("E2E / VMaaS Full Install"),
            {
                "name": "E2E",
                "status": "completed",
                "conclusion": "failure",
                "id": 1,
                "app": {"slug": "osac-ci"},
                "output": {"title": "Failed: vmaas"},
            },
        ]
    )
    assert "green" in e2e_check.finish_by_hand(fake, REPO, HEAD, lines, "", "checks")  # type: ignore[arg-type]


def test_a_comment_written_for_an_older_commit_cannot_start_anything() -> None:
    from osac_ci.e2e_start import refuse_stale_request

    old = "b" * 40
    asked, refused = refuse_stale_request(("vmaas",), "", old, HEAD)
    assert asked == () and "changed since the comment" in refused and "bbbbbbb is now aaaaaaa" in refused
    d = decide(inputs(requested=asked, request_refused=refused))
    assert d.action is Action.NOTHING_TO_START and not d.starts


def test_a_comment_for_the_current_commit_or_with_no_commit_is_not_refused() -> None:
    from osac_ci.e2e_start import refuse_stale_request

    assert refuse_stale_request(("vmaas",), "", HEAD, HEAD) == (("vmaas",), "")
    assert refuse_stale_request(("vmaas",), "", "", HEAD) == (("vmaas",), "")
    assert refuse_stale_request((), "", "b" * 40, HEAD) == ((), "")


def test_the_head_commit_is_in_the_comment_and_read_back() -> None:
    body = manual_run.render_comment(HEAD, views())
    assert f"<!-- head:{HEAD} -->" in body and manual_run.head_of(body) == HEAD
    assert manual_run.head_of("no marker") == ""


def test_two_comments_created_at_once_leave_the_oldest_filled_in() -> None:
    placeholder = {"id": 3, "user": {"login": "osac-ci[bot]"}, "body": f"{manual_run.MARKER}\nloading"}
    fake = Fake([passed("E2E / VMaaS Full Install")])
    fake.early = placeholder  # the early job posts its placeholder between our look and our POST
    assert manual_run.refresh(fake, POLICY, REPO, 7).startswith("created (kept the older")  # type: ignore[arg-type]
    assert [c["id"] for c in fake.comments] == [3]  # ours was deleted, the older one has the place
    assert f"VMaaS Full Install** · {PASSED} passed" in fake.comments[0]["body"]  # and it was filled in


def test_a_comment_created_alone_is_kept() -> None:
    fake = Fake([])
    assert manual_run.refresh(fake, POLICY, REPO, 7) == "created"  # type: ignore[arg-type]
    assert len(fake.comments) == 1 and not [p for p in fake.posted if p[0] == "DELETE"]


def test_a_duplicate_that_cannot_be_deleted_fails_before_anything_is_updated() -> None:
    placeholder = {"id": 3, "user": {"login": "osac-ci[bot]"}, "body": f"{manual_run.MARKER}\nloading"}
    fake = Fake([passed("E2E / VMaaS Full Install")])
    fake.early = placeholder
    fake.delete_status = 403
    with pytest.raises(GitHubError, match="duplicate"):
        manual_run.refresh(fake, POLICY, REPO, 7)  # type: ignore[arg-type]
    assert fake.comments[0]["body"].endswith("loading")  # the older comment was not touched
    assert not [p for p in fake.posted if p[0] == "PATCH"]


def test_a_duplicate_that_is_already_gone_is_not_an_error() -> None:
    placeholder = {"id": 3, "user": {"login": "osac-ci[bot]"}, "body": f"{manual_run.MARKER}\nloading"}
    fake = Fake([passed("E2E / VMaaS Full Install")])
    fake.early = placeholder
    fake.delete_status = 404
    assert manual_run.refresh(fake, POLICY, REPO, 7).startswith("created (kept")  # type: ignore[arg-type]


# a /test comment ---------------------------------------------------------------------------------------------------


def test_a_bare_command_starts_the_suites_the_change_needs_not_the_hand_only_ones() -> None:
    d = decide(inputs(requested=(NEEDED,), requested_by="bob"))
    assert d.starts and d.manual and d.suites == ("vmaas", "caas")
    assert d.notes == (("vmaas", "started by bob"), ("caas", "started by bob"))


def test_a_bare_command_skips_what_passed_or_runs_and_so_retries_a_failure() -> None:
    runs = (line("E2E / VMaaS Full Install", "success"), line("E2E / CaaS Full Install", "failure"))
    d = decide(inputs(requested=(NEEDED,), requested_by="bob", check_runs=runs))
    assert d.suites == ("caas",) and ("vmaas", "already passed on this commit; it was not run again") in d.notes


def test_a_bare_command_on_a_docs_only_change_says_so_and_starts_nothing() -> None:
    d = decide(inputs(requested=(NEEDED,), requested_by="bob", changed_files=("README.md",)))
    assert d.action is Action.NOTHING_TO_START and "docs only" in d.reason


def test_a_command_works_on_a_draft_without_an_approval() -> None:
    assert decide(inputs(requested=(NEEDED,), requested_by="bob", draft=True)).starts


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("/test", (NEEDED,)),
        ("/test  ", (NEEDED,)),
        ("/test vmaas", ("vmaas",)),
        ("/test vmaas caas\nplease", ("vmaas", "caas")),
        ("/test\tvmaas\r\nthanks", ("vmaas",)),
        ("/test vmaas vmaas", ("vmaas",)),
        ("/test bmaas-netris_2", ("bmaas-netris_2",)),
    ],
)
def test_the_command_names_the_suites_or_asks_for_the_ones_the_change_needs(
    body: str, expected: tuple[str, ...]
) -> None:
    assert manual_run.parse_command(body) == expected


@pytest.mark.parametrize(
    "body",
    [
        "",
        "hello\n/test vmaas",  # not on the first line
        "> /test vmaas",  # a quote
        "```\n/test vmaas\n```",  # a code fence
        " /test vmaas",  # indented
        "please /test vmaas",  # a sentence
        "/testing",
        "/test-all",
        "/test VMAAS",
        "/test vmaas, caas",
        "/test @needed",
        "/test vmaas && rm",
        "/test " + " ".join(["a"] * 11),  # more names than any repository has
        "/retest",
        "/test ?",
        "<!-- osac-ci:manual-run -->\n/test vmaas",
    ],
)
def test_anything_but_the_exact_command_is_not_a_request(body: str) -> None:
    assert manual_run.parse_command(body) is None


def command_api(body: str, *, author: str = "bob", kind: str = "User", issue: int = 7) -> Fake:
    fake = comment_api(body, author=author, issue=issue)
    inner = fake.request

    def request(method: str, path: str, body_: Any = None, **kw: Any) -> Response:
        response = inner(method, path, body_, **kw)
        if method == "GET" and path == f"/repos/{REPO}/issues/comments/9":
            response.data["user"]["type"] = kind
        return response

    fake.request = request  # type: ignore[method-assign]
    return fake


def test_a_member_s_command_asks_for_the_suites_it_names_and_is_not_tied_to_a_commit() -> None:
    got = manual_run.read_request(command_api("/test caas"), REPO, 7, 9, "bob")  # type: ignore[arg-type]
    assert got == (("caas",), "", "")


def test_a_bare_command_asks_for_the_suites_the_change_needs() -> None:
    assert manual_run.read_request(command_api("/test"), REPO, 7, 9, "bob") == ((NEEDED,), "", "")  # type: ignore[arg-type]


def test_the_owner_of_the_pull_request_may_use_the_command_when_a_member() -> None:
    api = command_api("/test vmaas", author="alice")
    assert manual_run.read_request(api, REPO, 7, 9, "alice") == (("vmaas",), "", "")  # type: ignore[arg-type]


def test_someone_outside_the_organization_is_refused_and_nothing_starts_by_command() -> None:
    api = command_api("/test vmaas", author="eve")
    asked, refused, _ = manual_run.read_request(api, REPO, 7, 9, "eve")  # type: ignore[arg-type]
    assert asked == () and "not a member" in refused


@pytest.mark.parametrize(
    "api",
    [
        command_api("/test vmaas", kind="Bot"),  # an app or a bot never asks, even a member-named one
        command_api("/test vmaas", author="carol"),  # the event's sender is not the comment's author
        command_api("/test vmaas", issue=8),  # a comment of another issue
        command_api("just a comment"),
    ],
)
def test_a_comment_that_is_not_a_person_s_own_command_asks_for_nothing(api: Fake) -> None:
    assert manual_run.read_request(api, REPO, 7, 9, "bob") == ((), "", "")  # type: ignore[arg-type]


def test_a_command_inside_the_control_comment_text_of_someone_else_is_not_read_as_boxes() -> None:
    # A person who copies the control comment (marker and checked box) is neither the app nor a command.
    api = command_api(checked("caas"), author="bob")
    assert manual_run.read_request(api, REPO, 7, 9, "bob") == ((), "", "")  # type: ignore[arg-type]


# the status block ---------------------------------------------------------------------------------------------------


def actions_check(
    name: str, conclusion: str | None = "success", started: str = "2026-10-10T10:00:00Z"
) -> dict[str, Any]:
    return {
        "name": name, "status": "completed" if conclusion else "in_progress", "conclusion": conclusion,
        "started_at": started, "app": {"slug": "github-actions"}, "details_url": f"https://x/{name.replace(' ', '-')}",
    }  # fmt: skip


def app_check(name: str, conclusion: str | None, title: str = "") -> dict[str, Any]:
    return {**passed(name), "conclusion": conclusion, "status": "completed" if conclusion else "in_progress",
            "output": {"title": title}, "details_url": "https://x/e2e"}  # fmt: skip


def review(login: str, state: str, commit: str = HEAD, at: str = "2026-10-10T10:00:00Z") -> dict[str, Any]:
    """A review as GitHub lists it."""
    return {"user": {"login": login, "type": "User"}, "state": state, "commit_id": commit, "submitted_at": at}


def rv(
    login: str,
    state: str,
    commit: str = HEAD,
    at: str = "2026-10-10T10:00:00Z",
    permission: str = "write",
    kind: str = "User",
) -> Review:
    """A review the way the decision reads it: with the reviewer's role."""
    return Review(login, state, "", commit, at, permission, kind)


OLD = "b" * 40


@pytest.mark.parametrize(
    ("runs", "state"),
    [
        ([actions_check("CI")], "passed"),
        ([actions_check("CI", None)], "active"),
        ([actions_check("CI", "failure")], "failed"),
        ([actions_check("CI", "timed_out")], "failed"),
        ([actions_check("CI", "cancelled")], "cancelled"),
    ],
)
def test_a_check_state_is_read_from_its_newest_run(runs: list[dict[str, Any]], state: str) -> None:
    view = manual_run.check_view(runs, "CI", "github-actions")
    assert view is not None and view.state == state and view.url == "https://x/CI"


def test_the_newest_run_of_a_check_wins() -> None:
    runs = [
        actions_check("CI", "failure", "2026-10-10T10:00:00Z"),
        actions_check("CI", "success", "2026-10-10T11:00:00Z"),
    ]
    view = manual_run.check_view(runs, "CI", "github-actions")
    assert view is not None and view.state == "passed"


@pytest.mark.parametrize(
    "runs",
    [
        [],
        [actions_check("lint")],
        [actions_check("CI", "skipped")],
        [actions_check("CI", "neutral")],
        [{**actions_check("CI"), "app": {"slug": "someone-else"}}],  # another app's check of that name says nothing
        [{**actions_check("CI"), "app": None}],
    ],
)
def test_a_commit_with_no_usable_check_of_that_name_has_no_view(runs: list[dict[str, Any]]) -> None:
    assert manual_run.check_view(runs, "CI", "github-actions") is None


def test_the_e2e_check_keeps_what_it_says_even_when_it_neither_passed_nor_failed() -> None:
    view = manual_run.check_view(
        [app_check("E2E", "neutral", "Waiting: approval needed")], "E2E", "osac-ci", keep_other=True
    )
    assert view == manual_run.CheckView("other", "https://x/e2e", "Waiting: approval needed")
    waiting = manual_run.check_view([app_check("E2E", None, "Waiting: approval")], "E2E", "osac-ci", keep_other=True)
    assert waiting is not None and waiting.state == "active" and waiting.title == "Waiting: approval"


def test_only_the_e2e_check_shows_its_title_the_title_of_an_actions_job_is_just_its_name() -> None:
    run = {**actions_check("CI"), "output": {"title": "CI"}}
    view = manual_run.check_view([run], "CI", "github-actions")
    assert view == manual_run.CheckView("passed", "https://x/CI")


def test_a_failed_ci_names_the_checks_that_failed_but_not_the_e2e_lines_or_a_check_that_passed_since() -> None:
    runs = [
        actions_check("CI", "failure"),
        actions_check("Unit tests", "failure"),
        actions_check("Lint", "failure", "2026-10-10T09:00:00Z"),
        actions_check("Lint", "success", "2026-10-10T10:30:00Z"),  # failed first, passed on the newest run
        actions_check("Integration test", "timed_out"),
        actions_check("Docs", "skipped"),
        passed("E2E / VMaaS Full Install") | {"conclusion": "failure"},
        actions_check("E2E", "failure"),
        {**actions_check("Snyk", "failure"), "app": {"slug": "snyk"}},
        {**actions_check("Netris suite", "failure"), "app": {"slug": "osac-ci"}},  # a line of this app is no check
    ]
    view = manual_run.check_view(runs, "CI", "github-actions", with_failed=True)
    assert view is not None and view.failed == ("Integration test", "Snyk", "Unit tests")
    passing = manual_run.check_view(
        [actions_check("CI"), actions_check("Optional", "failure")], "CI", "github-actions", with_failed=True
    )
    assert passing is not None and passing.failed == ()


LATER = "2026-10-10T11:00:00Z"


@pytest.mark.parametrize(
    ("reviews", "kind", "who"),
    [
        ([], "waiting", ()),
        ([rv("a", "COMMENTED")], "waiting", ()),
        ([rv("a", "APPROVED")], "approved", ("a",)),
        ([rv("b", "APPROVED"), rv("a", "APPROVED")], "approved", ("a", "b")),
        ([rv("a", "APPROVED", OLD)], "older", ("a",)),
        ([rv("a", "APPROVED", OLD), rv("b", "APPROVED")], "approved", ("b",)),
        ([rv("a", "APPROVED"), rv("a", "DISMISSED", at=LATER)], "waiting", ()),
        ([rv("a", "APPROVED"), rv("a", "COMMENTED", at=LATER)], "approved", ("a",)),
        ([rv("a", "CHANGES_REQUESTED"), rv("a", "APPROVED", at=LATER)], "approved", ("a",)),
        ([rv("a", "APPROVED"), rv("a", "CHANGES_REQUESTED", at=LATER)], "changes", ("a",)),
        ([rv("a", "APPROVED"), rv("b", "CHANGES_REQUESTED")], "changes", ("b",)),
        ([rv("a", "PENDING")], "waiting", ()),
        # who may approve: the role of a person counts, as in the decision
        ([rv("a", "APPROVED", permission="admin")], "approved", ("a",)),
        ([rv("a", "APPROVED", permission="maintain")], "approved", ("a",)),
        ([rv("a", "APPROVED", permission="triage")], "waiting", ()),
        ([rv("a", "APPROVED", permission="read")], "waiting", ()),
        ([rv("a", "APPROVED", permission="none")], "waiting", ()),
        ([rv("a", "APPROVED", permission="")], "waiting", ()),
        ([rv("a", "CHANGES_REQUESTED", permission="read"), rv("b", "APPROVED")], "approved", ("b",)),
        ([rv("author", "APPROVED")], "waiting", ()),  # the author does not approve their own pull request
        # CodeRabbit counts on a branch of the repository, never blocks
        ([rv("coderabbitai[bot]", "APPROVED", permission="", kind="Bot")], "approved", ("coderabbitai[bot]",)),
        ([rv("coderabbitai[bot]", "CHANGES_REQUESTED", permission="", kind="Bot")], "waiting", ()),
        (
            [rv("coderabbitai[bot]", "CHANGES_REQUESTED", permission="", kind="Bot"), rv("a", "APPROVED")],
            "approved",
            ("a",),
        ),
    ],
)
def test_the_approval_follows_the_rule_of_the_decision_on_the_head_commit(
    reviews: list[Review], kind: str, who: tuple[str, ...]
) -> None:
    assert manual_run.approval_of(reviews, HEAD, "author", False)[:2] == (kind, who)


@pytest.mark.parametrize(
    ("reviews", "kind", "who"),
    [
        ([rv("coderabbitai[bot]", "APPROVED", permission="", kind="Bot")], "waiting", ()),  # not on a fork
        ([rv("coderabbitai[bot]", "APPROVED", permission="", kind="Bot"), rv("a", "APPROVED")], "approved", ("a",)),
        ([rv("some-app", "APPROVED", permission="write", kind="Bot")], "waiting", ()),  # a person only, on a fork
        ([rv("a", "APPROVED", permission="write")], "approved", ("a",)),
    ],
)
def test_on_a_fork_only_a_person_with_write_access_counts(
    reviews: list[Review], kind: str, who: tuple[str, ...]
) -> None:
    assert manual_run.approval_of(reviews, HEAD, "author", True)[:2] == (kind, who)


@pytest.mark.parametrize(
    ("reviews", "kind", "who"),
    [
        ([rv("coderabbitai[bot]", "APPROVED", permission="", kind="Bot")], "approved", ("coderabbitai[bot]",)),
        ([rv("some-app", "APPROVED", permission="write", kind="Bot")], "waiting", ()),  # another app, even with write
    ],
)
def test_on_the_own_fork_of_a_member_coderabbit_counts_but_another_app_does_not(
    reviews: list[Review], kind: str, who: tuple[str, ...]
) -> None:
    assert manual_run.approval_of(reviews, HEAD, "author", True, True)[:2] == (kind, who)


def test_an_approval_that_does_not_count_is_named_so_the_row_does_not_say_approved() -> None:
    reviews = [rv("outsider", "APPROVED", permission="read"), rv("author", "APPROVED"), rv("a", "COMMENTED")]
    assert manual_run.approval_of(reviews, HEAD, "author", False) == ("waiting", (), ("author", "outsider"))
    assert manual_run.approval_of([rv("b", "APPROVED"), *reviews], HEAD, "author", False) == (
        "approved",
        ("b",),
        ("author", "outsider"),
    )
    assert (
        manual_run.approval_of(
            [rv("x", "APPROVED", permission="read"), rv("x", "DISMISSED", at=LATER)], HEAD, "a", False
        )[2]
        == ()
    )


def full_status(**changes: Any) -> manual_run.PrStatus:
    base = manual_run.PrStatus(
        "approved", ("alice",), (), manual_run.CheckView("passed", "https://x/CI"), manual_run.CheckView("passed", "https://x/J"),
        manual_run.CheckView("passed", "https://x/e2e", "Passed: all suites"), "squash",
    )  # fmt: skip
    return replace(base, **changes)


def block_of(body: str) -> str:
    return body.split(manual_run.STATUS_START)[1].split(manual_run.STATUS_END)[0]


def test_the_status_block_is_a_list_of_what_the_pull_request_waits_for() -> None:
    block = block_of(manual_run.render_comment(HEAD, views(), "", full_status()))
    assert block.splitlines()[1:] == [
        "> [!TIP]",
        "> ## 🚦 CI status",
        ">",
        f"> {lead('passed')}**Approval:** approved by `alice` on `aaaaaaa`",
        f"> {lead('passed')}**CI:** [passed](https://x/CI)",
        f"> {lead('passed')}**Jira reference:** [passed](https://x/J)",
        f"> {lead('passed')}**E2E:** [Passed: all suites](https://x/e2e)",
        f"> {lead('passed')}**Auto-merge:** on (squash)",
    ]


def test_the_code_owner_groups_are_listed_and_crossed_out_once_one_of_the_owners_approved() -> None:
    def rows(**changes: Any) -> str:
        return block_of(manual_run.render_comment(HEAD, views(), "", full_status(**changes)))

    infra, vmaas = "@osac-project/wg-infra", "@osac-project/wg-vmaas"
    none = (manual_run.OwnerGroup((infra,)), manual_run.OwnerGroup((vmaas,)))
    assert f"**Code owners:** waiting for approval from `{infra}` · `{vmaas}`" in rows(code_owners=none)
    assert "crossed out" not in rows(code_owners=none)
    part = (manual_run.OwnerGroup((infra,), "amej"), manual_run.OwnerGroup((vmaas,)))
    text = rows(code_owners=part)
    assert (
        f"{lead('pending')}**Code owners:** waiting for approval from ~~`{infra}`~~ · `{vmaas}` (crossed out: approved)"
        in text
    )
    done = (manual_run.OwnerGroup((infra,), "amej"), manual_run.OwnerGroup((vmaas,), "slintes"))
    assert f"{lead('passed')}**Code owners:** ~~`{infra}`~~ · ~~`{vmaas}`~~ (all approved)" in rows(code_owners=done)
    either = (manual_run.OwnerGroup((infra, "@bob"), "bob"),)
    assert f"~~`{infra}` or `@bob`~~" in rows(code_owners=either)
    many = (manual_run.OwnerGroup(("@a", "@b", "@c", "@d", "@e")),)
    assert "`@a` or `@b` or `@c` or 2 more" in rows(code_owners=many)
    unchecked = rows(code_owners=part, owners_checked=False)
    assert "(who approved could not be checked)" in unchecked and f"`{vmaas}`" in unchecked
    assert "**Code owners:**" not in rows(), "no owned file, no row"
    assert "**Code owners:**" not in rows(code_owners=none, closed="merged"), "a finished pull request"


def test_the_approval_row_says_it_runs_the_e2e_while_a_code_owner_group_has_not_approved() -> None:
    def rows(**changes: Any) -> str:
        return block_of(manual_run.render_comment(HEAD, views(), "", full_status(**changes)))

    waiting = (manual_run.OwnerGroup(("@o/t",)),)
    assert (
        "approved by `alice` on `aaaaaaa` · enough to run the E2E; the code owners below still have to approve"
        in rows(code_owners=waiting)
    )
    done = (manual_run.OwnerGroup(("@o/t",), "bob"),)
    assert "enough to run the E2E" not in rows(code_owners=done), "every group approved: the approval stands as it is"
    assert "enough to run the E2E" not in rows(), "no code owners"
    assert "enough to run the E2E" not in rows(code_owners=waiting, closed="merged")
    assert "enough to run the E2E" not in rows(code_owners=waiting, owners_checked=False), (
        "who approved is unknown: the note must not say the owners still have to"
    )


def test_the_approval_row_says_a_bot_approval_starts_the_e2e_only() -> None:
    def rows(**changes: Any) -> str:
        return block_of(manual_run.render_comment(HEAD, views(), "", full_status(**changes)))

    bot = rows(approvers=("coderabbitai[bot]",))
    assert (
        "approved by `coderabbitai[bot]` on `aaaaaaa` · a bot's approval starts the E2E only; a person still has to"
        in bot
    )
    waiting = (manual_run.OwnerGroup(("@o/t",)),)
    assert "a person still has to review" in rows(approvers=("coderabbitai[bot]",), code_owners=waiting)
    assert "a bot's approval" not in rows(), "a person approved"
    assert "a bot's approval" not in rows(approvers=("alice", "coderabbitai[bot]")), "a person approved as well"


def test_a_bot_is_never_the_approval_of_a_code_owner_group() -> None:
    assert manual_run.people_only(("alice", "coderabbitai[bot]", "osac-ci[bot]", "bob")) == ("alice", "bob")


class OwnersGitHub:
    """A repository's CODEOWNERS (base branch), the files of a pull request and the members of two teams."""

    def __init__(
        self, codeowners: str | None, files: list[str | tuple[str, str]], teams: Mapping[str, list[str] | None]
    ) -> None:
        self.codeowners, self.files, self.teams = codeowners, files, teams

    def request(self, method: str, path: str, *, params: Any = None, body: Any = None) -> Response:
        if method == "GET" and path.endswith("/contents/CODEOWNERS"):
            if self.codeowners is None:
                return Response(404, {}, {})
            assert (params or {}).get("ref") == "main", "read from the base branch, never the head"
            return Response(200, {"content": base64.b64encode(self.codeowners.encode()).decode()}, {})
        if method == "GET" and "/contents/" in path:
            return Response(404, {}, {})
        if method == "GET" and path.endswith("/pulls/7/reviews"):
            return Response(200, [], {})
        if method == "GET" and path.endswith("/statuses") and "/commits/" in path:
            return Response(200, [], {})
        if method == "GET" and path.endswith("/pulls/7/files"):
            page = (params or {}).get("page", "1")
            listed = [
                {"filename": f} if isinstance(f, str) else {"filename": f[0], "previous_filename": f[1]}
                for f in self.files
            ]
            return Response(200, listed if page == "1" else [], {})
        if method == "GET" and (m := re.fullmatch(r"/orgs/o/teams/([a-z-]+)/members", path)):
            members = self.teams[m.group(1)]
            if members is None:
                return Response(403, {}, {})
            return Response(200, [{"login": u} for u in members] if (params or {}).get("page", "1") == "1" else [], {})
        raise AssertionError(f"unexpected request {method} {path}")


OWNERS_FILE = "/.github/ @o/infra\n/tests/e2e/vmaas/ @o/vmaas\n/docs/ @o/infra @carol\n"
PR_FOR_OWNERS = {"base": {"ref": "main"}, "head": {"sha": HEAD}}


def owner_groups(gh: OwnersGitHub, approvers: tuple[str, ...]) -> tuple[tuple[manual_run.OwnerGroup, ...], bool]:
    return manual_run.code_owner_groups(gh, "o/r", 7, PR_FOR_OWNERS, approvers)  # type: ignore[arg-type]


def test_a_group_is_crossed_out_when_a_member_of_its_team_approved() -> None:
    gh = OwnersGitHub(
        OWNERS_FILE, [".github/x.yml", "tests/e2e/vmaas/t.py", "README.md"], {"infra": ["amej"], "vmaas": ["slintes"]}
    )
    groups, checked = owner_groups(gh, ("amej",))
    assert checked is True
    assert groups == (manual_run.OwnerGroup(("@o/infra",), "amej"), manual_run.OwnerGroup(("@o/vmaas",), ""))
    both, _ = owner_groups(gh, ("amej", "slintes"))
    assert [g.approved_by for g in both] == ["amej", "slintes"]
    nobody, _ = owner_groups(gh, ())
    assert [g.approved_by for g in nobody] == ["", ""]


def test_a_group_of_several_owners_is_one_group_and_a_login_owner_is_matched_without_regard_to_case() -> None:
    gh = OwnersGitHub(OWNERS_FILE, ["docs/a.md", "docs/b.md"], {"infra": ["amej"], "vmaas": []})
    groups, _ = owner_groups(gh, ("CAROL",))
    assert groups == (manual_run.OwnerGroup(("@o/infra", "@carol"), "CAROL"),)
    other, _ = owner_groups(gh, ("amej",))
    assert other == (manual_run.OwnerGroup(("@o/infra", "@carol"), "amej"),)


def test_a_login_owner_is_matched_whatever_the_case_of_either_side() -> None:
    gh = OwnersGitHub("/docs/ @Carol\n", ["docs/a.md"], {})
    groups, _ = owner_groups(gh, ("carol",))
    assert groups == (manual_run.OwnerGroup(("@Carol",), "carol"),)


def test_a_file_renamed_out_of_an_owned_folder_still_asks_its_owners() -> None:
    gh = OwnersGitHub(OWNERS_FILE, [("misc/new.yml", ".github/old.yml")], {"infra": ["amej"]})
    groups, _ = owner_groups(gh, ())
    assert groups == (manual_run.OwnerGroup(("@o/infra",), ""),)


def test_a_file_nobody_owns_adds_no_group_and_no_codeowners_means_no_groups() -> None:
    assert owner_groups(OwnersGitHub(OWNERS_FILE, ["README.md"], {}), ("amej",)) == ((), True)
    assert owner_groups(OwnersGitHub(None, ["docs/a.md"], {}), ("amej",)) == ((), True)
    assert manual_run.code_owner_groups(OwnersGitHub(OWNERS_FILE, [], {}), "o/r", 7, {}, ()) == ((), True), "no base"  # type: ignore[arg-type]


def test_a_team_that_cannot_be_read_shows_no_group_as_approved_and_says_so() -> None:
    gh = OwnersGitHub(OWNERS_FILE, [".github/x.yml", "tests/e2e/vmaas/t.py"], {"infra": ["amej"], "vmaas": None})
    groups, checked = owner_groups(gh, ("amej",))
    assert checked is False and [g.approved_by for g in groups] == ["", ""]


def test_the_status_of_a_pull_request_names_the_code_owners_of_its_changes(monkeypatch: pytest.MonkeyPatch) -> None:
    gh = OwnersGitHub(OWNERS_FILE, [".github/x.yml"], {"infra": ["amej"], "vmaas": []})
    pr = {"head": {"sha": HEAD, "repo": {"full_name": "o/r"}}, "base": {"ref": "main"}, "user": {"login": "author"}}
    monkeypatch.setattr(manual_run, "queue_view", lambda *a: None)
    monkeypatch.setattr(manual_run, "reviews_with_roles", lambda *a: [rv("amej", "APPROVED")])
    status = manual_run.status_of(gh, "o/r", 7, pr, [])  # type: ignore[arg-type]
    assert status.code_owners == (manual_run.OwnerGroup(("@o/infra",), "amej"),) and status.owners_checked is True
    closed = manual_run.status_of(gh, "o/r", 7, {**pr, "state": "closed", "merged": True}, [])  # type: ignore[arg-type]
    assert closed.code_owners == (), "a finished pull request has no owners to wait for"


def test_each_state_of_the_pull_request_has_its_own_row() -> None:
    def rows(**changes: Any) -> str:
        return block_of(manual_run.render_comment(HEAD, views(), "", full_status(**changes)))

    assert f"{lead('neutral')}**Auto-merge:** off" in rows(auto_merge="")
    assert f"{lead('warning')}**Draft:** mark it ready for review; suites can still be started by hand" in rows(
        draft=True
    )
    assert f"{lead('error')}**Merge conflict:** rebase on the target branch" in rows(conflict=True)
    assert f"{lead('pending')}**Approval:** waiting for an approval" in rows(approval="waiting", approvers=())
    assert (
        f"{lead('warning')}**Approval:** approved by `a` on an older commit; needs a new approval on `aaaaaaa`"
        in rows(approval="older", approvers=("a",))
    )
    assert f"{lead('error')}**Approval:** changes requested by `a`, `b`" in rows(
        approval="changes", approvers=("a", "b")
    )
    assert (
        "waiting for an approval (an approval by `x`, `y` does not count: not from someone who may approve here)"
        in rows(approval="waiting", approvers=(), ignored=("x", "y"))
    )
    assert (
        f"{lead('warning')}**Approval:** the reviews show an approval by `a`; who may approve could not be checked"
        in rows(approval="unchecked", approvers=("a",))
    )
    assert f"{lead('pending')}**Approval:** waiting for an approval" in rows(approval="unchecked", approvers=())
    assert f"{lead('error')}**CI:** [failed](https://x/CI)" in rows(ci=manual_run.CheckView("failed", "https://x/CI"))
    assert f"{lead('running')}**CI:** running" in rows(ci=manual_run.CheckView("active", running=True))
    assert f"{lead('pending')}**CI:** waiting" in rows(ci=manual_run.CheckView("active")), (
        "queued: the icon does not spin"
    )
    assert f"{lead('closed')}**CI:** cancelled" in rows(ci=manual_run.CheckView("cancelled"))
    assert "Jira" not in rows(jira=None) and "**CI:**" not in rows(ci=None) and "**E2E:**" not in rows(e2e=None)
    assert "Draft" not in rows() and "Merge conflict" not in rows()


def test_a_failed_ci_names_the_failed_checks_and_says_how_many_more_there_are() -> None:
    names = tuple(f"check {i}" for i in range(8))
    ci = manual_run.CheckView("failed", "https://x/CI", failed=names)
    block = block_of(manual_run.render_comment(HEAD, views(), "", full_status(ci=ci)))
    assert "failed: `check 0`, `check 1`, `check 2`, `check 3`, `check 4` and 3 more" in block
    few = block_of(manual_run.render_comment(HEAD, views(), "", full_status(ci=replace(ci, failed=("a", "b")))))
    assert "failed: `a`, `b`" in few and "more" not in few


def test_the_suites_summary_counts_every_state_in_a_fixed_order() -> None:
    many = tuple(
        manual_run.SuiteView(f"s{i}", f"E2E / S{i}", st, running=run)
        for i, (st, run) in enumerate(
            [
                ("none", False),
                ("passed", False),
                ("active", True),
                ("active", False),
                ("failed", False),
                ("failed", False),
            ]
        )
    )
    assert manual_run.suites_summary(many) == (
        f"{ERROR} 2 failed · {RUNNING} 1 running · {PENDING} 1 waiting · {PASSED} 1 passed · {NEUTRAL} 1 not run"
    )
    assert manual_run.suites_summary(()) == ""


def test_a_comment_with_no_status_yet_says_it_is_loading_and_keeps_the_markers() -> None:
    body = manual_run.render_comment(HEAD, views())
    assert "Loading the status of the head commit `aaaaaaa`..." in body
    assert manual_run.requested_suites(body) == () and manual_run.head_of(body) == HEAD
    assert manual_run.STATUS_BLOCK.search(body)


def test_the_status_of_a_pull_request_comes_from_its_data_its_reviews_and_its_checks() -> None:
    mine = {"full_name": REPO}
    pr = {"head": {"sha": HEAD, "repo": mine}, "user": {"login": "author"}, "draft": True, "mergeable_state": "dirty",
          "auto_merge": {"merge_method": "squash"}}  # fmt: skip
    runs = [actions_check("CI"), actions_check("jira-reference", "failure"), app_check("E2E", "success", "Passed")]
    status = manual_run.pr_status(pr, [rv("alice", "APPROVED")], runs, repo=REPO)
    assert status.approval == "approved" and status.approvers == ("alice",)
    assert status.ci is not None and status.ci.state == "passed"
    assert status.jira is not None and status.jira.state == "failed"
    assert status.e2e == manual_run.CheckView("passed", "https://x/e2e", "Passed")
    assert status.auto_merge == "squash" and status.draft and status.conflict
    plain = {"head": {"sha": HEAD, "repo": mine}, "auto_merge": None, "mergeable_state": "clean"}
    assert manual_run.pr_status(plain, [], [], repo=REPO) == manual_run.PrStatus("waiting")
    assert manual_run.pr_status({**plain, "auto_merge": {}}, [], [], repo=REPO).auto_merge == "on"
    assert manual_run.pr_status({}, [], [], repo=REPO).approval == "waiting"  # a pull request with no head says nothing


def test_a_pull_request_from_another_repository_is_a_fork_for_the_approval() -> None:
    coderabbit = [rv("coderabbitai[bot]", "APPROVED", permission="", kind="Bot")]
    own = {"head": {"sha": HEAD, "repo": {"full_name": REPO}}, "user": {"login": "author"}}
    fork = {"head": {"sha": HEAD, "repo": {"full_name": "someone/r"}}, "user": {"login": "author"}}
    assert manual_run.pr_status(own, coderabbit, [], repo=REPO).approval == "approved"
    assert manual_run.pr_status(fork, coderabbit, [], repo=REPO).approval == "waiting"
    gone = {"head": {"sha": HEAD, "repo": None}, "user": {"login": "author"}}  # the fork was deleted
    assert manual_run.pr_status(gone, coderabbit, [], repo=REPO).approval == "waiting"
    assert manual_run.pr_status(own, coderabbit, [], repo="O/R").approval == "approved", (
        "the repository name has no case"
    )


def test_the_panel_finds_a_member_with_a_private_membership_the_way_the_decision_does() -> None:
    coderabbit = [rv("coderabbitai[bot]", "APPROVED", permission="", kind="Bot")]
    head = {"sha": HEAD, "repo": {"full_name": "author/r", "owner": {"login": "author"}}}
    pr = {"head": head, "user": {"login": "author", "type": "User"}, "author_association": "CONTRIBUTOR"}
    assert manual_run.pr_status(pr, coderabbit, [], repo=REPO).approval == "waiting", "no lookup: not a member"
    found = manual_run.pr_status(pr, coderabbit, [], repo=REPO, is_member=lambda login: login == "author")
    assert found.approval == "approved"
    assert manual_run.pr_status(pr, coderabbit, [], repo=REPO, is_member=lambda login: False).approval == "waiting"


def test_when_the_roles_cannot_be_read_the_row_says_what_the_reviews_show_and_not_approved() -> None:
    pr = {"head": {"sha": HEAD, "repo": {"full_name": REPO}}, "user": {"login": "author"}}
    status = manual_run.pr_status(
        pr, [rv("a", "APPROVED", permission=""), rv("b", "APPROVED", OLD)], [], repo=REPO, roles_known=False
    )
    assert status.approval == "unchecked" and status.approvers == ("a",) and status.ignored == ()


def test_a_refresh_writes_the_status_and_follows_the_pull_request() -> None:
    fake = Fake([actions_check("CI", None)])
    fake.pr = {**fake.pr, "auto_merge": None}
    manual_run.refresh(fake, POLICY, REPO, 7)  # type: ignore[arg-type]
    body = fake.comments[0]["body"]
    assert "**Approval:** waiting" in body and "**CI:** [running]" in body and "**Auto-merge:** off" in body
    fake.runs[0] = actions_check("CI", "success")
    fake.reviews = [review("carol", "APPROVED")]
    fake.pr = {**fake.pr, "auto_merge": {"merge_method": "squash"}}
    assert manual_run.refresh(fake, POLICY, REPO, 7) == "updated"  # type: ignore[arg-type]
    body = fake.comments[0]["body"]
    assert "approved by `carol`" in body and "**CI:** [passed]" in body and "**Auto-merge:** on (squash)" in body
    assert manual_run.refresh(fake, POLICY, REPO, 7) == "unchanged"  # type: ignore[arg-type]


def test_a_refresh_asks_for_the_role_of_each_reviewer_and_does_not_count_who_may_not_approve() -> None:
    fake = Fake([actions_check("CI")])
    fake.reviews = [review("erin", "APPROVED"), review("alice", "APPROVED")]  # erin has no role; alice is the author
    manual_run.refresh(fake, POLICY, REPO, 7)  # type: ignore[arg-type]
    body = fake.comments[0]["body"]
    assert "waiting for an approval (an approval by `alice`, `erin` does not count" in body
    asked = [p[1] for p in fake.posted if "/collaborators/" in p[1]]
    assert asked == [f"/repos/{REPO}/collaborators/erin/permission"], "the author is not asked about"


def test_a_refresh_that_cannot_read_the_roles_does_not_say_approved() -> None:
    fake = Fake([actions_check("CI")])
    fake.reviews = [review("carol", "APPROVED")]
    fake.roles_status = 403
    assert manual_run.refresh(fake, POLICY, REPO, 7) == "created"  # type: ignore[arg-type]
    body = fake.comments[0]["body"]
    assert "the reviews show an approval by `carol`; who may approve could not be checked" in body
    assert "approved by" not in body


# the status block on its own ---------------------------------------------------------------------------------------


def commented(fake: Fake, **changes: Any) -> Fake:
    """A Fake that already holds a control comment written for the head commit."""
    manual_run.refresh(fake, POLICY, REPO, 7)  # type: ignore[arg-type]
    return fake


def test_the_status_block_alone_is_rewritten_and_the_rest_of_the_comment_is_kept() -> None:
    fake = Fake([actions_check("CI")])
    fake.pr = {**fake.pr, "auto_merge": None}
    fake.reviews = [review("carol", "APPROVED")]
    commented(fake)
    first = fake.comments[0]["body"]
    kept = first.replace(manual_run.NOTES_START, manual_run.NOTES_START + "\n> [!NOTE]\n> **Last request by bob**")
    fake.comments[0]["body"] = kept
    fake.pr = {**fake.pr, "auto_merge": {"merge_method": "squash"}}
    assert manual_run.refresh_status(fake, REPO, 7) == "updated"  # type: ignore[arg-type]
    body = fake.comments[0]["body"]
    assert "**Auto-merge:** on (squash)" in body and "**Auto-merge:** off" not in body
    assert (
        body.replace(f"{lead('neutral')}**Auto-merge:** off", "").split("<details>")[1] == kept.split("<details>")[1]
    ), "only the block changed"
    assert manual_run.refresh_status(fake, REPO, 7) == "unchanged"  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("setup", "why"),
    [
        ("none", "no control comment"),
        ("old", "no status block"),
        ("other-head", "no status block"),
    ],
)
def test_the_status_block_is_left_alone_when_it_cannot_be_trusted(setup: str, why: str) -> None:
    fake = Fake([actions_check("CI")])
    if setup != "none":
        commented(fake)
    if setup == "old":  # a comment written before the status block existed
        fake.comments[0]["body"] = manual_run.STATUS_BLOCK.sub("", fake.comments[0]["body"])
    if setup == "other-head":
        fake.pr = {**fake.pr, "head": {"sha": "c" * 40}}
    before = [dict(c) for c in fake.comments]
    assert why in manual_run.refresh_status(fake, REPO, 7)  # type: ignore[arg-type]
    assert fake.comments == before
    assert not [p for p in fake.posted if p[0] == "PATCH"], "nothing was written"


def test_a_failed_write_of_the_status_block_is_an_error() -> None:
    fake = Fake([actions_check("CI")])
    fake.pr = {**fake.pr, "auto_merge": None}
    commented(fake)
    fake.pr = {**fake.pr, "auto_merge": {"merge_method": "squash"}}
    fake.patch_status = 500
    with pytest.raises(GitHubError):
        manual_run.refresh_status(fake, REPO, 7)  # type: ignore[arg-type]


def test_the_command_rewrites_the_status_block_and_reports_it(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = Fake([actions_check("CI")])
    fake.pr = {**fake.pr, "auto_merge": None}
    commented(fake)
    fake.pr = {**fake.pr, "auto_merge": {"merge_method": "squash"}}
    monkeypatch.setattr(cli, "build_client", lambda **_: fake)
    assert cli.main(["manual-status", "--repo", REPO, "--number", "7"]) == 0
    assert "PR #7: status block updated" in capsys.readouterr().out
    assert "Auto-merge:** on (squash)" in fake.comments[0]["body"]


def test_a_failure_of_the_command_is_reported_and_exits_with_3(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = Fake([actions_check("CI")])
    commented(fake)
    fake.pr = {**fake.pr, "auto_merge": {"merge_method": "squash"}}
    fake.patch_status = 500
    monkeypatch.setattr(cli, "build_client", lambda **_: fake)
    assert cli.main(["manual-status", "--repo", REPO, "--number", "7"]) == 3
    assert "manual-status failed" in capsys.readouterr().err


# suite lines that are commit statuses ------------------------------------------------------------------------------


def status_line(context: str, state: str, url: str = "", creator: str = "osac-ci[bot]") -> dict[str, Any]:
    return {
        "context": context, "state": state, "description": "", "target_url": url, "creator": {"login": creator},
        "created_at": "2026-10-10T10:00:00Z",
    }  # fmt: skip


def test_a_suite_line_that_is_a_status_shows_its_state_and_links_the_job_in_the_comment() -> None:
    fake = Fake([actions_check("CI")])
    fake.statuses = [status_line("E2E / VMaaS Full Install", "success", "https://x/o/r/actions/runs/5/job/9")]
    manual_run.refresh(fake, POLICY, REPO, 7)  # type: ignore[arg-type]
    body = fake.comments[0]["body"]
    assert f"**VMaaS Full Install** · {PASSED} passed ([run](https://x/o/r/actions/runs/5/job/9))" in body
    assert f"<summary><b>🧪 E2E tests</b> · {PASSED} 1 passed · {NEUTRAL} 1 not run" in body


def test_a_status_line_and_a_check_run_line_of_one_suite_show_the_newer() -> None:
    fake = Fake([passed("E2E / VMaaS Full Install")])  # an older line, a check run (started 2026-10-10T10:00:00Z)
    fake.statuses = [{**status_line("E2E / VMaaS Full Install", "failure"), "created_at": "2026-10-10T11:00:00Z"}]
    manual_run.refresh(fake, POLICY, REPO, 7)  # type: ignore[arg-type]
    assert f"VMaaS Full Install** · {ERROR} failed" in fake.comments[0]["body"]


@pytest.mark.parametrize("creator", ["mallory", "github-actions[bot]"])
def test_a_status_of_someone_else_or_of_the_actions_bot_is_not_a_suite_line_in_the_comment(creator: str) -> None:
    fake = Fake([actions_check("CI")])
    fake.statuses = [status_line("E2E / VMaaS Full Install", "success", creator=creator)]
    manual_run.refresh(fake, POLICY, REPO, 7)  # type: ignore[arg-type]
    assert f"VMaaS Full Install** · {NEUTRAL} not run on this commit" in fake.comments[0]["body"]


def test_a_token_that_cannot_read_statuses_leaves_the_comment_written_from_the_check_runs() -> None:
    fake = Fake([passed("E2E / VMaaS Full Install")])
    fake.statuses_status = 403
    assert manual_run.refresh(fake, POLICY, REPO, 7) == "created"  # type: ignore[arg-type]
    assert f"VMaaS Full Install** · {PASSED} passed" in fake.comments[0]["body"]


# the merge queue ---------------------------------------------------------------------------------------------------


def queue_answer(entry: dict[str, Any] | None = None, *events: tuple[str, str, str]) -> dict[str, Any]:
    """The pull request as GraphQL gives it: its queue entry and its added/removed events (type, time, reason)."""
    nodes = [
        {"__typename": kind, "createdAt": at, **({"reason": reason} if kind.startswith("Removed") else {})}
        for kind, at, reason in events
    ]
    return {"mergeQueueEntry": entry, "timelineItems": {"nodes": nodes}}


ADDED = "AddedToMergeQueueEvent"
REMOVED = "RemovedFromMergeQueueEvent"


def queue_of(answer: dict[str, Any] | None) -> manual_run.QueueView | None:
    fake = Fake([])
    fake.queue = answer
    return manual_run.queue_view(fake, REPO, 7)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("state", "word"),
    [
        ("QUEUED", "waiting its turn"),
        ("AWAITING_CHECKS", "checks are running"),
        ("MERGEABLE", "ready to merge"),
        ("LOCKED", "locked, a pull request before it is failing"),
        ("UNMERGEABLE", "cannot be merged"),
        ("SOMETHING_NEW", "in the queue"),
    ],
)
def test_a_pull_request_in_the_queue_says_its_place_and_what_the_entry_is_doing(state: str, word: str) -> None:
    view = queue_of(queue_answer({"state": state, "position": 2}, (ADDED, "2026-10-20T10:00:00Z", "")))
    assert view == manual_run.QueueView("queued", f"position 2, {word}")
    no_place = queue_of(queue_answer({"state": "QUEUED", "position": None}))
    assert no_place == manual_run.QueueView("queued", "waiting its turn")


@pytest.mark.parametrize(
    ("reason", "detail", "person"),
    [
        ("failed_checks", "checks failed", False),
        ("checks_timed_out", "checks timed out", False),
        ("merge_conflict", "merge conflict: it no longer merges cleanly into its base branch, update it", False),
        ("manual", "taken out by a person", True),
        ("some_new_reason", "some new reason", False),
    ],
)
def test_a_pull_request_the_queue_let_go_says_why(reason: str, detail: str, person: bool) -> None:
    view = queue_of(queue_answer(None, (ADDED, "2026-10-20T10:00:00Z", ""), (REMOVED, "2026-10-20T11:00:00Z", reason)))
    assert view == manual_run.QueueView("removed", detail, person)


def test_a_pull_request_that_was_removed_and_queued_again_is_in_the_queue_and_one_removed_before_is_forgotten() -> None:
    again = queue_answer(
        {"state": "QUEUED", "position": 1},
        (REMOVED, "2026-10-20T10:00:00Z", "failed_checks"),
        (ADDED, "2026-10-20T11:00:00Z", ""),
    )
    assert queue_of(again) == manual_run.QueueView("queued", "position 1, waiting its turn")
    later = queue_answer(None, (REMOVED, "2026-10-20T10:00:00Z", "failed_checks"), (ADDED, "2026-10-20T11:00:00Z", ""))
    assert queue_of(later) == manual_run.QueueView("none"), "added last, and no entry now: nothing to say"


@pytest.mark.parametrize(
    "answer",
    [
        queue_answer(None),
        queue_answer(None, (ADDED, "2026-10-20T10:00:00Z", "")),
        queue_answer(None, (ADDED, "2026-10-20T10:00:00Z", ""), (REMOVED, "2026-10-20T11:00:00Z", "merged")),
    ],
)
def test_a_pull_request_never_queued_or_merged_through_the_queue_is_not_queued(answer: dict[str, Any]) -> None:
    assert queue_of(answer) == manual_run.QueueView("none")


def test_the_events_are_read_by_time_not_by_the_order_they_come_in() -> None:
    answer = queue_answer(None, (REMOVED, "2026-10-20T11:00:00Z", "manual"), (ADDED, "2026-10-20T10:00:00Z", ""))
    assert queue_of(answer) == manual_run.QueueView("removed", "taken out by a person", True)


def test_a_queue_that_the_token_may_not_read_has_no_view() -> None:
    assert queue_of(None) is None


def test_graphql_errors_and_a_missing_pull_request_give_no_view() -> None:
    class Odd:
        def __init__(self, response: Any) -> None:
            self.response = response

        def request(self, *_: Any, **__: Any) -> Any:
            if isinstance(self.response, Exception):
                raise self.response
            return self.response

    assert manual_run.queue_view(Odd(Response(200, {"errors": [{"message": "no"}]}, {})), REPO, 7) is None  # type: ignore[arg-type]
    assert (
        manual_run.queue_view(Odd(Response(200, {"data": {"repository": {"pullRequest": None}}}, {})), REPO, 7) is None
    )  # type: ignore[arg-type]
    assert manual_run.queue_view(Odd(Response(200, {"data": {"repository": None}}, {})), REPO, 7) is None  # type: ignore[arg-type]
    assert manual_run.queue_view(Odd(Response(500, {}, {})), REPO, 7) is None  # type: ignore[arg-type]
    good = {"data": {"repository": {"pullRequest": queue_answer({"state": "QUEUED", "position": 1})}}}
    assert manual_run.queue_view(Odd(Response(200, good, {})), REPO, 7) is not None  # type: ignore[arg-type]
    assert manual_run.queue_view(Odd(Response(502, good, {})), REPO, 7) is None  # type: ignore[arg-type]
    assert manual_run.queue_view(Odd(Response(200, {**good, "errors": [{"message": "partial"}]}, {})), REPO, 7) is None  # type: ignore[arg-type]
    assert manual_run.queue_view(Odd(GitHubError(502, "bad gateway")), REPO, 7) is None  # type: ignore[arg-type]


def test_the_question_names_the_repository_and_the_pull_request() -> None:
    fake = Fake([])
    fake.queue = queue_answer(None)
    manual_run.queue_view(fake, "o/r", 7)  # type: ignore[arg-type]
    method, path, body = next(p for p in fake.posted if p[1] == "/graphql")
    assert (method, body["variables"]) == ("POST", {"owner": "o", "name": "r", "number": 7})
    assert "mergeQueueEntry" in body["query"] and "REMOVED_FROM_MERGE_QUEUE_EVENT" in body["query"]


def rows_of(**changes: Any) -> str:
    return block_of(manual_run.render_comment(HEAD, views(), "", full_status(**changes)))


def test_each_state_of_the_queue_has_its_row_after_auto_merge() -> None:
    queued = rows_of(queue=manual_run.QueueView("queued", "position 3, checks are running"))
    assert f"{lead('pending')}**Merge queue:** in the queue (position 3, checks are running)" in queued
    assert queued.index("Auto-merge") < queued.index("Merge queue")
    failed = rows_of(queue=manual_run.QueueView("removed", "checks failed"))
    assert f"{lead('error')}**Merge queue:** removed from the queue: checks failed" in failed
    person = rows_of(queue=manual_run.QueueView("removed", "taken out by a person", True))
    assert (
        f"{lead('neutral')}**Merge queue:** taken out by a person" in person and "removed from the queue" not in person
    )
    assert f"{lead('neutral')}**Merge queue:** not queued" in rows_of(queue=manual_run.QueueView("none"))
    assert "Merge queue" not in rows_of(queue=None), "a queue that could not be read has no row"


def test_a_refresh_shows_the_queue_and_follows_it() -> None:
    fake = Fake([actions_check("CI")])
    fake.queue = queue_answer({"state": "AWAITING_CHECKS", "position": 1}, (ADDED, "2026-10-20T10:00:00Z", ""))
    manual_run.refresh(fake, POLICY, REPO, 7)  # type: ignore[arg-type]
    assert "**Merge queue:** in the queue (position 1, checks are running)" in fake.comments[0]["body"]
    fake.queue = queue_answer(
        None, (ADDED, "2026-10-20T10:00:00Z", ""), (REMOVED, "2026-10-20T11:00:00Z", "failed_checks")
    )
    assert manual_run.refresh(fake, POLICY, REPO, 7) == "updated"  # type: ignore[arg-type]
    assert "**Merge queue:** removed from the queue: checks failed" in fake.comments[0]["body"]


def test_the_status_block_on_its_own_follows_the_queue_too() -> None:
    fake = Fake([actions_check("CI")])
    commented(fake)
    assert "Merge queue" not in fake.comments[0]["body"], "no row when the queue could not be read"
    fake.queue = queue_answer(None, (ADDED, "2026-10-20T10:00:00Z", ""), (REMOVED, "2026-10-20T11:00:00Z", "manual"))
    assert manual_run.refresh_status(fake, REPO, 7) == "updated"  # type: ignore[arg-type]
    assert "**Merge queue:** taken out by a person" in fake.comments[0]["body"]


# the pull request is over --------------------------------------------------------------------------------------------


def over(state: str = "closed", **changes: Any) -> dict[str, Any]:
    return {"state": state, "base": {"ref": "main"}, **changes}


def test_a_merged_pull_request_says_so_and_drops_what_is_over() -> None:
    status = manual_run.pr_status(
        {
            "head": {"sha": HEAD, "repo": {"full_name": REPO}},
            **over(merged=True),
            "draft": True,
            "mergeable_state": "dirty",
        },
        [rv("alice", "APPROVED")],
        [actions_check("CI")],
        repo=REPO,
    )
    assert (status.closed, status.base) == ("merged", "main")
    block = block_of(
        manual_run.render_comment(
            HEAD, views(), "", replace(status, auto_merge="squash", queue=manual_run.QueueView("queued", "x"))
        )
    )
    rows = [r for r in block.splitlines() if r.startswith("> <img ")]
    assert rows[0] == f"> {lead('merged')}**Merged** into `main`"
    assert any("**Approval:** approved by `alice`" in r for r in rows) and any("**CI:**" in r for r in rows)
    assert not [r for r in rows if any(w in r for w in ("Auto-merge", "Merge queue", "Draft", "Merge conflict"))]


def test_a_pull_request_closed_without_merging_says_so() -> None:
    status = manual_run.pr_status({"head": {"sha": HEAD}, **over()}, [], [], repo=REPO)
    assert status.closed == "closed"
    block = block_of(manual_run.render_comment(HEAD, views(), "", status))
    assert (
        f"> {lead('closed')}**Closed** without merging" in block and "Merged" not in block and "Auto-merge" not in block
    )


@pytest.mark.parametrize("pr", [over(merged_at="2026-10-21T10:00:00Z"), over(merged=True)])
def test_a_pull_request_with_a_merge_time_or_flag_is_merged(pr: dict[str, Any]) -> None:
    assert manual_run.pr_status({"head": {"sha": HEAD}, **pr}, [], [], repo=REPO).closed == "merged"


def test_a_pull_request_with_no_state_is_taken_for_open() -> None:
    assert manual_run.pr_status({"head": {"sha": HEAD}}, [], [], repo=REPO).closed == ""


def test_a_merged_pull_request_with_no_base_still_says_merged() -> None:
    block = block_of(manual_run.render_comment(HEAD, views(), "", manual_run.PrStatus("waiting", closed="merged")))
    assert f"> {lead('merged')}**Merged**" in block and "into" not in block.split("Merged")[1].splitlines()[0]


def test_the_comment_of_a_merged_pull_request_is_rewritten_and_the_queue_is_not_asked_about() -> None:
    fake = Fake([actions_check("CI")])
    fake.queue = queue_answer({"state": "AWAITING_CHECKS", "position": 1}, (ADDED, "2026-10-20T10:00:00Z", ""))
    fake.pr = {**fake.pr, "auto_merge": None}
    commented(fake)
    assert "in the queue" in fake.comments[0]["body"]
    asked = len([p for p in fake.posted if p[1] == "/graphql"])
    fake.pr = {**fake.pr, **over(merged=True)}
    assert manual_run.refresh_status(fake, REPO, 7) == "updated"  # type: ignore[arg-type]
    body = fake.comments[0]["body"]
    assert f"{lead('merged')}**Merged** into `main`" in body and "Merge queue" not in body and "Auto-merge" not in body
    assert len([p for p in fake.posted if p[1] == "/graphql"]) == asked, (
        "no question about the queue of a closed pull request"
    )
    assert manual_run.refresh_status(fake, REPO, 7) == "unchanged"  # type: ignore[arg-type]


def test_the_full_refresh_of_a_closed_pull_request_only_updates_the_block_and_creates_nothing() -> None:
    fake = Fake([actions_check("CI")])
    commented(fake)
    suites_part = fake.comments[0]["body"].split("<details>")[1]
    fake.pr = {**fake.pr, **over(merged=True)}
    assert manual_run.refresh(fake, POLICY, REPO, 7) == "updated"  # type: ignore[arg-type]
    assert (
        f"{lead('merged')}**Merged**" in fake.comments[0]["body"]
        and fake.comments[0]["body"].split("<details>")[1] == suites_part
    )
    none = Fake([actions_check("CI")])
    none.pr = {**none.pr, **over()}
    assert manual_run.refresh(none, POLICY, REPO, 7).startswith("skipped") and none.comments == []  # type: ignore[arg-type]


class OrgSpy:
    """A client of the organization that says every account is a member, and remembers what it was asked."""

    def __init__(self) -> None:
        self.asked: list[str] = []

    def request(self, method: str, path: str, **_: object) -> Response:
        self.asked.append(path)
        return Response(204, None)


def test_the_refresh_of_a_closed_pull_request_asks_the_organization_client_for_the_membership() -> None:
    fake = Fake([actions_check("CI")])
    commented(fake)
    head = {"sha": HEAD, "repo": {"full_name": "alice/r", "owner": {"login": "alice"}}}
    private = {"head": head, "user": {"login": "alice", "type": "User"}, "author_association": "CONTRIBUTOR"}
    fake.pr = {**fake.pr, **over(merged=True), **private}
    org = OrgSpy()
    assert manual_run.refresh(fake, POLICY, REPO, 7, org_client=org) == "updated"  # type: ignore[arg-type]
    assert org.asked and set(org.asked) == {"/orgs/o/members/alice"}


def test_a_pull_request_in_the_queue_has_auto_merge_on_even_though_github_clears_it_while_queued() -> None:
    queued = manual_run.QueueView("queued", "position 1, waiting its turn")
    rows = block_of(manual_run.render_comment(HEAD, views(), "", full_status(auto_merge="", queue=queued)))
    assert f"{lead('passed')}**Auto-merge:** on (the pull request is in the merge queue)" in rows
    assert "Auto-merge:** off" not in rows
    for queue in (None, manual_run.QueueView("none"), manual_run.QueueView("removed", "checks failed")):
        off = block_of(manual_run.render_comment(HEAD, views(), "", full_status(auto_merge="", queue=queue)))
        assert f"{lead('neutral')}**Auto-merge:** off" in off, queue
    on = block_of(manual_run.render_comment(HEAD, views(), "", full_status(auto_merge="squash", queue=queued)))
    assert "**Auto-merge:** on (squash)" in on, "the method is shown when GitHub still has the request"


def test_a_pull_request_that_ended_before_the_comment_caught_up_with_its_last_commit_still_gets_the_final_block() -> (
    None
):
    fake = Fake([actions_check("CI")])
    commented(fake)  # written for HEAD
    newer = "c" * 40
    fake.pr = {**fake.pr, "head": {"sha": newer}}
    assert manual_run.refresh_status(fake, REPO, 7).startswith("skipped"), "open: the new commit brings a full refresh"
    fake.pr = {**fake.pr, **over(merged=True)}
    assert manual_run.refresh_status(fake, REPO, 7) == "updated"  # type: ignore[arg-type]
    assert f"{lead('merged')}**Merged** into `main`" in fake.comments[0]["body"]
    assert manual_run.head_of(fake.comments[0]["body"]) == HEAD, "only the block is rewritten"


def test_a_closed_pull_request_whose_comment_has_no_status_block_is_still_left_alone() -> None:
    fake = Fake([actions_check("CI")])
    commented(fake)
    fake.comments[0]["body"] = manual_run.STATUS_BLOCK.sub("", fake.comments[0]["body"])
    fake.pr = {**fake.pr, **over(merged=True), "head": {"sha": "c" * 40}}
    before = fake.comments[0]["body"]
    assert "no status block" in manual_run.refresh_status(fake, REPO, 7)  # type: ignore[arg-type]
    assert fake.comments[0]["body"] == before


CODERABBIT = "coderabbitai[bot]"


def rabbit(state: str, at: str = "2026-10-10T10:00:00Z") -> Review:
    return rv(CODERABBIT, state, at=at, permission="", kind="Bot")


@pytest.mark.parametrize(
    ("reviews", "blocked"),
    [
        ([rabbit("CHANGES_REQUESTED")], (CODERABBIT,)),
        ([rabbit("CHANGES_REQUESTED"), rabbit("APPROVED", LATER)], ()),
        ([rabbit("CHANGES_REQUESTED"), rabbit("DISMISSED", LATER)], ()),
        ([rabbit("CHANGES_REQUESTED"), rabbit("COMMENTED", LATER)], (CODERABBIT,)),
        ([rv("a", "CHANGES_REQUESTED")], ()),  # a person's request is the approval row's, not this one
        ([], ()),
    ],
)
def test_a_trusted_bot_that_still_asks_for_changes_is_named_as_the_block_of_the_review(
    reviews: list[Review], blocked: tuple[str, ...]
) -> None:
    pr = {"head": {"sha": HEAD, "repo": {"full_name": REPO}}, "user": {"login": "author"}}
    assert manual_run.pr_status(pr, reviews, [], repo=REPO).blocked_by == blocked


def test_the_block_of_a_bot_has_its_own_row_after_the_approval_and_explains_the_queue_row() -> None:
    rows = rows_of(blocked_by=(CODERABBIT,), queue=manual_run.QueueView("none"))
    lines = [line.removeprefix("> ") for line in rows.splitlines()]
    review = (
        f"{lead('error')}**Review:** `{CODERABBIT}` requested changes; "
        "GitHub will not merge until it approves or the review is dismissed"
    )
    assert review in lines
    assert lines.index(review) == next(i for i, line in enumerate(lines) if "**Approval:**" in line) + 1
    assert f"{lead('neutral')}**Merge queue:** not queued (blocked by the review above)" in lines
    assert "**Review:**" not in rows_of(queue=manual_run.QueueView("none"))
    assert "blocked by" not in rows_of(queue=manual_run.QueueView("none"))
    queued = rows_of(blocked_by=(CODERABBIT,), queue=manual_run.QueueView("queued", "position 1, waiting its turn"))
    assert "blocked by" not in queued
    assert "**Review:**" not in rows_of(blocked_by=(CODERABBIT,), closed="merged", base="main")


def test_every_icon_of_the_comment_is_an_image_that_exists_and_no_emoji_is_left_in_the_rows() -> None:
    from pathlib import Path

    folder = Path(__file__).resolve().parents[2] / "docs" / "icons"
    assert {p.stem for p in folder.glob("*.svg")} == set(manual_run.ICON_ALT)
    for name, alt in manual_run.ICON_ALT.items():
        svg = (folder / f"{name}.svg").read_text(encoding="utf-8")
        assert svg.startswith("<svg ") and f'aria-label="{alt}"' in svg and "<script" not in svg
        src = f"{manual_run.ICON_BASE}/{name}.svg"
        assert manual_run.icon(name) == (
            f'<img src="{src}" width="16" height="16" align="absmiddle" alt="{alt}" title="{alt}">'
        )
        assert manual_run.lead(name) == (
            f'<img src="{src}" width="16" height="28" align="absmiddle" alt="{alt}" title="{alt}">&nbsp;&nbsp;&nbsp;'
        )
    body = manual_run.render_comment(
        HEAD, views(), "", full_status(blocked_by=(CODERABBIT,), queue=manual_run.QueueView("none"))
    )
    assert not any(e in body for e in "✅❌⏳➖🔄❔🟣⚫🚫"), "the status and the suite lines use the images, not emoji"


def test_a_running_job_gets_the_spinning_icon_and_a_queued_one_the_clock() -> None:
    def run(name: str, status: str) -> dict[str, object]:
        return {"name": name, "status": status, "conclusion": None, "started_at": "2026-10-10T10:00:00Z",
                "app": {"slug": "github-actions"}}  # fmt: skip

    running = manual_run.check_view([run("CI", "in_progress")], "CI", "github-actions")
    queued = manual_run.check_view([run("CI", "queued")], "CI", "github-actions")
    assert running is not None and running.state == "active" and running.running
    assert queued is not None and queued.state == "active" and not queued.running
    assert manual_run.state_text("active", True) == f"{RUNNING} running"
    assert manual_run.state_text("active", False) == f"{PENDING} waiting"
    assert manual_run.state_text("passed", True) == f"{PASSED} passed", "only an active state can spin"


def test_the_spinning_icon_file_is_there_and_turns() -> None:
    svg = (ROOT / "docs" / "icons" / "running.svg").read_text(encoding="utf-8")
    assert "animateTransform" in svg and 'repeatCount="indefinite"' in svg and "<script" not in svg


def test_a_suite_line_spins_in_the_box_and_the_history_only_once_its_run_started() -> None:
    def raw(name: str, status: str, at: str) -> dict[str, object]:
        return {"name": name, "status": status, "conclusion": None, "started_at": at, "app": {"slug": "osac-ci"},
                "output": {"title": "x"}, "details_url": "https://github.com/o/r/actions/runs/5/job/1"}  # fmt: skip

    for status, spins in (("in_progress", True), ("queued", False)):
        runs = [raw("E2E / VMaaS Full Install", status, "2026-10-10T10:00:00Z")]
        (vm, _caas, _netris) = manual_run.views_for(SUITES, runs)
        assert vm.state == "active" and vm.running is spins
        assert manual_run.history_for(SUITES, runs)[0].running is spins
        box = manual_run.render_comment(HEAD, manual_run.views_for(SUITES, runs), "", None)
        assert (manual_run.icon("running") in box) is spins


class Quiet:
    """The workflow's own token: it edits comments quietly. ``status`` is what GitHub answers to an edit."""

    def __init__(self, status: int = 200, fake: Fake | None = None) -> None:
        self.status = status
        self.fake = fake
        self.calls: list[tuple[str, str, Any]] = []

    def request(self, method: str, path: str, body: Mapping[str, Any] | None = None, **_: Any) -> Response:
        self.calls.append((method, path, body))
        if self.status == 200 and self.fake is not None:
            wanted = int(path.rsplit("/", 1)[1])
            next(c for c in self.fake.comments if c["id"] == wanted)["body"] = body["body"]  # type: ignore[index]
        return Response(self.status, {}, {})


def patches(fake: Fake) -> list[tuple[str, str, Any]]:
    return [p for p in fake.posted if p[0] == "PATCH"]


def test_an_edit_is_made_with_the_quiet_token_and_not_with_the_app() -> None:
    fake = Fake([])
    manual_run.refresh(fake, POLICY, REPO, 7)  # type: ignore[arg-type]
    fake.runs.append(passed("E2E / VMaaS Full Install"))
    quiet = Quiet(fake=fake)
    assert manual_run.refresh(fake, POLICY, REPO, 7, edit_client=quiet) == "updated"  # type: ignore[arg-type]
    assert len(quiet.calls) == 1 and quiet.calls[0][0] == "PATCH"
    assert patches(fake) == [], "the app made no edit: that is what wakes the workflow"
    assert f"VMaaS Full Install** · {PASSED} passed" in fake.comments[0]["body"]


def test_the_comment_is_created_by_the_app_whatever_the_quiet_token() -> None:
    fake = Fake([])
    quiet = Quiet(fake=fake)
    assert manual_run.refresh(fake, POLICY, REPO, 7, edit_client=quiet) == "created"  # type: ignore[arg-type]
    assert quiet.calls == [], "a comment made with the workflow's token would have another author"
    assert [p for p in fake.posted if p[0] == "POST" and p[1].endswith("/comments")]


@pytest.mark.parametrize("refused", [401, 403, 404])
def test_a_quiet_token_that_is_refused_falls_back_to_the_app(refused: int) -> None:
    fake = Fake([])
    manual_run.refresh(fake, POLICY, REPO, 7)  # type: ignore[arg-type]
    fake.runs.append(passed("E2E / VMaaS Full Install"))
    quiet = Quiet(refused)
    assert manual_run.refresh(fake, POLICY, REPO, 7, edit_client=quiet) == "updated"  # type: ignore[arg-type]
    assert len(quiet.calls) == 1 and len(patches(fake)) == 1, "tried quietly, then edited as before"


def test_any_other_failure_of_the_quiet_edit_is_an_error_and_is_not_retried_with_the_app() -> None:
    fake = Fake([])
    manual_run.refresh(fake, POLICY, REPO, 7)  # type: ignore[arg-type]
    fake.runs.append(passed("E2E / VMaaS Full Install"))
    with pytest.raises(GitHubError):
        manual_run.refresh(fake, POLICY, REPO, 7, edit_client=Quiet(502))  # type: ignore[arg-type]
    assert patches(fake) == []


def test_without_a_quiet_token_the_app_edits_as_it_always_did() -> None:
    fake = Fake([])
    manual_run.refresh(fake, POLICY, REPO, 7)  # type: ignore[arg-type]
    fake.runs.append(passed("E2E / VMaaS Full Install"))
    manual_run.refresh(fake, POLICY, REPO, 7)  # type: ignore[arg-type]
    assert len(patches(fake)) == 1


def test_the_status_block_is_refreshed_quietly_too() -> None:
    fake = Fake([])
    manual_run.refresh(fake, POLICY, REPO, 7)  # type: ignore[arg-type]
    fake.pr = {**fake.pr, "draft": True, "mergeable": True}
    quiet = Quiet(fake=fake)
    result = manual_run.refresh_status(fake, REPO, 7, edit_client=quiet)  # type: ignore[arg-type]
    assert result in ("updated", "unchanged")
    if result == "updated":
        assert len(quiet.calls) == 1 and patches(fake) == []


def test_the_cli_builds_the_quiet_client_only_from_its_variable(monkeypatch: pytest.MonkeyPatch) -> None:
    from osac_ci import cli

    monkeypatch.delenv(cli.EDIT_TOKEN_ENV, raising=False)
    assert cli.build_edit_client() is None
    monkeypatch.setenv(cli.EDIT_TOKEN_ENV, "t")
    assert cli.build_edit_client() is not None


def failed_view(suite: str = "vmaas", **more: Any) -> manual_run.SuiteView:
    return manual_run.SuiteView(suite, f"E2E / {suite}", "failed", "https://x/run/1", **more)


def test_a_failed_suite_says_in_the_status_row_how_to_run_it_again_whatever_the_check_says() -> None:
    views = (failed_view("vmaas"), failed_view("caas"), manual_run.SuiteView("bmaas", "E2E / bmaas", "passed"))
    for e2e in (manual_run.CheckView("active", running=True, title="Running: vmaas, caas, bmaas"),
                manual_run.CheckView("failed", title="Failed: vmaas, caas")):  # fmt: skip
        block = block_of(manual_run.render_comment(HEAD, views, "", full_status(e2e=e2e)))
        assert "`vmaas`, `caas` failed: comment `/test vmaas caas` to run again" in block


def test_no_hint_without_a_failed_suite_or_for_a_version_the_line_does_not_show_now() -> None:
    passed_view = manual_run.SuiteView("vmaas", "E2E / vmaas", "passed")
    assert "to run again" not in block_of(manual_run.render_comment(HEAD, (passed_view,), "", full_status()))
    old = failed_view("caas-full", variant=True, current=False)
    assert "to run again" not in block_of(manual_run.render_comment(HEAD, (old,), "", full_status()))
    own = failed_view("caas-full", variant=True)
    assert "comment `/test caas-full` to run again" in block_of(
        manual_run.render_comment(HEAD, (own,), "", full_status())
    )


def test_the_box_of_a_failed_suite_says_to_tick_it_to_run_it_again() -> None:
    body = manual_run.render_comment(HEAD, (failed_view("vmaas"),), "", None)
    assert "failed ([run](https://x/run/1)) · tick the box to run it again" in body
    ok = manual_run.SuiteView("vmaas", "E2E / vmaas", "passed", "https://x/run/1")
    assert "tick the box" not in manual_run.render_comment(HEAD, (ok,), "", None)


def test_a_pull_request_that_is_over_gets_no_hint() -> None:
    done = full_status(closed="merged", e2e=manual_run.CheckView("failed", title="Failed: vmaas"))
    assert "to run again" not in block_of(manual_run.render_comment(HEAD, (failed_view("vmaas"),), "", done))


# why the queue let a pull request go -------------------------------------------------------------------------------

ENTRY = "e" * 40


def removed_answer(reason: str, actor: str = "github-merge-queue", sha: str | None = ENTRY) -> dict[str, Any]:
    node: dict[str, Any] = {
        "__typename": REMOVED, "createdAt": "2026-10-20T11:00:00Z", "reason": reason, "actor": {"login": actor},
        "beforeCommit": {"oid": sha} if sha else None,
    }  # fmt: skip
    return {"mergeQueueEntry": None, "timelineItems": {"nodes": [node]}}


def entry_run(
    name: str, conclusion: str | None, app: str = "github-actions", title: str = "", run: int = 1
) -> dict[str, Any]:
    return {"id": run, "name": name, "status": "completed", "conclusion": conclusion, "app": {"slug": app},
            "output": {"title": title}, "details_url": f"https://github.com/o/r/actions/runs/{run}"}  # fmt: skip


def removed_view(reason: str, runs: list[dict[str, Any]] | None = None, **given: Any) -> manual_run.QueueView | None:
    fake = Fake(runs or [])
    fake.queue = removed_answer(reason, **given)
    return manual_run.queue_view(fake, REPO, 7)  # type: ignore[arg-type]


def test_a_pull_request_removed_for_failed_checks_names_the_job_the_gate_of_the_entry_says_failed() -> None:
    runs = [
        entry_run("E2E", "failure", "osac-ci", "Failed: unit", 5),
        entry_run("unit / unit", "failure", run=6),
    ]
    view = removed_view("failed_checks", runs)
    assert view == manual_run.QueueView(
        "removed", "checks failed: unit", False, "https://github.com/o/r/actions/runs/5"
    )


def test_the_gate_of_a_stopped_entry_says_what_stopped_it() -> None:
    runs = [entry_run("E2E", "cancelled", "osac-ci", "Cancelled: stopped, CI / unit-tests failed", 5)]
    view = removed_view("failed_checks", runs)
    assert view is not None and view.detail == "checks failed: stopped, CI / unit-tests failed"


def test_without_a_gate_the_failed_checks_of_the_entry_are_named_and_a_long_list_is_cut() -> None:
    runs = [entry_run(f"job{i}", "failure", run=i + 1) for i in range(7)] + [entry_run("fine", "success", run=20)]
    view = removed_view("failed_checks", runs)
    assert view is not None and view.detail == "checks failed: job0, job1, job2, job3, job4 and 2 more"
    other = removed_view("failed_checks", [entry_run("E2E", "failure", "github-actions", "Failed: nope")])
    assert other is not None and other.detail == "checks failed: E2E", "only the app's own gate speaks for the entry"


def test_a_pull_request_removed_for_failed_checks_with_nothing_to_read_says_only_that() -> None:
    assert removed_view("failed_checks", []) == manual_run.QueueView("removed", "checks failed")
    assert removed_view("failed_checks", [], sha=None) == manual_run.QueueView("removed", "checks failed")


def test_a_pull_request_removed_for_a_conflict_says_to_update_the_branch() -> None:
    view = removed_view("merge_conflict")
    assert (
        view is not None
        and view.detail.startswith("merge conflict: it no longer merges cleanly")
        and not view.by_person
    )


def test_a_pull_request_taken_out_by_a_person_names_them_and_one_taken_out_by_the_queue_does_not() -> None:
    assert removed_view("manual", actor="carol") == manual_run.QueueView("removed", "taken out by carol", True)
    assert removed_view("manual", actor="github-merge-queue[bot]") == manual_run.QueueView(
        "removed", "taken out by a person", True
    )


def test_the_row_links_what_failed_when_it_knows_where_to_read_it() -> None:
    view = manual_run.QueueView("removed", "checks failed: unit", False, "https://github.com/o/r/actions/runs/5")
    assert manual_run._queue_row(view).endswith(
        "removed from the queue: [checks failed: unit](https://github.com/o/r/actions/runs/5)"
    )
    plain = manual_run.QueueView("removed", "checks failed")
    assert manual_run._queue_row(plain).endswith("removed from the queue: checks failed")


def test_the_graphql_query_asks_for_the_commit_and_the_actor_of_a_removal() -> None:
    assert "beforeCommit { oid }" in manual_run.QUEUE_QUERY and "actor { login }" in manual_run.QUEUE_QUERY


def test_a_commit_id_that_is_not_one_is_never_used_in_a_request() -> None:
    fake = Fake([entry_run("unit", "failure")])
    fake.queue = removed_answer("failed_checks", sha="../../etc/x")
    view = manual_run.queue_view(fake, REPO, 7)  # type: ignore[arg-type]
    assert view == manual_run.QueueView("removed", "checks failed")
    assert not [p for p in fake.posted if "/commits/" in p[1]], "nothing was asked of GitHub about it"


def test_the_e2e_check_of_the_queue_names_what_failed_and_a_passed_one_leaves_it_to_the_failed_checks() -> None:
    runs = [entry_run("E2E", "failure", "osac-ci", "Failed: vmaas", 5), entry_run("vmaas / e2e", "failure", run=6)]
    view = removed_view("failed_checks", runs)
    assert view == manual_run.QueueView(
        "removed", "checks failed: vmaas", False, "https://github.com/o/r/actions/runs/5"
    )
    stopped = [entry_run("E2E", "cancelled", "osac-ci", "Cancelled: stopped, CI failed", 5)]
    assert removed_view("failed_checks", stopped).detail == "checks failed: stopped, CI failed"  # type: ignore[union-attr]
    passed_e2e = [
        entry_run("E2E", "success", "osac-ci", "Passed: vmaas", 5),
        entry_run("CI / unit-tests", "failure", run=7),
    ]
    assert removed_view("failed_checks", passed_e2e).detail == "checks failed: CI / unit-tests"  # type: ignore[union-attr]


def test_a_check_name_cannot_inject_markdown_into_the_queue_row() -> None:
    hostile = "x](https://evil.example/p) [y"
    row = manual_run._queue_row(manual_run.QueueView("removed", f"checks failed: {hostile}", False))
    assert row.endswith(r"checks failed: x\]\(https://evil\.example/p\) \[y".replace("\\.", "."))
    assert "](https://evil" not in row.replace("\\]", "").replace("\\(", ""), "no link of the hostile text is made"
    linked = manual_run._queue_row(
        manual_run.QueueView("removed", hostile, False, "https://github.com/o/r/actions/runs/5")
    )
    assert linked.count("](") == 1 and linked.endswith("](https://github.com/o/r/actions/runs/5)")


def test_a_newline_or_a_control_character_in_a_name_cannot_break_the_row_and_a_long_one_is_cut() -> None:
    row = manual_run._queue_row(manual_run.QueueView("removed", "a\nb\r\n| c\x00d", False))
    assert "\n" not in row.split("removed from the queue: ", 1)[1] and "\x00" not in row
    long = manual_run._queue_row(manual_run.QueueView("removed", "n" * 500, False))
    assert long.endswith("…") and len(long.split("removed from the queue: ", 1)[1]) <= manual_run.MD_TEXT_MAX


def test_only_a_page_of_github_with_safe_characters_is_linked() -> None:
    hostile = (
        "https://evil.example/x",
        "http://github.com/o",
        "javascript:alert(1)",
        "https://github.com.evil.example/",
        "https://github.com/o/r/runs/5)(x",
        "https://github.com/a b",
        'https://github.com/a"b',
        "https://github.com/a<b>",
    )
    for bad in hostile:
        plain = manual_run._queue_row(manual_run.QueueView("removed", "checks failed: unit", False, bad))
        assert "](" not in plain and plain.endswith("checks failed: unit"), bad
    ok = "https://github.com/o/r/actions/runs/5/job/9?pr=1#step:3:1"
    assert manual_run._md_url(ok) == ok


def test_the_other_queue_rows_are_escaped_too() -> None:
    assert manual_run._queue_row(manual_run.QueueView("queued", "position 1, [x](y)")).endswith(
        r"(position 1, \[x\]\(y\))"
    )
    assert manual_run._queue_row(manual_run.QueueView("removed", "taken out by a_b", True)).endswith(
        r"taken out by a\_b"
    )
