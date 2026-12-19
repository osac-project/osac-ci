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
from datetime import UTC, datetime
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
FAKE_WEBHOOK_SECRET = b"fake-webhook-secret"
SHA = "a" * 40
CONFIG = """
webhook_secret_file: /run/secret
app: {id: "123", key_file: /run/key.pem, login: "autopilot-poc[bot]"}
debounce_seconds: 0
job_debounce_seconds: 0
repos:
  o/r: {}
"""


def signed(body: bytes, secret: bytes = FAKE_WEBHOOK_SECRET) -> str:
    return "sha256=" + hmac.new(secret, body, hashlib.sha256).hexdigest()


# signature ----------------------------------------------------------------------------------------------------------


def test_a_delivery_signed_with_the_secret_is_accepted_and_nothing_else_is() -> None:
    body = b'{"x":1}'
    assert webhook.signature_ok(FAKE_WEBHOOK_SECRET, body, signed(body))
    assert not webhook.signature_ok(FAKE_WEBHOOK_SECRET, body, signed(body, b"other"))
    assert not webhook.signature_ok(FAKE_WEBHOOK_SECRET, body + b" ", signed(body)), "a changed body"
    assert not webhook.signature_ok(FAKE_WEBHOOK_SECRET, body, None)
    assert not webhook.signature_ok(FAKE_WEBHOOK_SECRET, body, signed(body).removeprefix("sha256="))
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
        ("merge_group", repo(merge_group={"head_sha": SHA, "head_ref": f"gh-readonly-queue/main/pr-12-{'b' * 40}"}),
         webhook.Target("o/r", (), SHA, entry=True)),
        ("workflow_run", repo(workflow_run={"pull_requests": [], "head_sha": "c" * 40,
                                            "display_title": f"Autopilot E2E queue · #12 · {SHA}"}),
         webhook.Target("o/r", (), SHA, entry=True)),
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
        ("merge_group", repo(merge_group={"head_sha": "not-a-sha"})),
        ("push", repo()),
        ("pull_request", {"pull_request": {"number": 7}}),  # no repository
    ],
)
def test_a_delivery_about_no_pull_request_is_ignored(event: str, payload: dict[str, Any]) -> None:
    assert webhook.target_of(event, payload) is None


def test_a_check_the_app_wrote_does_not_wake_it_but_a_run_it_started_does() -> None:
    app = {"sender": {"login": "autopilot-poc[bot]"}}
    suite = {**repo(check_suite={"pull_requests": [{"number": 7}], "head_sha": SHA}), **app}
    assert webhook.target_of("check_suite", suite, "autopilot-poc[bot]") is None
    assert webhook.target_of("check_suite", suite, "") == webhook.Target("o/r", (7,))
    # Found live: the jobs of the E2E run the app started come with the app as sender, and they are what it follows.
    job = {**repo(workflow_job={"head_sha": SHA, "run_id": 5}), **app}
    assert webhook.target_of("workflow_job", job, "autopilot-poc[bot]") == webhook.Target("o/r", (), SHA, 5)
    title = f"Autopilot E2E · #7 · {SHA}"
    run = {**repo(workflow_run={"pull_requests": [], "head_sha": "c" * 40, "display_title": title}), **app}
    assert webhook.target_of("workflow_run", run, "autopilot-poc[bot]") == webhook.Target("o/r", (7,))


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
        self.runs: dict[int, dict[str, Any]] = {}
        self.entries: list[str] = []  # commits of the merge queue entries
        self.calls: list[str] = []  # every request, as "METHOD path"

    def request(self, method: str, path: str, *, params: Mapping[str, str] | None = None, body: Any = None) -> Response:
        self.calls.append(f"{method} {path}")
        if self.fail:
            return Response(502, {}, {})
        if method == "GET" and path == "/repos/o/r/pulls":
            return Response(200, self.pulls, {})
        if method == "GET" and path.startswith("/repos/o/r/commits/") and path.endswith("/pulls"):
            sha = path.split("/")[5]
            found = [
                {"number": p["number"], "state": "open", "base": {"repo": {"full_name": "o/r"}}}
                for p in self.pulls
                if (p.get("head") or {}).get("sha") == sha
            ]
            return Response(200, found, {})
        if method == "GET" and path == "/repos/o/r":
            return Response(200, {"default_branch": "trunk"}, {})
        if method == "POST" and path == "/graphql":
            assert body["variables"] == {"owner": "o", "name": "r", "branch": "trunk"}
            nodes = [{"headCommit": {"oid": s}, "baseCommit": {"oid": "b" * 40}, "pullRequest": {"number": 3}}
                     for s in self.entries]  # fmt: skip
            return Response(200, {"data": {"repository": {"mergeQueue": {"entries": {"nodes": nodes}}}}}, {})
        if method == "GET" and path.startswith("/repos/o/r/actions/runs/"):
            if int(path.rsplit("/", 1)[1]) not in self.runs:  # GitHub deleted it
                return Response(404, {"message": "Not Found"}, {})
            return Response(200, self.runs[int(path.rsplit("/", 1)[1])], {})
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
    said: list[dict[str, Any]],
    gh: Gh | None = None,
    plans: list[tuple[str, int]] | None = None,
    config: str = CONFIG,
    applied: list[tuple[Any, ...]] | None = None,
    start: tuple[str, ...] = (),
) -> server.Service:
    class FakePlan:
        def __init__(self, repo_name: str, number: int) -> None:
            self.repo_name, self.number, self.start = repo_name, number, start
            self.open, self.head_sha, self.e2e = True, SHA, "pending"
            self.ci = type("Ci", (), {"state": "passed"})()

        def as_dict(self) -> dict[str, Any]:
            return {"repo": self.repo_name, "pr": self.number}

    def fake_reconcile(_client: Any, repo_name: str, number: int, _policy: Any, _settings: Any, *, app_id: str) -> Any:
        assert app_id == "123", "the service reads its own checks as its app"
        if plans is not None:
            plans.append((repo_name, number))
        return FakePlan(repo_name, number)

    def fake_apply(writer: Any, plan: Any, _settings: Any, app_id: str, branch: str) -> tuple[str, ...]:
        if applied is not None:
            applied.append((type(writer).__name__, plan.number, app_id, branch))
        return ("did",)

    class FakePolicies:
        flakes = None

        def get(self, *_args: Any) -> Any:
            return self

    return server.Service(
        parse_config(config),
        FAKE_WEBHOOK_SECRET,
        Clients(gh or Gh()),
        policies=FakePolicies(),  # type: ignore[arg-type]
        reconcile_fn=fake_reconcile,
        apply_fn=fake_apply,
        say=lambda kind, **f: said.append({"kind": kind, **f}),
    )


def deliver(
    service: server.Service, event: str, payload: Any, delivery: str = "d1", secret: bytes = FAKE_WEBHOOK_SECRET
) -> int:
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
    assert deliver(service, "workflow_job", {**repo(workflow_job={"head_sha": SHA}), "action": "completed"}) == 202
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
    gh = Gh([{"number": 4}, {"number": 9}])
    gh.entries = [SHA]
    service = make(said, gh)
    service.sweep()
    assert service.dirty.pending() == 3, "both pull requests (none was looked at yet) and the queue entry"
    assert {service.dirty.take(0), service.dirty.take(0)} == {("pr", "o/r", 4), ("entry", "o/r", SHA)}
    assert service.dirty.take(0) is None, "the second pull request is spread over the sweep, not due yet"
    broken = make(said, Gh(fail=True))
    broken.sweep()
    assert said[-1]["kind"] == "error" and said[-1]["key"] == ["sweep", "o/r"]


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
        state = json.loads(answer.read())
        assert answer.status == 200 and state["healthy"] is True and state["pending"] == 1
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
        self.asked: list[Any] = []  # the body of each request for a token
        self.refuse = 0  # the status GitHub answers instead of a token, when set

    def client(self, bearer: str) -> Any:
        api = self
        api.bearers.append(bearer)

        class C:
            def request(self, method: str, path: str, **kw: Any) -> Response:
                if method == "GET" and path == "/repos/o/r/installation":
                    return Response(200, {"id": 42}, {}) if api.installed else Response(404, {}, {})
                if method == "POST" and path == "/app/installations/42/access_tokens":
                    api.asked.append(kw.get("body"))
                    if api.refuse:
                        return Response(api.refuse, {"message": "refused"}, {})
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
        self.checks: list[dict[str, Any]] = []  # the jobs as check runs of GitHub Actions on the commit
        self.by_id: dict[int, dict[str, Any]] = {}  # runs that can be read by their id but are not in the list

    def request(self, method: str, path: str, *, params: Mapping[str, str] | None = None, body: Any = None) -> Response:
        if path == "/repos/o/r/actions/workflows/ci.yml/runs":
            assert (params or {}).get("head_sha") == SHA
            return Response(200, {"workflow_runs": self.runs}, {})
        if path.startswith("/repos/o/r/actions/runs/") and path.endswith("/jobs"):
            assert (params or {}).get("filter") == "latest"
            return Response(200, {"jobs": self.jobs[int(path.split("/")[-2])]}, {})
        if path == f"/repos/o/r/commits/{SHA}/check-runs":
            assert (params or {}).get("app_id") == "15368", "the jobs are check runs of GitHub Actions"
            return Response(200, {"check_runs": self.checks}, {})
        if path.startswith("/repos/o/r/actions/runs/") and path.rsplit("/", 1)[1].isdigit():
            return Response(200, self.by_id[int(path.rsplit("/", 1)[1])], {})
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
    assert (state.state, state.failed, state.running) == ("failed", ("int",), ("ui",)), "failed at once, not at the end"
    jobs[2].pop()
    assert reconcile.ci_state(RunsApi(runs, jobs), "o/r", SHA, "ci.yml").failed == ("CI", "int")  # type: ignore[arg-type]
    assert reconcile.ci_state(RunsApi([], {}), "o/r", SHA, "ci.yml").state == "none"  # type: ignore[arg-type]
    unfinished = [{"id": 5, "event": "pull_request", "status": "in_progress"}]
    assert reconcile.ci_state(RunsApi(unfinished, {5: [job("lint")]}), "o/r", SHA, "ci.yml").state == "running"  # type: ignore[arg-type]


class ShakyApi(RunsApi):
    """The same API, with runs whose jobs GitHub fails to answer for and runs it has deleted."""

    def __init__(self, runs: list[dict[str, Any]], jobs: dict[int, list[dict[str, Any]]]) -> None:
        super().__init__(runs, jobs)
        self.jobs_status: dict[int, int] = {}  # run id -> the status its jobs get
        self.gone: set[int] = set()  # runs that answer 404
        self.checks_status = 200
        self.asked: list[str] = []

    def request(self, method: str, path: str, *, params: Mapping[str, str] | None = None, body: Any = None) -> Response:
        self.asked.append(path)
        tail = path.rsplit("/", 1)[1]
        if path.endswith("/jobs") and int(path.split("/")[-2]) in self.jobs_status:
            return Response(self.jobs_status[int(path.split("/")[-2])], {"message": "Server Error"}, {})
        if path.startswith("/repos/o/r/actions/runs/") and tail.isdigit() and int(tail) in self.gone:
            return Response(404, {"message": "Not Found"}, {})
        if path.endswith("/check-runs") and self.checks_status != 200:
            return Response(self.checks_status, {"message": "Server Error"}, {})
        return super().request(method, path, params=params, body=body)


def check_of_run(
    run_id: int, name: str, conclusion: str | None = "success", status: str = "completed"
) -> dict[str, Any]:
    link = f"https://github.com/o/r/actions/runs/{run_id}/job/{run_id}{len(name)}"
    return {"name": name, "status": status, "conclusion": conclusion, "html_url": link}


