"""What people and GitHub do around a pull request that the service does not act on yet, kept for later decisions.

The old flow does things Autopilot does not: it starts suites on a `/test` comment or a ticked checkbox, authorizes a
commit on `/ok-to-test`, enables auto-merge, and tells the merge queue the result. Before any of those is built, the
questions are how often, by whom, and what the numbers say. A delivery is read here, whatever the service does with it
(ignored or not), and each of these becomes one record in the history. Nothing is written to GitHub.

- ``request``: a `/test` comment, an `/ok-to-test` comment of a person, or a checkbox ticked on a comment of a bot (the
  control comment of the old flow): who, the suites asked for, and GitHub's word for how they belong to the repository.
- ``pr-event``: auto-merge switched on or off, and the pull request entering or leaving the merge queue (with the
  reason GitHub gives), by whom and when.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

_CHECKED = re.compile(r"^\s*[-*]\s*\[[xX]\]\s*(?P<name>.+?)\s*$", re.MULTILINE)
PR_EVENTS = frozenset({"auto_merge_enabled", "auto_merge_disabled", "enqueued", "dequeued"})


@dataclass(frozen=True)
class Observation:
    kind: str  # request | pr-event
    repo: str
    pr: int
    sha: str
    key: str  # what makes it the same observation when GitHub sends it twice
    at: str
    data: Mapping[str, Any] = field(default_factory=dict)


def _login(item: object) -> tuple[str, str]:
    """(login, type) of a user object of a payload; empty when it has none."""
    if isinstance(item, Mapping):
        return str(item.get("login") or ""), str(item.get("type") or "")
    return "", ""


def checked(body: str) -> list[str]:
    """The names of the boxes that are ticked in a comment."""
    return [found["name"] for found in _CHECKED.finditer(body)]


def _comment(payload: Mapping[str, Any], repo: str) -> list[Observation]:
    issue, comment = payload.get("issue"), payload.get("comment")
    if not (isinstance(issue, Mapping) and isinstance(issue.get("pull_request"), Mapping)):
        return []
    if not isinstance(comment, Mapping) or not isinstance(issue.get("number"), int):
        return []
    number, body = int(issue["number"]), str(comment.get("body") or "")
    who, who_type = _login(payload.get("sender"))
    author, author_type = _login(comment.get("user"))
    at = str(comment.get("updated_at") or comment.get("created_at") or "")
    key = f"request:{comment.get('id')}:{payload.get('action')}:{at}"
    text = body.lstrip()
    if text.startswith("/test"):
        suites = text.split("\n", 1)[0].split()[1:]
        data = {
            "how": "test",
            "who": who or author,
            "suites": suites,
            "association": str(comment.get("author_association") or ""),
        }
        return [Observation("request", repo, number, "", key, at, data)]
    if text.startswith("/ok-to-test") and who_type != "Bot":
        data = {"how": "ok-to-test", "who": who or author, "text": text.split("\n", 1)[0][:80],
                "association": str(comment.get("author_association") or "")}  # fmt: skip
        return [Observation("request", repo, number, "", key, at, data)]
    changes = payload.get("changes")
    before = changes.get("body") if isinstance(changes, Mapping) else None
    if payload.get("action") == "edited" and author_type == "Bot" and who_type != "Bot" and isinstance(before, Mapping):
        new = [name for name in checked(body) if name not in checked(str(before.get("from") or ""))]
        if new:
            data = {"how": "checkbox", "who": who, "suites": new, "association": ""}
            return [Observation("request", repo, number, "", key, at, data)]
    return []


def _pull_request(payload: Mapping[str, Any], repo: str) -> list[Observation]:
    action = str(payload.get("action") or "")
    pull = payload.get("pull_request")
    if action not in PR_EVENTS or not isinstance(pull, Mapping) or not isinstance(pull.get("number"), int):
        return []
    who, _ = _login(payload.get("sender"))
    head = pull.get("head")
    sha = str(head.get("sha") or "") if isinstance(head, Mapping) else ""
    at = str(pull.get("updated_at") or "")
    data: dict[str, Any] = {"action": action, "who": who}
    if payload.get("reason"):
        data["reason"] = str(payload["reason"])
    return [
        Observation("pr-event", repo, int(pull["number"]), sha, f"pr-event:{pull['number']}:{action}:{at}", at, data)
    ]


def observations(event: str, payload: Mapping[str, Any]) -> list[Observation]:
    """What a delivery says that is worth keeping, or nothing."""
    repository = payload.get("repository")
    repo = str(repository.get("full_name") or "") if isinstance(repository, Mapping) else ""
    if not repo:
        return []
    if event == "issue_comment":
        return _comment(payload, repo)
    if event == "pull_request":
        return _pull_request(payload, repo)
    return []
