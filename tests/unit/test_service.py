"""Autopilot as a service, first step: deliveries are checked and turned into pull requests to look at, the look is
done by one worker at a time per pull request, and it only says what it would do."""

from __future__ import annotations

import base64
import hashlib
import hmac
import http.client
import json
import shutil
import subprocess
import threading
from collections.abc import Mapping
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from osac_ci.e2e_start import Action, Decision, Inputs
from osac_ci.github.api import GitHubError, Response
from osac_ci.model import CheckRun
from osac_ci.service import auth, reconcile, server, webhook, work
from osac_ci.service.config import ConfigError, Repo, parse_config, read_secret

pytestmark = pytest.mark.unit
SECRET = b"s3cret"
SHA = "a" * 40
CONFIG = """
webhook_secret_file: /run/secret
app: {id: "123", key_file: /run/key.pem, login: "autopilot-poc[bot]"}
repos:
  o/r: {}
"""


def signed(body: bytes, secret: bytes = SECRET) -> str:
    return "sha256=" + hmac.new(secret, body, hashlib.sha256).hexdigest()


# signature ----------------------------------------------------------------------------------------------------------


def test_a_delivery_signed_with_the_secret_is_accepted_and_nothing_else_is() -> None:
    body = b'{"x":1}'
    assert webhook.signature_ok(SECRET, body, signed(body))
    assert not webhook.signature_ok(SECRET, body, signed(body, b"other"))
    assert not webhook.signature_ok(SECRET, body + b" ", signed(body)), "a changed body"
    assert not webhook.signature_ok(SECRET, body, None)
    assert not webhook.signature_ok(SECRET, body, signed(body).removeprefix("sha256="))
    assert not webhook.signature_ok(b"", body, signed(body, b"")), "no secret accepts nothing"


# which pull requests a delivery is about ------------------------------------------------------------------------------


def repo(**extra: Any) -> dict[str, Any]:
    return {"repository": {"full_name": "o/r"}, "sender": {"login": "dev"}, **extra}


@pytest.mark.parametrize(
    ("event", "payload", "expected"),
    [
        ("pull_request", repo(pull_request={"number": 7}), webhook.Target("o/r", (7,))),
        ("pull_request_review", repo(pull_request={"number": 7}), webhook.Target("o/r", (7,))),
        ("issue_comment", repo(issue={"number": 7, "pull_request": {}}, comment={"body": " /test vmaas"}),
         webhook.Target("o/r", (7,))),
        ("workflow_run", repo(workflow_run={"pull_requests": [{"number": 7}, {"number": 7}], "head_sha": SHA}),
         webhook.Target("o/r", (7,))),
        ("workflow_run", repo(workflow_run={"pull_requests": [], "head_sha": SHA}), webhook.Target("o/r", (), SHA)),
        ("workflow_run", repo(workflow_run={"pull_requests": [], "head_sha": "b" * 40,
                                            "display_title": f"Autopilot E2E · #9 · {SHA}"}),
         webhook.Target("o/r", (9,))),
        ("workflow_job", repo(workflow_job={"head_sha": SHA}), webhook.Target("o/r", (), SHA)),
        ("check_suite", repo(check_suite={"pull_requests": [{"number": 3}], "head_sha": SHA}),
         webhook.Target("o/r", (3,))),
        ("check_run", repo(check_run={"pull_requests": [], "head_sha": SHA}), webhook.Target("o/r", (), SHA)),
        ("merge_group", repo(merge_group={"head_ref": f"refs/heads/gh-readonly-queue/main/pr-12-{SHA}"}),
         webhook.Target("o/r", (12,))),
    ],
)  # fmt: skip
def test_a_delivery_names_the_pull_requests_it_is_about(event: str, payload: dict[str, Any], expected: Any) -> None:
    assert webhook.target_of(event, payload) == expected


