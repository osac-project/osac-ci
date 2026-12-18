"""``@ci-autopilot <command>`` in a pull request comment: what is a command, who is answered, what the answers say."""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from osac_ci.github.api import Response
from osac_ci.policy import Flakes
from osac_ci.service import commands as c
from osac_ci.service import server
from osac_ci.service.config import parse_config
from osac_ci.service.flakes import Seen
from osac_ci.service.reconcile import GATE, CiState, JobEnd, Plan
from osac_ci.service.writer import Check

SHA = "a" * 40
CI_RUN, E2E_RUN = 500, 600
BOT = "autopilot-poc[bot]"


# --- what is a command -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("body", "name", "args"),
    [
        ("@ci-autopilot status", "status", ""),
        ("@ci-autopilot why", "status", ""),
        ("@ci-autopilot WHY", "status", ""),
        ("  @ci-autopilot flake unit tests", "flake", "unit tests"),
        ("@ci-autopilot retest   lint  ", "retest", "lint"),
        ("@ci-autopilot", "help", ""),
        ("@ci-autopilot help me", "help", "me"),
        ("thanks!\n@ci-autopilot status\nmore", "status", ""),
        ("@ci-autopilot flake `x`\x07y", "flake", "`x` y"),
    ],
)
def test_a_line_that_starts_with_the_handle_is_a_command(body: str, name: str, args: str) -> None:
    found = c.parse(body)
    assert found is not None and found.name == name and found.args == args


@pytest.mark.parametrize(
    "body",
    [
        "",
        "please ask @ci-autopilot status",  # a mention in a sentence
        "> @ci-autopilot status",  # a quote
        "@ci-autopilotstatus",  # another name
        "@ci-autopilot-two status",
        "@autopilot status",  # a user that exists, and is not the app
        "/autopilot status",
        "ci-autopilot status",
        "x\n" * 40 + "@ci-autopilot status",  # past the lines that are read
    ],
)
def test_anything_else_is_not_a_command(body: str) -> None:
    assert c.parse(body) is None


def test_an_unknown_word_is_asked_about_not_run_and_the_arguments_are_bounded() -> None:
    assert c.parse("@ci-autopilot rm-rf /") == c.Command("unknown", "", "rm-rf")
    long = c.parse("@ci-autopilot retest " + "a" * 500)
    assert long is not None and len(long.args) == c.ARGS_MAX


def comment(login: str = "dev", association: str = "MEMBER", kind: str = "User") -> dict[str, Any]:
    return {"user": {"login": login, "type": kind}, "author_association": association}


@pytest.mark.parametrize("association", ["OWNER", "MEMBER"])
def test_an_organization_member_is_answered(association: str) -> None:
    assert c.refusal(comment(association=association), BOT) == ""


@pytest.mark.parametrize(
    "what",
    [
        comment(association="CONTRIBUTOR"),
        comment(association="NONE"),
        comment(association="COLLABORATOR"),
        comment(association="FIRST_TIME_CONTRIBUTOR"),
        comment(login="dependabot[bot]", kind="Bot"),
        comment(login=BOT),
        comment(kind="Bot"),
        {"author_association": "MEMBER"},
        {"user": {"login": ""}, "author_association": "MEMBER"},
        {},
    ],
)
def test_nobody_else_is_answered_not_even_with_a_refusal(what: dict[str, Any]) -> None:
    assert c.refusal(what, BOT) != ""


def test_a_pull_request_gets_a_few_answers_in_a_short_time() -> None:
    limiter = c.Limiter(count=3, window=100.0)
    assert [limiter.allow("o/r", 7, t) for t in (0, 1, 2, 3)] == [True, True, True, False]
    assert limiter.allow("o/r", 8, 3) and limiter.allow("o/other", 7, 3), "another pull request, another repository"
    assert limiter.allow("o/r", 7, 101), "the window slides"


def test_an_answer_names_the_comment_it_answers_and_cannot_be_taken_for_a_command() -> None:
    text = c.answer(42, "dev", c.HELP, c.Command("help", "", "help"))
    assert text.startswith("<!-- autopilot:answer:42 -->\n@dev ")
    assert all(c.parse(line) is None for line in [text, *text.splitlines()]), "no line starts with the handle"
    assert c.login_of({"user": {"login": "bad user"}}) == "", "a login that is not one is not named"
    assert c.login_of({"user": {"login": "dev"}}) == "dev" and c.login_of({}) == ""


