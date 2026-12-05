"""What the service keeps of requests, auto-merge and the merge queue before it acts on any of them, and the state of
the gate at the moment a pull request was merged."""

from __future__ import annotations

import hashlib
import hmac
import json
from pathlib import Path
from typing import Any

from test_merges import MERGE_SHA, Api, pull, service

from osac_ci.service import observe

REPO = {"full_name": "o/r"}


def comment(
    body: str,
    *,
    action: str = "created",
    who: str = "dev",
    who_type: str = "User",
    author: str = "dev",
    author_type: str = "User",
    before: str | None = None,
    association: str = "MEMBER",
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "action": action, "repository": REPO, "sender": {"login": who, "type": who_type},
        "issue": {"number": 7, "pull_request": {"url": "x"}},
        "comment": {"id": 55, "body": body, "user": {"login": author, "type": author_type},
                    "author_association": association, "created_at": "2026-12-04T10:00:00Z",
                    "updated_at": "2026-12-04T10:00:05Z"},
    }  # fmt: skip
    if before is not None:
        payload["changes"] = {"body": {"from": before}}
    return payload


def test_a_test_comment_is_a_request_with_who_the_suites_and_how_they_belong_to_the_repository() -> None:
    [seen] = observe.observations("issue_comment", comment("/test vmaas caas\nand a word more", association="MEMBER"))
    assert (seen.kind, seen.repo, seen.pr) == ("request", "o/r", 7)
    assert seen.data == {"how": "test", "who": "dev", "suites": ["vmaas", "caas"], "association": "MEMBER"}
    [bare] = observe.observations("issue_comment", comment("/test", association="NONE"))
    assert bare.data["suites"] == [] and bare.data["association"] == "NONE", "no suite named: the ones the change needs"


def test_an_ok_to_test_of_a_person_is_kept_and_the_boilerplate_of_a_bot_is_not() -> None:
    [seen] = observe.observations("issue_comment", comment("/ok-to-test abc123"))
    assert seen.data["how"] == "ok-to-test" and seen.data["who"] == "dev"
    assert observe.observations("issue_comment", comment("/ok-to-test", who="konflux[bot]", who_type="Bot")) == []


def test_a_box_ticked_on_the_comment_of_a_bot_is_a_request_for_that_suite() -> None:
    before = "- [ ] vmaas\n- [x] caas\n- [ ] bmaas"
    after = "- [x] vmaas\n- [x] caas\n- [ ] bmaas"
    [seen] = observe.observations(
        "issue_comment", comment(after, action="edited", before=before, author="osac-ci[bot]", author_type="Bot")
    )
    assert seen.data == {"how": "checkbox", "who": "dev", "suites": ["vmaas"], "association": ""}, "only the new one"
    unticked = comment(before, action="edited", before=after, author="osac-ci[bot]", author_type="Bot")
    assert observe.observations("issue_comment", unticked) == [], "a box that is cleared asks for nothing"
    by_bot = comment(after, action="edited", before=before, who="osac-ci[bot]", who_type="Bot", author="osac-ci[bot]",
                     author_type="Bot")  # fmt: skip
    assert observe.observations("issue_comment", by_bot) == [], "the bot rewriting its own comment is not a request"
    a_person = comment(after, action="edited", before=before)  # a comment of a person with boxes: not the control one
    assert observe.observations("issue_comment", a_person) == []


def test_other_comments_and_comments_on_issues_are_not_observed() -> None:
    assert observe.observations("issue_comment", comment("looks good")) == []
    on_issue = comment("/test")
    on_issue["issue"] = {"number": 7}
    assert observe.observations("issue_comment", on_issue) == []
    assert observe.observations("issue_comment", {"comment": {}, "issue": {}}) == [], "no repository, nothing"
    assert observe.observations("push", comment("/test")) == []


def pull_request(action: str, **extra: Any) -> dict[str, Any]:
    return {"action": action, "repository": REPO, "sender": {"login": "dev", "type": "User"},
            "pull_request": {"number": 7, "head": {"sha": "a" * 40}, "updated_at": "2026-12-04T10:00:00Z"},
            **extra}  # fmt: skip