@pytest.mark.parametrize(
    ("event", "payload"),
    [
        ("issue_comment", repo(issue={"number": 7, "pull_request": {}}, comment={"body": "looks good"})),
        ("issue_comment", repo(issue={"number": 7}, comment={"body": "/test"})),  # an issue, not a pull request
        ("pull_request", repo(pull_request={"number": 0})),
        ("pull_request", repo(pull_request={"number": True})),
        ("workflow_job", repo(workflow_job={"head_sha": "not-a-sha"})),
        ("merge_group", repo(merge_group={"head_ref": "refs/heads/main"})),
        ("push", repo()),
        ("pull_request", {"pull_request": {"number": 7}}),  # no repository
    ],
)
def test_a_delivery_about_no_pull_request_is_ignored(event: str, payload: dict[str, Any]) -> None:
    assert webhook.target_of(event, payload) is None


def test_what_the_app_did_itself_does_not_wake_it() -> None:
    payload = {**repo(pull_request={"number": 7}), "sender": {"login": "autopilot-poc[bot]"}}
    assert webhook.target_of("pull_request", payload, "autopilot-poc[bot]") is None
    assert webhook.target_of("pull_request", payload, "") == webhook.Target("o/r", (7,))


def test_a_commit_is_looked_up_only_when_the_delivery_named_no_pull_request() -> None:
    asked: list[str] = []

    def lookup(_repo: str, sha: str) -> tuple[int, ...]:
        asked.append(sha)
        return (4, 5)

    assert webhook.resolve(webhook.Target("o/r", (7,)), lookup) == (7,) and asked == []
    assert webhook.resolve(webhook.Target("o/r", (), SHA), lookup) == (4, 5) and asked == [SHA]
    assert webhook.resolve(webhook.Target("o/r"), lookup) == ()


# the work: one look per pull request at a time, no event lost ------------------------------------------------------


def test_many_marks_of_one_pull_request_are_one_look_and_the_order_is_kept() -> None:
    dirty: work.Dirty[str] = work.Dirty()
    for key in ("a", "b", "a", "a", "c"):
        dirty.mark(key)
    assert [dirty.take(0), dirty.take(0), dirty.take(0)] == ["a", "b", "c"]
    assert dirty.take(0.01) is None


def test_a_pull_request_marked_while_it_is_looked_at_is_looked_at_again_afterwards_and_never_twice_at_once() -> None:
    dirty: work.Dirty[str] = work.Dirty()
    dirty.mark("a")
    assert dirty.take(0) == "a"
    dirty.mark("a")  # an event arrives during the look
    dirty.mark("a")
    assert dirty.take(0.01) is None, "not given to a second worker while the first holds it"
    dirty.done("a")
    assert dirty.take(0) == "a" and dirty.pending() == 0
    dirty.done("a")
    assert dirty.take(0.01) is None, "once only"


def test_a_failure_is_reported_and_lets_the_pull_request_go() -> None:
    dirty: work.Dirty[str] = work.Dirty()
    errors: list[str] = []
    seen: list[str] = []

    def handle(key: str) -> None:
        seen.append(key)
        if key == "bad":
            raise GitHubError(502, "down")

    dirty.mark("bad")
    dirty.mark("good")
    threads = work.start_workers(dirty, 2, handle, lambda key, exc: errors.append(f"{key}: {exc}"))
    for _ in range(200):
        if len(seen) == 2 and dirty.pending() == 0:
            break
        threading.Event().wait(0.01)
    dirty.close()
    for thread in threads:
        thread.join(1)
    assert sorted(seen) == ["bad", "good"] and errors == ["bad: GitHub API error (HTTP 502): down"]
    dirty2: work.Dirty[str] = work.Dirty()
    dirty2.close()
    assert dirty2.take() is None


def test_a_delivery_sent_twice_is_done_once_and_old_ids_are_forgotten() -> None:
    seen = server.Seen(limit=2)
    assert seen.first_time("1") and not seen.first_time("1")
    assert seen.first_time("2") and seen.first_time("3")
    assert seen.first_time("1"), "the oldest id was dropped to keep the memory bounded"