def test_a_run_whose_jobs_github_cannot_answer_is_read_from_the_check_runs_of_the_commit() -> None:
    runs = [{"id": 2, "event": "pull_request", "status": "in_progress"}]
    api = ShakyApi(runs, {})
    api.jobs_status[2] = 502
    api.checks = [
        check_of_run(2, "lint"),
        check_of_run(2, "unit", "failure"),
        check_of_run(2, "ui", None, "in_progress"),
        check_of_run(1, "lint", "failure"),  # a job of another run of the commit: not this run's
    ]
    state = reconcile.ci_state(api, "o/r", SHA, "ci.yml")  # type: ignore[arg-type]
    assert (state.state, state.run_id, state.passed, state.failed, state.running) == (
        "failed",
        2,
        1,
        ("unit",),
        ("ui",),
    )
    api.checks_status = 502
    with pytest.raises(GitHubError) as caught:
        reconcile.ci_state(api, "o/r", SHA, "ci.yml")  # type: ignore[arg-type]
    assert caught.value.status == 502, "when the check runs fail too the look fails, as it did"


def test_a_refusal_of_the_jobs_is_not_taken_for_github_failing() -> None:
    api = ShakyApi([{"id": 2, "event": "pull_request", "status": "completed"}], {})
    api.jobs_status[2] = 403
    api.checks = [check_of_run(2, "lint")]
    with pytest.raises(GitHubError) as caught:
        reconcile.ci_state(api, "o/r", SHA, "ci.yml")  # type: ignore[arg-type]
    assert caught.value.status == 403
    assert not any(path.endswith("/check-runs") for path in api.asked), "a 403 is not worked around"


def test_a_listed_run_whose_jobs_are_gone_is_passed_over_for_the_one_before_it() -> None:
    """A run can still be listed after GitHub deleted it, and then its jobs answer 404."""
    runs = [{"id": 3, "event": "merge_group", "status": "completed"},
            {"id": 2, "event": "pull_request", "status": "completed"}]  # fmt: skip
    api = ShakyApi(runs, {2: [{"name": "lint", "status": "completed", "conclusion": "success"}]})
    api.jobs_status[3] = 404
    state = reconcile.ci_state(api, "o/r", SHA, "ci.yml")  # type: ignore[arg-type]
    assert (state.state, state.run_id) == ("passed", 2)
    api.jobs_status[2] = 404
    assert reconcile.ci_state(api, "o/r", SHA, "ci.yml").state == "none"  # type: ignore[arg-type]


def test_a_run_that_github_deleted_is_not_an_error_and_is_left_out() -> None:
    api = ShakyApi([], {})
    api.checks = [check_of_run(7, "lint"), check_of_run(8, "unit", "failure")]
    api.by_id = {7: {"id": 7, "path": ".github/workflows/ci.yml", "event": "merge_group", "status": "completed"}}
    api.gone.add(8)  # the newest run of the commit is gone: the older one is what is left to read
    state = reconcile.ci_state(api, "o/r", SHA, "ci.yml")  # type: ignore[arg-type]
    assert (state.state, state.run_id) == ("passed", 7)
    api.gone.add(7)
    assert reconcile.ci_state(api, "o/r", SHA, "ci.yml").state == "none", "nothing left of the entry's runs"  # type: ignore[arg-type]


def test_a_run_that_cannot_be_read_for_another_reason_is_an_error() -> None:
    api = ShakyApi([], {})
    api.request = lambda *a, **k: Response(500, {}, {})  # type: ignore[method-assign,assignment]
    with pytest.raises(GitHubError):
        reconcile.read_run(api, "o/r", 7)  # type: ignore[arg-type]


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
        self.tip = "a" * 40
        self.tip_reads = 0

    def request(self, method: str, path: str, *, params: Mapping[str, str] | None = None, body: Any = None) -> Response:
        if path == "/repos/o/r":
            return Response(200, {"default_branch": "trunk"}, {})
        if path == "/repos/o/r/branches/trunk":
            self.tip_reads += 1
            return Response(200, {"commit": {"sha": self.tip}}, {})
        name = path.removeprefix("/repos/o/r/contents/")
        assert (params or {}).get("ref") == self.tip, "read from the commit the default branch was at"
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
    assert api.tip_reads == 1, "the branch is resolved to a commit once, and both files are read at it"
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


def relayed(
    body: Mapping[str, Any], event: str = "pull_request", secret: bytes = FAKE_WEBHOOK_SECRET, delivery: str = "r1"
) -> dict:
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

    relay.forward(
        relay_lines, FAKE_WEBHOOK_SECRET, lambda *a: got.append(a) or 202, lambda kind, **f: said.append(kind)
    )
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

    relay.run(
        "https://smee.io/x", FAKE_WEBHOOK_SECRET, lambda *a: 202, lambda kind, **f: None,
        stopped=lambda: len(calls) >= 3, connect=connect, sleep=pauses.append,
    )  # fmt: skip
    assert len(calls) == 3 and pauses == [2.0, 4.0]


def test_the_relay_must_be_a_smee_channel() -> None:
    assert parse_config(CONFIG + "relay_url: https://smee.io/abc123\n").relay_url == "https://smee.io/abc123"
    for bad in ("http://smee.io/abc", "https://evil.example/abc", "https://smee.io/abc/../x"):
        with pytest.raises(ConfigError):
            parse_config(CONFIG + f"relay_url: {bad}\n")


# acting (not a dry run) ----------------------------------------------------------------------------------------------

ACTING = CONFIG + "dry_run: false\n"


def test_a_look_that_acts_writes_through_the_allowlist_and_starts_on_the_default_branch(
    said: list[dict[str, Any]],
) -> None:
    applied: list[tuple[Any, ...]] = []
    make(said, config=ACTING, applied=applied, start=("alpha",)).handle(("pr", "o/r", 7))
    make(said, config=ACTING, applied=applied).handle(("pr", "o/r", 8))
    assert applied == [("Allowed", 7, "123", "trunk"), ("Allowed", 8, "123", "")], "the branch is read only to start"
    assert said[-1]["kind"] == "applied" and said[-1]["done"] == ["did"]
    dry: list[tuple[Any, ...]] = []
    make(said, applied=dry, start=("alpha",)).handle(("pr", "o/r", 7))
    assert dry == [] and said[-1]["kind"] == "plan", "a dry run writes nothing"


def test_a_job_of_the_e2e_run_is_traced_to_its_pull_request_by_the_run_name(said: list[dict[str, Any]]) -> None:
    gh = Gh([{"number": 4, "head": {"sha": SHA}}])
    gh.runs = {
        55: {"display_title": f"Autopilot E2E · #9 · {SHA}", "head_sha": "c" * 40},
        56: {"display_title": "CI", "head_sha": SHA},
        57: {"display_title": "x", "head_sha": "nope"},
    }
    service = make(said, gh)
    assert webhook.target_of("workflow_job", repo(workflow_job={"head_sha": "c" * 40, "run_id": 55})) == webhook.Target(
        "o/r", (), "c" * 40, 55
    )
    for run_id in (55, 56, 57):
        service.mark(webhook.Target("o/r", (), "c" * 40, run_id))
    keys = [service.dirty.take(0) for _ in range(3)]
    assert keys == [("run", "o/r", 55), ("run", "o/r", 56), ("run", "o/r", 57)]
    for key in keys:
        assert key is not None
        service.handle(key)
        service.dirty.done(key)
    assert service.dirty.take(0) == ("pr", "o/r", 9), "by its name"
    assert service.dirty.take(0) == ("sha", "o/r", SHA), "another run: by its commit"
    assert service.dirty.take(0.01) is None


def test_a_look_for_a_run_that_github_deleted_ends_quietly(said: list[dict[str, Any]]) -> None:
    service = make(said, Gh([]))
    service.handle(("run", "o/r", 999))  # the workflow_job event named a run that is gone
    assert said[-1] == {**said[-1], "kind": "found", "gone": True}
    assert not any(e["kind"] == "error" for e in said)
    assert service.dirty.take(0.01) is None, "nothing to look at"


# the writer: an allowlist, and check runs put in their state -------------------------------------------------------


MAIN = "d" * 40  # the head commit of the default branch


class Api:
    """A fake GitHub for reconcile and apply: one pull request, its CI run, the E2E runs, the app's check runs."""

    def __init__(self) -> None:
        self.ci_jobs: list[dict[str, Any]] = [job("lint"), job("unit")]
        self.e2e_runs: list[dict[str, Any]] = []
        self.e2e_jobs: dict[int, list[dict[str, Any]]] = {}
        self.own: list[dict[str, Any]] = []
        self.calls: list[str] = []
        self.dispatch_status = 204
        self.main_checks: list[dict[str, Any]] = []  # jobs on the default branch's head commit (runs by dispatch)
        self.older_tips: dict[
            str, list[dict[str, Any]]
        ] = {}  # earlier heads of the branch, newest first, and their jobs
        self.run_by_id: dict[int, dict[str, Any]] = {}

    def request(self, method: str, path: str, *, params: Mapping[str, str] | None = None, body: Any = None) -> Response:
        self.calls.append(f"{method} {path}")
        if method == "GET" and path == "/repos/o/r":
            return Response(200, {"default_branch": "trunk"}, {})
        if method == "GET" and path == "/repos/o/r/pulls/7":
            return Response(200, getattr(self, "pull", {"title": "OSAC-1: x", "labels": []}), {})
        if method == "GET" and path == f"/repos/o/r/commits/{SHA}/pulls":
            page, per = int((params or {}).get("page", "1")), int((params or {}).get("per_page", "100"))
            return Response(200, getattr(self, "sharing", [])[(page - 1) * per : page * per], {})
        if method == "GET" and path == "/repos/o/r/commits":
            assert (params or {}).get("sha") == "trunk"
            tips = [{"sha": MAIN}, *({"sha": sha} for sha in self.older_tips)]
            return Response(200, tips[: int((params or {}).get("per_page", "30"))], {})
        if method == "GET" and path == f"/repos/o/r/commits/{MAIN}/check-runs":
            assert (params or {}).get("app_id") == "15368"
            return Response(200, {"check_runs": self.main_checks}, {})
        if (
            method == "GET"
            and path.startswith("/repos/o/r/commits/")
            and path.removesuffix("/check-runs") in {f"/repos/o/r/commits/{sha}" for sha in self.older_tips}
        ):
            return Response(200, {"check_runs": self.older_tips[path.split("/")[5]]}, {})
        if method == "GET" and path.startswith("/repos/o/r/actions/runs/") and path.rsplit("/", 1)[1].isdigit():
            return Response(200, self.run_by_id[int(path.rsplit("/", 1)[1])], {})
        if path == "/repos/o/r/actions/workflows/ci.yml/runs":
            return Response(200, {"workflow_runs": [{"id": 1, "event": "pull_request", "status": "completed"}]}, {})
        if path == "/repos/o/r/actions/runs/1/jobs":
            return Response(200, {"jobs": self.ci_jobs}, {})
        if path == "/repos/o/r/actions/workflows/e2e.yml/runs":
            assert (params or {}).get("event") == "workflow_dispatch"
            return Response(200, {"workflow_runs": self.e2e_runs}, {})
        if method == "GET" and path.startswith("/repos/o/r/actions/runs/") and path.endswith("/jobs"):
            return Response(200, {"jobs": self.e2e_jobs[int(path.split("/")[-2])]}, {})
        if method == "GET" and path == f"/repos/o/r/commits/{SHA}/check-runs":
            assert (params or {}).get("app_id") == "123"
            return Response(200, {"check_runs": self.own}, {})
        if method == "POST" and path == "/repos/o/r/check-runs" and getattr(self, "check_failures", 0) > 0:
            self.check_failures -= 1  # type: ignore[attr-defined]
            return Response(502, {}, {})
        if method == "POST" and path == "/repos/o/r/check-runs":
            self.own.append({**body, "id": 100 + len(self.own), "output": body["output"]})
            return Response(201, {}, {})
        if method == "PATCH" and path.startswith("/repos/o/r/check-runs/"):
            found = next(c for c in self.own if c["id"] == int(path.rsplit("/", 1)[1]))
            found.update(body)
            return Response(200, {}, {})
        if method == "POST" and path == "/repos/o/r/actions/workflows/e2e.yml/dispatches":
            return Response(self.dispatch_status, {}, {})
        raise AssertionError(f"unexpected {method} {path}")


@pytest.fixture
def policy() -> Any:
    from osac_ci.policy import parse_policy

    return parse_policy(
        "version: 1\nrepo: o/r\njobs:\n"
        '  alpha: {kind: e2e, check: "E2E / Alpha", suite: alpha}\n'
        '  beta: {kind: e2e, check: "E2E / Beta", suite: beta}\n'
    )


