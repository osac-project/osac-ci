"""A fast track: one person of the repository's fast-track team skips every test of one pull request.

The team (``fast_track.team`` of the policy, read from the default branch) runs the repository's fast-track workflow,
from the default branch, with the number of the pull request and a reason. Nothing is believed on the pull request's
say-so: who runs it comes from the run (``github.actor``); the pull request, its author and its files are read here, and
the refusals are the ones below.

A fast track is for one commit. It is the ``E2E`` check of the commit: the app writes it as passed, with the person and
the reason in its title and a mark in its text (see fast_mark.py). Only the app can write that check, so it is its own
proof, and nothing else needs to remember it. A new commit of the pull request has no mark, and no fast track. The rest
follows from the mark:

* the decision starts no suites (``Action.SKIP_FAST_TRACKED``) and no later write of the ``E2E`` check replaces it;
* the ``CI`` check passes too, in one of two ways. With ``fast_track.ci_check`` the fast track writes it itself, as
  passed (``write_ci``, with the workflow's own token, so GitHub attributes it to GitHub Actions, the source the ruleset
  requires): the runs of the CI workflow for the commit are stopped, and the pull request is ready for the merge queue
  at once. Without it the repository's CI workflow (``fast_track.ci_workflow``) asks ``fast-track-check`` and passes
  without its tests, and the fast track stops its runs for the commit and runs it again;
* the merge queue plan asks the same of the pull request of the entry (``for_queue``) and plans no job, and the result
  writes the ``E2E`` check of the entry with the same words.

What it does not do: it does not approve the pull request (the review rule is the repository's, and once it is met the
repository's auto-merge puts the pull request in the merge queue), it does not skip checks that are not tests (the Jira
reference), and it leaves a merge queue entry that is already being tested alone (it is planned again when rebuilt).
"""

from __future__ import annotations

import re
import time
import urllib.parse
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from osac_ci import e2e_dispatch
from osac_ci.e2e_check import CONTEXT, check_sha, fast_track_on, post_status
from osac_ci.fast_mark import REASON_MIN, FastTrack, clean_reason, encode
from osac_ci.github.api import GitHubClient, GitHubError, check_repo, get, paginate
from osac_ci.paths import matches
from osac_ci.policy import Policy

LOGIN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})")
QUEUE_REF = re.compile(r"(?:refs/heads/)?gh-readonly-queue/[^/]+(?:/[^/]+)*/pr-(\d+)-[0-9a-f]{40}")
ACTIONS_APP = "github-actions"  # the app of a check written with the workflow's own token
CANCEL_WAIT = 60.0  # seconds to wait for a cancelled run of the CI workflow to end before it is run again


def refusal(
    *,
    actor: str,
    in_team: bool,
    author: str,
    files: Sequence[str],
    reason: str,
    state: str,
    team: str,
    allow_author: bool,
    protected: Sequence[str],
    files_known: bool = True,
    shared_with: Sequence[int] = (),
) -> str | None:
    """Why this fast track is refused (a sentence the person reads), or None when it may go ahead. Pure.
    ``files_known`` is False when the list of changed files is not the whole list (a comparison holds 300 files at
    most, and a protected path may be among the ones left out). ``shared_with`` are the other open pull requests with
    the same head commit: the ``E2E`` check belongs to the commit, so it would pass for them too."""
    if state != "open":
        return "the pull request is not open"
    if len(reason) < REASON_MIN:
        return f"say why in a few words ({REASON_MIN} characters at least)"
    if not in_team:
        return f"{actor} is not in the {team} team, which is the only one that may fast-track"
    if actor == author and not allow_author:
        return "a person cannot fast-track their own pull request"
    if shared_with:
        also = ", ".join(f"#{n}" for n in sorted(shared_with)[:3])
        return f"the same commit is the head of {also} too, and a check belongs to the commit: close it or push first"
    if not files_known:
        return "the list of files it changes is not complete, so the protected paths cannot be checked"
    touched = sorted({f for f in files if any(matches(p, f) for p in protected)})
    if touched:
        shown = ", ".join(touched[:3]) + (f" and {len(touched) - 3} more" if len(touched) > 3 else "")
        return f"it changes files that decide how a change is judged ({shown}): those are reviewed, never fast-tracked"
    return None


