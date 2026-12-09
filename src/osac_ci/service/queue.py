"""A merge queue entry: its commit gets the same gate as a pull request, from its own CI run and its own E2E run.

GitHub builds a commit for each entry (the base, the entries ahead of it, and the pull request) and waits for the
required checks on it. The look at an entry reads everything from GitHub, as for a pull request: the entries of the
queue (which says the entry still exists and which pull request it is), the files the entry changes (base to entry,
which also covers the entries ahead of it), the entry's CI run (``ci.yml`` on ``merge_group``) and the E2E run the
service started for it. No approval is checked here: a pull request is only queued once GitHub's rules are met, and the
E2E run checks by itself that its commit is a queue entry (its ``verify`` job).

When the entry fails, the gate fails at once and its runs are cancelled, so the queue lets it go without waiting for
the slowest suite; when it has left the queue (merged, removed, or rebuilt as another commit), its runs that still go
are cancelled and nothing is written.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

from osac_ci.e2e_start import suites_for_files
from osac_ci.github.api import GitHubClient, GitHubError, check_repo
from osac_ci.policy import Policy
from osac_ci.service.config import Repo
from osac_ci.service.panel import ci_detail, render
from osac_ci.service.reconcile import (
    E2E_SUM,
    GATE,
    START_WINDOW,
    STARTED,
    CiState,
    JobEnd,
    check_of,
    ci_runs,
    ci_state,
    find_run,
    gate,
    run_state,
)
from osac_ci.service.webhook import QUEUE_RUN
from osac_ci.service.writer import Check, dispatch, own_checks, put_check

COMPARE_MAX = 300  # a comparison lists at most this many files: more means "not known", and every suite runs
ENTRIES = """query($owner: String!, $name: String!, $branch: String!) {
  repository(owner: $owner, name: $name) {
    mergeQueue(branch: $branch) {
      entries(first: 100) { nodes { headCommit { oid } baseCommit { oid } pullRequest { number } } }
    }
  }
}"""


@dataclass(frozen=True)
class Entry:
    sha: str
    number: int
    base_sha: str


@dataclass(frozen=True)
class EntryPlan:
    repo: str
    sha: str
    number: int
    present: bool
    ci: CiState
    e2e: str
    e2e_why: str
    gate: str
    gate_why: str
    start: tuple[str, ...]
    checks: tuple[Check, ...]
    cancel: tuple[int, ...]  # runs of the entry to stop: it failed, or it left the queue
    ended: tuple[JobEnd, ...] = ()  # the jobs of the entry's CI run and E2E run that have ended, for the history

    def as_dict(self) -> dict[str, Any]:
        return {
            "repo": self.repo, "entry": self.sha[:12], "pr": self.number, "present": self.present,
            "ci": {"state": self.ci.state, "run": self.ci.run_id, "failed": list(self.ci.failed)},
            "e2e": self.e2e, "e2e_why": self.e2e_why, "gate": self.gate, "gate_why": self.gate_why,
            "start": list(self.start), "cancel": list(self.cancel),
        }  # fmt: skip


def queue_entries(client: GitHubClient, repo: str, branch: str) -> tuple[Entry, ...]:
    owner, name = check_repo(repo).split("/")
    body = {"query": ENTRIES, "variables": {"owner": owner, "name": name, "branch": branch}}
    answer = client.request("POST", "/graphql", body=body)
    data = answer.data if isinstance(answer.data, Mapping) else {}
    if answer.status != 200 or data.get("errors"):
        raise GitHubError(answer.status, f"reading the merge queue of {repo} failed")
    queue = ((data.get("data") or {}).get("repository") or {}).get("mergeQueue") or {}
    found: list[Entry] = []
    for node in (queue.get("entries") or {}).get("nodes") or []:
        head, base, pull = node.get("headCommit"), node.get("baseCommit"), node.get("pullRequest")
        if isinstance(head, Mapping) and isinstance(pull, Mapping) and isinstance(pull.get("number"), int):
            base_sha = str(base.get("oid") or "") if isinstance(base, Mapping) else ""
            found.append(Entry(str(head.get("oid") or ""), int(pull["number"]), base_sha))
    return tuple(found)


def entry_files(client: GitHubClient, repo: str, base: str, head: str) -> tuple[str, ...]:
    """The files the entry changes against its base, or () when they are not known (every suite then runs)."""
    if not base:
        return ()
    answer = client.request("GET", f"/repos/{check_repo(repo)}/compare/{quote(base)}...{quote(head)}")
    data = answer.data if isinstance(answer.data, Mapping) else {}
    files = data.get("files")
    if answer.status != 200 or not isinstance(files, list) or len(files) >= COMPARE_MAX:
        return ()
    names: list[str] = []
    for raw in files:
        if isinstance(raw, Mapping):
            names.append(str(raw.get("filename") or ""))
            if raw.get("previous_filename"):
                names.append(str(raw["previous_filename"]))
    return tuple(n for n in names if n)


def _live_ci_runs(client: GitHubClient, repo: str, sha: str, workflow: str) -> tuple[int, ...]:
    runs = [run for run, _ in ci_runs(client, repo, sha, workflow) if run.get("event") == "merge_group"]
    return tuple(int(r["id"]) for r in runs if r.get("status") != "completed" and isinstance(r.get("id"), int))


def reconcile_entry(
    client: GitHubClient,
    repo: str,
    sha: str,
    policy: Policy,
    settings: Repo,
    *,
    app_id: str,
    branch: str,
    now: Callable[[], float] = time.time,
) -> EntryPlan:
    repo = check_repo(repo)
    entry = next((e for e in queue_entries(client, repo, branch) if e.sha == sha), None)

    def is_this_entry(name: str) -> bool:
        found = QUEUE_RUN.fullmatch(name)
        return found is not None and found["sha"] == sha

    needed = suites_for_files(policy, entry_files(client, repo, entry.base_sha, sha)) if entry else ()
    run = find_run(client, repo, settings.e2e_workflow, is_this_entry, needed)
    if entry is None:
        # Gone from the queue (merged, removed, rebuilt): stop what still runs for it, write nothing.
        live = (run.id,) if run and run.status != "completed" else ()
        live += _live_ci_runs(client, repo, sha, settings.ci_workflow)
        none = CiState("none")
        return EntryPlan(
            repo, sha, 0, False, none, "none", "not in the queue", "pending", "not in the queue", (), (), live
        )
    ci = ci_state(client, repo, sha, settings.ci_workflow, settings.ci_sum_job)
    start: tuple[str, ...] = ()
    marker = ""
    if run is not None:
        e2e, e2e_why = run_state(run, needed)
    elif not needed:
        e2e, e2e_why = "passed", "not affected by this change"
    else:
        own = own_checks(client, repo, sha, app_id)
        mark = own.get(E2E_SUM)
        started_at = mark.external_id.removeprefix(STARTED) if mark and mark.external_id.startswith(STARTED) else ""
        if started_at.isdigit() and now() - int(started_at) < START_WINDOW:
            e2e, e2e_why, marker = "running", "starting the E2E run", mark.external_id if mark else ""
        else:
            start, marker = needed, f"{STARTED}{int(now())}"
            e2e, e2e_why = "running", f"starting: {', '.join(start)}"
    gate_state, gate_why = gate(ci, e2e, False)
    rows = [("CI", ci.state, ci_detail(ci.passed, ci.failed, ci.running)), ("E2E", e2e, e2e_why)]
    panel = render(
        gate_state, gate_why, rows, sha, "merge queue entry of pull request", entry.number, run.url if run else ""
    )
    checks = (
        check_of(E2E_SUM, e2e, e2e_why, run.url if run else "", marker),
        check_of(GATE, gate_state, gate_why, summary=panel),
    )
    cancel: tuple[int, ...] = ()
    if gate_state == "failed":
        # The entry is out: stop the rest of its work so the runners are free for the entries behind it.
        cancel = ((run.id,) if run and run.status != "completed" else ()) + _live_ci_runs(
            client, repo, sha, settings.ci_workflow
        )
    ended = ci.ended + (run.ended if run else ())
    return EntryPlan(
        repo, sha, entry.number, True, ci, e2e, e2e_why, gate_state, gate_why, start, checks, cancel, ended
    )


def apply_entry(client: GitHubClient, plan: EntryPlan, settings: Repo, app_id: str, branch: str) -> tuple[str, ...]:
    """Start the entry's E2E run (before a check says so), write its checks, then stop what has to stop."""
    done: list[str] = []
    if plan.start:
        inputs = {"number": str(plan.number), "sha": plan.sha, "suites": json.dumps(list(plan.start)), "queue": "true"}
        dispatch(client, plan.repo, settings.e2e_workflow, branch, inputs)
        done.append(f"started the queue E2E run: {', '.join(plan.start)}")
    if plan.checks:
        own = own_checks(client, plan.repo, plan.sha, app_id)
        for check in plan.checks:
            how = put_check(client, plan.repo, plan.sha, check, own.get(check.name))
            if how != "kept":
                done.append(f"{how} {check.name}: {check.conclusion or check.status} ({check.title})")
    for run_id in plan.cancel:
        answer = client.request("POST", f"/repos/{check_repo(plan.repo)}/actions/runs/{run_id}/cancel")
        done.append(f"cancelled run {run_id}" if answer.status in (202, 409) else f"could not cancel run {run_id}")
    return tuple(done)