# --- the service -----------------------------------------------------------------------------------------

CONFIG = """
webhook_secret_file: /run/secret
app: {id: "123", key_file: /run/key.pem, login: "autopilot-poc[bot]"}
debounce_seconds: 0
repos:
  o/r: {commands: true, dry_run: false}
  o/watched: {commands: true}
  o/off: {}
history: {path: %s}
"""


def job(ident: int, name: str, conclusion: str, run: int = CI_RUN, step: str = "", attempt: int = 1) -> JobEnd:
    return JobEnd(ident, name, run, attempt, conclusion, "2026-12-18T10:00:00Z", "2026-12-18T10:05:00Z", step)


def plan(
    ended: tuple[JobEnd, ...] = (), open_: bool = True, draft: bool = False, summary: str = "### CI Autopilot: Failed"
) -> Plan:
    gate = Check(GATE, "completed", "failure", "Failed", summary=summary)
    ci = CiState("failed", CI_RUN, 1, tuple(j.name for j in ended if j.run_id == CI_RUN), (), ended)
    return Plan(
        "o/r", 7, SHA, open_, draft, ci, "running", "", "failed", "CI failed", "start", (), (), (gate,), (), ended
    )


class Gh:
    """A scripted GitHub for one repository: the comments that exist, and a record of what was written."""

    def __init__(self, repo: str = "o/r") -> None:
        self.repo = repo
        self.comments: dict[int, dict[str, Any]] = {}
        self.posts: list[tuple[str, str]] = []
        self.reruns: list[int] = []
        self.rerun_status = 201

    def say(self, ident: int, body: str, **kw: Any) -> int:
        self.comments[ident] = {
            "id": ident, "body": body, "user": {"login": kw.get("login", "dev"), "type": "User"},
            "author_association": kw.get("association", "MEMBER"),
            "issue_url": f"https://api.github.com/repos/{self.repo}/issues/7",
        }  # fmt: skip
        return ident

    def request(self, method: str, path: str, *, params: Mapping[str, str] | None = None, body: Any = None) -> Response:
        base = f"/repos/{self.repo}"
        if method == "GET" and path.startswith(f"{base}/issues/comments/"):
            found = self.comments.get(int(path.rsplit("/", 1)[1]))
            return Response(200, found, {}) if found else Response(404, {}, {})
        if method == "POST" and path.startswith(base) and path.endswith("/comments"):
            self.posts.append((path, body["body"]))
            return Response(201, {"id": 900 + len(self.posts)}, {})
        if method == "POST" and path.startswith(base) and path.endswith("/rerun"):
            self.reruns.append(int(path.split("/")[-2]))
            return Response(self.rerun_status, {}, {})
        raise AssertionError(f"unexpected {method} {path}")


class Clients:
    def __init__(self, gh: Gh) -> None:
        self.gh = gh

    def client_for(self, repo: str) -> Any:
        assert repo == self.gh.repo
        return self.gh


class Policies:
    def __init__(self, flakes: Flakes | None = None) -> None:
        self.flakes = flakes

    def get(self, *_args: Any) -> Any:
        return self


def start(
    tmp_path: Path,
    gh: Gh,
    shown: Plan,
    *,
    flakes: Flakes | None = None,
    config: str = CONFIG,
    clock: list[float] | None = None,
) -> server.Service:
    said: list[dict[str, Any]] = []
    service = server.Service(
        parse_config(config.replace("%s", str(tmp_path))),
        b"s",
        Clients(gh),  # type: ignore[arg-type]
        policies=Policies(flakes),  # type: ignore[arg-type]
        reconcile_fn=lambda *_a, **_k: shown,
        say=lambda kind, **fields: said.append({"kind": kind, **fields}),
        clock=(lambda: clock[0]) if clock else time.time,
    )
    service.said = said  # type: ignore[attr-defined]
    return service


def event(comment_id: int, body: str = "@ci-autopilot help", repo: str = "o/r", **over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "action": "created",
        "repository": {"full_name": repo},
        "issue": {"number": 7, "pull_request": {"url": "x"}},
        "comment": {"id": comment_id, "body": body},
        "sender": {"login": "dev"},
    }
    return {**base, **over}