# the service ----------------------------------------------------------------------------------------------------------


class Gh:
    def __init__(self, pulls: list[dict[str, Any]] | None = None, fail: bool = False) -> None:
        self.pulls = pulls or []
        self.fail = fail

    def request(self, method: str, path: str, *, params: Mapping[str, str] | None = None, body: Any = None) -> Response:
        if self.fail:
            return Response(502, {}, {})
        if method == "GET" and path == "/repos/o/r/pulls":
            return Response(200, self.pulls, {})
        raise AssertionError(f"unexpected {method} {path}")


class Clients:
    def __init__(self, gh: Gh) -> None:
        self.gh = gh

    def client_for(self, repo: str) -> Any:
        return self.gh


@pytest.fixture
def said() -> list[dict[str, Any]]:
    return []


def make(
    said: list[dict[str, Any]], gh: Gh | None = None, plans: list[tuple[str, int]] | None = None
) -> server.Service:
    class FakePlan:
        def __init__(self, repo_name: str, number: int) -> None:
            self.repo_name, self.number = repo_name, number

        def as_dict(self) -> dict[str, Any]:
            return {"repo": self.repo_name, "pr": self.number}

    def fake_reconcile(_client: Any, repo_name: str, number: int, _policy: Any, _settings: Any) -> FakePlan:
        if plans is not None:
            plans.append((repo_name, number))
        return FakePlan(repo_name, number)

    class FakePolicies:
        def get(self, *_args: Any) -> None:
            return None

    return server.Service(
        parse_config(CONFIG),
        SECRET,
        Clients(gh or Gh()),
        policies=FakePolicies(),  # type: ignore[arg-type]
        reconcile_fn=fake_reconcile,
        say=lambda kind, **f: said.append({"kind": kind, **f}),
    )


def deliver(service: server.Service, event: str, payload: Any, delivery: str = "d1", secret: bytes = SECRET) -> int:
    body = json.dumps(payload).encode()
    return service.receive(event, delivery, body, signed(body, secret))


def test_a_delivery_is_checked_then_its_pull_requests_are_queued(said: list[dict[str, Any]]) -> None:
    service = make(said)
    assert deliver(service, "pull_request", repo(pull_request={"number": 7}), secret=b"x") == 401
    assert service.dirty.pending() == 0
    assert deliver(service, "pull_request", repo(pull_request={"number": 7})) == 202
    assert deliver(service, "pull_request", repo(pull_request={"number": 7})) == 200, "the same delivery again"
    assert service.dirty.take(0) == ("pr", "o/r", 7)
    assert [s["kind"] for s in said] == ["refused", "queued", "duplicate"]


def test_a_delivery_of_another_repository_or_not_json_is_not_queued(said: list[dict[str, Any]]) -> None:
    service = make(said)
    other = {"repository": {"full_name": "x/y"}, "pull_request": {"number": 7}}
    assert deliver(service, "pull_request", other) == 202 and service.dirty.pending() == 0
    body = b"not json"
    assert service.receive("pull_request", "d9", body, signed(body)) == 400
    assert service.receive("pull_request", "", b"{}", signed(b"{}")) == 200, "no delivery id: nothing to do"


def test_a_commit_is_turned_into_its_open_pull_requests_by_a_worker(said: list[dict[str, Any]]) -> None:
    gh = Gh([{"number": 4, "head": {"sha": SHA}}, {"number": 5, "head": {"sha": "b" * 40}}])
    service = make(said, gh)
    assert deliver(service, "workflow_job", repo(workflow_job={"head_sha": SHA})) == 202
    key = service.dirty.take(0)
    assert key == ("sha", "o/r", SHA)
    service.handle(key)
    service.dirty.done(key)
    assert service.dirty.take(0) == ("pr", "o/r", 4) and service.dirty.take(0.01) is None


