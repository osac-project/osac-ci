"""Command line: validate a policy and explain PRs.

    osac-ci policy check policy/osac.yml
    osac-ci explain --policy policy/osac.yml --snapshot snapshot.json [--mode pr|queue]
    GH_TOKEN=... osac-ci explain-pr --policy policy/osac.yml --repo osac-project/osac --number 1438
    GH_TOKEN=... osac-ci replay --policy policy/osac.yml --repo osac-project/osac --days 60 --limit 100
    GH_TOKEN=... osac-ci report --policy policy/osac.yml --repo osac-project/osac --out-dir report

`explain` is offline: it turns a recorded snapshot into the verdict the control plane would publish.
`explain-pr` reads one live PR (read-only) and does the same. `replay` reads recently merged PRs and reports
whether the planner agrees they were ready (the parity evidence). None of them writes anything to GitHub.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
import sys
import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from osac_ci import (
    autopilot_summary,
    bot_approve,
    cancel_older,
    cheap_jobs,
    cheap_stage,
    clean_runs,
    e2e_check,
    e2e_dispatch,
    e2e_start,
    e2e_suites_check,
    fast_track,
    jira_reference,
    lockfacts,
    manual_run,
    queue_gate,
    queue_guard,
)
from osac_ci import compare as compare_mod
from osac_ci import e2e_compare as e2e_compare_mod
from osac_ci.authorize import authorize, override, reply
from osac_ci.compare import required_contexts
from osac_ci.flow import FlowError, flow
from osac_ci.github.api import GitHubClient, GitHubError, HttpClient, Response, rate_remaining
from osac_ci.github.snapshot import fetch_snapshot, parse_queue_branch
from osac_ci.model import CheckRun, LabelEvent, Mode, Review, Snapshot
from osac_ci.planner import plan_or_error
from osac_ci.policy import PolicyError, load_policy
from osac_ci.publish import CHECK_NAME, describe, find_open_prs, publish_pr, publish_queue, sweep
from osac_ci.render import render_markdown
from osac_ci.replay import load_explained, render, replay, to_json
from osac_ci.report import build_report, write_all
from osac_ci.rules_page import render_rules
from osac_ci.stale import StaleRules

TOKEN_ENV = ("GH_TOKEN", "GITHUB_TOKEN")
COMMENT_ENV = "OSAC_CI_COMMENT"  # the comment text; it is user input, so it never travels on the command line
APPROVE_TOKEN_ENV = "OSAC_CI_APPROVE_TOKEN"  # the bot's own credential, used only to submit an approval
ORG_TOKEN_ENV = "OSAC_CI_ORG_TOKEN"  # optional: a token that can only read the organization (membership, teams)
LINES_TOKEN_ENV = "OSAC_CI_LINES_TOKEN"  # optional: the app's token, to write the lines of the suites
EDIT_TOKEN_ENV = "OSAC_CI_EDIT_TOKEN"  # optional: the workflow's own token, to edit the control comment quietly
STATUSES_TOKEN_ENV = "OSAC_CI_STATUSES_TOKEN"  # optional: a token that can read commit statuses (the suite lines)


def snapshot_from_dict(data: dict[str, Any]) -> Snapshot:
    """Build a Snapshot from JSON. Unknown keys are rejected so a recorded fixture cannot silently drift."""
    allowed = {
        "repo", "number", "head_sha", "is_draft", "is_fork", "author", "author_is_org_member", "fork_owner",
        "fork_owner_is_org_member", "labels", "reviews", "label_events", "check_runs", "changed_files",
        "in_merge_queue", "queued_per_events", "base_ref", "codeowners", "team_members", "change_fingerprints",
    }  # fmt: skip
    unknown = set(data) - allowed
    if unknown:
        raise ValueError(f"unknown snapshot keys: {sorted(unknown)}")
    kwargs: dict[str, Any] = {
        k: v
        for k, v in data.items()
        if k not in {"labels", "reviews", "label_events", "check_runs", "changed_files", "team_members"}
    }
    return Snapshot(
        **kwargs,
        labels=frozenset(data.get("labels", ())),
        reviews=tuple(Review(**r) for r in data.get("reviews", ())),
        label_events=tuple(LabelEvent(**e) for e in data.get("label_events", ())),
        check_runs=tuple(CheckRun(**c) for c in data.get("check_runs", ())),
        changed_files=tuple(data.get("changed_files", ())),
        team_members={t: (None if m is None else frozenset(m)) for t, m in data.get("team_members", {}).items()},
    )


class _NoOrgToken:
    """Stands in for the organization client when it was required but is missing: every lookup fails loudly, so the
    PR gets a visible planner-error with the cause instead of an answer from a token that cannot see the org."""

    def request(self, method: str, path: str, *, params: Mapping[str, str] | None = None, body: Any = None) -> Response:
        raise GitHubError(0, f"{ORG_TOKEN_ENV} is not available (the organization app token could not be created)")


def _non_negative(text: str) -> int:
    value = int(text)
    if value < 0:
        raise argparse.ArgumentTypeError(f"must not be negative, got {value}")
    return value


def build_statuses_client() -> GitHubClient | None:
    """A client that reads commit statuses, when ``OSAC_CI_STATUSES_TOKEN`` is set (the decision reads the pull request
    with the workflow's own token, which may not read statuses); None otherwise."""
    token = os.environ.get(STATUSES_TOKEN_ENV)
    return HttpClient(token) if token else None


def build_org_client(*, required: bool = False) -> GitHubClient | None:
    """A client for organization lookups only, when ``OSAC_CI_ORG_TOKEN`` is set; otherwise the main client is used.

    With ``required`` a missing token never falls back to the main client (it cannot read the organization): lookups
    fail instead, which the planner reports as an error."""
    token = os.environ.get(ORG_TOKEN_ENV)
    if token:
        return HttpClient(token)
    return _NoOrgToken() if required else None


def build_lines_client() -> GitHubClient | None:
    """A client that writes the lines of the suites, when ``OSAC_CI_LINES_TOKEN`` is set (the dispatch is made with the
    workflow's own token, the lines with the app's); None otherwise: the main client writes them."""
    token = os.environ.get(LINES_TOKEN_ENV)
    return HttpClient(token) if token else None


def build_edit_client() -> GitHubClient | None:
    """A client that edits the control comment quietly, when ``OSAC_CI_EDIT_TOKEN`` is set: an edit made with the
    workflow's own token starts no workflow, so it does not wake an ``issue_comment`` run in the repository. None
    otherwise: the main client edits, as it always did."""
    token = os.environ.get(EDIT_TOKEN_ENV)
    return HttpClient(token) if token else None


def build_approve_client() -> GitHubClient:
    """The client that submits approvals. Its token is separate from the one that reads, so the read token never needs
    the right to approve and a missing approval token fails before anything is decided."""
    token = os.environ.get(APPROVE_TOKEN_ENV)
    if not token:
        raise SystemExit(f"error: set {APPROVE_TOKEN_ENV} to the credential that submits the approval")
    return HttpClient(token)


def build_client(*, anonymous_ok: bool = False) -> GitHubClient:
    """The real client, with the token taken from the environment (never from an argument or a file).

    ``anonymous_ok`` lets a command that reads public data only go on without one; the rate limit is then GitHub's low
    one for unauthenticated requests, and a private repository answers "not found"."""
    for name in TOKEN_ENV:
        if token := os.environ.get(name):
            return HttpClient(token)
    if anonymous_ok:
        return HttpClient("", anonymous=True)
    raise SystemExit(f"error: set one of {' or '.join(TOKEN_ENV)} (for example GH_TOKEN=$(gh auth token))")


CHEAP_WORKFLOWS_HELP = (
    "JSON list of the names of the repository's own workflows whose jobs the status lists next to the E2E suites "
    "(empty: none)"
)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="osac-ci", description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)

    check = sub.add_parser("policy", help="policy tools").add_subparsers(dest="policy_command", required=True)
    check.add_parser("check", help="validate a policy file").add_argument("policy", type=Path)

    explain = sub.add_parser("explain", help="print the verdict for a recorded snapshot")
    explain.add_argument("--policy", type=Path, required=True)
    explain.add_argument("--snapshot", type=Path, required=True)
    explain.add_argument("--mode", choices=[m.value for m in Mode], default=Mode.PR.value)

    live = sub.add_parser("explain-pr", help="read one live PR (read-only) and print its verdict")
    live.add_argument("--policy", type=Path, required=True)
    live.add_argument("--repo", required=True, help="owner/name")
    live.add_argument("--number", type=int, required=True)
    live.add_argument("--org", help="org used for membership lookups (default: the repo owner)")
    live.add_argument("--mode", choices=[m.value for m in Mode], default=Mode.PR.value)
    live.add_argument(
        "--no-membership-lookup",
        action="store_true",
        help="approximate org membership from author_association (needs no org-scoped token)",
    )

    rpt = sub.add_parser("report", help="write a table of every open PR with its state, reason and next step")
    rpt.add_argument("--policy", type=Path, required=True)
    rpt.add_argument("--repo", required=True, help="owner/name")
    rpt.add_argument("--out-dir", type=Path, default=Path("report"))
    rpt.add_argument("--formats", default="md,html,json", help="comma separated: md, html, json")
    rpt.add_argument("--include-drafts", action="store_true")
    rpt.add_argument("--limit", type=int)
    rpt.add_argument("--workers", type=int, default=6)
    rpt.add_argument("--org", help="org used for membership lookups (default: the repo owner)")
    rpt.add_argument(
        "--lookup-membership", action="store_true", help="look up org membership (needs an org-scoped token)"
    )

    pub = sub.add_parser("publish", help="post the verdict of one PR (or every open PR) as the OSAC CI check run")
    pub.add_argument("--policy", type=Path, required=True)
    pub.add_argument("--repo", required=True, help="owner/name")
    target = pub.add_mutually_exclusive_group(required=True)
    target.add_argument("--number", type=int, help="publish for this PR")
    target.add_argument("--all", action="store_true", help="publish for every open PR (the periodic sweep)")
    pub.add_argument("--check-name", default=CHECK_NAME)
    pub.add_argument("--note", default="", help="text placed above the verdict in the check summary")
    pub.add_argument("--org", help="org used for membership lookups (default: the repo owner)")
    pub.add_argument("--limit", type=_non_negative, help="with --all: stop after this many PRs")
    pub.add_argument(
        "--recent", type=_non_negative, help="with --all: look at this many most recently updated PRs per sweep"
    )
    pub.add_argument(
        "--rotate", type=_non_negative, help="with --all: plus this many of the others, a different slice each sweep"
    )
    pub.add_argument(
        "--interval", type=_non_negative, default=600, help="seconds between sweeps, for the rotation (default 600)"
    )
    pub.add_argument(
        "--reserve",
        type=_non_negative,
        default=0,
        help="with --all: skip the PRs not started once fewer requests are left (approximate with several workers)",
    )
    pub.add_argument(
        "--stale-only",
        action="store_true",
        help="with --all: read only the PRs whose posted verdict is missing, a planner error, older than the PR's last "
        "change, stuck in progress or old (one listing instead of reading every PR); not with --recent or --rotate",
    )
    pub.add_argument(
        "--stale-after",
        type=_non_negative,
        default=1800,
        help="with --stale-only: seconds an in-progress verdict may stand before it is looked at again (default 1800)",
    )
    pub.add_argument(
        "--verdict-app-id",
        type=_non_negative,
        default=15368,
        help="with --stale-only: id of the GitHub App that posts the verdicts (default 15368, the Actions built-in "
        "token); 0 accepts a verdict posted by any app, for a check posted with another app's token",
    )
    pub.add_argument(
        "--max-age",
        type=_non_negative,
        default=21600,
        help="with --stale-only: refresh any verdict older than this many seconds, 0 for never (default 21600)",
    )
    pub.add_argument("--dry-run", action="store_true", help="print what would be posted, post nothing")
    pub.add_argument(
        "--require-org-token",
        action="store_true",
        help=f"never fall back to the main token for organization lookups: without {ORG_TOKEN_ENV} they fail visibly",
    )
    pub.add_argument(
        "--lookup-membership", action="store_true", help="look up org membership (needs an org-scoped token)"
    )

    que = sub.add_parser("publish-queue", help="post the verdict of a merge-queue commit as the OSAC CI check run")
    que.add_argument("--policy", type=Path, required=True)
    que.add_argument("--repo", required=True, help="owner/name")
    que.add_argument("--sha", required=True, help="the queue commit (40 hex digits)")
    que.add_argument("--branch", required=True, help="the queue branch, gh-readonly-queue/<base>/pr-<n>-<sha>")
    que.add_argument("--check-name", default=CHECK_NAME)
    que.add_argument("--note", default="")
    que.add_argument("--dry-run", action="store_true")

    auth = sub.add_parser(
        "authorize", help="handle an /ok-to-test <sha> comment (the comment text is read from the environment)"
    )
    auth.add_argument("--policy", type=Path, required=True)
    auth.add_argument("--repo", required=True, help="owner/name")
    auth.add_argument("--number", type=int, required=True)
    auth.add_argument("--commenter", required=True, help="login of whoever commented")
    auth.add_argument("--org", help="org used for the membership check (default: the repo owner)")
    auth.add_argument("--dry-run", action="store_true", help="decide, but post neither the check nor the reply")

    fnd = sub.add_parser("find-pr", help="print the number of the open PR(s) a workflow run belongs to, one per line")
    fnd.add_argument("--repo", required=True, help="owner/name")
    fnd.add_argument("--sha", required=True, help="head commit of the run (exact)")

    lst = sub.add_parser(
        "lock-status", help="print whether a job may start on a commit (locked, open, not-applicable or unknown)"
    )
    lst.add_argument("--repo", required=True, help="owner/name")
    lst.add_argument("--sha", required=True, help="the commit the job runs on (full sha)")
    lst.add_argument("--job", required=True, help="the job id in the policy")
    lst.add_argument("--check-name", default=CHECK_NAME)

    ovr = sub.add_parser(
        "override",
        help="handle an /override <sha> <reason> comment: waive the protected-path approval (text from env)",
    )
    ovr.add_argument("--policy", type=Path, required=True)
    ovr.add_argument("--repo", required=True, help="owner/name")
    ovr.add_argument("--number", type=int, required=True)
    ovr.add_argument("--commenter", required=True, help="login of whoever commented")
    ovr.add_argument("--dry-run", action="store_true", help="decide, but post neither the check nor the reply")

    cmp = sub.add_parser(
        "compare", help="compare 'OSAC CI says ready' with 'every required check passed' on every open PR"
    )
    cmp.add_argument("--policy", type=Path, required=True)
    cmp.add_argument("--repo", required=True, help="owner/name")
    cmp.add_argument("--branch", default="main", help="branch whose rules list the required checks")
    cmp.add_argument("--include-drafts", action="store_true")
    cmp.add_argument("--limit", type=int, help="most PRs to read (with --backfill: 100 unless given)")
    cmp.add_argument(
        "--backfill",
        type=int,
        metavar="DAYS",
        help="compare PRs merged in the last DAYS days, each as it stood when it was enqueued or merged, "
        "instead of the open PRs",
    )
    cmp.add_argument("--workers", type=int, default=6)
    cmp.add_argument("--org", help="org used for membership lookups (default: the repo owner)")
    cmp.add_argument("--lookup-membership", action="store_true", help="look up org membership (needs an org token)")
    cmp.add_argument("--json", action="store_true", help="print JSON instead of markdown")
    cmp.add_argument("--json-file", type=Path, help="also write the JSON here, so one run gives both formats")
    cmp.add_argument(
        "--fail-on-looser", action="store_true", help="exit 1 when OSAC CI says ready while a required check has not"
    )

    ec = sub.add_parser(
        "e2e-compare", help="compare the E2E start decision with what the current flow did, on every open pull request"
    )
    ec.add_argument("--policy", type=Path, required=True)
    ec.add_argument("--repo", required=True, help="owner/name")
    ec.add_argument("--branch", default="main", help="branch whose rules list the required checks")
    ec.add_argument("--include-drafts", action="store_true")
    ec.add_argument("--limit", type=int)
    ec.add_argument("--workers", type=int, default=6)
    ec.add_argument("--json", action="store_true", help="print JSON instead of markdown")
    ec.add_argument("--json-file", type=Path, help="also write the JSON here, so one run gives both formats")

    bot = sub.add_parser(
        "bot-decide",
        help="say whether a dependency-update pull request may be approved automatically, and why (approves nothing)",
    )
    bot.add_argument("--repo", required=True, help="owner/name")
    bot_which = bot.add_mutually_exclusive_group(required=True)
    bot_which.add_argument("--number", type=int, help="the pull request")
    bot_which.add_argument("--head-sha", help="the open pull request(s) with exactly this head commit")
    bot.add_argument("--json", action="store_true", help="print JSON instead of markdown")
    bot.add_argument("--json-file", type=Path, help="also write the JSON (a list, one entry per pull request) here")

    botlist = sub.add_parser(
        "bot-list", help="print, as a JSON list, the open pull requests of the update bots (the sweep looks at these)"
    )
    botlist.add_argument("--repo", required=True, help="owner/name")

    rules = sub.add_parser(
        "explain-rules",
        help="write the page that says how a pull request merges (who approves, which bots), from policy/flow.yml",
    )
    rules.add_argument(
        "--policy", type=Path, action="append", default=[], help="a repository policy file whose suites to list"
    )
    rules.add_argument("--output", type=Path, help="write the page here instead of printing it")
    rules.add_argument("--check", action="store_true", help="fail when --output is not what would be written now")

    approve = sub.add_parser(
        "bot-approve",
        help="approve a dependency-update pull request when bot-decide says so, for the commit it decided on",
    )
    approve.add_argument("--repo", required=True, help="owner/name")
    approve_which = approve.add_mutually_exclusive_group(required=True)
    approve_which.add_argument("--number", type=int, help="the pull request")
    approve_which.add_argument("--head-sha", help="the open pull request(s) with exactly this head commit")
    approve.add_argument("--json", action="store_true", help="print JSON instead of markdown")
    approve.add_argument("--json-file", type=Path, help="also write the JSON (a list, one entry per pull request) here")

    dec = sub.add_parser(
        "e2e-decide",
        help="say whether the full-install E2E should start for a pull request now, and why (starts nothing)",
    )
    dec.add_argument("--policy", type=Path, required=True)
    dec.add_argument("--repo", required=True, help="owner/name")
    which = dec.add_mutually_exclusive_group(required=True)
    which.add_argument("--number", type=int, help="the pull request")
    which.add_argument("--head-sha", help="the open pull request(s) with exactly this head commit")
    dec.add_argument("--json", action="store_true", help="print JSON instead of markdown")
    dec.add_argument("--json-file", type=Path, help="also write the JSON (a list, one entry per pull request) here")
    dec.add_argument(
        "--manual-comment-id",
        type=int,
        help=(
            "this comment (an edit of the control comment, or a /test comment) asks for suites by hand; "
            "needs --number and --manual-by"
        ),
    )
    dec.add_argument(
        "--manual-by", default="", help="who edited or wrote the comment (a member of the organization may ask)"
    )
    dec.add_argument(
        "--cheap-workflows",
        default="",
        metavar="JSON",
        help=CHEAP_WORKFLOWS_HELP + "; a /test comment may then run a failed job of them again",
    )
    dec.add_argument(
        "--manual-comment-body-file",
        type=Path,
        help=(
            "the text of the edited control comment as the event delivered it; its checked boxes are the request "
            "(the live comment may have been rewritten by the app since)"
        ),
    )

    rerun = sub.add_parser(
        "e2e-rerun",
        help="run failed jobs of the repository's own workflows again, as a /test comment asked (each is checked)",
    )
    rerun.add_argument("--repo", required=True, help="owner/name")
    rerun.add_argument("--sha", required=True, help="the head commit whose jobs they are")
    rerun.add_argument("--jobs", required=True, metavar="JSON", help="JSON list of the ids of the jobs")
    rerun.add_argument("--cheap-workflows", required=True, metavar="JSON", help=CHEAP_WORKFLOWS_HELP)
    rerun.add_argument("--policy", type=Path, required=True, help="the policy: its cheap jobs may be run again too")
    rerun.add_argument("--lines-kind", choices=e2e_check.KINDS, default="statuses")

    suites_cmd = sub.add_parser(
        "e2e-suites",
        help="list the E2E suites a set of changed files needs (a merge queue entry has no pull request to ask)",
    )
    suites_cmd.add_argument("--policy", type=Path, required=True)
    suites_cmd.add_argument(
        "--files-from", type=Path, required=True, help="a file with one changed path per line (as git diff --name-only)"
    )
    suites_cmd.add_argument(
        "--checks", action="store_true", help="print a JSON object, suite -> line name, instead of the list of suites"
    )
    suites_cmd.add_argument(
        "--cheap",
        action="store_true",
        help="print the list of the cheap jobs the controller runs (kind cheap with a workflow) that the change needs",
    )

    qgate = sub.add_parser(
        "autopilot-queue-gate",
        help="write the CI Autopilot check of a merge queue entry (in progress, passed, failed or cancelled)",
    )
    qgate.add_argument("--repo", required=True, help="owner/name")
    qgate.add_argument("--sha", required=True, help="the commit of the queue entry")
    qgate.add_argument("--run-id", type=int, required=True, help="the run that holds the jobs of the entry")
    qgate.add_argument(
        "--jobs", required=True, metavar="JSON", help="JSON list of the ids of the jobs (cheap and suites)"
    )
    qgate.add_argument("--result", required=True, choices=queue_gate.RESULTS)
    qgate.add_argument("--detail", default="", help="what failed or why it was cancelled")
    qgate.add_argument("--run-url", default="", help="link of the run, the details link of the check")

    erep = sub.add_parser(
        "e2e-report",
        help="show the e2e-decide answer on the pull request as the one E2E status, and say whether this run starts it",
    )
    erep.add_argument("--repo", required=True, help="owner/name")
    erep.add_argument("--decision-file", type=Path, required=True, help="the JSON file written by e2e-decide")
    erep.add_argument("--run-id", type=int, required=True, help="the workflow run that would start the suites")
    erep.add_argument("--run-url", default="", help="link of that run, shown on the check")
    erep.add_argument("--json", action="store_true", help="print JSON instead of markdown")
    erep.add_argument("--json-file", type=Path, help="also write the JSON answer here")
    erep.add_argument(
        "--kind", choices=e2e_check.KINDS, default="statuses", help="write commit statuses (default) or check runs"
    )
    erep.add_argument(
        "--lines-kind",
        choices=e2e_check.KINDS,
        default=None,
        help="where the lines of the suites are written (default: as --kind); a status links its row to the job",
    )

    edis = sub.add_parser(
        "e2e-dispatch",
        help="start the suites whose job in the policy names a workflow as runs of their own, and write their lines",
    )
    edis.add_argument("--repo", required=True, help="owner/name")
    edis.add_argument("--sha", required=True, help="the head commit the suites run for")
    edis.add_argument("--number", type=int, required=True, help="the pull request")
    edis.add_argument("--head-repo", required=True, help="owner/name of the repository that holds the commit")
    edis.add_argument("--fork-author", default="", help="login of the author of a fork pull request")
    edis.add_argument("--fork-association", default="", help="author association of a fork pull request")
    edis.add_argument(
        "--dispatch",
        required=True,
        metavar="JSON",
        help="JSON list of {suite, workflow, check, tier} (from e2e-report)",
    )
    edis.add_argument("--lines-kind", choices=e2e_check.KINDS, default="statuses")
    edis.add_argument("--run-url", default="", help="link of the workflow run that dispatches, shown on a failed line")
    edis.add_argument("--json-file", type=Path, help="write the runs started here, as JSON")

    sin = sub.add_parser(
        "suite-inputs",
        help="check the dispatch inputs of a suite against its pull request and print the fork author and association",
    )
    sin.add_argument("--repo", required=True, help="owner/name of the repository of the pull request")
    sin.add_argument("--number", type=int, required=True)
    sin.add_argument("--sha", required=True, help="the commit the suite was started for")
    sin.add_argument("--head-repo", required=True, help="the repository the suite was told holds the commit")

    eend = sub.add_parser(
        "e2e-suite-ended",
        help="a suite that ran as a run of its own has ended: complete its line and add up the E2E check",
    )
    eend.add_argument("--policy", type=Path, required=True)
    eend.add_argument("--repo", required=True, help="owner/name")
    eend.add_argument("--run-id", type=int, required=True, help="the run of the suite that ended")
    eend.add_argument("--title", required=True, help="the name of that run (its display title)")
    eend.add_argument("--workflow-path", required=True, help="the workflow file of that run (.github/workflows/...)")
    eend.add_argument("--lines-kind", choices=e2e_check.KINDS, default="statuses")

    erst = sub.add_parser(
        "e2e-suite-restarted",
        help="a suite that had ended is going again (a re-run): show it on its line and make the E2E check wait for it",
    )
    erst.add_argument("--policy", type=Path, required=True)
    erst.add_argument("--repo", required=True, help="owner/name")
    erst.add_argument("--run-id", type=int, required=True, help="the run of the suite that goes again")
    erst.add_argument("--title", required=True, help="the name of that run (its display title)")
    erst.add_argument("--workflow-path", required=True, help="the workflow file of that run (.github/workflows/...)")
    erst.add_argument("--lines-kind", choices=e2e_check.KINDS, default="statuses")
    cstart = sub.add_parser(
        "cheap-start",
        help="a pull request opened or got a commit: start its cheap jobs as runs of their own and write their lines",
    )
    cstart.add_argument("--policy", type=Path, required=True)
    cstart.add_argument("--repo", required=True, help="owner/name")
    cstart.add_argument("--number", type=int, required=True, help="the pull request")
    cstart.add_argument("--lines-kind", choices=e2e_check.KINDS, default="statuses")
    cstart.add_argument("--run-url", default="", help="link of this workflow run, shown on a line that could not start")

    cend = sub.add_parser(
        "cheap-ended",
        help="a cheap job that ran as a run of its own has ended: complete its line and add up the CI check",
    )
    cend.add_argument("--policy", type=Path, required=True)
    cend.add_argument("--repo", required=True, help="owner/name")
    cend.add_argument("--run-id", type=int, required=True, help="the run of the job that ended")
    cend.add_argument("--title", required=True, help="the name of that run (its display title)")
    cend.add_argument("--workflow-path", required=True, help="the workflow file of that run (.github/workflows/...)")
    cend.add_argument("--lines-kind", choices=e2e_check.KINDS, default="statuses")
    cend.add_argument(
        "--json-file", type=Path, help="write {number, wake} here: wake is true when the CI check just got its answer"
    )

    jira = sub.add_parser(
        "jira-reference",
        help="write the Jira reference line of a pull request (from Prow's label, or from the title)",
    )
    jira.add_argument("--policy", type=Path, required=True)
    jira.add_argument("--repo", required=True, help="owner/name")
    jira.add_argument("--number", type=int, required=True, help="the pull request")
    jira.add_argument("--lines-kind", choices=e2e_check.KINDS, default="statuses")

    asum = sub.add_parser(
        "autopilot-summary",
        help="say what just happened on a pull request in the CI Autopilot check (the app's own summary of every line)",
    )
    asum.add_argument("--policy", type=Path, required=True)
    asum.add_argument("--repo", required=True, help="owner/name")
    asum.add_argument("--number", type=int, required=True, help="the pull request")
    asum.add_argument("--event", default="", help="what happened, in a line (added to the events of the check)")
    asum.add_argument("--run-url", default="", help="link of the workflow run, the details link of the check")

    cstr = sub.add_parser(
        "clean-start-runs",
        help="delete the finished runs of the controller's entry workflow for a pull request (they add rows to it)",
    )
    cstr.add_argument("--repo", required=True, help="owner/name")
    cstr.add_argument("--number", type=int, required=True, help="the pull request")
    cstr.add_argument("--workflow", required=True, help="the entry workflow file, such as autopilot.yml")

    efin = sub.add_parser("e2e-finish", help="record how the suites ended, as the E2E status")
    efin.add_argument("--repo", required=True, help="owner/name")
    efin.add_argument("--sha", required=True, help="the head commit the E2E ran for")
    efin.add_argument("--result", required=True, choices=e2e_check.RESULTS)
    efin.add_argument("--run-url", default="", help="link of the workflow run, shown with the status")
    efin.add_argument("--detail", default="", help="text after the result (default: none)")
    efin.add_argument(
        "--kind", choices=e2e_check.KINDS, default="statuses", help="write commit statuses (default) or check runs"
    )
    efin.add_argument(
        "--manual",
        action="store_true",
        help="the run was started by hand: write the E2E check only when every suite in --selected-checks has passed",
    )
    efin.add_argument(
        "--dispatched",
        default="[]",
        metavar="JSON",
        help="JSON list of the suite ids that run as runs of their own: the check is then added up from all the lines",
    )
    efin.add_argument(
        "--selected-checks", default="{}", metavar="JSON", help="JSON object: suite id -> line name (from e2e-decide)"
    )
    efin.add_argument(
        "--suite-checks",
        default="{}",
        metavar="JSON",
        help="JSON object: suite id -> line name of the suites this run started; a failed run then lets their lines "
        "decide (a suite run again since, by hand, may have passed)",
    )

    mcom = sub.add_parser(
        "manual-comment",
        help="create or refresh the comment that lists the E2E suites with a checkbox each (starts nothing)",
    )
    mcom.add_argument("--policy", type=Path, required=True)
    mcom.add_argument("--repo", required=True, help="owner/name")
    mcom.add_argument("--number", type=int, required=True, help="the pull request")
    mcom.add_argument(
        "--decision-file", type=Path, help="the JSON file written by e2e-decide, for the answer to a request"
    )
    mcom.add_argument("--by", default="", help="who asked, for the answer")
    mcom.add_argument("--run-url", default="", help="link of the workflow run, shown with the answer")
    mcom.add_argument("--cheap-workflows", default="", metavar="JSON", help=CHEAP_WORKFLOWS_HELP)

    cold = sub.add_parser(
        "cancel-older",
        help="cancel the E2E run of an older commit of a pull request (found by the E2E line of that commit)",
    )
    cold.add_argument("--repo", required=True, help="owner/name")
    cold.add_argument("--number", type=int, required=True, help="the pull request")
    cold.add_argument("--head-sha", required=True, help="the head commit that was decided on: its run is left alone")

    crun = sub.add_parser(
        "clean-runs",
        help="delete the finished runs of service workflows that ended skipped (they only fill the Actions tab)",
    )
    crun.add_argument("--repo", required=True, help="owner/name of the repository whose runs are deleted")
    crun.add_argument(
        "--workflow", action="append", required=True, help="a workflow file name, such as e2e-pr.yml (repeatable)"
    )
    crun.add_argument("--min-age-minutes", type=int, default=clean_runs.MIN_AGE_MINUTES, help="only runs this old")
    crun.add_argument("--dry-run", action="store_true", help="list what would be deleted; delete nothing")

    ftrack = sub.add_parser(
        "fast-track",
        help="skip every test of a pull request, for a member of the policy's fast-track team (run by a workflow)",
    )
    ftrack.add_argument("--policy", type=Path, required=True)
    ftrack.add_argument("--repo", required=True, help="owner/name")
    ftrack.add_argument("--number", type=int, required=True, help="the pull request")
    ftrack.add_argument(
        "--actor", required=True, help="who runs it (github.triggering_actor of the run, never typed by a person)"
    )
    ftrack.add_argument("--reason", required=True, help="why, in a few words (shown on the pull request)")
    ftrack.add_argument("--run-url", default="", help="link of the workflow run, the details link of the check")

    fci = sub.add_parser(
        "fast-track-ci",
        help="write the required CI check of a fast-tracked pull request, with the workflow's own token",
    )
    fci.add_argument("--policy", type=Path, required=True)
    fci.add_argument("--repo", required=True, help="owner/name")
    fci.add_argument("--number", type=int, required=True, help="the pull request")
    fci.add_argument("--run-url", default="", help="link of the workflow run, the details link of the check")

    fcheck = sub.add_parser(
        "fast-track-check",
        help="say whether a pull request, or the pull request of a merge queue entry, is fast-tracked (prints JSON)",
    )
    fcheck.add_argument("--repo", required=True, help="owner/name")
    which = fcheck.add_mutually_exclusive_group(required=True)
    which.add_argument("--number", type=int, help="the pull request (a workflow of a pull request)")
    which.add_argument("--head-ref", help="the branch of the entry (github.event.merge_group.head_ref)")

    fentry = sub.add_parser(
        "fast-track-entry", help="write the E2E check of a merge queue entry that is not tested (a fast track)"
    )
    fentry.add_argument("--repo", required=True, help="owner/name")
    fentry.add_argument("--sha", required=True, help="the commit of the queue entry")
    fentry.add_argument("--detail", required=True, help='who and why, "login: reason" (from fast-track-check)')
    fentry.add_argument("--run-url", default="", help="link of the run, the details link of the check")

    mstat = sub.add_parser(
        "manual-status",
        help="rewrite only the status block of the control comment (for what changed after the comment was written)",
    )
    mstat.add_argument("--repo", required=True, help="owner/name")
    mstat.add_argument("--number", type=int, required=True, help="the pull request")
    mstat.add_argument("--cheap-workflows", default="", metavar="JSON", help=CHEAP_WORKFLOWS_HELP)

    strack = sub.add_parser(
        "e2e-suites-track",
        help="create the suite lines on the pull request and keep them current until the jobs run",
    )
    strack.add_argument("--repo", required=True, help="owner/name")
    strack.add_argument("--sha", required=True, help="the head commit the suites run for")
    strack.add_argument("--run-id", type=int, required=True, help="the workflow run that holds the suite jobs")
    strack.add_argument("--run-url", default="")
    strack.add_argument(
        "--suite-checks", required=True, metavar="JSON", help="JSON object: suite id -> line name (from e2e-decide)"
    )
    strack.add_argument(
        "--runs",
        default="{}",
        metavar="JSON",
        help="JSON object: suite id -> {run, check} of the suites that run as a run of their own (from e2e-dispatch)",
    )
    strack.add_argument("--timeout", type=float, default=7200, help="seconds to wait for the jobs to get a runner")
    strack.add_argument("--interval", type=float, default=30, help="seconds between looks")
    strack.add_argument(
        "--follow",
        action="store_true",
        help="go on until every suite has ended, completing each line as its suite ends (not only until they run)",
    )
    strack.add_argument(
        "--kind", choices=e2e_check.KINDS, default="statuses", help="write commit statuses (default) or check runs"
    )

    ssettle = sub.add_parser("e2e-suites-settle", help="complete the suite lines with the result of each suite job")
    ssettle.add_argument("--repo", required=True, help="owner/name")
    ssettle.add_argument("--sha", required=True)
    ssettle.add_argument("--run-id", type=int, required=True)
    ssettle.add_argument("--run-url", default="")
    ssettle.add_argument(
        "--suite-checks", required=True, metavar="JSON", help="JSON object: suite id -> line name (from e2e-decide)"
    )
    ssettle.add_argument(
        "--kind", choices=e2e_check.KINDS, default="statuses", help="write commit statuses (default) or check runs"
    )

    for name, text in (
        ("e2e-queue-watch", "wait until a suite of a merge queue entry or a required check of its commit fails"),
        ("e2e-queue-verdict", "say what the required E2E check of a merge queue entry should be now"),
        ("e2e-queue-stop", "cancel every run of a merge queue entry's commit that has not ended"),
    ):
        guard = sub.add_parser(name, help=text)
        guard.add_argument("--repo", required=True, help="owner/name")
        guard.add_argument("--sha", required=True, help="the merge group commit")
        guard.add_argument("--run-id", type=int, required=True, help="the workflow run that holds the suite jobs")
        if name != "e2e-queue-stop":
            guard.add_argument("--suites", required=True, metavar="JSON", help="JSON list of the plan's suite ids")
            guard.add_argument("--branch", required=True, help="the branch the merge group is built on (base_ref)")
        if name == "e2e-queue-watch":
            guard.add_argument("--timeout", type=float, default=14400, help="seconds to watch before giving up")
            guard.add_argument("--interval", type=float, default=30, help="seconds between two looks")
        if name == "e2e-queue-verdict":
            guard.add_argument("--plan-result", required=True, help="the result of the plan job")
            guard.add_argument("--watch-outcome", required=True, help="how the watch step ended")

    rep = sub.add_parser("replay", help="check the planner against recently merged PRs (parity evidence)")
    rep.add_argument("--policy", type=Path, required=True)
    rep.add_argument("--repo", required=True, help="owner/name")
    rep.add_argument("--days", type=int, default=60)
    rep.add_argument("--limit", type=int, default=100)
    rep.add_argument("--org", help="org used for membership lookups (default: the repo owner)")
    rep.add_argument("--explained", type=Path, help="YAML ledger of signed-off disagreements (PR number: reason)")
    rep.add_argument("--json", action="store_true", help="print JSON instead of markdown")
    rep.add_argument("--no-membership-lookup", action="store_true")
    rep.add_argument(
        "--at",
        choices=["final", "enqueue"],
        default="final",
        help="judge each PR as it is now (final) or as it stood when it was enqueued or merged (enqueue)",
    )
    return parser