def _in_team(client: GitHubClient, org: str, team: str, login: str) -> bool:
    path = f"/orgs/{urllib.parse.quote(org, safe='')}/teams/{urllib.parse.quote(team, safe='')}/memberships/{login}"
    response = client.request("GET", path)
    if response.status == 404:
        return False
    if response.status != 200 or not isinstance(response.data, Mapping):
        raise ValueError(f"could not read the {team} team membership of {login} (HTTP {response.status})")
    return response.data.get("state") == "active"


def _files(client: GitHubClient, repo: str, base: str, head: str) -> tuple[list[str], int]:
    """The paths that commit ``head`` changes against ``base`` (a renamed file counts under both names) and how many
    files were listed (one for each entry, however many names it has). The comparison names the commit, so the files
    are those of the commit the fast track is for, whatever is pushed to the pull request meanwhile. It is read once,
    without paging: GitHub puts at most 300 files in it, and a pull request with more is refused because the count
    does not reach its total."""
    data = get(client, f"/repos/{repo}/compare/{check_sha(base)}...{check_sha(head)}")
    raw_files = data.get("files")
    files: list[str] = []
    listed = 0
    for raw in raw_files if isinstance(raw_files, list) else []:
        listed += 1
        files.append(str(raw["filename"]))
        if raw.get("previous_filename"):
            files.append(str(raw["previous_filename"]))
    return files, listed


def _same_head(client: GitHubClient, repo: str, sha: str, number: int) -> list[int]:
    """The other open pull requests whose head is this commit (a branch opened against two base branches, or two
    branches at one commit)."""
    found: list[int] = []
    for raw in paginate(client, f"/repos/{repo}/pulls", params={"state": "open"}):
        other = raw.get("head")
        if isinstance(other, Mapping) and other.get("sha") == sha and raw.get("number") != number:
            found.append(int(raw["number"]))
    return found


def _runs(client: GitHubClient, path: str, params: Mapping[str, str]) -> list[Mapping[str, Any]]:
    return [r for r in paginate(client, path, key="workflow_runs", params=params) if isinstance(r, Mapping)]


def _cancel(client: GitHubClient, repo: str, run_id: int) -> bool:
    try:
        response = client.request("POST", f"/repos/{repo}/actions/runs/{run_id}/cancel")
    except GitHubError:
        return False
    return response.status in (202, 404, 409)  # accepted; already gone; already finished


def cancel_suites(client: GitHubClient, repo: str, number: int, sha: str) -> tuple[list[str], list[str]]:
    """Cancel the E2E suites that run as runs of their own for this pull request and this commit, found by the name of
    the run. Returns the suites stopped and the suites that could not be (one failure does not stop the rest)."""
    stopped: list[str] = []
    failed: list[str] = []
    for status in ("queued", "in_progress"):
        for run in _runs(client, f"/repos/{repo}/actions/runs", {"event": "workflow_dispatch", "status": status}):
            found = e2e_dispatch.RUN_NAME.fullmatch(str(run.get("display_title") or ""))
            if (
                found is None
                or int(found["number"]) != number
                or found["sha"] != sha
                or not isinstance(run.get("id"), int)
            ):
                continue
            (stopped if _cancel(client, repo, int(run["id"])) else failed).append(found["suite"])
    return stopped, failed