def test_a_look_at_a_pull_request_logs_its_plan(said: list[dict[str, Any]]) -> None:
    plans: list[tuple[str, int]] = []
    service = make(said, plans=plans)
    service.handle(("pr", "o/r", 7))
    assert plans == [("o/r", 7)]
    assert said[-1] == {"kind": "plan", "dry_run": True, "repo": "o/r", "pr": 7}


def test_the_sweep_marks_every_open_pull_request_and_survives_a_failure(said: list[dict[str, Any]]) -> None:
    service = make(said, Gh([{"number": 4}, {"number": 9}]))
    service.sweep()
    assert {service.dirty.take(0), service.dirty.take(0)} == {("pr", "o/r", 4), ("pr", "o/r", 9)}
    broken = make(said, Gh(fail=True))
    broken.sweep()
    assert said[-2]["kind"] == "error" and said[-1] == {"kind": "swept", "pending": 0}


def test_the_endpoint_answers_github_and_queues_the_work(said: list[dict[str, Any]]) -> None:
    service = make(said)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.handler_for(service))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    port = httpd.server_address[1]

    def post(path: str, body: bytes, headers: dict[str, str]) -> int:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request("POST", path, body=body, headers=headers)
        status = conn.getresponse().status
        conn.close()
        return status

    try:
        body = json.dumps(repo(pull_request={"number": 7})).encode()
        good = {"X-GitHub-Event": "pull_request", "X-GitHub-Delivery": "x1", "X-Hub-Signature-256": signed(body)}
        assert post("/webhook", body, good) == 202
        assert post("/webhook", body, {**good, "X-GitHub-Delivery": "x2", "X-Hub-Signature-256": "sha256=00"}) == 401
        assert post("/other", body, good) == 404
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.putrequest("POST", "/webhook")
        conn.putheader("Content-Length", str(server.MAX_BODY + 1))
        conn.endheaders()
        assert conn.getresponse().status == 413, "refused before the body is read"
        conn.close()
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request("GET", "/healthz")
        answer = conn.getresponse()
        assert answer.status == 200 and json.loads(answer.read()) == {"pending": 1}
        conn.close()
    finally:
        httpd.shutdown()
        httpd.server_close()


# tokens ---------------------------------------------------------------------------------------------------------------


def test_the_app_token_is_an_rs256_jwt_issued_a_minute_back_for_nine_minutes() -> None:
    token = auth.app_jwt("123", Path("/k.pem"), 1_000_000.0, lambda _p, data: b"sig:" + data[:4])
    head, claims, sig = token.split(".")

    def decode(part: str) -> Any:
        return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))

    assert json.loads(decode(head)) == {"alg": "RS256", "typ": "JWT"}
    assert json.loads(decode(claims)) == {"iat": 1_000_000 - 60, "exp": 1_000_000 - 60 + 540, "iss": "123"}
    assert decode(sig) == b"sig:" + head[:4].encode()


@pytest.mark.skipif(shutil.which("openssl") is None, reason="openssl is not installed")
def test_openssl_signs_what_the_public_key_verifies(tmp_path: Path) -> None:
    key, pub = tmp_path / "key.pem", tmp_path / "pub.pem"
    subprocess.run(["openssl", "genrsa", "-out", str(key), "2048"], check=True, capture_output=True)
    subprocess.run(["openssl", "rsa", "-in", str(key), "-pubout", "-out", str(pub)], check=True, capture_output=True)
    data = b"header.payload"
    (tmp_path / "sig").write_bytes(auth.openssl_sign(key, data))
    (tmp_path / "data").write_bytes(data)
    verify = subprocess.run(
        [
            "openssl",
            "dgst",
            "-sha256",
            "-verify",
            str(pub),
            "-signature",
            str(tmp_path / "sig"),
            str(tmp_path / "data"),
        ],
        capture_output=True,
    )
    assert verify.returncode == 0
    with pytest.raises(GitHubError):
        auth.openssl_sign(tmp_path / "missing.pem", data)