def _decide_command(
    args: argparse.Namespace,
    decide: Callable[[GitHubClient, int], Any],
    render: Callable[[Any], str],
    to_json: Callable[[Any], str],
    name: str,
) -> int:
    """Shared by the commands that answer a question about pull requests without changing anything: find the pull
    requests (one number, or whatever open ones have this head commit), decide each, print markdown or JSON, optionally
    write the JSON. A GitHub failure exits 3 and prints no answer."""
    try:
        client = build_client()
        numbers = [args.number] if args.number is not None else find_open_prs(client, args.repo, sha=args.head_sha)
        decisions = [decide(client, n) for n in numbers]
    except (GitHubError, KeyError, ValueError) as exc:
        print(f"error: {name} failed: {exc}", file=sys.stderr)
        return 3
    as_json = json.dumps([json.loads(to_json(d)) for d in decisions], indent=2)
    if args.json_file:
        try:
            args.json_file.write_text(as_json + "\n", encoding="utf-8")
        except OSError as exc:
            print(f"error: cannot write {args.json_file}: {exc}", file=sys.stderr)
            return 3
    if args.json:
        print(as_json)
    else:
        print("\n".join(render(d) for d in decisions) or "No open pull request has this head.", end="")
    return 0


def _e2e_report(args: argparse.Namespace) -> int:
    try:
        entries = json.loads(args.decision_file.read_text(encoding="utf-8"))
        if not isinstance(entries, list):
            raise ValueError("the decision file must hold a list")
        found = e2e_check.report(
            build_client(), args.repo, entries, args.run_id, args.run_url, args.kind, lines_kind=args.lines_kind
        )
    except (OSError, GitHubError, KeyError, ValueError) as exc:
        print(f"error: e2e-report failed: {exc}", file=sys.stderr)
        return 3
    if args.json_file:
        try:
            args.json_file.write_text(e2e_check.to_json(found) + "\n", encoding="utf-8")
        except OSError as exc:
            print(f"error: cannot write {args.json_file}: {exc}", file=sys.stderr)
            return 3
    print(e2e_check.to_json(found) if args.json else e2e_check.render(found), end="")
    return 0