def ask(service: server.Service, gh: Gh, body: str, ident: int = 1, **kw: Any) -> None:
    gh.say(ident, body, **kw)
    key = service._command_key("issue_comment", event(ident, body, gh.repo))  # noqa: SLF001
    assert key == ("cmd", gh.repo, ident)
    service.handle(key)


def said(service: server.Service, kind: str) -> list[dict[str, Any]]:
    return [s for s in service.said if s["kind"] == kind]  # type: ignore[attr-defined]


def test_only_a_new_comment_on_a_pull_request_of_a_repository_that_asked_has_a_command(tmp_path: Path) -> None:
    key = start(tmp_path, Gh(), plan())._command_key  # noqa: SLF001
    assert key("issue_comment", event(5)) == ("cmd", "o/r", 5)
    assert key("issue_comment", event(5, repo="o/off")) is None, "the repository has not switched commands on"
    assert key("issue_comment", event(5, repo="x/y")) is None
    assert key("issue_comment", event(5, action="edited")) is None
    assert key("issue_comment", event(5, action="deleted")) is None
    assert key("issue_comment", event(5, issue={"number": 7})) is None, "a comment on an issue"
    assert key("issue_comment", event(5, comment={"id": 5, "body": "looks good"})) is None
    assert key("issue_comment", event(5, comment={"id": "5", "body": "@ci-autopilot help"})) is None
    assert key("issue_comment", event(5, sender={"login": BOT})) is None, "the service's own comment"
    assert key("pull_request", event(5)) is None


def test_the_webhook_only_queues_the_work_and_the_comment_is_read_again_from_github(tmp_path: Path) -> None:
    gh = Gh()
    service = start(tmp_path, gh, plan())
    body = json.dumps(event(9)).encode()
    signature = "sha256=" + hmac.new(b"s", body, hashlib.sha256).hexdigest()
    assert service.receive("issue_comment", "d1", body, signature) == 202
    assert service.dirty.take(0) == ("cmd", "o/r", 9) and gh.posts == [], "nothing is answered while receiving"
    gh.say(9, "@ci-autopilot help", association="CONTRIBUTOR")  # what GitHub says now, not what the delivery said
    service.handle(("cmd", "o/r", 9))
    assert gh.posts == [] and said(service, "command-ignored")[0]["reason"] == "not an organization member"


# --- the answers -----------------------------------------------------------------------------------------


def test_help_is_answered_to_the_person_with_the_marker_and_counted(tmp_path: Path) -> None:
    gh = Gh()
    service = start(tmp_path, gh, plan())
    ask(service, gh, "@ci-autopilot help", 11)
    [(path, text)] = gh.posts
    assert path == "/repos/o/r/issues/7/comments"
    assert text.startswith("<!-- autopilot:answer:11 -->\n@dev ") and "@ci-autopilot retest" in text
    assert service.commands[("help", "answered")] == 1
    assert 'autopilot_commands_total{command="help",result="answered"} 1' in service.metrics()


def test_an_unknown_word_is_answered_with_the_list(tmp_path: Path) -> None:
    gh = Gh()
    service = start(tmp_path, gh, plan())
    ask(service, gh, "@ci-autopilot merge")
    assert "I do not know `merge`" in gh.posts[0][1] and "@ci-autopilot status" in gh.posts[0][1]
    assert service.commands[("unknown", "answered")] == 1


def test_a_member_is_answered_and_a_stranger_a_bot_and_the_service_itself_are_not(tmp_path: Path) -> None:
    gh = Gh()
    service = start(tmp_path, gh, plan())
    ask(service, gh, "@ci-autopilot help", 1, association="CONTRIBUTOR")
    ask(service, gh, "@ci-autopilot help", 2, login="dependabot[bot]")
    ask(service, gh, "@ci-autopilot help", 3, login=BOT)
    assert gh.posts == []
    assert [s["reason"] for s in said(service, "command-ignored")] == [
        "not an organization member", "a bot", "a bot"
    ]  # fmt: skip
    assert service.commands[("help", "ignored")] == 3
    ask(service, gh, "@ci-autopilot help", 4)
    assert len(gh.posts) == 1