def look(api: Api, policy: Any, action: Action = Action.START, now: float = 1000.0, state: str = "open") -> Any:
    def fetch(_client: Any, _policy: Any, _repo: str, _number: int, *, org_client: Any) -> Inputs:
        return inputs(state=state)

    found = decision(action, ("alpha", "beta"), (("alpha", "E2E / Alpha"), ("beta", "E2E / Beta")))
    return reconcile.reconcile(api, "o/r", 7, policy, Repo(), app_id="123", now=lambda: now, fetch=fetch,  # type: ignore[arg-type]
                               decide_fn=lambda _i: found)  # fmt: skip


def checks_of(plan: Any) -> dict[str, tuple[str, str, str]]:
    return {c.name: (c.status, c.conclusion, c.title) for c in plan.checks}


def test_an_approved_commit_starts_one_e2e_run_and_says_so_at_once(policy: Any) -> None:
    api = Api()
    plan = look(api, policy)
    assert plan.start == ("alpha", "beta")
    assert checks_of(plan) == {
        "E2E": ("in_progress", "", "starting: alpha, beta"),
        "CI Autopilot": ("in_progress", "", "waiting for E2E"),
        "E2E / Alpha": ("queued", "", "Waiting for a runner"),
        "E2E / Beta": ("queued", "", "Waiting for a runner"),
    }
    assert plan.checks[0].external_id == "started:1000"
    done = reconcile.apply(api, plan, Repo(), "123", "trunk")
    assert done[0] == "started the E2E run: alpha, beta" and len(done) == 5
    assert api.calls.index("POST /repos/o/r/actions/workflows/e2e.yml/dispatches") < api.calls.index(
        "POST /repos/o/r/check-runs"
    ), "the run is started before a check says it was"
    assert reconcile.apply(api, plan, Repo(), "123", "trunk")[1:] == (), "the second time every check is kept"


def test_a_run_started_a_moment_ago_is_not_started_again_and_a_lost_one_is(policy: Any) -> None:
    api = Api()
    api.own = [
        {"id": 5, "name": "E2E", "status": "in_progress", "external_id": "started:1000", "output": {"title": "x"}}
    ]
    plan = look(api, policy, now=1000 + 599)
    assert plan.start == () and checks_of(plan)["E2E"] == ("in_progress", "", "starting the E2E run")
    assert plan.checks[0].external_id == "started:1000", "the mark is kept, not moved"
    assert look(api, policy, now=1000 + 601).start == ("alpha", "beta"), "after ten minutes without a run"


def test_once_there_is_a_run_its_jobs_are_the_truth(policy: Any) -> None:
    api = Api()
    api.e2e_runs = [
        {"id": 40, "display_title": f"Autopilot E2E · #7 · {SHA}", "status": "in_progress", "html_url": "https://r/40"},
        {"id": 41, "display_title": f"Autopilot E2E · #8 · {SHA}", "status": "completed"},  # another pull request
    ]
    api.e2e_jobs = {40: [job("verify"), job("alpha", conclusion="failure"), job("beta", "in_progress", None),
                         job("gamma", conclusion="skipped")]}  # fmt: skip
    plan = look(api, policy, action=Action.WAIT_APPROVAL)
    assert plan.start == ()
    assert checks_of(plan) == {
        "E2E": ("completed", "failure", "failed: alpha"),
        "CI Autopilot": ("completed", "failure", "E2E failed"),
        "E2E / Alpha": ("completed", "failure", "Failure"),
        "E2E / Beta": ("in_progress", "", "In progress"),
    }
    assert plan.checks[0].url == "https://r/40"


@pytest.mark.parametrize(
    ("jobs", "status", "expected"),
    [
        ([job("verify", conclusion="failure")], "completed", "failed"),
        ([job("verify"), job("alpha")], "completed", "passed"),
        ([job("verify"), job("alpha"), job("beta", "queued", None)], "in_progress", "running"),
        ([job("verify")], "in_progress", "running"),
        ([job("verify"), job("alpha", conclusion="skipped")], "completed", "failed"),  # ended and ran nothing
        ([job("verify"), job("alpha", conclusion="cancelled")], "completed", "failed"),
    ],
)
def test_the_state_of_an_e2e_run(jobs: list[dict[str, Any]], status: str, expected: str) -> None:
    run = reconcile.E2eRun(1, status, "", "", {j["name"]: (j["status"], j["conclusion"] or "", "") for j in jobs})
    assert reconcile.run_state(run)[0] == expected


def test_an_e2e_run_whose_jobs_github_cannot_answer_is_read_from_the_check_runs_of_its_commit() -> None:
    head = "e" * 40

    class Shaky:
        def request(
            self, method: str, path: str, *, params: Mapping[str, str] | None = None, body: Any = None
        ) -> Response:
            if path == "/repos/o/r/actions/workflows/e2e.yml/runs":
                runs = [{"id": 90, "display_title": "Autopilot E2E · #7", "status": "in_progress", "head_sha": head}]
                return Response(200, {"workflow_runs": runs}, {})
            if path == "/repos/o/r/actions/runs/90/jobs":
                return Response(502, {}, {})
            assert path == f"/repos/o/r/commits/{head}/check-runs", path
            return Response(200, {"check_runs": [check_of_run(90, "alpha"), check_of_run(91, "beta", "failure")]}, {})

    found = reconcile.find_run(Shaky(), "o/r", "e2e.yml", lambda title: "#7" in title)  # type: ignore[arg-type]
    assert found is not None and found.id == 90
    assert list(found.jobs) == ["alpha"], "the jobs of this run only"


def test_a_closed_pull_request_gets_nothing(policy: Any) -> None:
    api = Api()
    plan = look(api, policy, action=Action.SKIP_CLOSED, state="closed")
    assert plan.checks == () and plan.start == () and reconcile.apply(api, plan, Repo(), "123", "trunk") == ()
    assert api.calls == []


def gone_branch(state: str) -> tuple[Api, Any]:
    api = Api()
    api.pull = {"state": state, "title": "OSAC-1: x", "labels": [], "head": {"sha": SHA}, "draft": False}

    def fetch(_client: Any, _policy: Any, _repo: str, _number: int, *, org_client: Any) -> Inputs:
        raise GitHubError(404, "GET /repos/o/r/branches/release-0.5")

    return api, fetch


def test_a_closed_pull_request_whose_base_branch_is_gone_is_closed_not_an_error(policy: Any) -> None:
    api, fetch = gone_branch("closed")
    plan = reconcile.reconcile(api, "o/r", 7, policy, Repo(), app_id="123", fetch=fetch)  # type: ignore[arg-type]
    assert plan.head_sha == SHA and plan.checks == () and plan.start == ()
    assert plan.decision == Action.SKIP_CLOSED.value and not plan.open


def test_an_open_pull_request_whose_base_branch_cannot_be_read_is_still_an_error(policy: Any) -> None:
    api, fetch = gone_branch("open")
    with pytest.raises(GitHubError, match="404"):
        reconcile.reconcile(api, "o/r", 7, policy, Repo(), app_id="123", fetch=fetch)  # type: ignore[arg-type]


def test_a_failure_that_is_not_a_missing_branch_is_not_taken_for_a_closed_pull_request(policy: Any) -> None:
    api, _ = gone_branch("closed")

    def fetch(_client: Any, _policy: Any, _repo: str, _number: int, *, org_client: Any) -> Inputs:
        raise GitHubError(502, "GET /repos/o/r/pulls/7")

    with pytest.raises(GitHubError, match="502"):
        reconcile.reconcile(api, "o/r", 7, policy, Repo(), app_id="123", fetch=fetch)  # type: ignore[arg-type]
    assert "GET /repos/o/r/pulls/7" not in api.calls, "the pull request is not read again for another failure"


def test_a_start_that_github_refuses_writes_no_check(policy: Any) -> None:
    api = Api()
    api.dispatch_status = 422
    with pytest.raises(GitHubError):
        reconcile.apply(api, look(api, policy), Repo(), "123", "trunk")
    assert "POST /repos/o/r/check-runs" not in api.calls


@pytest.mark.parametrize(
    ("method", "path", "allowed"),
    [
        ("GET", "/repos/o/r/pulls/7", True),
        ("POST", "/repos/o/r/check-runs", True),
        ("PATCH", "/repos/o/r/check-runs/12", True),
        ("POST", "/repos/o/r/actions/workflows/e2e.yml/dispatches", True),
        ("POST", "/repos/o/r/actions/jobs/9/rerun", True),
        ("POST", "/repos/o/r/actions/runs/9/cancel", True),
        ("PUT", "/repos/o/r/pulls/7/merge", False),
        ("POST", "/repos/o/r/pulls/7/reviews", False),
        ("POST", "/repos/o/r/issues/7/comments", True),
        ("PATCH", "/repos/o/r/issues/comments/9", True),
        ("DELETE", "/repos/o/r/issues/comments/9", False),
        ("PATCH", "/repos/o/r/issues/7", False),
        ("PUT", "/repos/o/r/issues/7/lock", False),
        ("POST", "/repos/o/r/issues/7/labels", False),
        ("POST", "/repos/o/r/issues/7/assignees", False),
        ("PUT", "/repos/o/r/contents/README.md", False),
        ("DELETE", "/repos/o/r/actions/runs/9", False),
        ("POST", "/repos/o/r/check-runs/../pulls/7/merge", False),
        ("POST", "/graphql", False),
    ],
)
def test_the_service_may_only_write_checks_and_start_or_stop_runs(method: str, path: str, allowed: bool) -> None:
    from osac_ci.service.writer import Allowed, RefusedWrite

    sent: list[str] = []

    class Any200:
        def request(self, m: str, p: str, **_: Any) -> Response:
            sent.append(f"{m} {p}")
            return Response(200, {}, {})

    writer = Allowed(Any200())
    if allowed:
        assert writer.request(method, path).status == 200 and sent == [f"{method} {path}"]
    else:
        with pytest.raises(RefusedWrite):
            writer.request(method, path)
        assert sent == [], "refused before it leaves the process"


def test_a_check_is_changed_only_when_it_differs() -> None:
    from osac_ci.service.writer import Check, Existing, differs

    have = Existing(1, "completed", "success", "Passed", "https://u", "", "")
    assert not differs(Check("x", "completed", "success", "Passed"), have), "no link wanted: the old one is fine"
    assert differs(Check("x", "completed", "failure", "Passed"), have)
    assert differs(Check("x", "in_progress", "", "Passed"), have)
    assert differs(Check("x", "completed", "success", "Other"), have)
    assert differs(Check("x", "completed", "success", "Passed", url="https://v"), have)
    assert not differs(Check("x", "in_progress", "success", "T"), Existing(1, "in_progress", "", "T", "", "", ""))


def test_a_run_whose_verify_job_refused_the_commit_fails_at_once_and_says_why() -> None:
    jobs = {"verify": ("completed", "failure", ""), "alpha": ("queued", "", "")}  # the run has not ended yet
    state, why = reconcile.run_state(reconcile.E2eRun(1, "in_progress", "", "", jobs))
    assert state == "failed" and "refused the commit" in why


def test_a_repository_without_the_e2e_workflow_has_no_run() -> None:
    class NoWorkflow:
        def request(self, method: str, path: str, **_: Any) -> Response:
            return Response(404, {"message": "Not Found"}, {})

    assert reconcile.e2e_run(NoWorkflow(), "o/r", 7, SHA, "e2e.yml") is None  # type: ignore[arg-type]

    class Broken:
        def request(self, method: str, path: str, **_: Any) -> Response:
            return Response(502, {}, {})

    with pytest.raises(GitHubError):
        reconcile.e2e_run(Broken(), "o/r", 7, SHA, "e2e.yml")  # type: ignore[arg-type]


# the merge queue -----------------------------------------------------------------------------------------------------

ENTRY = "e" * 40
BASE = "b" * 40