def test_auto_merge_and_the_queue_are_kept_with_who_when_and_the_reason() -> None:
    for action in ("auto_merge_enabled", "auto_merge_disabled", "enqueued"):
        [seen] = observe.observations("pull_request", pull_request(action))
        assert (seen.kind, seen.pr, seen.sha) == ("pr-event", 7, "a" * 40)
        assert seen.data == {"action": action, "who": "dev"} and seen.at == "2026-12-04T10:00:00Z"
    [left] = observe.observations("pull_request", pull_request("dequeued", reason="CI_FAILURE"))
    assert left.data == {"action": "dequeued", "who": "dev", "reason": "CI_FAILURE"}
    assert observe.observations("pull_request", pull_request("synchronize")) == []
    assert observe.observations("pull_request", pull_request("opened")) == []


def test_the_same_delivery_gives_the_same_key_and_a_later_change_another() -> None:
    first = observe.observations("pull_request", pull_request("enqueued"))[0].key
    assert observe.observations("pull_request", pull_request("enqueued"))[0].key == first
    later = pull_request("enqueued")
    later["pull_request"]["updated_at"] = "2026-12-04T11:00:00Z"
    assert observe.observations("pull_request", later)[0].key != first, "queued again an hour later: a new one"


# the service ------------------------------------------------------------------------------------------------------


def deliver(made: Any, event: str, payload: dict[str, Any], delivery: str) -> int:
    body = json.dumps(payload).encode()
    secret = b"s3cret"
    signature = "sha256=" + hmac.new(secret, body, hashlib.sha256).hexdigest()
    return int(made.receive(event, delivery, body, signature))


def test_the_service_records_a_request_once_even_for_a_delivery_it_does_not_act_on(tmp_path: Path) -> None:
    made, said = service(tmp_path, Api([]), {})
    made._secret = b"s3cret"
    assert deliver(made, "pull_request", pull_request("auto_merge_enabled"), "d1") == 202
    assert deliver(made, "pull_request", pull_request("auto_merge_enabled"), "d2") == 202  # GitHub sent it twice
    assert deliver(made, "issue_comment", comment("/test vmaas", association="CONTRIBUTOR"), "d3") == 202
    events = [s for s in said if s["kind"] in ("pr-event", "request")]
    assert [(s["kind"], s.get("action") or s.get("how")) for s in events] == [
        ("pr-event", "auto_merge_enabled"),
        ("request", "test"),
    ], "the repeat is not recorded again"
    records = [json.loads(line) for f in tmp_path.rglob("*.jsonl") for line in f.read_text().splitlines()]
    kept = {r["kind"]: r for r in records if r["kind"] in ("pr-event", "request")}
    assert kept["request"]["data"]["association"] == "CONTRIBUTOR" and kept["request"]["pr"] == 7
    assert kept["pr-event"]["data"]["who"] == "dev" and kept["pr-event"]["sha"] == "a" * 40
    again, _ = service(tmp_path, Api([]), {})
    again._secret = b"s3cret"
    deliver(again, "pull_request", pull_request("auto_merge_enabled"), "d9")
    after = [json.loads(line) for f in tmp_path.rglob("*.jsonl") for line in f.read_text().splitlines()]
    assert len([r for r in after if r["kind"] == "pr-event"]) == 1, "nor after a restart"


def test_a_delivery_of_another_repository_or_a_broken_one_is_not_observed_and_never_changes_the_answer() -> None:
    made, said = service(None, Api([]), {})
    made._secret = b"s3cret"
    other = pull_request("enqueued")
    other["repository"] = {"full_name": "someone/else"}
    assert deliver(made, "pull_request", other, "d1") == 202
    assert not any(s["kind"] == "pr-event" for s in said)
    broken = pull_request("enqueued")
    broken["pull_request"]["number"] = "seven"
    assert deliver(made, "pull_request", broken, "d2") == 202
    assert not any(s["kind"] == "observe-error" for s in said), "a payload that does not fit is just not observed"


