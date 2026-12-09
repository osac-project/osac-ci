"""What the service may write, and the writing itself.

``Allowed`` wraps the app's client and refuses every request that is not a read or one of a short list of writes:
create or update a check run, start a workflow, run a job again, cancel a run. Whatever a decision gets wrong, the
service cannot merge, approve, comment, label, or change a file, because the request is refused here before it leaves
the process.

``Writer`` puts a check run in the wanted state with as few requests as possible: it reads the app's own check runs of
the commit once, changes only those that differ, and creates the missing ones.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

from osac_ci.github.api import GitHubClient, GitHubError, Response, check_repo, paginate

_REPO = r"/repos/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+"
WRITES = (
    ("POST", re.compile(rf"{_REPO}/check-runs")),
    ("PATCH", re.compile(rf"{_REPO}/check-runs/[0-9]+")),
    ("POST", re.compile(rf"{_REPO}/actions/workflows/[A-Za-z0-9_.-]+\.ya?ml/dispatches")),
    ("POST", re.compile(rf"{_REPO}/actions/jobs/[0-9]+/rerun")),
    ("POST", re.compile(rf"{_REPO}/actions/runs/[0-9]+/cancel")),
    # The panel comment (a repository's `comment: true`): written once and then changed in place. The allowlist cannot
    # tell whose comment it is: ``put_comment`` only changes one that carries the marker and the app's own login.
    ("POST", re.compile(rf"{_REPO}/issues/[0-9]+/comments")),
    ("PATCH", re.compile(rf"{_REPO}/issues/comments/[0-9]+")),
)


class RefusedWrite(GitHubError):
    def __init__(self, method: str, path: str) -> None:
        super().__init__(0, f"the service may not {method} {path}")


def _is_query(body: Any) -> bool:
    """A GraphQL request that only reads: a ``query`` operation and no ``mutation`` anywhere in its text."""
    text = body.get("query") if isinstance(body, Mapping) else None
    return isinstance(text, str) and text.lstrip().startswith("query") and "mutation" not in text.lower()


@dataclass(frozen=True)
class Allowed:
    client: GitHubClient

    def request(self, method: str, path: str, *, params: Mapping[str, str] | None = None, body: Any = None) -> Response:
        if method == "POST" and path == "/graphql" and _is_query(body):
            return self.client.request(method, path, params=params, body=body)  # a read: GraphQL reads are POSTs
        if method != "GET" and not any(method == m and pattern.fullmatch(path) for m, pattern in WRITES):
            raise RefusedWrite(method, path)
        return self.client.request(method, path, params=params, body=body)


@dataclass(frozen=True)
class Check:
    """The wanted state of one check run of the app on a commit. ``status`` is queued, in_progress or completed; a
    completed one has a ``conclusion`` (success or failure: never neutral, which a required check counts as passed)."""

    name: str
    status: str
    conclusion: str = ""
    title: str = ""
    summary: str = ""
    url: str = ""
    external_id: str = ""

    def body(self, sha: str = "") -> dict[str, Any]:
        output = {"title": self.title[:140], "summary": self.summary or self.title}
        out: dict[str, Any] = {"name": self.name, "status": self.status, "output": output}
        if sha:
            out["head_sha"] = sha
        if self.status == "completed":
            out["conclusion"] = self.conclusion
        if self.url:
            out["details_url"] = self.url
        if self.external_id:
            out["external_id"] = self.external_id
        return out


@dataclass(frozen=True)
class Existing:
    id: int
    status: str
    conclusion: str
    title: str
    url: str
    external_id: str
    started_at: str
    summary: str = ""


def own_checks(client: GitHubClient, repo: str, sha: str, app_id: str) -> dict[str, Existing]:
    """The app's check runs on the commit, the newest of each name. One request for all of them."""
    path = f"/repos/{check_repo(repo)}/commits/{sha}/check-runs"
    found: dict[str, Existing] = {}
    for raw in paginate(client, path, key="check_runs", params={"app_id": app_id, "filter": "latest"}):
        name, run_id = raw.get("name"), raw.get("id")
        if not isinstance(name, str) or not isinstance(run_id, int):
            continue
        if name in found and found[name].id > run_id:
            continue
        output = raw.get("output") if isinstance(raw.get("output"), Mapping) else {}
        found[name] = Existing(run_id, str(raw.get("status") or ""), str(raw.get("conclusion") or ""),
                               str(output.get("title") or ""), str(raw.get("details_url") or ""),
                               str(raw.get("external_id") or ""), str(raw.get("started_at") or ""),
                               str(output.get("summary") or ""))  # fmt: skip
    return found