class QueueApi(Api):
    """Api, plus the merge queue, the comparison of an entry and the runs of an entry."""

    def __init__(self) -> None:
        super().__init__()
        self.entries: list[tuple[str, int]] = [(ENTRY, 7)]
        self.files: list[str] = ["src/a.go"]
        self.queue_ci: list[dict[str, Any]] = []  # runs of ci.yml for the entry (merge_group)
        self.cancelled: list[int] = []

    def request(self, method: str, path: str, *, params: Mapping[str, str] | None = None, body: Any = None) -> Response:
        if method == "POST" and path == "/graphql":
            self.calls.append("POST /graphql")
            nodes = [{"headCommit": {"oid": s}, "baseCommit": {"oid": BASE}, "pullRequest": {"number": n}}
                     for s, n in self.entries]  # fmt: skip
            return Response(200, {"data": {"repository": {"mergeQueue": {"entries": {"nodes": nodes}}}}}, {})
        if method == "GET" and path == f"/repos/o/r/compare/{BASE}...{ENTRY}":
            return Response(200, {"files": [{"filename": f} for f in self.files]}, {})
        if path == "/repos/o/r/actions/workflows/ci.yml/runs" and (params or {}).get("head_sha") == ENTRY:
            wanted = (params or {}).get("event")
            runs = [r for r in self.queue_ci if wanted is None or r.get("event", "merge_group") == wanted]
            return Response(200, {"workflow_runs": runs}, {})
        if method == "GET" and path.endswith("/jobs") and int(path.split("/")[-2]) in {r["id"] for r in self.queue_ci}:
            return Response(200, {"jobs": self.ci_jobs}, {})
        if method == "GET" and path == f"/repos/o/r/commits/{ENTRY}/check-runs":
            return Response(200, {"check_runs": self.own}, {})
        if method == "POST" and path.endswith("/cancel"):
            self.cancelled.append(int(path.split("/")[-2]))
            return Response(202, {}, {})
        return super().request(method, path, params=params, body=body)


def look_entry(api: QueueApi, policy: Any, now: float = 1000.0) -> Any:
    from osac_ci.service import queue

    return queue.reconcile_entry(api, "o/r", ENTRY, policy, Repo(), app_id="123", branch="trunk", now=lambda: now)  # type: ignore[arg-type]


def test_a_queue_entry_starts_its_own_e2e_run_for_the_suites_its_change_needs(policy: Any) -> None:
    from osac_ci.service import queue

    api = QueueApi()
    api.queue_ci = [{"id": 70, "event": "merge_group", "status": "in_progress"}]
    api.ci_jobs = []
    plan = look_entry(api, policy)
    assert plan.present and plan.number == 7 and plan.start == ("alpha", "beta")
    assert {c.name: (c.status, c.title) for c in plan.checks} == {
        "E2E": ("in_progress", "starting: alpha, beta"),
        "CI Autopilot": ("in_progress", "waiting for CI and E2E"),
    }
    sent: list[tuple[str, Any]] = []

    class Recorder(QueueApi):
        def request(self, method: str, path: str, *, params: Any = None, body: Any = None) -> Response:
            if path.endswith("/dispatches"):
                sent.append((path, body))
            return api.request(method, path, params=params, body=body)

    done = queue.apply_entry(Recorder(), plan, Repo(), "123", "trunk")  # type: ignore[arg-type]
    assert done[0] == "started the queue E2E run: alpha, beta"
    assert sent == [("/repos/o/r/actions/workflows/e2e.yml/dispatches", {"ref": "trunk", "inputs": {
        "number": "7", "sha": ENTRY, "suites": '["alpha", "beta"]', "queue": "true"}})]  # fmt: skip


def test_an_entry_whose_change_needs_no_suite_passes_e2e_without_a_run(policy: Any) -> None:
    from osac_ci.policy import parse_policy

    docs_only = parse_policy(
        "version: 1\nrepo: o/r\npath_filters:\n  filters:\n    code: ['**', '!docs/**']\njobs:\n"
        '  alpha: {kind: e2e, check: "E2E / Alpha", suite: alpha, filters: [code]}\n'
    )
    api = QueueApi()
    api.files = ["docs/a.md"]
    api.queue_ci = [{"id": 70, "event": "merge_group", "status": "completed"}]
    plan = look_entry(api, docs_only)
    assert plan.start == () and plan.e2e == "passed" and plan.gate == "passed"
    api.files = []  # not known (a comparison too big): every suite runs
    assert look_entry(api, docs_only).start == ("alpha",)


def test_a_failed_entry_fails_its_gate_and_stops_its_runs(policy: Any) -> None:
    from osac_ci.service import queue

    api = QueueApi()
    api.queue_ci = [{"id": 70, "event": "merge_group", "status": "in_progress"}]
    api.ci_jobs = [job("unit", conclusion="failure"), job("lint", "in_progress", None)]
    api.e2e_runs = [{"id": 80, "display_title": f"Autopilot E2E queue · #7 · {ENTRY}", "status": "in_progress"}]
    api.e2e_jobs = {80: [job("verify"), job("alpha", "in_progress", None)]}
    plan = look_entry(api, policy)
    assert plan.gate == "failed" and sorted(plan.cancel) == [70, 80] and plan.start == ()
    queue.apply_entry(api, plan, Repo(), "123", "trunk")
    assert sorted(api.cancelled) == [70, 80]


def test_an_entry_that_left_the_queue_gets_nothing_written_and_its_runs_stopped(policy: Any) -> None:
    from osac_ci.service import queue

    api = QueueApi()
    api.entries = [("f" * 40, 8)]  # another entry; ours is gone
    api.queue_ci = [{"id": 70, "event": "merge_group", "status": "queued"}, {"id": 71, "status": "completed"}]
    api.e2e_runs = [{"id": 80, "display_title": f"Autopilot E2E queue · #7 · {ENTRY}", "status": "in_progress"}]
    api.e2e_jobs = {80: [job("verify")]}
    plan = look_entry(api, policy)
    assert not plan.present and plan.checks == () and sorted(plan.cancel) == [70, 80]
    done = queue.apply_entry(api, plan, Repo(), "123", "trunk")
    assert sorted(api.cancelled) == [70, 80] and "POST /repos/o/r/check-runs" not in api.calls and len(done) == 2


def test_the_e2e_run_of_an_entry_is_the_truth_once_it_exists(policy: Any) -> None:
    api = QueueApi()
    api.queue_ci = [{"id": 70, "event": "merge_group", "status": "completed"}]
    api.e2e_runs = [{"id": 80, "display_title": f"Autopilot E2E queue · #7 · {ENTRY}", "status": "completed"},
                    {"id": 81, "display_title": f"Autopilot E2E · #7 · {ENTRY}", "status": "completed"}]  # fmt: skip
    api.e2e_jobs = {80: [job("verify"), job("alpha"), job("beta")]}
    plan = look_entry(api, policy)
    assert (plan.e2e, plan.gate, plan.start, plan.cancel) == ("passed", "passed", (), ())


def test_a_graphql_read_is_allowed_and_a_graphql_write_is_not() -> None:
    from osac_ci.service.writer import Allowed, RefusedWrite

    class Ok:
        def request(self, m: str, p: str, **_: Any) -> Response:
            return Response(200, {}, {})

    writer = Allowed(Ok())
    assert writer.request("POST", "/graphql", body={"query": "query { viewer { login } }"}).status == 200
    for text in ("mutation { mergePullRequest(input: {}) { clientMutationId } }",
                 "query { a } mutation { b }", "  MUTATION { x }", "{ viewer { login } }"):  # fmt: skip
        with pytest.raises(RefusedWrite):
            writer.request("POST", "/graphql", body={"query": text})
    with pytest.raises(RefusedWrite):
        writer.request("POST", "/graphql", body=None)


def test_a_comparison_cut_at_its_limit_runs_every_suite_and_another_entrys_run_is_not_ours(policy: Any) -> None:
    from osac_ci.policy import parse_policy

    one_area = parse_policy(
        "version: 1\nrepo: o/r\npath_filters:\n  filters:\n    code: ['src/**']\njobs:\n"
        '  alpha: {kind: e2e, check: "E2E / Alpha", suite: alpha, filters: [code]}\n'
    )
    api = QueueApi()
    api.files = [f"docs/{i}.md" for i in range(300)]  # GitHub's limit: the list may be cut, so it is not known
    api.queue_ci = [{"id": 70, "event": "merge_group", "status": "completed"}]
    assert look_entry(api, one_area).start == ("alpha",)
    api.files = ["src/a.go"]
    api.e2e_runs = [{"id": 80, "display_title": f"Autopilot E2E queue · #8 · {'f' * 40}", "status": "completed"}]
    api.e2e_jobs = {80: [job("verify"), job("alpha")]}
    assert look_entry(api, one_area).start == ("alpha",), "the run of another entry says nothing about this one"


QUEUE_BRANCH = f"gh-readonly-queue/main/pr-12-{'b' * 40}"


@pytest.mark.parametrize(
    ("event", "item"),
    [
        ("workflow_run", {"head_sha": SHA, "head_branch": QUEUE_BRANCH, "pull_requests": []}),
        ("workflow_job", {"head_sha": SHA, "head_branch": QUEUE_BRANCH, "run_id": 55, "conclusion": "failure"}),
        ("check_suite", {"head_sha": SHA, "head_branch": QUEUE_BRANCH, "pull_requests": []}),
        ("check_run", {"head_sha": SHA, "check_suite": {"head_branch": QUEUE_BRANCH}, "pull_requests": []}),
    ],
)  # fmt: skip
def test_a_delivery_of_a_queue_branch_is_a_look_at_the_entry(
    event: str, item: dict[str, Any], said: list[dict[str, Any]]
) -> None:
    gh = Gh()
    service = make(said, gh)
    assert deliver(service, event, {**repo(**{event: item}), "action": "completed"}) == 202
    assert service.dirty.take(0) == ("entry", "o/r", SHA)
    assert gh.calls == [], "the branch says it: nothing is asked"
    assert service.dirty.take(0.01) is None


@pytest.mark.parametrize("branch", ["trunk", "fix/gh-readonly-queue/x", None])
def test_a_commit_of_no_pull_request_off_the_queue_branches_is_no_entry(
    branch: str | None, said: list[dict[str, Any]]
) -> None:
    """Found live: the tip of the default branch was looked at as an entry for every workflow that ran on it."""
    service = make(said, Gh())
    suite = {"head_sha": SHA, "head_branch": branch, "pull_requests": []}
    assert deliver(service, "check_suite", {**repo(check_suite=suite), "action": "completed"}) == 202
    key = service.dirty.take(0)
    assert key == ("sha", "o/r", SHA)
    service.handle(key)
    service.dirty.done(key)
    assert service.dirty.take(0.01) is None
    assert said[-1] == {"kind": "found", "repo": "o/r", "sha": SHA[:12], "prs": []}


def test_a_delivery_of_a_queue_branch_that_names_its_pull_request_looks_at_that() -> None:
    suite = {"head_sha": SHA, "head_branch": QUEUE_BRANCH, "pull_requests": [{"number": 3}]}
    assert webhook.target_of("check_suite", repo(check_suite=suite)) == webhook.Target("o/r", (3,))


@pytest.mark.parametrize(("conclusion", "looked"), [("success", False), ("skipped", False), ("failure", True)])
def test_only_a_job_of_a_queue_entry_that_decides_something_is_looked_at(
    conclusion: str, looked: bool, said: list[dict[str, Any]]
) -> None:
    service = make(said, Gh())
    job_of = {"head_sha": SHA, "head_branch": QUEUE_BRANCH, "run_id": 55, "conclusion": conclusion}
    deliver(service, "workflow_job", {**repo(workflow_job=job_of), "action": "completed"})
    assert service.dirty.take(0.01) == (("entry", "o/r", SHA) if looked else None)


# the lookups that stand in for a list of runs that is behind --------------------------------------------------------

NOW = 1_800_000_000.0


