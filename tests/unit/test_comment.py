"""The panel comment: one per pull request, made once and changed in place, and only ever the service's own."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

import pytest
from test_scale import World, deliver, repo, sha_of

from osac_ci.github.api import GitHubError, Response
from osac_ci.service.writer import COMMENT_MARKER, Allowed, comment_body, put_comment

pytestmark = pytest.mark.unit
LOGIN = "ci-autopilot[bot]"
BODY = comment_body("### CI Autopilot: Passed\n\nok")


class Comments:
    """The comments of one pull request, as GitHub keeps them."""

    def __init__(self, existing: list[dict[str, Any]] | None = None) -> None:
        self.items = list(existing or [])
        self.calls: list[str] = []
        self.fail_post = False
        self.gone: set[int] = set()
        self.next_id = 100

    def request(self, method: str, path: str, *, params: Mapping[str, str] | None = None, body: Any = None) -> Response:
        self.calls.append(f"{method} {path}")
        if method == "GET" and path == "/repos/o/r/issues/7/comments":
            return Response(200, self.items if (params or {}).get("page", "1") == "1" else [], {})
        if method == "POST" and path == "/repos/o/r/issues/7/comments":
            if self.fail_post:
                return Response(403, {"message": "Resource not accessible by integration"}, {})
            self.next_id += 1
            made = {"id": self.next_id, "user": {"login": LOGIN}, "body": body["body"]}
            self.items.append(made)
            return Response(201, made, {})
        found = re.fullmatch(r"/repos/o/r/issues/comments/(\d+)", path)
        if method == "PATCH" and found:
            comment = next((c for c in self.items if c["id"] == int(found[1])), None)
            if comment is None or comment["id"] in self.gone:
                return Response(404, {}, {})
            comment["body"] = body["body"]
            return Response(200, comment, {})
        raise AssertionError(f"unexpected {method} {path}")


def person(i: int, body: str, login: str = "dev") -> dict[str, Any]:
    return {"id": i, "user": {"login": login}, "body": body}


def test_the_first_look_makes_the_comment_with_the_marker_on_its_first_line() -> None:
    api = Comments([person(1, "LGTM")])
    how, now = put_comment(api, "o/r", 7, BODY, LOGIN, None)  # type: ignore[arg-type]
    assert how == "created" and now == (101, BODY)
    assert api.items[-1]["body"].splitlines()[0] == COMMENT_MARKER


def test_what_was_written_last_is_not_written_again_and_costs_no_request() -> None:
    api = Comments()
    how, known = put_comment(api, "o/r", 7, BODY, LOGIN, None)  # type: ignore[arg-type]
    api.calls.clear()
    assert put_comment(api, "o/r", 7, BODY, LOGIN, known) == ("kept", known)  # type: ignore[arg-type]
    assert api.calls == []


def test_a_changed_panel_is_one_edit_of_the_comment_it_knows() -> None:
    api = Comments()
    _, known = put_comment(api, "o/r", 7, BODY, LOGIN, None)  # type: ignore[arg-type]
    api.calls.clear()
    newer = comment_body("### CI Autopilot: Failed")
    how, now = put_comment(api, "o/r", 7, newer, LOGIN, known)  # type: ignore[arg-type]
    assert (how, now) == ("updated", (known[0], newer)) and api.calls == [
        f"PATCH /repos/o/r/issues/comments/{known[0]}"
    ]
    assert len([c for c in api.items if c["user"]["login"] == LOGIN]) == 1, "changed in place, never a second one"


def test_after_a_restart_the_comment_is_found_by_its_marker_and_author_and_kept_or_edited() -> None:
    api = Comments([person(1, "hi"), person(2, BODY, LOGIN)])
    assert put_comment(api, "o/r", 7, BODY, LOGIN, None) == ("kept", (2, BODY))  # type: ignore[arg-type]
    assert not [c for c in api.calls if c.startswith(("POST", "PATCH"))]
    how, now = put_comment(api, "o/r", 7, comment_body("changed"), LOGIN, None)  # type: ignore[arg-type]
    assert how == "updated" and now[0] == 2 and api.items[1]["body"].endswith("changed")


def test_a_comment_of_a_person_is_never_changed_even_one_that_copies_the_marker() -> None:
    copied = person(1, f"{COMMENT_MARKER}\nI copied your marker", "mallory")
    ours_without_marker = person(2, "a comment of the app that is no panel", LOGIN)
    api = Comments([copied, ours_without_marker])
    how, now = put_comment(api, "o/r", 7, BODY, LOGIN, None)  # type: ignore[arg-type]
    assert how == "created" and now[0] == 101
    assert copied["body"].endswith("I copied your marker") and ours_without_marker["body"].startswith("a comment of")
    assert not [c for c in api.calls if c.startswith("PATCH")]


def test_a_comment_that_was_deleted_is_made_again() -> None:
    api = Comments()
    _, known = put_comment(api, "o/r", 7, BODY, LOGIN, None)  # type: ignore[arg-type]
    api.items.clear()  # a person deleted it
    how, now = put_comment(api, "o/r", 7, comment_body("again"), LOGIN, known)  # type: ignore[arg-type]
    assert how == "created" and now[0] != known[0] and len(api.items) == 1


def test_a_refusal_is_an_error_and_not_a_guess() -> None:
    api = Comments()
    api.fail_post = True
    with pytest.raises(GitHubError):
        put_comment(api, "o/r", 7, BODY, LOGIN, None)  # type: ignore[arg-type]


def test_line_endings_and_trailing_space_are_not_a_change() -> None:
    api = Comments([person(2, BODY.replace("\n", "\r\n") + "\n", LOGIN)])
    assert put_comment(api, "o/r", 7, BODY, LOGIN, None)[0] == "kept"  # type: ignore[arg-type]


def test_the_comment_goes_through_the_allowlist_and_nothing_else_about_issues_does() -> None:
    api = Comments()
    put_comment(Allowed(api), "o/r", 7, BODY, LOGIN, None)  # type: ignore[arg-type]
    assert api.calls == ["GET /repos/o/r/issues/7/comments", "POST /repos/o/r/issues/7/comments"]


# in the service -----------------------------------------------------------------------------------------------------


class Plan:
    def __init__(self, text: str = "### CI Autopilot: Waiting") -> None:
        self.number, self.head_sha, self.open, self.start, self.e2e = 4, sha_of(4), True, (), "pending"
        self.ci = type("Ci", (), {"state": "passed", "failed": ()})()
        self.e2e_why, self.gate, self.gate_why, self.decision, self.ended = "waiting", "pending", "waiting", "start", ()
        self.comment = text

    def as_dict(self) -> dict[str, Any]:
        return {"pr": self.number}


def comment_world(comment: bool = True) -> tuple[World, Comments, list[Plan]]:
    world = World(comment=comment)
    api = Comments()
    plans = [Plan()]
    world.service._reconcile = lambda *a, **k: plans[0]
    world.service._apply = lambda *a, **k: ()
    world.service.config = world.service.config.model_copy(update={"dry_run": False})
    inner = world.gh.request

    def request(method: str, path: str, **kw: Any) -> Response:
        if "/issues/" in path:
            return api.request(method, path.replace("/issues/4/", "/issues/7/"), **kw)
        return inner(method, path, **kw)  # type: ignore[arg-type]

    world.gh.request = request  # type: ignore[method-assign]
    return world, api, plans


def test_a_repository_with_comment_on_gets_one_comment_that_follows_the_panel() -> None:
    world, api, plans = comment_world()
    world.service.handle(("pr", "o/r", 4))
    assert [c["body"] for c in api.items] == [comment_body("### CI Autopilot: Waiting")]
    api.calls.clear()
    world.service.handle(("pr", "o/r", 4))
    assert api.calls == [], "the same panel: no request at all"
    plans[0] = Plan("### CI Autopilot: Passed")
    world.service.handle(("pr", "o/r", 4))
    assert [c["body"] for c in api.items] == [comment_body("### CI Autopilot: Passed")] and len(api.calls) == 1
    applied = [s for s in world.said if s["kind"] == "applied"]
    assert [s["done"] for s in applied] == [["created the panel comment"], [], ["updated the panel comment"]]


def test_a_repository_without_the_setting_gets_no_comment() -> None:
    world, api, _ = comment_world(comment=False)
    world.service.handle(("pr", "o/r", 4))
    assert api.items == [] and api.calls == []


def test_a_closed_pull_request_is_left_as_it_is() -> None:
    world, api, plans = comment_world()
    plans[0].open = False
    world.service.handle(("pr", "o/r", 4))
    assert api.calls == []


def test_a_comment_that_cannot_be_written_is_said_and_does_not_stop_the_look() -> None:
    world, api, _ = comment_world()
    api.fail_post = True
    world.service.handle(("pr", "o/r", 4))
    assert any(s["kind"] == "comment-error" and s["pr"] == 4 for s in world.said)
    assert any(s["kind"] == "applied" for s in world.said)
    assert world.service._looked, "the look itself was recorded"


def test_the_service_does_not_wake_itself_up_with_its_own_comment() -> None:
    world, _, _ = comment_world()
    own = {**repo(issue={"number": 4, "pull_request": {}}, comment={"body": BODY}), "action": "edited"}
    assert deliver(world.service, "issue_comment", own, "c1") == 202
    assert world.service.dirty.pending() == 0, "only a request such as /test means anything"


def test_a_refusal_to_change_the_comment_it_knows_is_an_error_and_a_missing_one_is_made_again() -> None:
    api = Comments([person(5, BODY, LOGIN)])
    real = api.request

    def refusing(method: str, path: str, **kw: Any) -> Response:
        if method == "PATCH":
            return Response(403, {"message": "Resource not accessible by integration"}, {})
        return real(method, path, **kw)

    api.request = refusing  # type: ignore[method-assign]
    with pytest.raises(GitHubError):
        put_comment(api, "o/r", 7, comment_body("newer"), LOGIN, (5, BODY))  # type: ignore[arg-type]
    assert api.calls == [], "refused at the first edit: no looking for another comment to try"
    with pytest.raises(GitHubError):
        put_comment(api, "o/r", 7, comment_body("newer"), LOGIN, None)  # type: ignore[arg-type]


# the comment that is made first -------------------------------------------------------------------------------


def opened(action: str = "opened") -> dict[str, Any]:
    return {**repo(pull_request={"number": 4}), "action": action}


def test_only_a_pull_request_that_starts_or_comes_back_asks_for_its_comment_first() -> None:
    from osac_ci.service import webhook

    for action, early in (("opened", "new"), ("reopened", "check"), ("ready_for_review", "check"), ("synchronize", ""),
                          ("edited", ""), ("closed", ""), ("labeled", "")):  # fmt: skip
        assert webhook.target_of("pull_request", opened(action)).early == early, action  # type: ignore[union-attr]
    review = {**repo(pull_request={"number": 4}), "action": "opened"}
    assert webhook.target_of("pull_request_review", review).early == ""  # type: ignore[union-attr]


def calls_in_order(world: World, api: Comments) -> list[str]:
    log: list[str] = []
    inner = world.service._reconcile

    def reconcile(*a: Any, **k: Any) -> Any:
        log.append("look")
        return inner(*a, **k)

    world.service._reconcile = reconcile
    real = api.request

    def spy(method: str, path: str, **kw: Any) -> Response:
        log.append(f"{method} comments" if "comments" in path else path)
        return real(method, path, **kw)

    api.request = spy  # type: ignore[method-assign]
    return log


def run(world: World) -> None:
    while (key := world.service.dirty.take(0)) is not None:
        try:
            world.service.handle(key)
        finally:
            world.service.dirty.done(key)


def test_an_opened_pull_request_gets_its_comment_before_anything_else_is_read() -> None:
    world, api, _ = comment_world()
    world.service.config = world.service.config.model_copy(update={"debounce_seconds": 5.0})
    world.service.dirty._delay = 5.0
    log = calls_in_order(world, api)
    assert deliver(world.service, "pull_request", opened()) == 202
    run(world)  # take(0) gives the key only when it is due: it is, at once, though the wait of other events is 5 s
    assert log[:2] == ["POST comments", "look"], "the comment first, then the look"
    assert [c["body"] for c in api.items][0].startswith(COMMENT_MARKER) and len(api.items) == 1
    assert "GET /repos/o/r/issues/7/comments" not in api.calls, "a pull request just opened has no comment to look for"


def test_the_look_fills_in_the_placeholder_it_made_and_does_not_make_another() -> None:
    world, api, plans = comment_world()
    deliver(world.service, "pull_request", opened())
    run(world)
    assert [c["id"] for c in api.items] == [101] and "starting" not in api.items[0]["body"]
    assert api.items[0]["body"] == comment_body(plans[0].comment)
    assert [c for c in api.calls if c.startswith("POST")] == ["POST /repos/o/r/issues/7/comments"]
    assert [c for c in api.calls if c.startswith("PATCH")] == ["PATCH /repos/o/r/issues/comments/101"]


def test_a_placeholder_is_what_the_comment_says_until_the_first_look_has_read_the_pull_request() -> None:
    world, api, _ = comment_world()
    seen_while_looking: list[str] = []
    world.service._reconcile = lambda *a, **k: (seen_while_looking.append(api.items[0]["body"]), Plan())[1]
    deliver(world.service, "pull_request", opened())
    run(world)
    assert "### CI Autopilot: starting" in seen_while_looking[0] and seen_while_looking[0].startswith(COMMENT_MARKER)


def test_a_pull_request_that_came_back_keeps_the_comment_it_has_and_a_placeholder_never_replaces_a_panel() -> None:
    world, api, plans = comment_world()
    api.items.append(
        person(55, comment_body("### CI Autopilot: Passed\n\nthe old panel"), world.service.config.app.login)
    )
    plans[0] = Plan("### CI Autopilot: Passed\n\nthe old panel")
    deliver(world.service, "pull_request", opened("reopened"))
    seen_first: list[str] = []
    inner = world.service._reconcile
    world.service._reconcile = lambda *a, **k: (seen_first.append(api.items[0]["body"]), inner(*a, **k))[1]
    run(world)
    assert "the old panel" in seen_first[0], "the placeholder did not replace the panel"
    assert len(api.items) == 1 and not [c for c in api.calls if c.startswith("POST")]


def test_no_comment_is_reserved_without_the_setting_and_a_refusal_does_not_stop_the_look() -> None:
    off, api_off, _ = comment_world(comment=False)
    deliver(off.service, "pull_request", opened())
    run(off)
    assert api_off.calls == [] and api_off.items == []
    world, api, _ = comment_world()
    api.fail_post = True
    deliver(world.service, "pull_request", opened())
    run(world)
    errors = [s for s in world.said if s["kind"] == "comment-error"]
    assert len(errors) == 2, "the placeholder at the start and the panel at the end both said they were refused"
    assert any(s["kind"] == "applied" for s in world.said), "and the look went on"


def test_a_comment_the_service_already_knows_is_not_reserved_again() -> None:
    world, api, _ = comment_world()
    world.service._comments[("o/r", 4)] = (9, "known")
    world.service._reserve_comment(Allowed(api), "o/r", 4, fresh=True)  # type: ignore[arg-type]
    assert api.calls == [] and api.items == []


# one service, one repository that is written to and one that is only watched ------------------------------------


def two_repos(**over: Any) -> World:
    world = World(comment=True)
    cfg = world.service.config
    repos = {
        **cfg.repos,
        "o/watched": cfg.repos["o/r"].model_copy(update={"dry_run": True}),
    }
    world.service.config = cfg.model_copy(update={"dry_run": False, "repos": repos, **over})
    return world


def test_a_repository_can_be_watched_while_another_is_acted_on() -> None:
    world = two_repos()
    assert world.service.config.is_dry("o/watched") is True and world.service.config.is_dry("o/r") is False
    world = two_repos(dry_run=True)
    assert world.service.config.is_dry("o/watched") is True and world.service.config.is_dry("o/r") is True
    cfg = world.service.config
    live = cfg.model_copy(
        update={"repos": {**cfg.repos, "o/r": cfg.repos["o/r"].model_copy(update={"dry_run": False})}}
    )
    assert live.is_dry("o/r") is False, "its own setting wins over the service's"


def test_a_watched_repository_gets_no_comment_and_no_placeholder_while_the_other_does() -> None:
    world, api, _ = comment_world()
    cfg = world.service.config
    world.service.config = cfg.model_copy(
        update={"repos": {**cfg.repos, "o/r": cfg.repos["o/r"].model_copy(update={"dry_run": True})}}
    )
    deliver(world.service, "pull_request", opened())
    run(world)
    assert api.calls == [] and api.items == [], "watched: nothing is written, not even the placeholder"
    assert any(s["kind"] == "plan" and s.get("dry_run") is True for s in world.said)
    world.service.config = cfg.model_copy(
        update={"repos": {**cfg.repos, "o/r": cfg.repos["o/r"].model_copy(update={"dry_run": False})}}
    )
    deliver(world.service, "pull_request", opened(), delivery="d2")
    run(world)
    assert len(api.items) == 1, "acted on: the comment is made"


def test_a_person_s_token_is_only_for_a_service_that_writes_nowhere() -> None:
    from osac_ci.service.config import parse_config

    base = "webhook_secret_file: /s\napp: {id: '1', key_file: /k, login: b}\ndry_run: false\n"
    cfg = parse_config(base + "repos: {a/b: {dry_run: true}, c/d: {dry_run: true}}\n")
    assert all(cfg.is_dry(r) for r in cfg.repos)
    cfg = parse_config(base + "repos: {a/b: {dry_run: true}, c/d: {}}\n")
    assert not all(cfg.is_dry(r) for r in cfg.repos)


def test_a_person_s_token_is_refused_when_any_repository_is_written_to() -> None:
    import pytest as _pytest

    from osac_ci.service.config import ConfigError, parse_config
    from osac_ci.service.server import check_token_allowed

    base = "webhook_secret_file: /s\napp: {id: '1', key_file: /k, login: b}\n"
    check_token_allowed(parse_config(base + "dry_run: true\nrepos: {a/b: {}, c/d: {}}\n"), "tok")
    check_token_allowed(parse_config(base + "dry_run: false\nrepos: {a/b: {dry_run: true}}\n"), "tok")
    check_token_allowed(parse_config(base + "dry_run: false\nrepos: {a/b: {}}\n"), "")  # no token: nothing to refuse
    for text in (
        "dry_run: true\nrepos: {a/b: {}, c/d: {dry_run: false}}\n",
        "dry_run: false\nrepos: {a/b: {dry_run: true}, c/d: {}}\n",
    ):
        with _pytest.raises(ConfigError):
            check_token_allowed(parse_config(base + text), "tok")


def test_an_entry_look_in_a_watched_repository_writes_nothing() -> None:
    world, api, _ = comment_world()
    cfg = world.service.config
    world.service.config = cfg.model_copy(
        update={"repos": {**cfg.repos, "o/r": cfg.repos["o/r"].model_copy(update={"dry_run": True})}}
    )

    class Entry:
        present, number, sha, gate, gate_why, e2e, e2e_why, ended = False, 0, "a" * 40, "pending", "", "none", "", ()
        ci = type("Ci", (), {"state": "none"})()

        def as_dict(self) -> dict[str, Any]:
            return {"pr": 0}

    called: list[str] = []
    world.service._reconcile_entry = lambda *a, **k: Entry()
    world.service._apply_entry = lambda *a, **k: called.append("apply") or ()  # type: ignore[func-returns-value]
    world.service._entry("o/r", "a" * 40)
    assert called == [] and any(s["kind"] == "entry-plan" for s in world.said)


def test_a_look_whose_writes_failed_is_not_recorded_as_looked_at_so_the_sweep_makes_it_again() -> None:
    world, _, _ = comment_world()
    working = world.service._apply

    def refused(*_a: Any, **_k: Any) -> tuple[str, ...]:
        raise GitHubError(502, "writing the gate")

    world.service._apply = refused  # type: ignore[method-assign]
    with pytest.raises(GitHubError):
        world.service.handle(("pr", "o/r", 4))
    assert ("o/r", 4) not in world.service._looked, "a failed gate update must not look settled"
    world.service._apply = working  # type: ignore[method-assign]
    world.service.handle(("pr", "o/r", 4))
    assert ("o/r", 4) in world.service._looked