def differs(want: Check, have: Existing) -> bool:
    if (want.status, want.title[:140]) != (have.status, have.title):
        return True
    if want.summary and want.summary.strip() != have.summary.strip():
        return True  # a check with a panel is rewritten when the panel changes, though its title did not
    if want.status == "completed" and want.conclusion != have.conclusion:
        return True
    return bool(want.url) and want.url != have.url


def put_check(client: GitHubClient, repo: str, sha: str, want: Check, have: Existing | None) -> str:
    """Create or change one check run. Returns what was done: created, updated or kept."""
    repo = check_repo(repo)
    if have is not None and not differs(want, have):
        return "kept"
    # A check run that has a conclusion keeps it when it is set back to in progress, so it would go on counting as
    # failed (or passed) while a re-run goes. A new check run of the same name is the latest, and it is what counts.
    reopened = have is not None and have.status == "completed" and want.status != "completed"
    if have is None or reopened:
        answer = client.request("POST", f"/repos/{repo}/check-runs", body=want.body(sha))
        done = "created"
    else:
        answer = client.request("PATCH", f"/repos/{repo}/check-runs/{have.id}", body=want.body())
        done = "updated"
    if answer.status not in (200, 201):
        raise GitHubError(answer.status, f"writing the check {want.name!r} failed")
    return done


COMMENT_MARKER = "<!-- osac-ci-autopilot:panel -->"  # the first line of the comment: how the service finds its own


def comment_body(panel: str) -> str:
    return f"{COMMENT_MARKER}\n{panel}"


def _same(a: str, b: str) -> bool:
    return a.replace("\r\n", "\n").strip() == b.replace("\r\n", "\n").strip()


def put_comment(
    client: GitHubClient,
    repo: str,
    number: int,
    body: str,
    login: str,
    known: tuple[int, str] | None,
    *,
    create_only: bool = False,
    nothing_there: bool = False,
) -> tuple[str, tuple[int, str]]:
    """The panel comment of a pull request, written once and changed in place. ``known`` is the (id, body) of the
    comment as the service wrote it last, which saves looking for it. Only a comment that has the marker and was written
    by ``login`` is ever changed: a person's comment, even one that copies the marker, is left alone.
    ``create_only`` makes the comment when there is none and leaves one that is there as it is (a placeholder must not
    replace a panel); ``nothing_there`` says the pull request was opened a moment ago, so none can exist and the
    comments are not listed.
    Returns what was done (created, updated or kept) and the (id, body) now."""
    repo = check_repo(repo)
    if known is not None and _same(known[1], body):
        return "kept", known
    if known is not None:
        answer = client.request("PATCH", f"/repos/{repo}/issues/comments/{known[0]}", body={"body": body})
        if answer.status == 200:
            return "updated", (known[0], body)
        if answer.status != 404:
            raise GitHubError(answer.status, "changing the panel comment failed")
    found = (
        None
        if nothing_there
        else next(
            (
                c
                for c in paginate(client, f"/repos/{repo}/issues/{number}/comments")
                if isinstance(c, Mapping)
                and isinstance(c.get("id"), int)
                and (c.get("user") or {}).get("login") == login
                and str(c.get("body") or "").startswith(COMMENT_MARKER)
            ),
            None,
        )
    )
    if found is not None:
        if create_only:
            return "kept", (int(found["id"]), str(found["body"]))
        if _same(str(found["body"]), body):
            return "kept", (int(found["id"]), body)
        answer = client.request("PATCH", f"/repos/{repo}/issues/comments/{int(found['id'])}", body={"body": body})
        if answer.status != 200:
            raise GitHubError(answer.status, "changing the panel comment failed")
        return "updated", (int(found["id"]), body)
    answer = client.request("POST", f"/repos/{repo}/issues/{number}/comments", body={"body": body})
    data = answer.data if isinstance(answer.data, Mapping) else {}
    if answer.status != 201 or not isinstance(data.get("id"), int):
        raise GitHubError(answer.status, "writing the panel comment failed")
    return "created", (int(data["id"]), body)


def dispatch(client: GitHubClient, repo: str, workflow: str, branch: str, inputs: Mapping[str, str]) -> None:
    path = f"/repos/{check_repo(repo)}/actions/workflows/{quote(workflow, safe='')}/dispatches"
    answer = client.request("POST", path, body={"ref": branch, "inputs": dict(inputs)})
    if answer.status != 204:
        raise GitHubError(answer.status, f"starting {workflow} failed")