def stamp(ago: float) -> str:
    return datetime.fromtimestamp(NOW - ago, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class PagedChecks:
    """A commit with many check runs, newest first, a hundred to a page, as GitHub lists them."""

    def __init__(self, checks: list[dict[str, Any]]) -> None:
        self.checks = checks
        self.pages: list[int] = []

    def request(self, method: str, path: str, *, params: Mapping[str, str] | None = None, body: Any = None) -> Response:
        assert path == f"/repos/o/r/commits/{SHA}/check-runs", path
        asked = dict(params or {})
        assert (asked["app_id"], asked["filter"], asked["per_page"]) == ("15368", "latest", "100")
        page = int(asked["page"])
        self.pages.append(page)
        return Response(200, {"check_runs": self.checks[(page - 1) * 100 : page * 100]}, {})


def aged(count: int, ago: float | None) -> list[dict[str, Any]]:
    return [{"name": f"c{i}", "started_at": None if ago is None else stamp(ago)} for i in range(count)]


@pytest.mark.parametrize(
    ("checks", "pages", "read"),
    [
        (aged(40, 10), 1, 40),  # one page: all of it, however old
        (aged(40, 99_999), 1, 40),
        (aged(150, 10), 2, 150),
        (aged(150, 10) + aged(500, 7200), 3, 300),  # stops at the first page that is all older than an hour
        (aged(300, 3500) + aged(10, 7200), 4, 310),
        (aged(250, None), 3, 250),  # no start time is not taken for old
        (aged(6000, 10), 50, 5000),  # more than the page limit: what was read, not an error
    ],
)
def test_the_checks_of_a_commit_are_read_as_far_back_as_they_are_recent(
    checks: list[dict[str, Any]], pages: int, read: int
) -> None:
    api = PagedChecks(checks)
    found = reconcile.recent_checks(api, "o/r", SHA, now=lambda: NOW)  # type: ignore[arg-type]
    assert (api.pages, len(found)) == (list(range(1, pages + 1)), read)
    assert found == checks[:read]


class BusyCommit(RunsApi):
    """The runs are not in the list, and the commit has more check runs than the page limit allows."""

    def request(self, method: str, path: str, *, params: Mapping[str, str] | None = None, body: Any = None) -> Response:
        if path != f"/repos/o/r/commits/{SHA}/check-runs":
            return super().request(method, path, params=params, body=body)
        page = int((params or {})["page"])
        return Response(200, {"check_runs": self.checks[(page - 1) * 100 : page * 100]}, {})


def test_a_busy_commit_still_shows_the_ci_run_that_just_started() -> None:
    api = BusyCommit([], {})
    other = {"name": "scan", "status": "completed", "conclusion": "success", "html_url": "https://example.com/x"}
    api.checks = [check("unit", 55, "in_progress", None)] + [other] * 6000
    api.by_id = {55: {"id": 55, "path": ".github/workflows/ci.yml", "event": "merge_group", "status": "in_progress"}}
    state = reconcile.ci_state(api, "o/r", SHA, "ci.yml")  # type: ignore[arg-type]
    assert (state.state, state.run_id) == ("running", 55)


class BusyMain(Api):
    """The default branch's head commit has more check runs than the page limit allows."""

    def request(self, method: str, path: str, *, params: Mapping[str, str] | None = None, body: Any = None) -> Response:
        if method != "GET" or path != f"/repos/o/r/commits/{MAIN}/check-runs":
            return super().request(method, path, params=params, body=body)
        page = int((params or {})["page"])
        return Response(200, {"check_runs": self.main_checks[(page - 1) * 100 : page * 100]}, {})


def test_a_busy_default_branch_still_shows_the_e2e_run_that_was_just_started() -> None:
    api = BusyMain()
    title = f"Autopilot E2E · #7 · {SHA}"
    other = {"name": "scan", "status": "completed", "conclusion": "success", "html_url": "https://example.com/x"}
    api.main_checks = [check("alpha", 90, "in_progress", None)] + [other] * 6000
    api.run_by_id = {90: {"id": 90, "event": "workflow_dispatch", "path": ".github/workflows/e2e.yml",
                          "display_title": title, "status": "in_progress", "html_url": "https://r/90"}}  # fmt: skip
    run = reconcile.e2e_run(api, "o/r", 7, SHA, "e2e.yml")  # type: ignore[arg-type]
    assert run is not None and run.id == 90 and set(run.jobs) == {"alpha"}


def test_the_stand_in_for_a_runs_jobs_still_refuses_a_list_it_cannot_read_whole() -> None:
    """A part of one run's jobs could call it passed with a failed one left out."""
    api = BusyShakyCommit([], {})
    api.checks = [check_of_run(55, "unit")] * 6000
    with pytest.raises(GitHubError, match="too many pages"):
        reconcile.run_jobs(api, "o/r", SHA, 55)  # type: ignore[arg-type]


class BusyShakyCommit(BusyCommit):
    def request(self, method: str, path: str, *, params: Mapping[str, str] | None = None, body: Any = None) -> Response:
        if path.endswith("/jobs"):
            return Response(502, {}, {})
        return super().request(method, path, params=params, body=body)


# a run must cover the suites the change needs -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("jobs", "status", "required", "expected"),
    [
        ([job("verify"), job("gamma")], "completed", ("alpha", "gamma"), "failed"),  # alpha never ran
        ([job("verify"), job("alpha", conclusion="skipped"), job("gamma")], "completed", ("alpha", "gamma"), "failed"),
        ([job("verify"), job("alpha"), job("gamma")], "completed", ("alpha", "gamma"), "passed"),
        ([job("verify"), job("gamma")], "in_progress", ("alpha", "gamma"), "running"),  # may still come
        ([job("verify"), job("alpha"), job("beta")], "completed", ("alpha",), "passed"),  # extra suites are fine
        ([job("verify"), job("gamma")], "completed", (), "passed"),  # nothing known to require: as before
    ],
)
def test_a_run_passes_only_when_every_required_suite_ran_and_passed(
    jobs: list[dict[str, Any]], status: str, required: tuple[str, ...], expected: str
) -> None:
    run = reconcile.E2eRun(1, status, "", "", {j["name"]: (j["status"], j["conclusion"] or "", "") for j in jobs})
    state, why = reconcile.run_state(run, required)
    assert state == expected
    if expected == "failed":
        assert "did not run" in why and "alpha" in why


def test_a_later_partial_dispatch_does_not_replace_the_run_that_has_every_suite(policy: Any) -> None:
    api = Api()
    title = f"Autopilot E2E · #7 · {SHA}"
    api.e2e_runs = [
        {"id": 41, "display_title": title, "status": "completed", "conclusion": "success"},  # a partial one, by hand
        {"id": 40, "display_title": title, "status": "completed", "conclusion": "success"},  # the service's full run
    ]
    api.e2e_jobs = {40: [job("verify"), job("alpha"), job("beta")], 41: [job("verify"), job("gamma")]}
    plan = look(api, policy, action=Action.ALREADY_PASSED)
    assert plan.e2e == "passed" and plan.checks[0].title == "passed: alpha, beta"
    api.e2e_jobs[40] = [job("verify"), job("alpha")]  # no run covers alpha and beta: the newest says what is missing
    plan = look(api, policy, action=Action.ALREADY_PASSED)
    assert plan.e2e == "failed" and "did not run: alpha, beta" in plan.checks[0].title


def test_a_queue_entry_with_a_run_that_skipped_a_needed_suite_does_not_pass(policy: Any) -> None:
    api = QueueApi()
    api.queue_ci = [{"id": 70, "event": "merge_group", "status": "completed"}]
    api.e2e_runs = [{"id": 80, "display_title": f"Autopilot E2E queue · #7 · {ENTRY}", "status": "completed"}]
    api.e2e_jobs = {80: [job("verify"), job("alpha", conclusion="skipped"), job("beta")]}  # only beta ran
    plan = look_entry(api, policy)
    assert plan.e2e == "failed" and plan.gate == "failed" and "did not run: alpha" in plan.e2e_why


def test_a_run_that_is_still_going_says_what_it_waits_for_and_a_skipped_job_does_not_cover(policy: Any) -> None:
    going = reconcile.E2eRun(
        1, "in_progress", "", "", {"verify": ("completed", "success", ""), "gamma": ("queued", "", "")}
    )
    assert reconcile.run_state(going, ("alpha", "gamma")) == ("running", "running: gamma")
    waiting = reconcile.E2eRun(1, "in_progress", "", "", {"verify": ("completed", "success", "")})
    assert reconcile.run_state(waiting, ("alpha",)) == ("running", "waiting for alpha")
    skipped = reconcile.E2eRun(2, "completed", "", "", {"alpha": ("completed", "skipped", "")})
    assert not reconcile.covers(skipped, ("alpha",)) and reconcile.covers(skipped, ())


def check(name: str, run_id: int, status: str = "completed", conclusion: str | None = "success") -> dict[str, Any]:
    return {"name": name, "status": status, "conclusion": conclusion,
            "html_url": f"https://github.com/o/r/actions/runs/{run_id}/job/{abs(hash(name)) % 1000}"}  # fmt: skip


def test_a_run_the_list_does_not_show_yet_is_read_from_the_jobs_on_the_commit() -> None:
    """Found live: a merge queue entry's CI run is not in the workflow's list for minutes, while its jobs are."""
    api = RunsApi([], {})
    api.checks = [check("lint", 55), check("unit", 55, "in_progress", None), check("CI", 55, "queued", None)]
    api.by_id = {55: {"id": 55, "path": ".github/workflows/ci.yml", "event": "merge_group", "status": "in_progress"}}
    state = reconcile.ci_state(api, "o/r", SHA, "ci.yml", "CI")  # type: ignore[arg-type]
    assert (state.state, state.run_id, state.passed, state.running) == ("running", 55, 1, ("unit",))
    api.checks[1] = check("unit", 55, "completed", "failure")
    assert reconcile.ci_state(api, "o/r", SHA, "ci.yml", "CI").failed == ("unit",)  # type: ignore[arg-type]


def test_jobs_of_another_workflow_or_run_are_not_the_ci(tmp_path: Path) -> None:
    api = RunsApi([], {})
    api.checks = [check("scan", 60), check("lint", 55)]
    api.by_id = {
        60: {"id": 60, "path": ".github/workflows/codeql.yml", "event": "pull_request", "status": "completed"},
        55: {"id": 55, "path": ".github/workflows/ci.yml", "event": "pull_request", "status": "completed"},
    }
    assert reconcile.ci_state(api, "o/r", SHA, "ci.yml").run_id == 55  # type: ignore[arg-type]
    api.by_id[55]["event"] = "push"  # a run of the same workflow that is not a pull request's or an entry's
    assert reconcile.ci_state(api, "o/r", SHA, "ci.yml").state == "none"  # type: ignore[arg-type]
    api.by_id[55]["event"] = "pull_request"
    api.by_id[55]["path"] = ".github/workflows/other.yml"
    assert reconcile.ci_state(api, "o/r", SHA, "ci.yml").state == "none"  # type: ignore[arg-type]
    api.checks = [{"name": "x", "status": "completed", "conclusion": "success", "html_url": "https://example.com/x"}]
    assert reconcile.ci_state(api, "o/r", SHA, "ci.yml").state == "none"  # type: ignore[arg-type]


def test_a_dispatched_run_the_list_does_not_show_yet_is_found_on_the_default_branch(policy: Any) -> None:
    """Found live: the list of runs was minutes behind for a run just dispatched, and the service started another."""
    api = Api()
    title = f"Autopilot E2E · #7 · {SHA}"

    def job_check(name: str, run_id: int, status: str = "completed", conclusion: str = "success") -> dict[str, Any]:
        return {"name": name, "status": status, "conclusion": conclusion,
                "html_url": f"https://github.com/o/r/actions/runs/{run_id}/job/{len(name)}"}  # fmt: skip

    api.main_checks = [job_check("verify", 90), job_check("alpha", 90, "in_progress", ""), job_check("x", 91)]
    api.run_by_id = {
        90: {"id": 90, "event": "workflow_dispatch", "path": ".github/workflows/e2e.yml", "display_title": title,
             "status": "in_progress", "html_url": "https://r/90"},
        91: {"id": 91, "event": "workflow_dispatch", "path": ".github/workflows/e2e.yml",
             "display_title": f"Autopilot E2E · #8 · {SHA}", "status": "completed"},
    }  # fmt: skip
    run = reconcile.e2e_run(api, "o/r", 7, SHA, "e2e.yml")  # type: ignore[arg-type]
    assert run is not None and run.id == 90 and run.status == "in_progress" and set(run.jobs) == {"verify", "alpha"}
    plan = look(api, policy, action=Action.WAIT_APPROVAL)
    assert plan.start == () and checks_of(plan)["E2E"][0] == "in_progress", "not started a second time"
    api.run_by_id[90]["path"] = ".github/workflows/other.yml"  # another workflow's run of the same name is not ours
    assert reconcile.e2e_run(api, "o/r", 7, SHA, "e2e.yml") is None  # type: ignore[arg-type]
    api.run_by_id[90].update(path=".github/workflows/e2e.yml", event="push")
    assert reconcile.e2e_run(api, "o/r", 7, SHA, "e2e.yml") is None  # type: ignore[arg-type]