class AppApi:
    """GitHub's app endpoints: the installation of the repository, and a token that expires at ``expires``."""

    def __init__(self, installed: bool = True) -> None:
        self.installed, self.minted, self.expires = installed, 0, "2026-12-01T13:00:00Z"
        self.bearers: list[str] = []

    def client(self, bearer: str) -> Any:
        api = self
        api.bearers.append(bearer)

        class C:
            def request(self, method: str, path: str, **_: Any) -> Response:
                if method == "GET" and path == "/repos/o/r/installation":
                    return Response(200, {"id": 42}, {}) if api.installed else Response(404, {}, {})
                if method == "POST" and path == "/app/installations/42/access_tokens":
                    api.minted += 1
                    return Response(201, {"token": f"t{api.minted}", "expires_at": api.expires}, {})
                raise AssertionError(path)

        return C()


def test_an_installation_token_is_kept_until_shortly_before_it_expires() -> None:
    api = AppApi()
    clock = {"now": 1_796_126_400.0}  # 2026-12-01T12:00:00Z, the token lasts an hour
    tokens = auth.AppTokens("123", Path("/k.pem"), now=lambda: clock["now"], sign=lambda _p, _d: b"s", http=api.client)
    assert tokens.token_for("o/r") == "t1"
    clock["now"] += 3000  # 10 minutes left
    assert tokens.token_for("o/r") == "t1"
    clock["now"] += 400  # less than 5 minutes left
    assert tokens.token_for("o/r") == "t2" and api.minted == 2
    with pytest.raises(GitHubError, match="not installed"):
        auth.AppTokens("123", Path("/k"), sign=lambda _p, _d: b"s", http=AppApi(False).client).token_for("o/r")
    with pytest.raises(ValueError):
        auth.AppTokens("abc", Path("/k"))


# configuration --------------------------------------------------------------------------------------------------------


def test_the_configuration_is_strict_and_safe_by_default() -> None:
    config = parse_config(CONFIG)
    assert config.dry_run is True and config.listen.host == "127.0.0.1" and config.repos["o/r"] == Repo()
    for bad in (
        CONFIG + "extra: 1\n",
        CONFIG.replace("o/r: {}", "o/r: {policy: ../secret.yml}"),
        CONFIG.replace("o/r: {}", "o/r: {ci_workflow: 'ci yml'}"),
        CONFIG.replace("o/r:", "not a repo:"),
        CONFIG.replace('id: "123"', 'id: "12a"'),
        "- a list\n",
        "a: [unclosed\n",
        CONFIG + "sweep_seconds: 5\n",
    ):
        with pytest.raises(ConfigError):
            parse_config(bad)


def test_a_secret_file_is_read_without_its_newline_and_must_not_be_empty(tmp_path: Path) -> None:
    (tmp_path / "s").write_text("abc\n")
    assert read_secret(tmp_path / "s") == b"abc"
    (tmp_path / "e").write_text("\n")
    for path in (tmp_path / "e", tmp_path / "missing"):
        with pytest.raises(ConfigError):
            read_secret(path)


# the look: CI, E2E, the gate ---------------------------------------------------------------------------------------


class RunsApi:
    def __init__(self, runs: list[dict[str, Any]], jobs: dict[int, list[dict[str, Any]]]) -> None:
        self.runs, self.jobs = runs, jobs

    def request(self, method: str, path: str, *, params: Mapping[str, str] | None = None, body: Any = None) -> Response:
        if path == "/repos/o/r/actions/workflows/ci.yml/runs":
            assert (params or {}).get("head_sha") == SHA
            return Response(200, {"workflow_runs": self.runs}, {})
        if path.startswith("/repos/o/r/actions/runs/") and path.endswith("/jobs"):
            assert (params or {}).get("filter") == "latest"
            return Response(200, {"jobs": self.jobs[int(path.split("/")[-2])]}, {})
        raise AssertionError(path)