def rerun_ci(
    client: GitHubClient,
    repo: str,
    sha: str,
    workflow: str,
    sleep: Callable[[float], None] = time.sleep,
    wait: float = CANCEL_WAIT,
) -> str:
    """Run the repository's CI workflow again for the commit, so that its plan sees the fast track and the ``CI`` check
    passes. A run that is still going is cancelled first (a run can only be run again when it has ended). A run that
    already passed is left alone: there is nothing to skip, and running it again would only keep ``CI`` pending while
    the tests run once more. Returns what to say about it ("" when the workflow has no run for the commit). Never
    raises ``GitHubError``: this runs after the ``E2E`` check was written, and a failure here must not look like a fast
    track that failed."""
    failed = f"could not run {workflow} again"
    try:
        path = f"/repos/{repo}/actions/workflows/{urllib.parse.quote(workflow, safe='')}/runs"
        runs = _runs(client, path, {"head_sha": sha, "event": "pull_request"})
        if not runs:
            return ""
        run = max(runs, key=lambda r: int(r["id"]))
        run_id = int(run["id"])
        if run.get("status") == "completed" and run.get("conclusion") == "success":
            return f"{workflow} had already passed, not run again"
        if run.get("status") != "completed":
            _cancel(client, repo, run_id)
            waited = 0.0
            while waited < wait:
                current = get(client, f"/repos/{repo}/actions/runs/{run_id}")
                if current.get("status") == "completed":
                    break
                sleep(2.0)
                waited += 2.0
            else:
                return f"{failed} (the run did not end in {int(wait)} s)"
        response = client.request("POST", f"/repos/{repo}/actions/runs/{run_id}/rerun")
    except GitHubError:
        return failed
    return f"ran {workflow} again" if response.status == 201 else failed


def _withdraw(client: GitHubClient, repo: str, sha: str, title: str, sleep: Callable[[float], None]) -> bool:
    """Write a newer ``E2E`` check that fails and has no mark, so the pass of the fast track no longer is the newest.
    Tried three times (a write is not repeated by the client); True when it was written."""
    body = {
        "name": CONTEXT,
        "head_sha": sha,
        "status": "completed",
        "conclusion": "failure",
        "output": {"title": title, "summary": "Push a new commit, and fast-track again if it is still needed."},
    }
    for attempt in range(3):
        try:
            if client.request("POST", f"/repos/{repo}/check-runs", body=body).status in (200, 201):
                return True
        except GitHubError:
            pass
        if attempt < 2:
            sleep(2.0)
    return False