def _e2e_suites(args: argparse.Namespace) -> int:
    try:
        if args.command == "e2e-suites-track":
            ids = e2e_suites_check.track(
                build_client(), args.repo, args.sha, args.run_id, args.run_url,
                e2e_suites_check.parse_lines(args.suite_checks),
                timeout=args.timeout, interval=args.interval, kind=args.kind, follow=args.follow,
                runs=e2e_suites_check.parse_runs(args.runs),
            )  # fmt: skip
        else:
            ids = e2e_suites_check.settle(
                build_client(), args.repo, args.sha, args.run_id, args.run_url,
                e2e_suites_check.parse_lines(args.suite_checks), args.kind,
            )  # fmt: skip
    except (GitHubError, KeyError, ValueError) as exc:
        print(f"error: {args.command} failed: {exc}", file=sys.stderr)
        return 3
    print(json.dumps(ids))
    return 0


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.command == "find-pr":
        try:
            numbers = find_open_prs(build_client(), args.repo, sha=args.sha)
        except (GitHubError, ValueError) as exc:
            print(f"error: find-pr failed: {exc}", file=sys.stderr)
            return 3
        print("\n".join(str(n) for n in numbers))
        return 0

    if args.command == "lock-status":
        try:
            print(lockfacts.lookup(build_client(anonymous_ok=True), args.repo, args.sha, args.job, args.check_name))
        except ValueError as exc:
            print(f"error: lock-status failed: {exc}", file=sys.stderr)
            return 3
        return 0

    if args.command == "explain-rules":
        try:
            page = render_rules(flow(), [load_policy(p) for p in args.policy])
        except (FlowError, PolicyError, OSError, UnicodeDecodeError) as exc:
            print(f"error: explain-rules failed: {exc}", file=sys.stderr)
            return 3
        if args.check:
            if args.output is None:
                print("error: --check needs --output", file=sys.stderr)
                return 2
            try:
                current = args.output.read_text(encoding="utf-8") if args.output.exists() else None
            except (OSError, UnicodeDecodeError) as exc:
                print(f"error: explain-rules failed: cannot read {args.output}: {exc}", file=sys.stderr)
                return 3
            if current != page:
                print(
                    f"error: {args.output} is stale; run: osac-ci explain-rules --output {args.output}", file=sys.stderr
                )
                return 1
            return 0
        if args.output is not None:
            try:
                args.output.parent.mkdir(parents=True, exist_ok=True)
                args.output.write_text(page, encoding="utf-8")
            except OSError as exc:
                print(f"error: explain-rules failed: cannot write {args.output}: {exc}", file=sys.stderr)
                return 3
            return 0
        print(page, end="")
        return 0

    if args.command == "bot-list":
        try:
            numbers = bot_approve.list_bot_pulls(build_client(), args.repo)
        except (GitHubError, ValueError) as exc:
            print(f"error: bot-list failed: {exc}", file=sys.stderr)
            return 3
        print(json.dumps(numbers))
        return 0

    if args.command == "bot-decide":
        return _decide_command(
            args,
            lambda client, n: bot_approve.decide(bot_approve.fetch_inputs(client, args.repo, n)),
            bot_approve.render_markdown,
            bot_approve.to_json,
            "bot-decide",
        )

    if args.command == "bot-approve":
        write = build_approve_client()
        return _decide_command(
            args,
            lambda client, n: bot_approve.approve(client, write, args.repo, n),
            bot_approve.render_approval,
            bot_approve.approval_json,
            "bot-approve",
        )

    if args.command == "e2e-report":
        return _e2e_report(args)

    if args.command == "e2e-dispatch":
        try:
            items = json.loads(args.dispatch)
            if not isinstance(items, list) or not all(isinstance(i, dict) for i in items):
                raise ValueError("--dispatch must be a JSON list of objects")
            started, failed = e2e_dispatch.dispatch_suites(
                build_client(),
                args.repo,
                items,
                sha=args.sha,
                number=args.number,
                head_repo=args.head_repo,
                fork_author=args.fork_author,
                fork_association=args.fork_association,
                lines_client=build_lines_client(),
                lines_kind=args.lines_kind,
                run_url=args.run_url,
            )
        except (GitHubError, KeyError, ValueError) as exc:
            print(f"error: e2e-dispatch failed: {exc}", file=sys.stderr)
            return 3
        for s in started:
            print(f"Started {s.suite} as run {s.run}: {s.url}")
        for suite in failed:
            print(f"error: {suite} could not be started", file=sys.stderr)
        if args.json_file is not None:
            args.json_file.write_text(
                json.dumps({"runs": {s.suite: {"run": s.run, "check": s.check} for s in started}, "failed": failed}),
                encoding="utf-8",
            )
        return 3 if failed else 0

    if args.command == "e2e-rerun":
        try:
            ids = json.loads(args.jobs)
            if not isinstance(ids, list):
                raise ValueError("--jobs must be a JSON list of ids")
            done = cheap_stage.rerun(
                build_client(),
                args.repo,
                args.sha,
                ids,
                cheap_jobs.parse_workflows(args.cheap_workflows),
                load_policy(args.policy),
                lines_kind=args.lines_kind,
            )
        except (GitHubError, KeyError, PolicyError, ValueError) as exc:
            print(f"error: e2e-rerun failed: {exc}", file=sys.stderr)
            return 3
        for name, started, what in done:
            print(f"{'Ran again' if started else 'error:'} {name}: {what}", file=None if started else sys.stderr)
        return 0 if all(started for _, started, _ in done) else 3

    if args.command == "suite-inputs":
        try:
            author, association = e2e_dispatch.verify_suite_inputs(
                build_client(), args.repo, args.number, args.sha, args.head_repo
            )
        except (GitHubError, KeyError, ValueError) as exc:
            print(f"error: suite-inputs failed: {exc}", file=sys.stderr)
            return 3
        print(f"fork-author={author}")
        print(f"fork-association={association}")
        return 0

    if args.command == "e2e-suite-ended":
        try:
            said = e2e_dispatch.suite_ended(
                build_client(),
                args.repo,
                args.run_id,
                args.title,
                args.workflow_path,
                load_policy(args.policy),
                lines_kind=args.lines_kind,
            )
        except (GitHubError, KeyError, PolicyError, ValueError) as exc:
            print(f"error: e2e-suite-ended failed: {exc}", file=sys.stderr)
            return 3
        print(f"E2E suite: {said}")
        return 0

    if args.command == "autopilot-queue-gate":
        try:
            jobs = json.loads(args.jobs)
            if not isinstance(jobs, list) or not all(isinstance(j, str) for j in jobs):
                raise ValueError("--jobs must be a JSON list of ids")
            said = queue_gate.write(
                build_client(), args.repo, args.sha, args.run_id, jobs, args.result, args.detail, args.run_url
            )
        except (GitHubError, KeyError, ValueError) as exc:
            print(f"error: autopilot-queue-gate failed: {exc}", file=sys.stderr)
            return 3
        print(f"{autopilot_summary.NAME} (queue entry): {said}")
        return 0

    if args.command == "jira-reference":
        try:
            said = jira_reference.update(
                build_client(), args.repo, args.number, load_policy(args.policy), args.lines_kind
            )
        except (GitHubError, KeyError, PolicyError, ValueError) as exc:
            print(f"error: jira-reference failed: {exc}", file=sys.stderr)
            return 3
        print(f"Jira reference: {said}")
        return 0

    if args.command == "autopilot-summary":
        try:
            said = autopilot_summary.update(
                build_client(), args.repo, args.number, load_policy(args.policy), args.event, args.run_url
            )
        except (GitHubError, KeyError, PolicyError, ValueError) as exc:
            print(f"error: autopilot-summary failed: {exc}", file=sys.stderr)
            return 3
        print(f"{autopilot_summary.NAME}: {said}")
        return 0

    if args.command == "clean-start-runs":
        try:
            gone = clean_runs.clean_start_runs(build_client(), args.repo, args.workflow, args.number)
        except (GitHubError, ValueError) as exc:
            print(f"error: clean-start-runs failed: {exc}", file=sys.stderr)
            return 3
        print(f"Removed {len(gone)} finished run(s) of the entry workflow for pull request #{args.number}.")
        return 0

    if args.command == "cheap-start":
        try:
            done = cheap_stage.start(
                build_client(),
                args.repo,
                args.number,
                load_policy(args.policy),
                lines_kind=args.lines_kind,
                run_url=args.run_url,
            )
        except (GitHubError, KeyError, PolicyError, ValueError) as exc:
            print(f"error: cheap-start failed: {exc}", file=sys.stderr)
            return 3
        for s in done.started:
            print(f"Started {s.suite} as run {s.run}: {s.url}")
        for job in done.failed:
            print(f"error: {job} could not be started", file=sys.stderr)
        print(f"CI check: {done.sum}")
        return 3 if done.failed else 0

    if args.command == "cheap-ended":
        try:
            said, number, summed = cheap_stage.ended_detail(
                build_client(),
                args.repo,
                args.run_id,
                args.title,
                args.workflow_path,
                load_policy(args.policy),
                lines_kind=args.lines_kind,
            )
        except (GitHubError, KeyError, PolicyError, ValueError) as exc:
            print(f"error: cheap-ended failed: {exc}", file=sys.stderr)
            return 3
        print(f"Cheap job: {said}")
        if args.json_file is not None:
            # the answer of the CI check is news for the E2E decision (a pass starts it, a failure holds it back)
            wake = number is not None and summed in ("success", "failure")
            args.json_file.write_text(json.dumps({"number": number, "wake": wake}), encoding="utf-8")
        return 0

    if args.command == "e2e-suite-restarted":
        try:
            said = e2e_dispatch.suite_restarted(
                build_client(),
                args.repo,
                args.run_id,
                args.title,
                args.workflow_path,
                load_policy(args.policy),
                lines_kind=args.lines_kind,
            )
        except (GitHubError, KeyError, PolicyError, ValueError) as exc:
            print(f"error: e2e-suite-restarted failed: {exc}", file=sys.stderr)
            return 3
        print(f"E2E suite: {said}")
        return 0

    if args.command == "fast-track":
        try:
            said = fast_track.apply(
                build_client(), args.repo, args.number, args.actor, args.reason, load_policy(args.policy), args.run_url
            )
        except (GitHubError, KeyError, PolicyError, ValueError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 3
        print(f"Fast track: {said}")
        return 0

    if args.command == "fast-track-ci":
        try:
            policy = load_policy(args.policy)
            if policy.fast_track is None or policy.fast_track.ci_check is None:
                print("Fast track: the policy has no fast_track.ci_check, so the CI workflow runs again instead")
                return 0
            said = fast_track.write_ci(build_client(), args.repo, args.number, policy, args.run_url)
        except (GitHubError, KeyError, PolicyError, ValueError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 3
        print(f"Fast track: {said}")
        return 0

    if args.command == "fast-track-check":
        try:
            client = build_client()
            found = (
                fast_track.current(client, args.repo, args.number)
                if args.number is not None
                else fast_track.for_queue(client, args.repo, args.head_ref)
            )
        except (GitHubError, KeyError, ValueError) as exc:
            print(f"error: fast-track-check failed: {exc}", file=sys.stderr)
            return 3
        print(json.dumps(fast_track.outputs(found)))
        return 0

    if args.command == "fast-track-entry":
        try:
            fast_track.entry_check(build_client(), args.repo, args.sha, args.detail, args.run_url)
        except (GitHubError, ValueError) as exc:
            print(f"error: fast-track-entry failed: {exc}", file=sys.stderr)
            return 3
        print(f"E2E (queue entry): Fast track: skipped by {args.detail}")
        return 0

    if args.command == "e2e-finish":
        try:
            if args.manual:
                selected = json.loads(args.selected_checks)
                if not isinstance(selected, dict):
                    raise ValueError("--selected-checks must be a JSON object")
                print(
                    "E2E by hand: "
                    + e2e_check.finish_by_hand(build_client(), args.repo, args.sha, selected, args.run_url, args.kind)
                )
                return 0
            suite_checks = json.loads(args.suite_checks)
            if not isinstance(suite_checks, dict):
                raise ValueError("--suite-checks must be a JSON object")
            dispatched = json.loads(args.dispatched)
            if not isinstance(dispatched, list):
                raise ValueError("--dispatched must be a JSON list")
            finisher = e2e_check.finish_with_dispatched if dispatched else e2e_check.finish_from_lines
            said = finisher(
                build_client(), args.repo, args.sha, args.result, args.run_url, args.detail, suite_checks, args.kind
            )
        except (GitHubError, KeyError, ValueError) as exc:
            print(f"error: e2e-finish failed: {exc}", file=sys.stderr)
            return 3
        print(f"E2E status: {said}")
        return 0

    if args.command in ("e2e-queue-watch", "e2e-queue-verdict", "e2e-queue-stop"):
        try:
            client = build_client()
            if args.command == "e2e-queue-stop":
                print(json.dumps(queue_guard.stop_runs(client, args.repo, args.sha, args.run_id)))
                return 0
            wanted = json.loads(args.suites)
            if not isinstance(wanted, list) or not all(isinstance(x, str) for x in wanted):
                raise ValueError("--suites must be a JSON list of suite ids")
            branch = queue_guard.branch_name(args.branch)
            if args.command == "e2e-queue-watch":
                required = {r.context for r in required_contexts(client, args.repo, branch)}
                outcome = queue_guard.watch(
                    client, args.repo, args.sha, args.run_id, wanted, required,
                    timeout=args.timeout, interval=args.interval,
                )  # fmt: skip
                print(json.dumps({"outcome": outcome}))
            else:
                try:
                    # reading the required checks is part of what may fail: the fallback covers it
                    required = {r.context for r in required_contexts(client, args.repo, branch)}
                    found = queue_guard.verdict(
                        client, args.repo, args.sha, args.run_id, wanted, required, args.plan_result, args.watch_outcome
                    )
                except GitHubError as exc:
                    print(
                        f"::warning::the state of the entry could not be read ({exc}); closing it as cancelled",
                        file=sys.stderr,
                    )
                    found = queue_guard.UNREADABLE
                print(json.dumps({"result": found.result, "detail": found.detail, "stop": found.stop}))
        except (GitHubError, KeyError, ValueError) as exc:
            print(f"error: {args.command} failed: {exc}", file=sys.stderr)
            return 3
        return 0

    if args.command in ("e2e-suites-track", "e2e-suites-settle"):
        return _e2e_suites(args)

    if args.command == "cancel-older":
        try:
            done = cancel_older.cancel_older(build_client(), args.repo, args.number, args.head_sha)
        except (GitHubError, ValueError) as exc:
            print(f"error: cancel-older failed: {exc}", file=sys.stderr)
            return 3
        for sha, run in done:
            print(f"Cancelling run {run}, which is running the E2E of the older commit {sha[:7]}")
        if not done:
            print("No older commit has an E2E running.")
        return 0

    if args.command == "clean-runs":
        try:
            results = clean_runs.clean(
                build_client(), args.repo, args.workflow, min_age_minutes=args.min_age_minutes, dry_run=args.dry_run
            )
        except (GitHubError, ValueError) as exc:
            print(f"error: clean-runs failed: {exc}", file=sys.stderr)
            return 3
        print(clean_runs.render(results, dry_run=args.dry_run), end="")
        return 3 if any(r.failed for r in results) else 0

    if args.command == "manual-status":
        try:
            result = manual_run.refresh_status(
                build_client(),
                args.repo,
                args.number,
                edit_client=build_edit_client(),
                org_client=build_org_client(),
                cheap_workflows=cheap_jobs.parse_workflows(args.cheap_workflows),
            )
        except (GitHubError, KeyError, ValueError) as exc:
            print(f"error: manual-status failed: {exc}", file=sys.stderr)
            return 3
        print(f"PR #{args.number}: status block {result}")
        return 0

    try:
        policy = load_policy(args.policy)
    except PolicyError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if args.command == "policy":
        print(f"OK: {policy.repo}: {len(policy.jobs)} jobs")
        return 0

    if args.command == "e2e-suites":
        try:
            names = [n for n in args.files_from.read_text(encoding="utf-8").splitlines() if n]
        except (OSError, ValueError) as exc:
            print(f"error: cannot read {args.files_from}: {exc}", file=sys.stderr)
            return 3
        if args.cheap:
            print(json.dumps([j.name for j in cheap_stage.needed_jobs(policy, names)]))
        elif args.checks:
            print(json.dumps(dict(e2e_start.suite_checks_for_files(policy, names))))
        else:
            print(json.dumps(list(e2e_start.suites_for_files(policy, names))))
        return 0

    if args.command == "report":
        formats = [f.strip() for f in args.formats.split(",") if f.strip()]
        unknown = set(formats) - {"md", "html", "json"}
        if unknown or not formats:
            print(f"error: unknown formats {sorted(unknown)}; use md, html, json", file=sys.stderr)
            return 2
        try:
            report = build_report(
                build_client(),
                policy,
                args.repo,
                generated_at=datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC"),
                org=args.org,
                include_drafts=args.include_drafts,
                limit=args.limit,
                lookup_membership=args.lookup_membership,
                workers=args.workers,
            )
            names = write_all(report, args.out_dir, formats)
        except (GitHubError, ValueError, OSError) as exc:
            print(f"error: report failed: {exc}", file=sys.stderr)
            return 3
        summary = ", ".join(f"{n} {s.value}" for s, n in report.counts()) or "no open PRs"
        print(f"{len(report.rows)} open PRs ({summary}); wrote {', '.join(names)} to {args.out_dir}")
        return 0

    if args.command == "publish":
        common = {
            "org": args.org,
            "lookup_membership": args.lookup_membership,
            "check_name": args.check_name,
            "note": args.note,
            "dry_run": args.dry_run,
            "org_client": build_org_client(required=args.require_org_token),
        }
        if args.stale_only and not args.all:
            print("error: --stale-only needs --all", file=sys.stderr)
            return 2
        if args.stale_only and (args.recent is not None or args.rotate is not None):
            print(
                "error: --stale-only chooses its PRs itself; do not combine it with --recent or --rotate",
                file=sys.stderr,
            )
            return 2
        try:
            client = build_client()
            if args.all:
                outcomes = sweep(
                    client,
                    policy,
                    args.repo,
                    limit=args.limit,
                    recent=args.recent,
                    rotate=args.rotate,
                    tick=int(time.time() // max(1, args.interval)),
                    reserve=args.reserve,
                    stale=StaleRules(args.stale_after, args.max_age) if args.stale_only else None,
                    verdict_app_id=args.verdict_app_id or None,
                    **common,
                )
            else:
                outcomes = [publish_pr(client, policy, args.repo, args.number, **common)]
        except (GitHubError, ValueError) as exc:
            print(f"error: publish failed: {exc}", file=sys.stderr)
            return 3
        print(describe(outcomes), end="")
        left = rate_remaining(client)
        if left is not None and args.all and (args.recent is not None or args.rotate is not None or args.reserve):
            print(
                f"requests left in this token's window: {left}"
            )  # only for a budgeted sweep: other output is unchanged
        return 1 if any(o.action == "failed" for o in outcomes) else 0

    if args.command == "publish-queue":
        base = parse_queue_branch(args.branch)
        if base is None:
            print(f"error: {args.branch!r} is not a merge-queue branch", file=sys.stderr)
            return 2
        try:
            outcome = publish_queue(
                build_client(),
                policy,
                args.repo,
                args.sha,
                base,
                check_name=args.check_name,
                note=args.note,
                dry_run=args.dry_run,
            )
        except (GitHubError, ValueError) as exc:
            print(f"error: publish-queue failed: {exc}", file=sys.stderr)
            return 3
        print(describe([outcome]), end="")
        return 0

    if args.command == "authorize":
        try:
            client = build_client()
            result = authorize(
                client,
                build_org_client(required=True) or client,
                policy,
                args.repo,
                args.number,
                args.commenter,
                os.environ.get(COMMENT_ENV, ""),
                org=args.org,
                dry_run=args.dry_run,
            )
            if result.handled and not args.dry_run:
                reply(client, args.repo, args.number, result.message)
        except (GitHubError, ValueError) as exc:
            print(f"error: authorize failed: {exc}", file=sys.stderr)
            return 3
        state = "granted" if result.granted else ("refused" if result.handled else "ignored")
        print(f"PR #{args.number}: {state}: {result.message}")
        return 0

    if args.command == "override":
        try:
            client = build_client()
            result = override(
                client,
                build_org_client(required=True) or client,
                policy,
                args.repo,
                args.number,
                args.commenter,
                os.environ.get(COMMENT_ENV, ""),
                dry_run=args.dry_run,
            )
            if result.handled and not args.dry_run:
                reply(client, args.repo, args.number, result.message)
        except (GitHubError, ValueError) as exc:
            print(f"error: override failed: {exc}", file=sys.stderr)
            return 3
        state = "granted" if result.granted else ("refused" if result.handled else "ignored")
        print(f"PR #{args.number}: {state}: {result.message}")
        return 0

    if args.command == "compare":
        if args.backfill is not None and args.backfill < 1:
            print("error: --backfill needs a number of days of 1 or more", file=sys.stderr)
            return 2
        try:
            when = datetime.now(UTC)
            common: dict[str, Any] = {
                "generated_at": when.strftime("%Y-%m-%d %H:%M UTC"),
                "branch": args.branch,
                "org": args.org,
                "org_client": build_org_client(),
                "lookup_membership": args.lookup_membership,
                "workers": args.workers,
            }
            if args.backfill is not None:
                found = compare_mod.backfill(
                    build_client(),
                    policy,
                    args.repo,
                    now=when,
                    days=args.backfill,
                    limit=100 if args.limit is None else args.limit,
                    **common,
                )
            else:
                found = compare_mod.compare(
                    build_client(),
                    policy,
                    args.repo,
                    include_drafts=args.include_drafts,
                    limit=args.limit,
                    **common,
                )
        except (GitHubError, ValueError) as exc:
            print(f"error: compare failed: {exc}", file=sys.stderr)
            return 3
        if args.json_file:
            try:
                args.json_file.write_text(compare_mod.to_json(found) + "\n", encoding="utf-8")
            except OSError as exc:
                print(f"error: cannot write {args.json_file}: {exc}", file=sys.stderr)
                return 3
        print(compare_mod.to_json(found) if args.json else compare_mod.render(found), end="")
        return 1 if args.fail_on_looser and found.looser else 0

    if args.command == "manual-comment":
        try:
            notes: str | None = None
            if args.decision_file is not None:
                entries = json.loads(args.decision_file.read_text(encoding="utf-8"))
                found = [n for e in entries if isinstance(e, dict) for n in e.get("notes", [])]
                if found:
                    notes = manual_run.answer_text(
                        [(str(n["suite"]), str(n["note"])) for n in found], args.by, args.run_url
                    )
            result = manual_run.refresh(
                build_client(),
                policy,
                args.repo,
                args.number,
                notes=notes,
                org_client=build_org_client(),
                edit_client=build_edit_client(),
                cheap_workflows=cheap_jobs.parse_workflows(args.cheap_workflows),
            )
        except (OSError, GitHubError, KeyError, ValueError) as exc:
            print(f"error: manual-comment failed: {exc}", file=sys.stderr)
            return 3
        print(f"PR #{args.number}: control comment {result}")
        return 0

    if args.command == "e2e-decide":
        if (args.manual_comment_id is None) != (not args.manual_by):
            print("error: --manual-comment-id and --manual-by go together", file=sys.stderr)
            return 2
        if args.manual_comment_id is not None and args.number is None:
            print("error: a request by hand needs --number", file=sys.stderr)
            return 2

        def _inputs(client: GitHubClient, n: int) -> e2e_start.Inputs:
            asked: tuple[str, ...] = ()
            refused = ""
            seen = ""
            if args.manual_comment_id is not None:
                given = (
                    args.manual_comment_body_file.read_text(encoding="utf-8")
                    if args.manual_comment_body_file is not None
                    else None
                )
                asked, refused, seen = manual_run.read_request(
                    client, args.repo, n, args.manual_comment_id, args.manual_by,
                    org_client=build_org_client(), event_body=given,
                )  # fmt: skip
            inputs = e2e_start.fetch_inputs(
                client, policy, args.repo, n,
                requested=asked, requested_by=args.manual_by, request_refused=refused, request_sha=seen,
                comment_given=args.manual_comment_id is not None,
                statuses_client=build_statuses_client(),
                org_client=build_org_client(),
                cheap_workflows=cheap_jobs.parse_workflows(args.cheap_workflows),
            )  # fmt: skip
            fast = fast_track.current(client, args.repo, n) if policy.fast_track is not None else None
            return dataclasses.replace(inputs, fast_tracked=f"{fast.login}: {fast.reason}") if fast else inputs

        return _decide_command(
            args,
            lambda client, n: e2e_start.decide(_inputs(client, n)),
            e2e_start.render_markdown,
            e2e_start.to_json,
            "e2e-decide",
        )

    if args.command == "e2e-compare":
        try:
            found_e2e = e2e_compare_mod.compare(
                build_client(),
                policy,
                args.repo,
                generated_at=datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC"),
                branch=args.branch,
                include_drafts=args.include_drafts,
                limit=args.limit,
                workers=args.workers,
            )
        except (GitHubError, ValueError) as exc:
            print(f"error: e2e-compare failed: {exc}", file=sys.stderr)
            return 3
        if args.json_file:
            try:
                args.json_file.write_text(e2e_compare_mod.to_json(found_e2e) + "\n", encoding="utf-8")
            except OSError as exc:
                print(f"error: cannot write {args.json_file}: {exc}", file=sys.stderr)
                return 3
        print(e2e_compare_mod.to_json(found_e2e) if args.json else e2e_compare_mod.render(found_e2e), end="")
        return 0

    if args.command == "replay":
        try:
            report = replay(
                build_client(),
                policy,
                args.repo,
                now=datetime.now(UTC),
                days=args.days,
                limit=args.limit,
                org=args.org,
                explained=load_explained(args.explained),
                lookup_membership=not args.no_membership_lookup,
                at=args.at,
            )
        except (GitHubError, ValueError, OSError) as exc:
            print(f"error: replay failed: {exc}", file=sys.stderr)
            return 3
        print(to_json(report) if args.json else render(report), end="")
        return 1 if report.unexplained else 0

    if args.command == "explain":
        try:
            snapshot = snapshot_from_dict(json.loads(args.snapshot.read_text(encoding="utf-8")))
        except (OSError, ValueError, TypeError) as exc:
            print(f"error: cannot load snapshot: {exc}", file=sys.stderr)
            return 2
    else:
        try:
            snapshot = fetch_snapshot(
                build_client(),
                args.repo,
                args.number,
                org=args.org or args.repo.split("/", 1)[0],
                lookup_membership=not args.no_membership_lookup,
                approval=policy.approval,
                protected=policy.protected_paths,
                override=policy.override,
                org_client=build_org_client(),
                trust=policy.trust,
            )
        except (GitHubError, ValueError) as exc:
            print(f"error: cannot read the PR: {exc}", file=sys.stderr)
            return 3

    print(render_markdown(plan_or_error(snapshot, policy, Mode(args.mode))), end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