def job(name: str, status: str = "completed", conclusion: str | None = "success") -> dict[str, Any]:
    return {"name": name, "status": status, "conclusion": conclusion}


def test_the_ci_state_is_read_from_the_jobs_of_the_newest_run_of_the_commit() -> None:
    runs = [
        {"id": 1, "event": "pull_request", "status": "completed"},
        {"id": 2, "event": "pull_request", "status": "completed"},
        {"id": 3, "event": "workflow_dispatch", "status": "completed"},  # not a run of the pull request
    ]
    jobs = {1: [job("lint", conclusion="failure")], 2: [job("lint"), job("unit"), job("skipped", conclusion="skipped"),
                                                       job("CI", conclusion="failure")]}  # fmt: skip
    state = reconcile.ci_state(RunsApi(runs, jobs), "o/r", SHA, "ci.yml", "CI")  # type: ignore[arg-type]
    assert state == reconcile.CiState("passed", 2, 2), "the newest run; the old sum job is not one of the jobs"
    jobs[2].append(job("int", conclusion="timed_out"))
    jobs[2].append(job("ui", status="in_progress", conclusion=None))
    state = reconcile.ci_state(RunsApi(runs, jobs), "o/r", SHA, "ci.yml", "CI")  # type: ignore[arg-type]
    assert (state.state, state.failed, state.running) == ("running", ("int",), ("ui",)), "running while a job goes"
    jobs[2].pop()
    assert reconcile.ci_state(RunsApi(runs, jobs), "o/r", SHA, "ci.yml").failed == ("CI", "int")  # type: ignore[arg-type]
    assert reconcile.ci_state(RunsApi([], {}), "o/r", SHA, "ci.yml").state == "none"  # type: ignore[arg-type]
    unfinished = [{"id": 5, "event": "pull_request", "status": "in_progress"}]
    assert reconcile.ci_state(RunsApi(unfinished, {5: [job("lint")]}), "o/r", SHA, "ci.yml").state == "running"  # type: ignore[arg-type]


def inputs(lines: tuple[CheckRun, ...] = (), state: str = "open", draft: bool = False) -> Inputs:
    return Inputs(number=7, head_sha=SHA, author="dev", state=state, draft=draft, reviews=(), check_runs=lines,
                  changed_files=("a.go",), changed_files_known=True, cheap=(), suites=(), filters={})  # fmt: skip


def decision(action: Action, suites: tuple[str, ...] = (), checks: tuple[tuple[str, str], ...] = ()) -> Decision:
    return Decision(number=7, head_sha=SHA, action=action, reason="r", suites=suites, selected_checks=checks)


def line(check: str, status: str = "completed", conclusion: str | None = "success") -> CheckRun:
    return CheckRun(check, status, conclusion, "2026-12-01T10:00:00Z", app="osac-ci")


def test_the_e2e_state_follows_the_lines_first_then_the_decision() -> None:
    checks = (("vmaas", "E2E / VMaaS"), ("caas", "E2E / CaaS"))
    failed = inputs((line("E2E / VMaaS", conclusion="failure"), line("E2E / CaaS", "in_progress", None)))
    assert reconcile.e2e_state(decision(Action.ALREADY_PASSED, checks=checks), failed) == ("failed", "failed: vmaas")
    running = inputs((line("E2E / CaaS", "in_progress", None),))
    assert reconcile.e2e_state(decision(Action.WAIT_APPROVAL, checks=checks), running) == ("running", "running: caas")
    start = decision(Action.START, ("vmaas", "caas"), checks)
    assert reconcile.e2e_state(start, inputs()) == ("pending", "would start: vmaas, caas")
    assert reconcile.e2e_state(decision(Action.SKIP_NOT_APPLICABLE), inputs())[0] == "passed"
    assert reconcile.e2e_state(decision(Action.SKIP_FAST_TRACKED), inputs())[0] == "passed"
    assert reconcile.e2e_state(decision(Action.WAIT_APPROVAL), inputs())[0] == "pending"
    assert reconcile.e2e_state(decision(Action.NOTHING_TO_START), inputs()) == ("pending", "nothing-to-start")