def test_a_merge_says_what_the_gate_last_said_about_the_head_commit(tmp_path: Path) -> None:
    api = Api(["unit"], {"unit": ("completed", "success")})
    made, _ = service(tmp_path, api, {7: pull()})
    assert made.history is not None
    head = "a" * 40
    made.history.look("o/r", "pr", 7, head, {"gate": ("passed", ""), "ci": ("passed", ""), "e2e": ("passed", "")})
    made.handle(("pr", "o/r", 7))
    records = [json.loads(line) for f in tmp_path.rglob("*.jsonl") for line in f.read_text().splitlines()]
    [merged] = [r for r in records if r["kind"] == "merge"]
    assert (merged["data"]["gate"], merged["data"]["ci"], merged["data"]["e2e"]) == ("passed", "passed", "passed")
    text = made.metrics()
    assert 'autopilot_merges_by_gate{repo="o/r",verdict="clean",gate="passed",window="30d"} 1' in text


def test_a_merge_the_service_never_looked_at_before_says_so_in_the_numbers(tmp_path: Path) -> None:
    made, _ = service(tmp_path, Api(["unit"], {"unit": ("completed", "success")}), {7: pull()})
    made.handle(("pr", "o/r", 7))
    assert 'autopilot_merges_by_gate{repo="o/r",verdict="clean",gate="unrecorded",window="30d"} 1' in made.metrics()


def test_a_request_or_a_queue_event_is_not_taken_for_a_merge(tmp_path: Path) -> None:
    """They are kept next to the merges in the same files, and read back with them: only a merge counts as one."""
    made, _ = service(tmp_path, Api([]), {})
    made._secret = b"s3cret"
    deliver(made, "pull_request", pull_request("enqueued"), "d1")
    deliver(made, "issue_comment", comment("/test vmaas"), "d2")
    again, _ = service(tmp_path, Api([]), {})
    assert again.history is not None and again.history.load("o/r") >= 2
    assert again.history.merge_log._rows == [], "the requests and queue events are read back, and none is a merge"
    assert "autopilot_merges_by_gate{" not in again.metrics(), "nothing was merged: no row, not even a blank one"
    assert made.history is not None and made.history.merge_log._rows == [], "nor in the task that wrote them"


def test_a_queue_merge_says_what_the_gate_said_of_its_queue_entry_not_of_the_head_commit(tmp_path: Path) -> None:
    """The queue runs its own E2E on its own commit, so the head commit of the pull request is still waiting for one."""
    for recorded_with in (7, None):
        folder = tmp_path / str(recorded_with)
        api = Api(["unit"], {})
        api.queue_run = True
        made, _ = service(folder, api, {7: pull(by="adriengentil")})
        assert made.history is not None
        made.history.look("o/r", "pr", 7, "a" * 40, {"gate": ("pending", "waiting for E2E"), "e2e": ("pending", "")})
        made.history.look("o/r", "entry", recorded_with, MERGE_SHA, {"gate": ("passed", ""), "e2e": ("passed", "")})
        made.handle(("pr", "o/r", 7))
        records = [json.loads(line) for f in folder.rglob("*.jsonl") for line in f.read_text().splitlines()]
        [merged] = [r for r in records if r["kind"] == "merge"]
        assert merged["data"]["verdict"] == "queue" and merged["data"]["gate"] == "passed", recorded_with
        assert merged["data"]["gate_of"] == "entry"
    api = Api(["unit"], {"unit": ("completed", "success")})
    direct, _ = service(tmp_path / "direct", api, {7: pull()})
    assert direct.history is not None
    direct.history.look("o/r", "pr", 7, "a" * 40, {"gate": ("passed", "")})
    direct.history.look("o/r", "entry", 7, MERGE_SHA, {"gate": ("failed", "")})  # not a queue merge: not looked at
    direct.handle(("pr", "o/r", 7))
    records = [json.loads(line) for f in (tmp_path / "direct").rglob("*.jsonl") for line in f.read_text().splitlines()]
    [merged] = [r for r in records if r["kind"] == "merge"]
    assert merged["data"]["gate"] == "passed" and "gate_of" not in merged["data"]