def test_a_comment_is_answered_once_also_after_a_restart(tmp_path: Path) -> None:
    gh = Gh()
    first = start(tmp_path, gh, plan())
    ask(first, gh, "@ci-autopilot help", 1)
    first.handle(("cmd", "o/r", 1))
    assert len(gh.posts) == 1, "the same comment again in this process"
    again = start(tmp_path, gh, plan())
    again.handle(("cmd", "o/r", 1))
    assert len(gh.posts) == 1, "the history remembers it: a restart does not answer it again"


def test_a_comment_that_was_edited_into_something_else_or_deleted_is_judged_as_it_is_now(tmp_path: Path) -> None:
    gh = Gh()
    service = start(tmp_path, gh, plan())
    gh.say(1, "never mind")
    service.handle(("cmd", "o/r", 1))
    service.handle(("cmd", "o/r", 2))  # deleted: GitHub says 404
    assert gh.posts == []


def test_too_many_commands_on_one_pull_request_are_ignored_after_a_few(tmp_path: Path) -> None:
    gh = Gh()
    clock = [1000.0]
    service = start(tmp_path, gh, plan(), clock=clock)
    for n in range(1, 9):
        clock[0] += 1
        ask(service, gh, "@ci-autopilot help", n)
    assert len(gh.posts) == c.ANSWERS_PER_PULL_REQUEST
    assert said(service, "command-ignored")[-1]["reason"] == "too many answers"
    clock[0] += c.ANSWER_WINDOW + 1
    ask(service, gh, "@ci-autopilot help", 20)
    assert len(gh.posts) == c.ANSWERS_PER_PULL_REQUEST + 1


def test_status_is_the_gate_of_the_pull_request_as_it_is_now(tmp_path: Path) -> None:
    gh = Gh()
    service = start(tmp_path, gh, plan(summary="### CI Autopilot: Failed\n\n| CI | Failed | unit |"))
    ask(service, gh, "@ci-autopilot why")
    assert "### CI Autopilot: Failed" in gh.posts[0][1] and "| CI | Failed | unit |" in gh.posts[0][1]
    other = Gh()
    closed = start(tmp_path / "c", other, plan(open_=False))
    ask(closed, other, "@ci-autopilot status", 2)
    assert "is closed" in other.posts[0][1]


FAILED = (
    job(1, "unit tests", "failure", step="Run"),
    job(2, "lint", "success"),
    job(3, "e2e suite", "failure", run=E2E_RUN),
)


def seeded(service: server.Service) -> None:
    """The job 'unit tests' failed in step 'Run' on three other pull requests and passed on three: a flake."""
    assert service.history is not None
    service.history.load("o/r")
    for pr in (1, 2, 3):
        service.history.index.add(Seen(time.time(), pr, f"{pr:040x}", "unit tests", 1, "failure", "Run"))
        service.history.index.add(Seen(time.time(), pr + 10, f"{pr + 10:040x}", "unit tests", 1, "success", ""))


def test_flake_judges_the_failed_jobs_from_the_history_of_the_same_job(tmp_path: Path) -> None:
    gh = Gh()
    service = start(tmp_path, gh, plan(FAILED), flakes=Flakes())
    seeded(service)
    ask(service, gh, "@ci-autopilot flake")
    text = gh.posts[0][1]
    assert "| unit tests | Likely a flake |" in text and "the same failure on 3 other pull requests" in text
    assert "lint" not in text, "a job that passed is not judged"
    ask(service, gh, "@ci-autopilot flake unit", 2)
    assert "unit tests" in gh.posts[1][1]


def test_flake_says_so_when_nothing_failed_or_the_repository_has_no_verdicts(tmp_path: Path) -> None:
    gh = Gh()
    service = start(tmp_path, gh, plan(FAILED), flakes=Flakes())
    ask(service, gh, "@ci-autopilot flake nothing-like-it")
    assert "No job matching `nothing-like-it` has failed" in gh.posts[0][1]
    other = Gh()
    quiet = start(tmp_path / "q", other, plan(FAILED), flakes=None)
    ask(quiet, other, "@ci-autopilot flake")
    assert "not switched on" in other.posts[0][1]


def test_retest_runs_the_failed_jobs_of_the_ci_run_only_and_says_how_many_re_runs_are_left(tmp_path: Path) -> None:
    gh = Gh()
    service = start(tmp_path, gh, plan(FAILED))
    ask(service, gh, "@ci-autopilot retest")
    assert gh.reruns == [1], "the failed job of the CI run; not the E2E suite, not the job that passed"
    assert "Running again: `unit tests`" in gh.posts[0][1] and "1 more re-run of this commit allowed" in gh.posts[0][1]