@pytest.mark.parametrize(
    ("ci", "e2e", "draft", "expected"),
    [
        ("failed", "passed", False, "failed"),
        ("passed", "failed", False, "failed"),
        ("passed", "passed", True, "pending"),
        ("passed", "passed", False, "passed"),
        ("running", "passed", False, "pending"),
        ("passed", "pending", False, "pending"),
        ("none", "passed", False, "pending"),
    ],
)
def test_the_gate_passes_only_when_everything_passed(ci: str, e2e: str, draft: bool, expected: str) -> None:
    state = reconcile.CiState(ci, failed=("lint",) if ci == "failed" else ())
    assert reconcile.gate(state, e2e, draft)[0] == expected


def test_a_look_says_what_it_would_write_and_start() -> None:
    api = RunsApi([{"id": 2, "event": "pull_request", "status": "completed"}], {2: [job("lint")]})
    found = inputs()

    def fetch(_client: Any, _policy: Any, repo_name: str, number: int, *, org_client: Any) -> Inputs:
        assert (repo_name, number, org_client) == ("o/r", 7, api)
        return found

    start = decision(Action.START, ("vmaas",), (("vmaas", "E2E / VMaaS"),))
    plan = reconcile.reconcile(api, "o/r", 7, None, Repo(), fetch=fetch, decide_fn=lambda _i: start)  # type: ignore[arg-type]
    assert (plan.ci.state, plan.e2e, plan.gate, plan.start) == ("passed", "pending", "pending", ("vmaas",))
    assert plan.actions == (
        "write CI: passed",
        "write E2E: pending (would start: vmaas)",
        "write CI Autopilot: pending (waiting for E2E)",
        "start the E2E run: vmaas",
    )
    assert plan.as_dict()["sha"] == SHA[:12]
    found = inputs(state="closed")
    closed = reconcile.reconcile(api, "o/r", 7, None, Repo(), fetch=fetch,  # type: ignore[arg-type]
                                 decide_fn=lambda _i: decision(Action.SKIP_CLOSED))  # fmt: skip
    assert closed.actions == () and closed.ci.state == "none", "a closed pull request gets nothing"


# the policy of the repository ----------------------------------------------------------------------------------------


POLICY = """version: 1
repo: o/r
path_filters: {mode: enforce, file: filters/ci-filters.yml}
jobs:
  vmaas: {kind: e2e, check: "E2E / VMaaS", suite: vmaas, filters: [code]}
"""


class ContentsApi:
    def __init__(self, files: dict[str, str]) -> None:
        self.files = files
        self.read: list[str] = []

    def request(self, method: str, path: str, *, params: Mapping[str, str] | None = None, body: Any = None) -> Response:
        if path == "/repos/o/r":
            return Response(200, {"default_branch": "trunk"}, {})
        name = path.removeprefix("/repos/o/r/contents/")
        assert (params or {}).get("ref") == "trunk", "read from the default branch"
        self.read.append(name)
        if name not in self.files:
            return Response(404, {}, {})
        content = base64.b64encode(self.files[name].encode()).decode()
        return Response(200, {"encoding": "base64", "content": content}, {})


def test_the_policy_and_its_filters_are_read_from_the_default_branch() -> None:
    api = ContentsApi({".github/e2e-policy.yml": POLICY, ".github/filters/ci-filters.yml": "code: ['src/**']\n"})
    policy = reconcile.read_policy(api, "o/r", ".github/e2e-policy.yml")  # type: ignore[arg-type]
    assert policy.path_filters.filters == {"code": ("src/**",)}
    assert api.read == [".github/e2e-policy.yml", ".github/filters/ci-filters.yml"]
    outside = ContentsApi({".github/e2e-policy.yml": POLICY.replace("filters/ci-filters.yml", "../../etc/x.yml")})
    with pytest.raises(GitHubError, match="outside"):
        reconcile.read_policy(outside, "o/r", ".github/e2e-policy.yml")  # type: ignore[arg-type]