def apply(
    client: GitHubClient,
    repo: str,
    number: int,
    actor: str,
    reason: str,
    policy: Policy,
    run_url: str = "",
    sleep: Callable[[float], None] = time.sleep,
) -> str:
    """Fast-track the pull request. Raises ``ValueError`` with the sentence the person reads when it is refused."""
    repo = check_repo(repo)
    rule = policy.fast_track
    if rule is None:
        raise ValueError("the policy of this repository has no fast_track: nobody may fast-track")
    if not LOGIN.fullmatch(actor):
        raise ValueError("the actor is not a login")
    pull = get(client, f"/repos/{repo}/pulls/{number}")
    head = pull.get("head")
    sha = check_sha(str(head.get("sha", ""))) if isinstance(head, Mapping) else ""
    user = pull.get("user")
    author = str(user.get("login", "")) if isinstance(user, Mapping) else ""
    why = clean_reason(reason)
    is_open = pull.get("state") == "open"
    base = pull.get("base")
    base_sha = check_sha(str(base.get("sha", ""))) if isinstance(base, Mapping) and is_open else ""
    files, listed = _files(client, repo, base_sha, sha) if is_open else ([], 0)
    total = pull.get("changed_files")
    shared = _same_head(client, repo, sha, number) if is_open else []
    stop = refusal(
        actor=actor,
        in_team=_in_team(client, repo.split("/", 1)[0], rule.team, actor),
        author=author,
        files=files,
        reason=why,
        state=str(pull.get("state")),
        team=rule.team,
        allow_author=rule.allow_author,
        protected=rule.protected_paths,
        # the whole list: a comparison holds 300 files at most, so compare with the total the pull request reports
        files_known=not is_open or (isinstance(total, int) and not isinstance(total, bool) and listed == total),
        shared_with=shared,
    )
    if stop is not None:
        raise ValueError(f"fast track refused: {stop}")
    fast = FastTrack(sha, number, actor, why)
    # The E2E check first: if it cannot be written nothing has been stopped, and the CI workflow, run again, reads it.
    summary = (
        f"> **Fast track** by @{actor}: {why}\n\nEvery test of commit `{sha[:7]}` is skipped. A new commit has none."
    )
    body = {
        "name": CONTEXT,
        "head_sha": sha,
        "status": "completed",
        "conclusion": "success",
        "output": {"title": fast.title[:140], "summary": summary, "text": encode(fast)},
    }
    if run_url:
        body["details_url"] = run_url
    response = client.request("POST", f"/repos/{repo}/check-runs", body=body)
    if response.status not in (200, 201):
        raise GitHubError(response.status, f"writing the {CONTEXT} check failed")
    # A pull request that took the commit as its head while the check was written would pass on it too: look again now
    # that the check is there, and withdraw it (a newer check without the mark) when there is one. A lookup that fails
    # is an answer that is not known: the check is withdrawn then, too.
    if is_open:
        late: list[int] | None
        try:
            late = _same_head(client, repo, sha, number)
        except GitHubError:
            late = None
        if late is None or late:
            also = ", ".join(f"#{n}" for n in sorted(late or [])[:3])
            withdrawn = (
                f"Fast track withdrawn: {also} has the same head commit"
                if late
                else "Fast track withdrawn: the other pull requests could not be read"
            )
            if not _withdraw(client, repo, sha, withdrawn, sleep):
                raise ValueError(
                    f"fast track NOT withdrawn: {withdrawn.lower()}, and the E2E check of commit {sha[:7]} "
                    "still passes (the mark is active): push a new commit"
                )
            raise ValueError(f"fast track refused: {withdrawn}")
    # From here the fast track stands: what goes wrong is said to the person, it does not undo anything.
    notes: list[str] = []
    try:
        stopped, failed = cancel_suites(client, repo, number, sha)
        notes += [f"stopped {', '.join(sorted(set(stopped)))}"] if stopped else []
        notes += [f"could not stop {', '.join(sorted(set(failed)))}"] if failed else []
    except GitHubError:
        notes.append("could not look for suites that still run")
    if rule.ci_check is None:
        again = rerun_ci(client, repo, sha, rule.ci_workflow, sleep)
        if again:
            notes.append(again)
    else:
        notes.append(f"the {rule.ci_check} check is written next")
    more = f", {'; '.join(notes)}" if notes else ""
    return f"{fast.title} (commit {sha[:7]}{more})"