def test_retest_is_limited_for_each_commit(tmp_path: Path) -> None:
    gh = Gh()
    service = start(tmp_path, gh, plan(FAILED))
    for n in range(1, 4):
        ask(service, gh, "@ci-autopilot retest", n)
    assert gh.reruns == [1, 1], "twice, not a third time"
    assert "run again 2 times already" in gh.posts[2][1]


def test_retest_can_be_pointed_at_one_job_and_a_refusal_of_github_is_said(tmp_path: Path) -> None:
    many = (job(1, "unit tests", "failure"), job(2, "integration", "failure"))
    gh = Gh()
    service = start(tmp_path, gh, plan(many))
    ask(service, gh, "@ci-autopilot retest integ")
    assert gh.reruns == [2]
    refusing = Gh()
    refusing.rerun_status = 403
    other = start(tmp_path / "x", refusing, plan(many))
    ask(other, refusing, "@ci-autopilot retest")
    assert (
        "was not run again: GitHub answered 403" in refusing.posts[0][1] and "Running again" not in refusing.posts[0][1]
    )


def test_retest_runs_nothing_where_the_service_only_watches_for_a_draft_or_when_nothing_failed(tmp_path: Path) -> None:
    watching = Gh("o/watched")
    service = start(tmp_path, watching, plan(FAILED))
    ask(service, watching, "@ci-autopilot retest")
    assert watching.reruns == [] and "only watches this repository" in watching.posts[0][1]
    draft = Gh()
    drafted = start(tmp_path / "d", draft, plan(FAILED, draft=True))
    ask(drafted, draft, "@ci-autopilot retest")
    assert draft.reruns == [] and "draft" in draft.posts[0][1]
    fine = Gh()
    passing = start(tmp_path / "p", fine, plan((job(2, "lint", "success"),)))
    ask(passing, fine, "@ci-autopilot retest")
    assert fine.reruns == [] and "No job has failed" in fine.posts[0][1]


def test_the_text_of_the_arguments_cannot_break_the_answer(tmp_path: Path) -> None:
    gh = Gh()
    service = start(tmp_path, gh, plan(FAILED), flakes=Flakes())
    ask(service, gh, "@ci-autopilot flake `<script>|x")
    assert "<script>" not in gh.posts[0][1] and "`<script>" not in gh.posts[0][1]


def test_the_numbers_of_the_commands_are_there_from_the_start_only_when_a_repository_asks(tmp_path: Path) -> None:
    text = start(tmp_path, Gh(), plan()).metrics()
    for name in c.NAMES:
        for result in c.RESULTS:
            assert f'autopilot_commands_total{{command="{name}",result="{result}"}} 0' in text
    off = CONFIG.replace("commands: true, ", "").replace("o/watched: {commands: true}", "o/watched: {}")
    assert "autopilot_commands_total" not in start(tmp_path / "n", Gh(), plan(), config=off).metrics()


def test_the_commands_are_off_unless_a_repository_switches_them_on() -> None:
    base = "webhook_secret_file: /s\napp: {id: '1', key_file: /k, login: b}\nrepos: {o/r: {}}\n"
    assert parse_config(base).repos["o/r"].commands is False
    assert parse_config(base.replace("{o/r: {}}", "{o/r: {commands: true}}")).repos["o/r"].commands is True


def test_without_a_history_a_comment_is_still_answered_once(tmp_path: Path) -> None:
    gh = Gh()
    service = start(tmp_path, gh, plan(), config=CONFIG.replace("history: {path: %s}\n", ""))
    assert service.history is None
    ask(service, gh, "@ci-autopilot help", 1)
    service.handle(("cmd", "o/r", 1))
    assert len(gh.posts) == 1


def test_an_answer_that_is_the_list_has_no_footer_pointing_at_the_list() -> None:
    assert "Answer to" not in c.answer(1, "dev", c.HELP, c.Command("help", "", "help"))
    assert "Answer to" not in c.answer(1, "dev", c.unknown("x"), c.Command("unknown", "", "x"))
    other = c.answer(1, "dev", "text", c.Command("status", "", "why"))
    assert other.endswith("<sub>Answer to `@ci-autopilot why`. Other commands: ``@ci-autopilot help``.</sub>")