def test_a_dispatched_run_is_found_after_a_merge_moved_the_head_of_the_default_branch() -> None:
    """The jobs of a run are checks of the commit it was dispatched on; a merge a minute later is the new head."""
    api = Api()
    title = f"Autopilot E2E · #7 · {SHA}"
    before, older = "e" * 40, "f" * 40
    api.main_checks = []  # nothing of ours on the new head
    api.older_tips = {
        before: [{"name": "alpha", "status": "in_progress", "conclusion": "",
                  "html_url": "https://github.com/o/r/actions/runs/90/job/1"}],
        older: [],
    }  # fmt: skip
    api.run_by_id = {90: {"id": 90, "event": "workflow_dispatch", "path": ".github/workflows/e2e.yml",
                          "display_title": title, "status": "in_progress", "html_url": "https://r/90"}}  # fmt: skip
    run = reconcile.e2e_run(api, "o/r", 7, SHA, "e2e.yml")  # type: ignore[arg-type]
    assert run is not None and run.id == 90 and set(run.jobs) == {"alpha"}
    # only the newest few commits are searched: a run further back is not reached
    far = [
        {
            "name": "alpha",
            "status": "queued",
            "conclusion": "",
            "html_url": "https://github.com/o/r/actions/runs/90/job/1",
        }
    ]
    api.older_tips = {"e" * 40: [], "a" * 40: [], "b" * 40: far}
    assert reconcile.e2e_run(api, "o/r", 7, SHA, "e2e.yml") is None  # type: ignore[arg-type]


def test_a_check_that_goes_back_to_running_is_a_new_check_run_and_a_finished_one_is_changed_in_place() -> None:
    """Found in a drill: a re-run turned a failed check in progress, but it kept its failure conclusion."""
    from osac_ci.service.writer import Check, Existing, put_check

    sent: list[tuple[str, str]] = []

    class C:
        def request(self, method: str, path: str, **_: Any) -> Response:
            sent.append((method, path))
            return Response(201, {}, {})

    done = Existing(5, "completed", "failure", "failed: alpha", "", "", "")
    assert put_check(C(), "o/r", SHA, Check("E2E", "in_progress", "", "running: alpha"), done) == "created"  # type: ignore[arg-type]
    assert sent == [("POST", "/repos/o/r/check-runs")]
    sent.clear()
    assert put_check(C(), "o/r", SHA, Check("E2E", "completed", "success", "passed"), done) == "updated"  # type: ignore[arg-type]
    assert sent == [("PATCH", "/repos/o/r/check-runs/5")]
    sent.clear()
    going = Existing(6, "in_progress", "", "starting", "", "", "")
    assert put_check(C(), "o/r", SHA, Check("E2E", "in_progress", "", "running"), going) == "updated"  # type: ignore[arg-type]
    assert sent == [("PATCH", "/repos/o/r/check-runs/6")]


def test_the_checks_the_service_writes_are_not_requirements_the_e2e_waits_for(policy: Any) -> None:
    """Found in a drill: the failed gate, a required check, held the E2E back from a re-run for good."""
    from osac_ci.compare import Requirement

    seen: list[tuple[str, ...]] = []

    def fetch(_client: Any, _policy: Any, _repo: str, _number: int, *, org_client: Any) -> Inputs:
        from dataclasses import replace

        return replace(
            inputs(), cheap=(Requirement("CI Autopilot", None), Requirement("E2E", None), Requirement("lint", None))
        )

    def decide_fn(i: Inputs) -> Decision:
        seen.append(tuple(r.context for r in i.cheap))
        return decision(Action.WAIT_APPROVAL)

    reconcile.reconcile(Api(), "o/r", 7, policy, Repo(), app_id="123", fetch=fetch, decide_fn=decide_fn)  # type: ignore[arg-type]
    assert seen == [("lint",)], "another repository's required checks still count"


def test_a_push_stops_the_e2e_runs_of_the_older_commits_of_the_pull_request(policy: Any) -> None:
    api = Api()
    old, other = "9" * 40, "8" * 40
    api.e2e_runs = [
        {"id": 51, "display_title": f"Autopilot E2E · #7 · {old}", "status": "in_progress"},  # stale: stop it
        {"id": 52, "display_title": f"Autopilot E2E · #7 · {old}", "status": "completed"},  # ended: nothing to stop
        {"id": 53, "display_title": f"Autopilot E2E · #8 · {old}", "status": "in_progress"},  # another pull request
        {"id": 54, "display_title": f"Autopilot E2E · #7 · {SHA}", "status": "in_progress"},  # the head's own run
        {"id": 55, "display_title": f"Autopilot E2E queue · #7 · {other}", "status": "in_progress"},  # a queue entry
        {"id": 56, "display_title": "something else", "status": "in_progress"},
    ]
    api.e2e_jobs = {54: [job("verify"), job("alpha", "in_progress", None)]}
    plan = look(api, policy, action=Action.WAIT_APPROVAL)
    assert plan.cancel == (51,)
    sent: list[str] = []

    class Recorder(Api):
        def request(self, method: str, path: str, **kw: Any) -> Response:
            if path.endswith("/cancel"):
                sent.append(path)
                return Response(202, {}, {})
            return api.request(method, path, **kw)

    done = reconcile.apply(Recorder(), plan, Repo(), "123", "trunk")
    assert sent == ["/repos/o/r/actions/runs/51/cancel"] and "cancelled the run 51 of an older commit" in done


def test_a_run_list_that_cannot_be_read_stops_nothing() -> None:
    class NoList:
        def request(self, method: str, path: str, **_: Any) -> Response:
            return Response(502, {}, {})

    assert reconcile.stale_runs(NoList(), "o/r", 7, SHA, "e2e.yml") == ()  # type: ignore[arg-type]


# the queue sweep and the Jira reference ----------------------------------------------------------------------------


def test_the_queue_sweep_marks_only_the_entries_and_a_failure_is_logged(said: list[dict[str, Any]]) -> None:
    gh = Gh([{"number": 4}])
    gh.entries = [SHA, "c" * 40]
    service = make(said, gh)
    service.sweep_queue()
    assert [service.dirty.take(0), service.dirty.take(0)] == [("entry", "o/r", SHA), ("entry", "o/r", "c" * 40)]
    assert service.dirty.take(0.01) is None, "the open pull requests are the other sweep's"
    broken = make(said, Gh(fail=True))
    broken.sweep_queue()
    assert said[-1]["kind"] == "error" and said[-1]["key"] == ["queue-sweep", "o/r"]


def test_the_queue_is_swept_every_minute_by_default_and_not_faster_than_fifteen_seconds() -> None:
    assert parse_config(CONFIG).queue_sweep_seconds == 60
    assert parse_config(CONFIG + "queue_sweep_seconds: 15\n").queue_sweep_seconds == 15
    with pytest.raises(ConfigError):
        parse_config(CONFIG + "queue_sweep_seconds: 5\n")


@pytest.mark.parametrize(
    ("mode", "pull", "expected"),
    [
        ("title", {"title": "OSAC-1234: a change"}, "passed"),
        ("title", {"title": "NO-ISSUE: a change"}, "passed"),
        ("title", {"title": "a change"}, "failed"),
        ("title", {"title": "[release-0.4] OSAC-1: x"}, "failed"),
        ("title", {}, "failed"),
        ("label", {"labels": [{"name": "jira/valid-reference"}], "title": "x"}, "passed"),
        ("label", {"labels": [{"name": "other"}], "title": "OSAC-1: x"}, "pending"),  # Prow may still set it
        ("label", {"labels": "not a list"}, "pending"),
    ],
)
def test_the_jira_reference_follows_the_title_or_the_label(mode: str, pull: dict[str, Any], expected: str) -> None:
    from osac_ci.policy import JiraReference

    assert reconcile.jira_state(pull, JiraReference(mode=mode))[0] == expected  # type: ignore[arg-type]


def on_branch(base: str, title: str, labels: tuple[str, ...] = ()) -> dict[str, Any]:
    return {"base": {"ref": base}, "title": title, "labels": [{"name": name} for name in labels]}


@pytest.mark.parametrize("mode", ["label", "title"])
@pytest.mark.parametrize(
    ("pull", "expected"),
    [
        # a release pull request: the prefix and the reference are in the title, Prow's label is neither needed nor read
        (on_branch("release-0.5", "[release-0.5] OSAC-1234: a change"), "passed"),
        (on_branch("release-0.5", "[release-0.5] NO-ISSUE: a change"), "passed"),
        (on_branch("release-0.5", "OSAC-1234: a change", ("jira/valid-reference",)), "failed"),  # no prefix
        (on_branch("release-0.5", "[release-0.4] OSAC-1234: a change"), "failed"),  # the wrong branch
        (on_branch("release-0.5", "[release-0.5] a change"), "failed"),  # no reference
        # any other branch: no prefix, and the reference is judged as before
        (on_branch("main", "[release-0.5] OSAC-1234: a change", ("jira/valid-reference",)), "failed"),
        # no branch to judge by: no verdict
        ({"title": "[release-0.5] OSAC-1234: a change"}, "pending"),
        ({"base": "release-0.5", "title": "[release-0.5] OSAC-1234: a change"}, "pending"),
    ],
)
def test_the_release_prefix_is_judged_from_the_branch_and_the_title(
    mode: str, pull: dict[str, Any], expected: str
) -> None:
    from osac_ci.policy import JiraReference

    assert reconcile.jira_state(pull, JiraReference(mode=mode, release_prefix=True))[0] == expected  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("mode", "pull", "expected"),
    [
        ("label", on_branch("main", "OSAC-1: x", ("jira/valid-reference",)), "passed"),
        ("label", on_branch("main", "OSAC-1: x"), "pending"),
        ("title", on_branch("main", "OSAC-1: x"), "passed"),
        ("title", on_branch("main", "x"), "failed"),
    ],
)
def test_a_pull_request_against_main_keeps_the_reference_rule_of_its_mode(
    mode: str, pull: dict[str, Any], expected: str
) -> None:
    from osac_ci.policy import JiraReference

    assert reconcile.jira_state(pull, JiraReference(mode=mode, release_prefix=True))[0] == expected  # type: ignore[arg-type]


def test_without_the_release_prefix_setting_a_release_title_is_judged_as_before() -> None:
    from osac_ci.policy import JiraReference

    pull = on_branch("release-0.5", "[release-0.5] OSAC-1: x")
    assert JiraReference().release_prefix is False
    assert reconcile.jira_state(pull, JiraReference(mode="title"))[0] == "failed"  # the prefix is not a key
    assert reconcile.jira_state(pull, JiraReference(mode="label"))[0] == "pending"


def test_what_is_wrong_with_the_title_is_what_the_line_and_the_gate_say() -> None:
    from osac_ci.policy import JiraReference

    state, why = reconcile.jira_state(on_branch("release-0.5", "OSAC-1: x"), JiraReference(release_prefix=True))
    assert state == "failed" and "[release-0.5]" in why
    assert reconcile.gate(reconcile.CiState("passed"), "passed", False, state, why) == ("failed", why)


@pytest.mark.parametrize(
    ("ci", "e2e", "jira", "expected"),
    [
        ("passed", "passed", None, ("passed", "CI and E2E passed")),
        ("passed", "passed", "passed", ("passed", "CI and E2E and Jira reference passed")),
        ("passed", "passed", "failed", ("failed", "no Jira reference in the title")),
        ("passed", "passed", "pending", ("pending", "waiting for Jira reference")),
        ("running", "passed", "passed", ("pending", "waiting for CI")),
    ],
)
def test_the_jira_reference_is_part_of_the_gate_only_when_the_policy_has_one(
    ci: str, e2e: str, jira: str | None, expected: tuple[str, str]
) -> None:
    assert reconcile.gate(reconcile.CiState(ci), e2e, False, jira) == expected