def write_ci(
    client: GitHubClient,
    repo: str,
    number: int,
    policy: Policy,
    run_url: str = "",
    sleep: Callable[[float], None] = time.sleep,
    wait: float = CANCEL_WAIT,
) -> str:
    """Write the repository's required ``CI`` check for a fast-tracked pull request. ``client`` holds the workflow's own
    token (``github.token``), so GitHub attributes the check to GitHub Actions, the source the ruleset requires; the
    token of the OSAC CI app would not do. Nothing is believed from the caller: the pull request must be open and its
    head commit must carry a fast track made for it (the app's ``E2E`` check), or nothing is written.

    The runs of the CI workflow for the commit are stopped first and waited for, because a run that ends later writes
    its own ``CI`` check, which would replace this one. A run that already passed is left alone (the check passes).
    Raises ``ValueError`` with the sentence the person reads."""
    repo = check_repo(repo)
    rule = policy.fast_track
    if rule is None or rule.ci_check is None:
        raise ValueError("the policy has no fast_track.ci_check: nothing to write")
    pull = get(client, f"/repos/{repo}/pulls/{number}")
    head = pull.get("head")
    sha = check_sha(str(head.get("sha", ""))) if isinstance(head, Mapping) else ""
    if pull.get("state") != "open" or not sha:
        raise ValueError("the pull request is not open")
    fast = fast_track_on(client, repo, sha, number)
    if fast is None:
        raise ValueError(f"commit {sha[:7]} has no fast track for #{number}: nothing is written")
    path = f"/repos/{repo}/actions/workflows/{urllib.parse.quote(rule.ci_workflow, safe='')}/runs"
    runs = _runs(client, path, {"head_sha": sha, "event": "pull_request"})
    newest = max(runs, key=lambda r: int(r["id"])) if runs else None
    if newest is not None and newest.get("status") == "completed" and newest.get("conclusion") == "success":
        return f"{rule.ci_check} had already passed on commit {sha[:7]}"
    live = [r for r in runs if r.get("status") != "completed"]
    for run in live:
        if not _cancel(client, repo, int(run["id"])):
            raise ValueError(f"could not stop the run {run['id']} of {rule.ci_workflow}: nothing is written")
    waited = 0.0
    while live and waited < wait:
        live = [
            r for r in live if get(client, f"/repos/{repo}/actions/runs/{int(r['id'])}").get("status") != "completed"
        ]
        if live:
            sleep(2.0)
            waited += 2.0
    if live:
        raise ValueError(f"a run of {rule.ci_workflow} did not end in {int(wait)} s: nothing is written")
    summary = f"> **Fast track** by @{fast.login}: {fast.reason}\n\nThe tests of commit `{sha[:7]}` were skipped."
    body = {
        "name": rule.ci_check,
        "head_sha": sha,
        "status": "completed",
        "conclusion": "success",
        "output": {"title": fast.title[:140], "summary": summary},
    }
    if run_url:
        body["details_url"] = run_url
    response = client.request("POST", f"/repos/{repo}/check-runs", body=body)
    if response.status not in (200, 201):
        raise GitHubError(response.status, f"writing the {rule.ci_check} check failed")
    # The ruleset takes the check from GitHub Actions only: say so, at once, when it is not what was written (a token of
    # another app, or of a person, makes a check the required rule does not count).
    made = response.data if isinstance(response.data, Mapping) else {}
    app = made.get("app")
    source = str(app.get("slug", "")) if isinstance(app, Mapping) else ""
    if source != ACTIONS_APP or made.get("name") != rule.ci_check or made.get("conclusion") != "success":
        raise ValueError(
            f"the {rule.ci_check} check was written by {source or 'nobody known'}, not by {ACTIONS_APP}: "
            "the required rule does not count it. The workflow must use its own github.token"
        )
    return f"{rule.ci_check} written as passed on commit {sha[:7]} (by {source})"


def _pull_head(client: GitHubClient, repo: str, number: int) -> str:
    pull = get(client, f"/repos/{repo}/pulls/{number}")
    head = pull.get("head")
    if pull.get("state") != "open" or not isinstance(head, Mapping):
        return ""
    return check_sha(str(head.get("sha", "")))


def current(client: GitHubClient, repo: str, number: int) -> FastTrack | None:
    """The fast track of the pull request's current head commit, if it has one."""
    repo = check_repo(repo)
    sha = _pull_head(client, repo, number)
    return fast_track_on(client, repo, sha, number) if sha else None


def for_queue(client: GitHubClient, repo: str, head_ref: str) -> FastTrack | None:
    """The fast track that holds for a merge queue entry, or None. The pull request the entry is built from is named by
    its branch (``gh-readonly-queue/<base>/pr-<N>-<sha>``); it must be open, and the ``E2E`` check of its current head
    commit, written by the app, must carry a fast track for that commit. Nothing the entry says can make it look
    fast-tracked: the branch only names a pull request, and the proof is read from the app's check."""
    found = QUEUE_REF.fullmatch(head_ref)
    return current(client, repo, int(found.group(1))) if found else None


def outputs(fast: FastTrack | None) -> dict[str, Any]:
    """The plain facts, for a workflow to read."""
    return {"fast": fast is not None, "login": fast.login if fast else "", "reason": fast.reason if fast else ""}


def entry_check(client: GitHubClient, repo: str, sha: str, detail: str, run_url: str = "") -> None:
    """Write the ``E2E`` check of a merge queue entry that is not tested: passed, and why (``detail`` is
    ``login: reason``)."""
    post_status(client, repo, sha, CONTEXT, "success", f"Fast track: skipped by {detail}", run_url, "checks")