def test_a_policy_is_read_again_only_after_a_minute() -> None:
    clock = {"now": 0.0}
    reads: list[str] = []

    def read(_client: Any, repo_name: str, _path: str) -> Any:
        reads.append(repo_name)
        return object()

    policies = reconcile.Policies(now=lambda: clock["now"], read=read)
    first = policies.get(None, "o/r", "p.yml")  # type: ignore[arg-type]
    clock["now"] = 59
    assert policies.get(None, "o/r", "p.yml") is first  # type: ignore[arg-type]
    clock["now"] = 61
    assert policies.get(None, "o/r", "p.yml") is not first and reads == ["o/r", "o/r"]  # type: ignore[arg-type]


# the relay -----------------------------------------------------------------------------------------------------------


def sse(*objects: Mapping[str, Any]) -> list[str]:
    lines = ["event: ready\n", "data: {}\n", "\n"]
    for obj in objects:
        lines += [f"data: {json.dumps(obj)}\n", "\n"]
    return lines


def relayed(body: Mapping[str, Any], event: str = "pull_request", secret: bytes = SECRET, delivery: str = "r1") -> dict:
    raw = json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode()
    return {"x-github-event": event, "x-github-delivery": delivery, "x-hub-signature-256": signed(raw, secret),
            "body": body}  # fmt: skip


def test_a_relayed_delivery_is_written_back_in_githubs_form_and_its_signature_checked() -> None:
    got: list[tuple[str, str, bytes, str | None]] = []
    said: list[str] = []
    good = relayed({"action": "opened", "title": "café ünïcode", "n": 1})
    ascii_raw = json.dumps({"t": "é"}, separators=(",", ":")).encode()  # a body GitHub sent with \\u escapes
    escaped = {"x-github-event": "issue_comment", "x-github-delivery": "r3", "x-hub-signature-256": signed(ascii_raw),
               "body": {"t": "é"}}  # fmt: skip
    forged = relayed({"action": "opened"}, secret=b"not-ours", delivery="r2")
    relay_lines = sse(good, forged, escaped, {"body": {"x": 1}})  # the last one is not a delivery
    from osac_ci.service import relay

    relay.forward(relay_lines, SECRET, lambda *a: got.append(a) or 202, lambda kind, **f: said.append(kind))
    assert [(e, d) for e, d, _, _ in got] == [("pull_request", "r1"), ("issue_comment", "r3")]
    assert got[0][2] == json.dumps(good["body"], separators=(",", ":"), ensure_ascii=False).encode()
    assert got[1][2] == ascii_raw
    assert said == ["refused"], "the forged one"


def test_the_relay_connects_again_with_a_growing_pause_until_stopped() -> None:
    from osac_ci.service import relay

    calls: list[str] = []
    pauses: list[float] = []

    def connect(url: str) -> list[str]:
        calls.append(url)
        if len(calls) < 3:
            raise OSError("reset")  # two failures in a row: the pause doubles
        return []

    relay.run("https://smee.io/x", SECRET, lambda *a: 202, lambda kind, **f: None, stopped=lambda: len(calls) >= 3,
              connect=connect, sleep=pauses.append)  # fmt: skip
    assert len(calls) == 3 and pauses == [2.0, 4.0]


def test_the_relay_must_be_a_smee_channel() -> None:
    assert parse_config(CONFIG + "relay_url: https://smee.io/abc123\n").relay_url == "https://smee.io/abc123"
    for bad in ("http://smee.io/abc", "https://evil.example/abc", "https://smee.io/abc/../x"):
        with pytest.raises(ConfigError):
            parse_config(CONFIG + f"relay_url: {bad}\n")