def test_a_pull_request_without_a_jira_reference_gets_a_failed_line_and_a_failed_gate() -> None:
    from osac_ci.policy import parse_policy

    with_jira = parse_policy(
        "version: 1\nrepo: o/r\njira_reference: {mode: title}\njobs:\n"
        '  alpha: {kind: e2e, check: "E2E / Alpha", suite: alpha}\n'
    )
    api = Api()
    api.pull = {"title": "no key here", "labels": []}  # type: ignore[attr-defined]
    plan = look(api, with_jira, action=Action.ALREADY_PASSED)
    assert checks_of(plan)["Jira reference"][:2] == ("completed", "failure")
    assert plan.gate == "failed" and "Jira" in plan.gate_why
    api.pull = {"title": "OSAC-7: fine", "labels": []}  # type: ignore[attr-defined]
    plan = look(api, with_jira, action=Action.ALREADY_PASSED)
    assert checks_of(plan)["Jira reference"][:2] == ("completed", "success")
    assert plan.gate == "passed" and plan.gate_why == "CI and E2E and Jira reference passed"
    plan = look(api, policy_without_jira(), action=Action.ALREADY_PASSED)
    assert "Jira reference" not in checks_of(plan)


def test_a_release_pull_request_without_its_prefix_gets_a_failed_line_that_says_what_to_write() -> None:
    from osac_ci.policy import parse_policy

    with_prefix = parse_policy(
        "version: 1\nrepo: o/r\njira_reference: {release_prefix: true}\njobs:\n"
        '  alpha: {kind: e2e, check: "E2E / Alpha", suite: alpha}\n'
    )
    api = Api()
    api.pull = {"title": "OSAC-7: fine on main", "labels": [], "base": {"ref": "release-0.5"}}  # type: ignore[attr-defined]
    plan = look(api, with_prefix, action=Action.ALREADY_PASSED)
    assert checks_of(plan)["Jira reference"][:2] == ("completed", "failure")
    assert plan.gate == "failed" and "[release-0.5]" in plan.gate_why
    api.pull = {"title": "[release-0.5] OSAC-7: fine", "labels": [], "base": {"ref": "release-0.5"}}  # type: ignore[attr-defined]
    plan = look(api, with_prefix, action=Action.ALREADY_PASSED)
    assert checks_of(plan)["Jira reference"][:2] == ("completed", "success")
    assert plan.gate == "passed"


def policy_without_jira() -> Any:
    from osac_ci.policy import parse_policy

    return parse_policy('version: 1\nrepo: o/r\njobs:\n  alpha: {kind: e2e, check: "E2E / Alpha", suite: alpha}\n')


# the panel of the gate -----------------------------------------------------------------------------------------------


def panel_of(plan: Any) -> str:
    return next(c.summary for c in plan.checks if c.name == "CI Autopilot")


def test_the_gate_carries_a_panel_of_what_it_is_made_of(policy: Any) -> None:
    plan = look(Api(), policy)
    panel = panel_of(plan)
    assert panel.startswith("### CI Autopilot: Waiting\n")
    assert "| E2E | Running | starting: alpha, beta |" in panel
    assert "| CI | Passed | 2 passed |" in panel
    assert "&nbsp;&nbsp;&nbsp;Alpha | Queued | Waiting for a runner |" in panel, "each suite under the E2E row"
    assert f"pull request #7, commit `{SHA[:12]}`" in panel
    assert "E2E run](" not in panel, "no run yet: no link"


def test_the_comment_of_the_plan_is_the_panel_of_the_gate(policy: Any) -> None:
    plan = look(Api(), policy)
    assert plan.comment and plan.comment == panel_of(plan)
    assert look(Api(), policy, state="closed").comment == "", "a closed pull request has none"


def test_the_panel_has_the_jira_row_only_when_the_policy_has_a_jira_line() -> None:
    from osac_ci.policy import parse_policy

    with_jira = parse_policy(
        "version: 1\nrepo: o/r\njira_reference: {mode: title}\njobs:\n"
        '  alpha: {kind: e2e, check: "E2E / Alpha", suite: alpha}\n'
    )
    api = Api()
    api.pull = {"title": "no key here", "labels": []}  # type: ignore[attr-defined]
    panel = panel_of(look(api, with_jira, action=Action.ALREADY_PASSED))
    assert "| Jira reference | Failed | No Jira reference: start the title with OSAC-1234: or NO-ISSUE: |" in panel
    assert "Jira reference" not in panel_of(look(Api(), policy_without_jira(), action=Action.ALREADY_PASSED))


def test_a_panel_that_changed_is_written_though_the_title_did_not_and_one_that_did_not_is_kept(policy: Any) -> None:
    from osac_ci.service.writer import Check, Existing, differs

    have = Existing(1, "in_progress", "", "waiting for E2E", "", "", "", "### one\n")
    assert not differs(Check("x", "in_progress", "", "waiting for E2E", "### one\n"), have)
    assert not differs(Check("x", "in_progress", "", "waiting for E2E", "### one"), have), (
        "a trailing newline is nothing"
    )
    assert differs(Check("x", "in_progress", "", "waiting for E2E", "### two\n"), have)
    assert not differs(Check("x", "in_progress", "", "waiting for E2E"), have), "a check with no panel is left as it is"


def test_the_service_rewrites_the_gate_when_only_its_panel_changed(policy: Any) -> None:
    api = Api()
    plan = look(api, policy, action=Action.ALREADY_PASSED)
    reconcile.apply(api, plan, Repo(), "123", "trunk")
    gate = next(c for c in api.own if c["name"] == "CI Autopilot")
    assert gate["output"]["summary"].startswith("### CI Autopilot")
    again = look(api, policy, action=Action.ALREADY_PASSED)
    assert reconcile.apply(api, again, Repo(), "123", "trunk") == (), "nothing changed: nothing written"
    gate["output"]["summary"] = "### an older panel"
    done = reconcile.apply(api, look(api, policy, action=Action.ALREADY_PASSED), Repo(), "123", "trunk")
    assert [d for d in done if "CI Autopilot" in d], "the panel was old: the gate is rewritten"


def test_the_panel_of_a_queue_entry_says_whose_it_is(policy: Any) -> None:
    api = QueueApi()
    api.queue_ci = [{"id": 70, "event": "merge_group", "status": "in_progress"}]
    api.ci_jobs = [job("unit", conclusion="failure"), job("lint", "in_progress", None)]
    plan = look_entry(api, policy)
    panel = next(c.summary for c in plan.checks if c.name == "CI Autopilot")
    assert "merge queue entry of pull request #" in panel and "| CI | Failed | failed: unit; running: lint |" in panel


def test_a_first_round_that_raises_does_not_end_the_thread_that_reads_it_again() -> None:
    """The cost, the capacity and the quarantine are read once at a start: a failure of that first read (a cut-off
    answer from Cost Explorer) once ended the thread and nothing read them again."""
    stop = threading.Event()
    said: list[dict[str, Any]] = []
    calls: list[int] = []

    def work() -> None:
        calls.append(1)
        if len(calls) == 1:
            raise http.client.IncompleteRead(b"")
        if len(calls) == 3:
            stop.set()

    server.first_then_repeat(stop, "cost", 0.01, work, lambda kind, **f: said.append({"kind": kind, **f}))
    assert len(calls) == 3, "once at the start, then the rounds"
    assert (
        [s["kind"] for s in said] == ["error"] and said[0]["key"] == ["cost"] and "IncompleteRead" in said[0]["error"]
    )


def test_a_token_is_asked_for_only_what_the_configuration_names_and_for_the_one_repository() -> None:
    api = AppApi()
    plain = auth.AppTokens("123", Path("/k.pem"), sign=lambda _p, _d: b"s", http=api.client)
    plain.token_for("o/r")
    assert api.asked == [None], "without a configuration the request is what it always was: the installation's own"
    api = AppApi()
    scoped = auth.AppTokens(
        "123",
        Path("/k.pem"),
        sign=lambda _p, _d: b"s",
        http=api.client,
        permissions={"contents": "read", "checks": "write"},
        one_repository=True,
    )
    scoped.token_for("o/r")
    assert api.asked == [{"permissions": {"contents": "read", "checks": "write"}, "repositories": ["r"]}]
    only_permissions = AppApi()
    auth.AppTokens(
        "123", Path("/k.pem"), sign=lambda _p, _d: b"s", http=only_permissions.client, permissions={"issues": "write"}
    ).token_for("o/r")
    assert only_permissions.asked == [{"permissions": {"issues": "write"}}], "the repository is not narrowed unasked"
    only_repository = AppApi()
    auth.AppTokens(
        "123", Path("/k.pem"), sign=lambda _p, _d: b"s", http=only_repository.client, one_repository=True
    ).token_for("o/r")
    assert only_repository.asked == [{"repositories": ["r"]}]


def test_an_installation_that_refuses_the_scoped_token_is_an_error_not_a_wider_token() -> None:
    api = AppApi()
    api.refuse = 422  # the app does not hold a permission that was named
    tokens = auth.AppTokens(
        "123", Path("/k.pem"), sign=lambda _p, _d: b"s", http=api.client, permissions={"merge_queues": "read"}
    )
    with pytest.raises(GitHubError, match="no installation token"):
        tokens.token_for("o/r")
    assert len(api.asked) == 1, "it does not try again with another request"


def test_the_app_section_names_permissions_the_service_may_write_and_nothing_that_changes_code() -> None:
    base = CONFIG.replace(
        'app: {id: "123", key_file: /run/key.pem, login: "autopilot-poc[bot]"}',
        'app: {id: "123", key_file: /run/key.pem, login: "autopilot-poc[bot]", %s}',
    )
    ok = parse_config(
        base % "token_permissions: {contents: read, checks: write, issues: write}, token_for_one_repository: true"
    )
    assert ok.app.token_permissions == {"contents": "read", "checks": "write", "issues": "write"}
    assert ok.app.token_for_one_repository
    assert parse_config(CONFIG).app.token_permissions is None and not parse_config(CONFIG).app.token_for_one_repository
    for bad in (
        "{contents: write}",
        "{administration: write}",
        "{workflows: write}",
        "{secrets: write}",
        "{members: write}",
    ):
        with pytest.raises(ConfigError, match="never needs to write"):
            parse_config(base % f"token_permissions: {bad}")
    with pytest.raises(ConfigError):
        parse_config(base % "token_permissions: {Contents: read}")
    with pytest.raises(ConfigError):
        parse_config(base % "token_permissions: {contents: admin}")


def test_an_empty_permission_map_is_refused_and_not_read_as_every_permission() -> None:
    """GitHub reads an absent `permissions` as everything the installation holds: `{}` forwarded as nothing is that."""
    base = CONFIG.replace(
        'app: {id: "123", key_file: /run/key.pem, login: "autopilot-poc[bot]"}',
        'app: {id: "123", key_file: /run/key.pem, login: "autopilot-poc[bot]", %s}',
    )
    with pytest.raises(ConfigError, match="at least one permission"):
        parse_config(base % "token_permissions: {}")
    assert parse_config(base % "token_permissions: null").app.token_permissions is None


# --- the reconciler: evidence, fallbacks, one commit, one dispatch, one verdict ---------------------------------


def test_a_run_whose_jobs_cannot_be_read_by_either_way_is_not_a_pass() -> None:
    """The jobs answer 502 and no check of the commit names the run: an empty list would read as nothing failing and
    nothing running, which is a pass."""
    api = BusyShakyCommit([], {})
    api.checks = [check_of_run(77, "unit")]  # a check of another run only
    with pytest.raises(GitHubError, match="cannot be read"):
        reconcile.run_jobs(api, "o/r", SHA, 55)  # type: ignore[arg-type]
    api.checks = [check_of_run(55, "unit")]
    assert [c["name"] for c in reconcile.run_jobs(api, "o/r", SHA, 55) or []] == ["unit"]  # type: ignore[arg-type]


