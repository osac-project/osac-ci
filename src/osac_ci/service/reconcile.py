"""One look at one pull request: read its whole state from GitHub, decide, and say what should be on it.

This is the only place the service decides, and it decides from the state alone (never from the event that woke it), so
calling it twice, late, or after a restart gives the same answer. The E2E decision is osac-ci's own (``e2e_start``); the
CI state is read from the jobs of the one CI run of the head commit. In this first step the answer is a ``Plan``: what
the service would write and start, which the server logs and nothing applies.
"""

from __future__ import annotations

import base64
import tempfile
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import quote

from osac_ci import yamlio
from osac_ci.e2e_start import Action, Decision, Inputs, decide, fetch_inputs, line_state
from osac_ci.github.api import GitHubClient, GitHubError, check_repo, get, paginate
from osac_ci.planner import latest_checks
from osac_ci.policy import Policy, load_policy
from osac_ci.service.config import Repo

FAILED = frozenset({"failure", "timed_out", "cancelled", "action_required", "startup_failure", "stale"})
POLICY_TTL = 60.0  # seconds a policy read from the default branch is kept before it is read again


@dataclass(frozen=True)
class CiState:
    """The jobs of the newest CI run of the commit: ``state`` is none (no run), running, failed or passed."""

    state: str
    run_id: int = 0
    passed: int = 0
    failed: tuple[str, ...] = ()
    running: tuple[str, ...] = ()


@dataclass(frozen=True)
class Plan:
    repo: str
    number: int
    head_sha: str
    open: bool
    draft: bool
    ci: CiState
    e2e: str  # none | pending | running | failed | passed
    e2e_why: str
    gate: str  # pending | failed | passed (never neutral: a required check counts neutral as passed)
    gate_why: str
    decision: str  # the E2E decision's action
    start: tuple[str, ...]  # the suites the E2E run would start
    actions: tuple[str, ...]  # what the service would write or start, in words

    def as_dict(self) -> dict[str, Any]:
        return {
            "repo": self.repo,
            "pr": self.number,
            "sha": self.head_sha[:12],
            "open": self.open,
            "draft": self.draft,
            "ci": {"state": self.ci.state, "run": self.ci.run_id, "passed": self.ci.passed,
                   "failed": list(self.ci.failed), "running": list(self.ci.running)},
            "e2e": self.e2e, "e2e_why": self.e2e_why, "gate": self.gate, "gate_why": self.gate_why,
            "decision": self.decision, "start": list(self.start), "actions": list(self.actions),
        }  # fmt: skip


def ci_state(client: GitHubClient, repo: str, sha: str, workflow: str, sum_job: str = "") -> CiState:
    """The newest run of ``workflow`` for the commit on a pull request, and its latest jobs. One run holds every cheap
    job, so this is two requests, whatever the number of jobs. ``sum_job`` is a job that only adds the others up: it is
    not one of them."""
    path = f"/repos/{check_repo(repo)}/actions/workflows/{quote(workflow, safe='')}/runs"
    runs = [r for r in paginate(client, path, key="workflow_runs", params={"head_sha": sha}) if isinstance(r, Mapping)]
    runs = [r for r in runs if r.get("event") in ("pull_request", "merge_group") and isinstance(r.get("id"), int)]
    if not runs:
        return CiState("none")
    run = max(runs, key=lambda r: int(r["id"]))
    jobs = paginate(
        client, f"/repos/{repo}/actions/runs/{int(run['id'])}/jobs", key="jobs", params={"filter": "latest"}
    )
    passed, failed, running = 0, [], []
    for job in jobs:
        name = str(job.get("name") or "")
        if sum_job and name == sum_job:
            continue
        if job.get("status") != "completed":
            running.append(name)
        elif job.get("conclusion") in FAILED:
            failed.append(name)
        elif job.get("conclusion") == "success":
            passed += 1
    state = "running" if running else "failed" if failed else "passed"
    if run.get("status") != "completed" and state == "passed":
        state = "running"  # the run has jobs still to come (a matrix or a later stage not created yet)
    return CiState(state, int(run["id"]), passed, tuple(sorted(failed)), tuple(sorted(running)))


_E2E_STATE = {
    Action.START: ("pending", "would start"),
    Action.WAIT_APPROVAL: ("pending", "waiting for an approval of the head commit"),
    Action.BLOCKED_CHANGES_REQUESTED: ("pending", "changes were requested"),
    Action.BLOCKED_CHEAP_FAILED: ("pending", "waiting for CI to pass"),
    Action.SKIP_DRAFT: ("pending", "a draft"),
    Action.SKIP_CLOSED: ("none", "the pull request is closed"),
    Action.ALREADY_PASSED: ("passed", "every suite the change needs passed"),
    Action.SKIP_NOT_APPLICABLE: ("passed", "not affected by this change"),
    Action.SKIP_FAST_TRACKED: ("passed", "fast-tracked"),
    Action.RUNNING_BY_HAND: ("running", "suites run by hand"),
}