def test_a_look_fails_when_the_ci_run_has_no_readable_job_and_never_passes_on_it() -> None:
    api = BusyShakyCommit([{"id": 55, "event": "pull_request", "status": "completed", "head_sha": SHA}], {})
    api.checks = []
    with pytest.raises(GitHubError):
        reconcile.ci_state(api, "o/r", SHA, "ci.yml")  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("conclusion", "state"),
    [("success", "passed"), ("neutral", "failed"), ("action_required", "failed"), ("failure", "failed")],
)
def test_a_suite_passes_the_sum_only_with_the_conclusion_success(conclusion: str, state: str) -> None:
    run = reconcile.E2eRun(1, "completed", "success", "", {"alpha": ("completed", conclusion, "")})
    assert reconcile.run_state(run, ("alpha",))[0] == state


def test_a_queued_suite_is_pending_and_a_skipped_required_suite_is_not_a_pass() -> None:
    queued = reconcile.E2eRun(1, "in_progress", "", "", {"alpha": ("queued", "", "")})
    assert reconcile.run_state(queued, ("alpha",))[0] == "running"
    skipped = reconcile.E2eRun(
        1, "completed", "success", "", {"beta": ("completed", "success", ""), "alpha": ("completed", "skipped", "")}
    )
    assert reconcile.run_state(skipped, ("alpha", "beta"))[0] == "failed"


def test_the_stand_in_for_the_list_of_runs_also_prefers_the_run_that_covers_the_required_suites() -> None:
    """The list is behind, so both dispatches are found through the checks of the default branch's head: a newer one
    with fewer suites must not replace the older one that ran them all."""
    api = BusyMain()
    title = f"Autopilot E2E · #7 · {SHA}"
    dispatch = {"event": "workflow_dispatch", "path": ".github/workflows/e2e.yml", "display_title": title,
                "status": "completed", "conclusion": "success", "html_url": "https://r"}  # fmt: skip
    api.main_checks = [check("alpha", 91), check("alpha", 90), check("beta", 90)]
    api.run_by_id = {90: {"id": 90, **dispatch}, 91: {"id": 91, **dispatch}}
    full = reconcile.e2e_run(api, "o/r", 7, SHA, "e2e.yml", ("alpha", "beta"))  # type: ignore[arg-type]
    assert full is not None and full.id == 90 and set(full.jobs) == {"alpha", "beta"}
    partial = reconcile.e2e_run(api, "o/r", 7, SHA, "e2e.yml", ("alpha", "beta", "gamma"))  # type: ignore[arg-type]
    assert partial is not None and partial.id == 91, "none covers it: the newest"


def test_the_policy_is_refused_when_the_tip_of_the_branch_cannot_be_read() -> None:
    api = ContentsApi({".github/e2e-policy.yml": POLICY, ".github/filters/ci-filters.yml": "code: ['src/**']\n"})
    api.tip = "not-a-commit"
    with pytest.raises(GitHubError, match="tip of trunk"):
        reconcile.read_policy(api, "o/r", ".github/e2e-policy.yml")  # type: ignore[arg-type]


def test_a_dispatch_that_github_accepted_is_not_repeated_when_its_check_cannot_be_written(
    policy: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(reconcile.time, "time", lambda: 1000.0)
    api = Api()
    first = look(api, policy)
    assert first.start == ("alpha", "beta")
    api.check_failures = 99  # type: ignore[attr-defined]
    with pytest.raises(GitHubError):
        reconcile.apply(api, first, Repo(), "123", "trunk")  # type: ignore[arg-type]
    started = [c for c in api.calls if c.endswith("/dispatches")]
    assert len(started) == 1
    api.check_failures = 0  # type: ignore[attr-defined]
    second = look(api, policy, now=1100.0)  # the run is not in the list yet and the marker was never written
    assert second.start == (), "the run is on its way: not started again"
    assert checks_of(second)["E2E"][:2] == ("in_progress", "")
    assert second.e2e == "running" and "starting" in second.e2e_why
    marker = next(c.external_id for c in second.checks if c.name == "E2E")
    assert marker == "started:1000", "the marker keeps the time of the dispatch, and is written again"


def test_the_marker_of_a_started_run_is_written_again_when_the_first_try_fails(
    policy: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(reconcile, "DISPATCH_WRITE_PAUSE", 0.0)
    monkeypatch.setattr(reconcile.time, "time", lambda: 1000.0)
    api = Api()
    plan = look(api, policy)
    api.check_failures = 1  # type: ignore[attr-defined]
    reconcile.apply(api, plan, Repo(), "123", "trunk")  # type: ignore[arg-type]
    assert [e["external_id"] for e in api.own if e["name"] == "E2E"] == ["started:1000"]
    assert len([c for c in api.calls if c.endswith("/dispatches")]) == 1


def test_a_definite_refusal_of_the_dispatch_still_allows_the_next_look_to_start_it(policy: Any) -> None:
    api = Api()
    api.dispatch_status = 422
    with pytest.raises(GitHubError):
        reconcile.apply(api, look(api, policy), Repo(), "123", "trunk")  # type: ignore[arg-type]
    api.dispatch_status = 204
    assert look(api, policy, now=1010.0).start == ("alpha", "beta"), "nothing was started, nothing is remembered"


def _jira_api(own_title: str, other: dict[str, Any] | None) -> Api:
    api = Api()
    api.pull = {"title": own_title, "labels": [], "base": {"ref": "main"}}  # type: ignore[attr-defined]
    api.sharing = [other] if other else []  # type: ignore[attr-defined]
    return api


def test_two_pull_requests_of_one_commit_get_one_jira_verdict_the_worst_of_them() -> None:
    from osac_ci.policy import parse_policy

    with_jira = parse_policy(
        "version: 1\nrepo: o/r\njira_reference: {mode: title}\njobs:\n"
        '  alpha: {kind: e2e, check: "E2E / Alpha", suite: alpha}\n'
    )
    other = {
        "number": 8,
        "state": "open",
        "title": "no key",
        "labels": [],
        "base": {"ref": "release-0.5"},
        "head": {"sha": SHA},
    }
    plan = look(_jira_api("OSAC-7: fine", other), with_jira, action=Action.ALREADY_PASSED)
    line = checks_of(plan)["Jira reference"]
    assert line[:2] == ("completed", "failure") and "#8" in line[2] and "#7" not in line[2]
    assert plan.gate == "failed", "one of the two titles has no key"
    # the same commit seen from the other pull request: the same line
    both_good = {**other, "title": "OSAC-8: fine"}
    plan = look(_jira_api("OSAC-7: fine", both_good), with_jira, action=Action.ALREADY_PASSED)
    assert checks_of(plan)["Jira reference"][:2] == ("completed", "success")


def test_a_closed_pull_request_of_the_commit_and_the_pull_request_itself_do_not_change_the_verdict() -> None:
    from osac_ci.policy import parse_policy

    with_jira = parse_policy(
        "version: 1\nrepo: o/r\njira_reference: {mode: title}\njobs:\n"
        '  alpha: {kind: e2e, check: "E2E / Alpha", suite: alpha}\n'
    )
    closed = {"number": 9, "state": "closed", "title": "no key", "labels": [], "base": {"ref": "main"}}
    itself = {"number": 7, "state": "open", "title": "OSAC-7: fine", "labels": [], "base": {"ref": "main"}}
    api = _jira_api("OSAC-7: fine", None)
    api.sharing = [closed, itself]  # type: ignore[attr-defined]
    plan = look(api, with_jira, action=Action.ALREADY_PASSED)
    assert checks_of(plan)["Jira reference"][:2] == ("completed", "success")


def test_the_token_source_refuses_an_empty_permission_map_too() -> None:
    from osac_ci.service.auth import AppTokens

    with pytest.raises(ValueError, match="at least one permission"):
        AppTokens("123", Path("/run/key.pem"), permissions={})
    AppTokens("123", Path("/run/key.pem"), permissions=None)  # left out: the installation's own, as before
    AppTokens("123", Path("/run/key.pem"), permissions={"checks": "write"})


def test_the_window_of_a_started_run_counts_from_the_moment_github_accepted_it(
    policy: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Planned at 1000, accepted at 1590: the ten minutes run from 1590, and the marker says 1590."""
    api = Api()
    first = look(api, policy, now=1000.0)
    monkeypatch.setattr(reconcile.time, "time", lambda: 1590.0)
    api.check_failures = 99  # type: ignore[attr-defined]
    with pytest.raises(GitHubError):
        monkeypatch.setattr(reconcile, "DISPATCH_WRITE_PAUSE", 0.0)
        reconcile.apply(api, first, Repo(), "123", "trunk")  # type: ignore[arg-type]
    api.check_failures = 0  # type: ignore[attr-defined]
    within = look(api, policy, now=2100.0)  # 510 seconds after it was accepted, 1100 after it was planned
    assert within.start == () and next(c.external_id for c in within.checks if c.name == "E2E") == "started:1590"
    assert look(api, policy, now=2200.0).start == ("alpha", "beta"), "more than ten minutes after it was accepted"


def test_the_marker_written_for_a_started_run_carries_the_time_it_was_accepted(
    policy: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    api = Api()
    plan = look(api, policy, now=1000.0)
    monkeypatch.setattr(reconcile.time, "time", lambda: 1590.0)
    reconcile.apply(api, plan, Repo(), "123", "trunk")  # type: ignore[arg-type]
    assert [e["external_id"] for e in api.own if e["name"] == "E2E"] == ["started:1590"]


def test_a_finished_ci_run_with_no_job_at_all_is_an_error_and_a_run_that_just_started_is_not() -> None:
    done = RunsApi([{"id": 1, "event": "pull_request", "status": "completed"}], {1: []})
    with pytest.raises(GitHubError, match="came back empty"):
        reconcile.ci_state(done, "o/r", SHA, "ci.yml")  # type: ignore[arg-type]
    starting = RunsApi([{"id": 1, "event": "pull_request", "status": "in_progress"}], {1: []})
    assert reconcile.ci_state(starting, "o/r", SHA, "ci.yml").state != "passed"  # type: ignore[arg-type]


def test_a_covering_run_ends_the_search_and_an_older_run_that_cannot_be_read_does_not_matter() -> None:
    class Refusing(dict):  # type: ignore[type-arg]
        def __missing__(self, key: int) -> Any:
            raise GitHubError(502, f"GET run {key}")

    api = BusyMain()
    title = f"Autopilot E2E · #7 · {SHA}"
    dispatch = {"event": "workflow_dispatch", "path": ".github/workflows/e2e.yml", "display_title": title,
                "status": "completed", "conclusion": "success", "html_url": "https://r"}  # fmt: skip
    api.main_checks = [check("alpha", 91), check("beta", 91), check("alpha", 90)]
    api.run_by_id = Refusing({91: {"id": 91, **dispatch}})
    run = reconcile.e2e_run(api, "o/r", 7, SHA, "e2e.yml", ("alpha", "beta"))  # type: ignore[arg-type]
    assert run is not None and run.id == 91
    with pytest.raises(GitHubError):  # 91 is partial for gamma: the older one is read, and it cannot be
        reconcile.e2e_run(api, "o/r", 7, SHA, "e2e.yml", ("alpha", "beta", "gamma"))  # type: ignore[arg-type]


def test_the_pull_requests_of_a_commit_are_read_to_the_last_page_and_only_those_with_that_head_count() -> None:
    from osac_ci.policy import parse_policy

    with_jira = parse_policy(
        "version: 1\nrepo: o/r\njira_reference: {mode: title}\njobs:\n"
        '  alpha: {kind: e2e, check: "E2E / Alpha", suite: alpha}\n'
    )
    base = {"state": "open", "title": "OSAC-1: fine", "labels": [], "base": {"ref": "main"}}
    crowd = [{**base, "number": 100 + i, "head": {"sha": SHA}} for i in range(100)]  # one full page, all fine
    no_key = {**base, "number": 8, "title": "no key", "head": {"sha": SHA}}
    api = _jira_api("OSAC-7: fine", None)
    api.sharing = [*crowd, no_key]  # type: ignore[attr-defined]
    plan = look(api, with_jira, action=Action.ALREADY_PASSED)
    assert checks_of(plan)["Jira reference"][:2] == ("completed", "failure"), "the one on the second page is found"
    contains_only = {**no_key, "head": {"sha": "f" * 40}}  # a pull request that merely contains the commit
    api.sharing = [contains_only]  # type: ignore[attr-defined]
    plan = look(api, with_jira, action=Action.ALREADY_PASSED)
    assert checks_of(plan)["Jira reference"][:2] == ("completed", "success"), "another head is another commit's"