def e2e_state(decision: Decision, inputs: Inputs) -> tuple[str, str]:
    """What the E2E sum should say: a suite line that failed or still runs comes first, then the decision."""
    latest = latest_checks(inputs.check_runs)
    lines = {suite: line_state(latest, check) for suite, check in decision.selected_checks}
    if failed := sorted(s for s, state in lines.items() if state == "failed"):
        return "failed", f"failed: {', '.join(failed)}"
    if running := sorted(s for s, state in lines.items() if state == "active"):
        return "running", f"running: {', '.join(running)}"
    state, why = _E2E_STATE.get(decision.action, ("pending", decision.action.value))
    if decision.action is Action.START:
        why = f"would start: {', '.join(decision.suites)}"
    return state, why


def gate(ci: CiState, e2e: str, draft: bool) -> tuple[str, str]:
    """The one required check: failed as soon as anything failed, passed only when everything passed."""
    if ci.state == "failed":
        return "failed", f"CI failed: {', '.join(ci.failed)}"
    if e2e == "failed":
        return "failed", "E2E failed"
    if draft:
        return "pending", "a draft"
    if ci.state == "passed" and e2e == "passed":
        return "passed", "CI and E2E passed"
    waiting = [name for name, state in (("CI", ci.state), ("E2E", e2e)) if state != "passed"]
    return "pending", f"waiting for {' and '.join(waiting)}"


def actions_of(
    ci: CiState, e2e: str, e2e_why: str, gate_state: str, gate_why: str, start: Sequence[str]
) -> tuple[str, ...]:
    said = [
        f"write CI: {ci.state}" + (f" ({', '.join(ci.failed)})" if ci.failed else ""),
        f"write E2E: {e2e} ({e2e_why})",
        f"write CI Autopilot: {gate_state} ({gate_why})",
    ]
    if start:
        said.append(f"start the E2E run: {', '.join(start)}")
    return tuple(said)


def reconcile(
    client: GitHubClient,
    repo: str,
    number: int,
    policy: Policy,
    settings: Repo,
    *,
    fetch: Callable[..., Inputs] = fetch_inputs,
    decide_fn: Callable[[Inputs], Decision] = decide,
) -> Plan:
    repo = check_repo(repo)
    inputs = fetch(client, policy, repo, number, org_client=client)
    decision = decide_fn(inputs)
    is_open = inputs.state == "open"
    ci = (
        ci_state(client, repo, inputs.head_sha, settings.ci_workflow, settings.ci_sum_job)
        if is_open
        else CiState("none")
    )
    e2e, e2e_why = e2e_state(decision, inputs)
    gate_state, gate_why = gate(ci, e2e, inputs.draft) if is_open else ("pending", "the pull request is closed")
    start = decision.suites if decision.starts else ()
    actions = actions_of(ci, e2e, e2e_why, gate_state, gate_why, start) if is_open else ()
    return Plan(repo, number, inputs.head_sha, is_open, inputs.draft, ci, e2e, e2e_why, gate_state, gate_why,
                decision.action.value, start, actions)  # fmt: skip


def _read_file(client: GitHubClient, repo: str, path: str, ref: str) -> str:
    data = get(client, f"/repos/{repo}/contents/{quote(path)}", {"ref": ref})
    if not isinstance(data, Mapping) or data.get("encoding") != "base64":
        raise GitHubError(0, f"{path} is not a file of {repo}")
    return base64.b64decode(str(data.get("content") or "")).decode("utf-8")


def read_policy(client: GitHubClient, repo: str, path: str) -> Policy:
    """The repository's policy from its default branch, with the path filters file it points at (relative to the
    policy). They are written to a private temporary directory only to reuse ``load_policy`` as it is."""
    repo = check_repo(repo)
    branch = str(get(client, f"/repos/{repo}").get("default_branch") or "main")
    text = _read_file(client, repo, path, branch)
    raw = yamlio.load(text)
    filters = raw.get("path_filters") if isinstance(raw, dict) else None
    with tempfile.TemporaryDirectory(prefix="osac-ci-policy-") as tmp:
        here = Path(tmp) / "policy"
        here.mkdir()
        (here / "policy.yml").write_text(text, encoding="utf-8")
        if isinstance(filters, dict) and isinstance(filters.get("file"), str):
            relative = PurePosixPath(filters["file"])
            if relative.is_absolute() or ".." in relative.parts:
                raise GitHubError(0, f"the policy of {repo} points outside its directory")
            source = str(PurePosixPath(path).parent / relative)
            target = here / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(_read_file(client, repo, source, branch), encoding="utf-8")
        return load_policy(here / "policy.yml")


class Policies:
    """The policy of each repository, read again at most every ``POLICY_TTL`` seconds."""

    def __init__(self, now: Callable[[], float] = time.monotonic, read: Callable[..., Policy] = read_policy) -> None:
        self._now, self._read = now, read
        self._kept: dict[str, tuple[Policy, float]] = {}
        self._lock = threading.Lock()

    def get(self, client: GitHubClient, repo: str, path: str) -> Policy:
        with self._lock:
            kept = self._kept.get(repo)
            if kept and self._now() - kept[1] < POLICY_TTL:
                return kept[0]
        policy = self._read(client, repo, path)
        with self._lock:
            self._kept[repo] = (policy, self._now())
        return policy
