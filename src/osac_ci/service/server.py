"""The service process: an HTTP endpoint for GitHub's webhooks, the workers that look at pull requests, and the sweep.

A delivery is checked (signature, size, a delivery seen before) and answered at once; the work happens after. The answer
never depends on the work: GitHub only needs to know the delivery arrived. Every line the process logs is one JSON
object, so the log can be read with ``jq`` and kept as the record of what the service saw and decided.
"""

from __future__ import annotations

import json
import signal
import threading
import time
from collections import Counter, OrderedDict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from osac_ci.github.api import GitHubError, HttpClient, check_repo, get, paginate
from osac_ci.service import capacity, relay
from osac_ci.service import commands as commands_mod
from osac_ci.service import cost as costs
from osac_ci.service import quarantine as quarantine_mod
from osac_ci.service.auth import AppTokens, Clients, FixedToken
from osac_ci.service.config import Config, ConfigError, load_config, read_secret
from osac_ci.service.etag import KEPT_BYTES, ConditionalClient, EtagCache, OneLook
from osac_ci.service.flakes import FAIL, judge, recovered, section
from osac_ci.service.history import FileSink, History
from osac_ci.service.merges import PASSING, REV, VERDICTS, Merge, Merged, MergeLog, read_merge, results_on
from osac_ci.service.meter import Meter, Metered
from osac_ci.service.notify import KINDS as FAILURE_KINDS
from osac_ci.service.notify import (
    Cascade,
    Failure,
    Slack,
    SlackBot,
    chai_group_request,
    chai_request,
    failure_of,
    group_message,
    message,
    watched_names,
)
from osac_ci.service.observe import observations
from osac_ci.service.queue import apply_entry, queue_entries, reconcile_entry
from osac_ci.service.reconcile import E2E_SUM, GATE, CiState, Policies, apply, gate, read_run, reconcile
from osac_ci.service.replay import AppOnly, replay_in_passes
from osac_ci.service.webhook import QUEUE_RUN, RUN_TITLE, SHA, Target, on_queue, signature_ok, target_of
from osac_ci.service.work import Dirty, start_workers
from osac_ci.service.writer import Allowed, comment_body, put_comment

MAX_BODY = 25 * 1024 * 1024  # GitHub caps a delivery at 25 MB
DELIVERIES_KEPT = 10_000  # how many delivery ids are remembered to drop a delivery sent twice
COMMAND_TRIES = 3  # a command that failed is tried this many times in all
COMMAND_RETRY_SECONDS = 30.0  # the wait before the second try; the third waits twice as long
LOOKUPS_KEPT = 5_000  # how many run and commit lookups are remembered (they never change, so one request is enough)
BRANCH_KEPT = 600  # seconds a repository's default branch is remembered
CATCH_UP_SECONDS = 600  # how often the merged pull requests are checked for one with no record
CATCH_UP_HOURS = 48  # how far back that check goes
CAPACITY_SECONDS = 60  # how often ECS is asked how many tasks the service has
CAPACITY_STALE = 300  # a count of tasks older than this is not shown: it may no longer be true
RECENT = 86_400  # a pull request changed within this many seconds is looked at first after a start
SKEW = 5  # seconds of difference allowed between GitHub's clock and ours when comparing an update with a look
PAUSE_MAX = 900  # the longest a look is put off because of the request budget
JOB_EVENTS = ("workflow_job", "check_run", "check_suite")
PLACEHOLDER = (
    "### CI Autopilot: starting\n\nReading the state of this pull request. The table appears here in a few seconds."
)

# A key of work: ("pr", repo, number) to look at a pull request, ("entry", repo, sha) to look at a merge queue entry,
# ("sha", repo, sha) to find the pull requests of a commit first, or ("run", repo, run id) to find the pull request or
# entry of a run by its name (a lookup is a request to GitHub, so it is done by a worker and not while GitHub waits).
Key = tuple[str, str, int | str]


@dataclass(frozen=True)
class Looked:
    """What the last look at a pull request was: when it started, at which commit, and whether the pull request had
    nothing in flight at the end of it. It only saves requests: without it, every pull request is looked at."""

    at: float
    sha: str
    settled: bool


def settled(plan: Any) -> bool:
    """Nothing is in flight for the pull request: it is closed, or its CI has an end and no E2E run goes or has just
    been started. What it waits for next (an approval, a push) arrives as an event that changes the pull request."""
    return (not plan.open) or (plan.ci.state in ("passed", "failed") and plan.e2e != "running" and not plan.start)


def epoch(stamp: object) -> float | None:
    if not isinstance(stamp, str):
        return None
    try:
        return datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def log(kind: str, **fields: Any) -> None:
    record = {"ts": datetime.now(UTC).isoformat(timespec="seconds"), "kind": kind, **fields}
    print(json.dumps(record, default=str, sort_keys=False), flush=True)


class Seen:
    """The last delivery ids, to answer a delivery sent again without doing its work twice."""

    def __init__(self, limit: int = DELIVERIES_KEPT) -> None:
        self._ids: OrderedDict[str, None] = OrderedDict()
        self._limit = limit
        self._lock = threading.Lock()

    def first_time(self, delivery: str) -> bool:
        with self._lock:
            if delivery in self._ids:
                return False
            self._ids[delivery] = None
            if len(self._ids) > self._limit:
                self._ids.popitem(last=False)
            return True


def _label(value: str) -> str:
    """A value as a Prometheus label: backslash, quote and newline escaped."""
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


class Service:
    def __init__(
        self,
        config: Config,
        secret: bytes,
        clients: Clients,
        *,
        policies: Policies | None = None,
        reconcile_fn: Callable[..., Any] = reconcile,
        apply_fn: Callable[..., tuple[str, ...]] = apply,
        reconcile_entry_fn: Callable[..., Any] = reconcile_entry,
        apply_entry_fn: Callable[..., tuple[str, ...]] = apply_entry,
        say: Callable[..., None] = log,
        clock: Callable[[], float] | None = None,
        cost_fn: Callable[[], costs.CostSnapshot] | None = None,
        slack: Slack | None = None,
        bot: SlackBot | None = None,
    ) -> None:
        self.meter = Meter(clock or time.time)
        self.config, self._secret, self._clients = config, secret, Metered(clients, self.meter)
        self.events: Counter[str] = Counter()  # what the service logged, by kind: the counters of /metrics
        self._cost_fn = cost_fn or ((lambda tag=config.cost.tag_value: costs.read(tag)) if config.cost else None)
        self._cost = costs.CostSnapshot()  # the last good reading of what the service costs
        self._own_merges = MergeLog()  # the merges seen when there is no history to keep them
        self.etags: EtagCache | None = None  # the cache of GitHub's answers, for the numbers of its size
        self.task_use: Callable[[], capacity.TaskUse | None] = capacity.task
        self.service_state: Callable[[], capacity.ServiceState | None] = capacity.service
        self._tasks: capacity.ServiceState | None = None  # the last good count of the tasks of the service
        self._capacity_failed: dict[str, str] = {}  # by what was read: the failure said, so that it is said once
        self._merged: OrderedDict[str, None] = OrderedDict()  # merges noted in this process (without a history)
        self._slack = slack
        self._bot = bot  # the bot token: the message is threaded and chai-bot is asked to look at the failure
        window = (config.notify.group_minutes if config.notify else 30) * 60.0
        self._cascade_window = window
        self._cascade = Cascade(config.notify.group_after if config.notify else 3, window)
        self.quarantine: quarantine_mod.Quarantine | None = (
            quarantine_mod.Quarantine(
                *(getattr(config.quarantine, k) for k in ("repo", "path", "ref", "old_days", "groups"))
            )
            if config.quarantine
            else None
        )
        self.commands: Counter[tuple[str, str]] = Counter()  # answers by (command, result)
        self._answers = commands_mod.Limiter()
        self._answered: OrderedDict[str, None] = OrderedDict()  # comments answered in this process
        self._command_tries: OrderedDict[str, int] = OrderedDict()  # tries made for a command that failed
        self._replies: OrderedDict[str, tuple[int, str]] = OrderedDict()  # the answer made, until it is posted
        self._retests: dict[tuple[str, str], int] = {}  # re-runs made for a (repository, commit)
        self._quarantine_said: str | None = None  # the state of the list that was last said (a problem, or ""): once
        self.queue_failures: Counter[tuple[str, str]] = Counter()  # failed queue entries by (repository, kind of job)
        self.failed_entries: Counter[str] = Counter()  # failed queue entries by repository, each counted once
        self.slack_posts: Counter[str] = Counter()  # the messages to Slack by result: sent | failed
        self.chai_pings: Counter[str] = Counter()  # the requests to chai-bot by result: sent | failed
        self._told: OrderedDict[str, None] = OrderedDict()  # failed entries told in this process
        self._raw_say = say
        self._now = clock or time.time
        self._policies = policies or Policies()
        self._reconcile, self._apply = reconcile_fn, apply_fn
        self._reconcile_entry, self._apply_entry = reconcile_entry_fn, apply_entry_fn
        self.dirty: Dirty[Key] = Dirty(config.debounce_seconds, clock or time.monotonic)
        self.seen = Seen()
        self._lock = threading.Lock()
        self._urgent: set[Key] = set()  # keys an event or a queue entry asked for: the sweeps' own do not count
        self._looked: dict[tuple[str, int], Looked] = {}
        self._run_keys: OrderedDict[tuple[str, int], Key] = OrderedDict()
        self._sha_prs: OrderedDict[tuple[str, str], tuple[int, ...]] = OrderedDict()
        self._branches: dict[str, tuple[str, float]] = {}
        self._comments: dict[tuple[str, int], tuple[int, str]] = {}  # the panel comment of a pull request: (id, text)
        self._early: dict[Key, str] = {}  # pull requests whose comment is to be made before the look: "new" or "check"
        self._booted = (clock or time.time)()
        self._swept = self._booted  # when the last sweep ended: a sweep that stopped is a service that is stuck
        self.history: History | None = (
            History(FileSink(config.history.path), config.history.events, clock or time.time, self._say)
            if config.history
            else None
        )

    def preload_history(self) -> None:
        """Read the history back at start and say how much there was: the proof that it outlived the last task."""
        if self.history is None:
            return
        for repo in self.config.repos:
            try:
                self._say("history-loaded", repo=repo, records=self.history.load(repo))
            except OSError as exc:
                self._say("history-error", repo=repo, error=f"{type(exc).__name__}: {exc}")
        self._judge_merges_again()

    def catch_up(self) -> None:
        """Record the merges that were missed: a delivery that never came, or a look made before GitHub said the pull
        request was merged. One request for each repository lists the pull requests closed last; each merged one of the
        last two days that has no record is looked at."""
        if self.history is not None and not self.history.keeps("merges"):
            return
        for repo in self.config.repos:
            try:
                if self.history is not None:
                    self.history.load(repo)
                path = f"/repos/{check_repo(repo)}/pulls"
                params = {"state": "closed", "sort": "updated", "direction": "desc", "per_page": "100"}
                answer = self._clients.client_for(repo).request("GET", path, params=params)
                if answer.status != 200 or not isinstance(answer.data, list):
                    raise GitHubError(answer.status, f"GET {path}")
            except (GitHubError, OSError) as exc:
                self._say("error", key=["catch-up", repo], error=str(exc))
                continue
            missed = []
            for pull in answer.data:
                if not isinstance(pull, Mapping) or not isinstance(pull.get("number"), int):
                    continue
                at = epoch(str(pull.get("merged_at") or ""))
                if at is None or at < self._now() - CATCH_UP_HOURS * 3600:
                    continue
                number, sha = int(pull["number"]), str(pull.get("merge_commit_sha") or "")
                if not self.merge_log().has(repo, number, sha, REV):
                    missed.append(number)
                    self._mark(("pr", repo, number), background=True)
            if missed:
                self._say("catch-up", repo=repo, prs=missed)

    def _judge_merges_again(self) -> None:
        """A merge of the last month that was judged by older rules is looked at again: the look reads the merged pull
        request and records it with the current rules, which replaces the old verdict in the numbers. Without this a
        wrong verdict would stay for a month, since a merged pull request is not looked at again by itself."""
        if self.history is None:
            return
        again = self.history.merge_log.judged_before(self._now(), REV)
        for merged in again:
            if merged.repo in self.config.repos:
                self._mark(("pr", merged.repo, merged.pr), background=True)
        if again:
            self._say("merges-rejudged", count=len(again))

    def health(self) -> tuple[bool, dict[str, Any]]:
        """Whether the service is doing its work. It is not when a look has gone on longer than ``stuck_seconds`` (a
        worker is stuck), or a pull request has waited that long and no look has ended in that time either (no worker
        is working: a long queue after a start is work, not a fault), or the sweep has not ended for several rounds."""
        limit = float(self.config.stuck_seconds)
        wait, busy, quiet = self.dirty.oldest_wait(), self.dirty.longest_busy(), self.dirty.quiet_for()
        swept = self._now() - self._swept
        why = [
            text
            for text, bad in (
                (
                    f"a pull request has waited {wait:.0f}s for a look and none has ended for {quiet:.0f}s",
                    wait > limit and quiet > limit,
                ),
                (f"a look has gone on for {busy:.0f}s", busy > limit),
                (f"the sweep has not ended for {swept:.0f}s", swept > 3 * self.config.sweep_seconds + limit),
            )
            if bad
        ]
        return not why, {"healthy": not why, "why": why, "pending": self.dirty.pending(), "oldest_wait": round(wait, 1),
                         "longest_busy": round(busy, 1), "last_sweep_age": round(swept, 1)}  # fmt: skip

    def metrics(self) -> str:
        """The numbers of the service in the text format Prometheus reads."""
        ok, state = self.health()
        lines = [
            "# TYPE autopilot_healthy gauge", f"autopilot_healthy {int(ok)}",
            "# TYPE autopilot_pending gauge", f"autopilot_pending {state['pending']}",
            "# TYPE autopilot_oldest_wait_seconds gauge", f"autopilot_oldest_wait_seconds {state['oldest_wait']}",
            "# TYPE autopilot_longest_busy_seconds gauge", f"autopilot_longest_busy_seconds {state['longest_busy']}",
            "# TYPE autopilot_last_sweep_age_seconds gauge",
            f"autopilot_last_sweep_age_seconds {state['last_sweep_age']}",
            "# TYPE autopilot_github_requests_total counter", f"autopilot_github_requests_total {self.meter.total()}",
            "# TYPE autopilot_events_total counter",
        ]  # fmt: skip
        lines += [f'autopilot_events_total{{kind="{kind}"}} {n}' for kind, n in sorted(self.events.items())]
        lines += self._merge_lines()
        lines += self._queue_failure_lines()
        lines += self._quarantine_lines()
        lines += self._command_lines()
        lines += self._cost_lines()
        lines += self._memory_lines()
        lines += self._capacity_lines()
        left = [(o, self.meter.remaining(o)) for o in sorted({r.split("/")[0] for r in self.config.repos})]
        lines += ["# TYPE autopilot_rate_remaining gauge"]
        lines += [f'autopilot_rate_remaining{{owner="{o}"}} {n}' for o, n in left if n is not None]
        return "\n".join(lines) + "\n"

    def _queue_failure_lines(self) -> list[str]:
        """The failed queue entries since the start: each once by repository, and by kind of job (an entry that failed
        in two kinds counts in both). Every repository and kind is there from the start, at 0, so that a graph counts
        the first failure too. The messages to Slack by result. The pull request and the job are in the log and the
        history, not in the labels: they would make a series for every one."""
        repos = sorted(self.config.repos)
        lines = ["# TYPE autopilot_queue_failed_entries_total counter"]
        lines += [
            f'autopilot_queue_failed_entries_total{{repo="{_label(r)}"}} {self.failed_entries.get(r, 0)}' for r in repos
        ]
        lines += ["# TYPE autopilot_queue_failures_total counter"]
        for repo in repos:
            for kind in FAILURE_KINDS:
                lines.append(
                    f'autopilot_queue_failures_total{{repo="{_label(repo)}",kind="{kind}"}} '
                    f"{self.queue_failures.get((repo, kind), 0)}"
                )
        lines += ["# TYPE autopilot_slack_messages_total counter"]
        lines += [
            f'autopilot_slack_messages_total{{result="{r}"}} {self.slack_posts.get(r, 0)}'
            for r in ("sent", "failed", "filtered", "grouped")
        ]
        lines += ["# TYPE autopilot_chai_pings_total counter"]
        lines += [f'autopilot_chai_pings_total{{result="{r}"}} {self.chai_pings.get(r, 0)}' for r in ("sent", "failed")]
        return lines

    def merge_log(self) -> MergeLog:
        return self.history.merge_log if self.history is not None else self._own_merges

    def _memory_lines(self) -> list[str]:
        """The memory of the process and what the cache of GitHub's answers holds of it."""
        lines: list[str] = []
        resident = resident_bytes()
        if resident:
            lines += ["# TYPE autopilot_memory_bytes gauge", f"autopilot_memory_bytes {resident}"]
        if self.etags is not None:
            count, size = self.etags.size()
            lines += ["# TYPE autopilot_cache_entries gauge", f"autopilot_cache_entries {count}"]
            lines += ["# TYPE autopilot_cache_bytes gauge", f"autopilot_cache_bytes {size}"]
            lines += ["# TYPE autopilot_cache_limit_bytes gauge", f"autopilot_cache_limit_bytes {KEPT_BYTES}"]
        return lines

    def refresh_quarantine(self) -> None:
        """Read the list of quarantined tests once (see quarantine.py). Changes and problems are said once."""
        if self.quarantine is None:
            return
        repo = self.quarantine.repo
        problem, added, removed = self.quarantine.refresh(self._clients.client_for(repo), self._now())
        if problem != self._quarantine_said:
            if problem:
                self._say("quarantine-error", repo=repo, error=problem)
            else:
                self._say("quarantine-ok", repo=repo, tests=len(self.quarantine.entries()))
            self._quarantine_said = problem
        if added or removed:
            self._say(
                "quarantine-changed",
                repo=repo,
                added=quarantine_mod.describe(added),
                removed=quarantine_mod.describe(removed),
            )

    def _command_lines(self) -> list[str]:
        """The commands answered since the start, by command and result; every one is there from the start, at 0."""
        if not any(r.commands for r in self.config.repos.values()):
            return []
        lines = ["# TYPE autopilot_commands_total counter"]
        for name in commands_mod.NAMES:
            for result in commands_mod.RESULTS:
                count = self.commands.get((name, result), 0)
                lines.append(f'autopilot_commands_total{{command="{name}",result="{result}"}} {count}')
        return lines

    def _quarantine_lines(self) -> list[str]:
        if self.quarantine is None:
            return []
        today = datetime.fromtimestamp(self._now(), UTC).date()
        return self.quarantine.lines(today, self._now())

    def _command_key(self, event: str, payload: Mapping[str, Any]) -> Key | None:
        """The work for a comment that starts with a command, or None. The webhook is only a hint: who wrote it and what
        it says is read again from GitHub when the command is carried out (``_command``)."""
        if event != "issue_comment" or payload.get("action") != "created":
            return None
        repository, issue, comment = payload.get("repository"), payload.get("issue"), payload.get("comment")
        repo = str(repository.get("full_name") or "") if isinstance(repository, Mapping) else ""
        if repo not in self.config.repos or not self.config.repos[repo].commands:
            return None
        if not (isinstance(issue, Mapping) and isinstance(issue.get("pull_request"), Mapping)):
            return None
        if not isinstance(comment, Mapping) or not isinstance(comment.get("id"), int):
            return None
        sender = payload.get("sender")
        if isinstance(sender, Mapping) and sender.get("login") == self.config.app.login:
            return None
        if commands_mod.parse(str(comment.get("body") or "")) is None:
            return None
        return ("cmd", repo, int(comment["id"]))

    def _count_command(self, name: str, result: str) -> None:
        self.commands[(name, result)] += 1

    def _command(self, repo: str, comment_id: int) -> None:
        """Answer one comment that has a command (see commands.py). It never raises: a command is a convenience. A
        failure is counted under the command that was asked (``unknown`` only when it was not read yet), and tried
        again twice, later: the rerun requests of a ``retest`` are never made twice, only the reply is."""
        seen: list[str] = []
        key = f"command:{comment_id}"
        try:
            name, result = self._answer_command(repo, comment_id, seen)
        except Exception as exc:  # noqa: BLE001
            name = seen[0] if seen else "unknown"
            with self._lock:
                tries = self._command_tries.get(key, 0) + 1
                self._command_tries[key] = tries
                retry = tries < COMMAND_TRIES
                if retry:
                    self._answered.pop(key, None)  # the reservation of this try ends with it
                else:
                    self._replies.pop(key, None)  # no try is left: the prepared answer is not kept for ever
                while len(self._command_tries) > LOOKUPS_KEPT:
                    self._command_tries.popitem(last=False)
            self._say(
                "command-error", repo=repo, comment=comment_id, error=f"{type(exc).__name__}: {str(exc)[:200]}",
                attempt=tries, retry=retry,
            )  # fmt: skip
            if retry:
                self._mark(
                    ("cmd", repo, comment_id), delay=COMMAND_RETRY_SECONDS * tries
                )  # urgent, as the first try was
                return
            result = "failed"
        else:
            with self._lock:
                self._command_tries.pop(key, None)
        self._count_command(name, result)

    def _answer_command(self, repo: str, comment_id: int, seen: list[str]) -> tuple[str, str]:
        key = f"command:{comment_id}"
        with self._lock:
            if key in self._answered:
                return "unknown", "ignored"
            self._answered[key] = None
            while len(self._answered) > LOOKUPS_KEPT:
                self._answered.popitem(last=False)
        if self.history is not None and self.history.keeps("observations") and self.history.has(repo, key):
            return "unknown", "ignored"  # answered before a restart
        client = self._clients.client_for(repo)
        found = get(client, f"/repos/{check_repo(repo)}/issues/comments/{comment_id}")
        comment: Mapping[str, Any] = found if isinstance(found, Mapping) else {}
        command = commands_mod.parse(str(comment.get("body") or ""))
        if command is None:
            return "unknown", "ignored"
        seen.append(command.name)
        why = commands_mod.refusal(comment, self.config.app.login)
        number = _issue_number(comment)
        if why or number is None:
            self._say("command-ignored", repo=repo, comment=comment_id, reason=why or "not a pull request comment")
            return command.name, "ignored"
        with self._lock:
            ready = self._replies.get(key)
        if ready is None:
            if self._reply_exists(client, repo, number, comment_id):
                return command.name, "ignored"  # a reply of the app is there already: a restart, or a lost response
            if not self._answers.allow(repo, number, self._now()):
                self._say("command-ignored", repo=repo, comment=comment_id, pr=number, reason="too many answers")
                return command.name, "ignored"
            text = self._command_text(repo, number, command, client)
            with self._lock:
                # Kept until the reply is accepted or the tries are over, and never evicted before: a try that follows
                # posts it, and would otherwise ask for the re-runs again. At most a few commands are in this state.
                self._replies[key] = (number, text)
        else:
            number, text = ready
            if self._reply_exists(client, repo, number, comment_id):
                with self._lock:  # GitHub took the reply and the response was lost: it is done
                    self._replies.pop(key, None)
                return command.name, "answered"
        writer = Allowed(client)
        posted = writer.request(
            "POST",
            f"/repos/{check_repo(repo)}/issues/{number}/comments",
            body={"body": commands_mod.answer(comment_id, commands_mod.login_of(comment), text, command)},
        )
        if posted.status != 201:
            raise GitHubError(posted.status, "posting the answer")
        with self._lock:
            self._replies.pop(key, None)
        self._say(
            "command",
            repo=repo,
            pr=number,
            comment=comment_id,
            command=command.name,
            who=commands_mod.login_of(comment),
        )
        if self.history is not None:
            self.history.observe(
                repo, "command", number, "", key, {"command": command.name, "who": commands_mod.login_of(comment)}
            )
        return command.name, "answered"

    def _reply_exists(self, client: Any, repo: str, number: int, comment_id: int) -> bool:
        """Whether the app already answered this comment: its marker is in a comment of the app on the pull request.
        The history says so across a restart only when it keeps observations; this reads the pull request itself, so
        a redelivered comment is never answered twice, and neither is one whose reply was posted but not seen."""
        marker = f"<!-- autopilot:answer:{comment_id} -->"
        path = f"/repos/{check_repo(repo)}/issues/{number}/comments"
        for item in paginate(client, path):
            user = item.get("user") if isinstance(item, Mapping) else None
            if (
                isinstance(item, Mapping)
                and isinstance(user, Mapping)
                and user.get("login") == self.config.app.login
                and marker in str(item.get("body") or "")
            ):
                return True
        return False

    def _command_text(self, repo: str, number: int, command: Any, client: Any) -> str:
        if command.name == "help":
            return commands_mod.HELP
        if command.name == "unknown":
            return commands_mod.unknown(command.word)
        settings = self.config.repos[repo]
        policy = self._policies.get(client, repo, settings.policy)
        plan = self._reconcile(client, repo, number, policy, settings, app_id=self.config.app.id)
        if command.name == "status":
            plan, _ = self._with_flakes(repo, plan, policy.flakes)
            gate = next((c.summary for c in plan.checks if c.name == GATE and c.summary), "")
            return commands_mod.status(gate, "" if plan.open else "closed")
        if not plan.open:
            return commands_mod.status("", "closed")
        failed = [j for j in plan.ended if j.conclusion in FAIL]
        if command.name == "flake":
            return self._flake_text(repo, plan, policy.flakes, failed, command.args)
        return self._retest_text(repo, plan, client, failed, command.args)

    def _flake_text(self, repo: str, plan: Any, cfg: Any, failed: Sequence[Any], args: str) -> str:
        if cfg is None:
            return "Flake verdicts are not switched on for this repository."
        if self.history is None:
            return "The service keeps no history here, so it has nothing to judge a job by."
        wanted = commands_mod.jobs_matching((j.name for j in failed), args)
        if not wanted:
            return commands_mod.no_failed_job(args)
        self.history.load(repo)
        now = self._now()
        last = {j.name: j for j in failed}  # the newest attempt of each job
        verdicts = [
            judge(self.history.index, name=n, step=last[n].failed_step, pr=plan.number, attempt=last[n].attempt,
                  now=now, window_days=cfg.window_days, infra_steps=cfg.infra_steps, min_runs=cfg.min_runs,
                  other_prs=cfg.other_prs, broken_prs=cfg.broken_prs, repo=repo)
            for n in wanted
        ]  # fmt: skip
        return section(verdicts).strip()

    def _retest_text(self, repo: str, plan: Any, client: Any, failed: Sequence[Any], args: str) -> str:
        if self.config.is_dry(repo):
            return commands_mod.retest_refused("Autopilot only watches this repository, it does not run jobs here")
        if plan.draft or not plan.head_sha:
            return commands_mod.retest_refused("the pull request is a draft")
        mine = {
            j.name: j for j in failed if j.run_id == plan.ci.run_id
        }  # the jobs of the CI run, not of the E2E suites
        wanted = commands_mod.jobs_matching(mine, args)
        if not wanted:
            return commands_mod.no_failed_job(args)
        with self._lock:
            used = self._retests.get((repo, plan.head_sha), 0)
            if used >= commands_mod.RETESTS_PER_COMMIT:
                return commands_mod.retest_refused(
                    f"this commit was run again {used} times already: push a change, or ask a person"
                )
            self._retests[(repo, plan.head_sha)] = used + 1
            while len(self._retests) > LOOKUPS_KEPT:
                self._retests.pop(next(iter(self._retests)))
        writer = Allowed(client)
        started: list[str] = []
        refused: list[tuple[str, str]] = []
        unconfirmed: list[str] = []  # the request whose outcome is not known: it may have started the job
        for position, name in enumerate(wanted[: commands_mod.JOBS_PER_RETEST]):
            try:
                answer = writer.request("POST", f"/repos/{check_repo(repo)}/actions/jobs/{mine[name].id}/rerun")
            except (OSError, GitHubError):
                # Not asked for again, as it may have started: the jobs before it are told as started, this one as not
                # confirmed, and the ones that follow were not tried.
                unconfirmed.append(name)
                refused.extend(
                    (rest, "not tried: the request before it got no answer")
                    for rest in wanted[position + 1 : commands_mod.JOBS_PER_RETEST]
                )
                break
            if answer.status in (200, 201):
                started.append(name)
            else:
                refused.append((name, f"GitHub answered {answer.status} (the run may still be going)"))
        for name in wanted[commands_mod.JOBS_PER_RETEST :]:
            refused.append((name, "more than the limit for one command"))
        left = commands_mod.RETESTS_PER_COMMIT - used - 1
        if not started and not unconfirmed:
            # GitHub said no to every job: no run again was made, so it does not count against the commit.
            with self._lock:
                self._retests[(repo, plan.head_sha)] = max(self._retests.get((repo, plan.head_sha), 1) - 1, 0)
            left += 1
        return commands_mod.retest(started, refused, left, unconfirmed)

    def _capacity_failure(self, what: str, error: str) -> None:
        if error != self._capacity_failed.get(what):
            self._say("capacity-error", what=what, error=error)
        self._capacity_failed[what] = error

    def refresh_capacity(self) -> None:
        """Ask ECS how many tasks the service has. A failure keeps the last count for a while and is said once."""
        try:
            found = self.service_state()
        except capacity.CapacityError as exc:
            self._capacity_failure("service", str(exc))
            return
        self._capacity_failed.pop("service", None)
        self._tasks = found

    def _capacity_lines(self) -> list[str]:
        """What the task has and uses (read now) and the tasks of the service (read once a minute)."""
        lines: list[str] = []
        try:
            use = self.task_use()
            self._capacity_failed.pop("task", None)
        except capacity.CapacityError as exc:
            use = None
            self._capacity_failure("task", str(exc))
        if use is not None:
            for name, kind, value in (
                ("autopilot_task_cpu_limit_vcpus", "gauge", use.cpu_limit),
                ("autopilot_task_cpu_seconds_total", "counter", round(use.cpu_seconds, 3)),
                ("autopilot_task_memory_limit_bytes", "gauge", use.memory_limit),
                ("autopilot_task_memory_used_bytes", "gauge", use.memory_used),
                ("autopilot_task_started_timestamp_seconds", "gauge", int(use.started)),
            ):
                lines += [f"# TYPE {name} {kind}", f"{name} {value}"]
            labels = f'revision="{_label(use.revision)}",image="{_label(use.image)}"'
            lines += ["# TYPE autopilot_task_info gauge", f"autopilot_task_info{{{labels}}} 1"]
        tasks = self._tasks
        if tasks is not None and self._now() - tasks.read_at <= CAPACITY_STALE:
            lines.append("# TYPE autopilot_service_tasks gauge")
            for state, n in (("desired", tasks.desired), ("running", tasks.running), ("pending", tasks.pending)):
                lines.append(f'autopilot_service_tasks{{state="{state}"}} {n}')
            lines += [
                "# TYPE autopilot_service_deployments gauge",
                f"autopilot_service_deployments {tasks.deployments}",
            ]
            lines.append("# TYPE autopilot_service_rollout_info gauge")
            lines.append(f'autopilot_service_rollout_info{{state="{_label(tasks.rollout)}"}} 1')
        return lines

    def _merge_lines(self) -> list[str]:
        """The merges of the last day and of the last 30 days (``window``), counted from the log: every repository and
        verdict is there from the start, at 0, so that a graph has a line before the first merge. Each forced merge of
        the last 30 days is a series of its own (the pull request, who merged it and the checks that were missing), with
        the time it was merged as the value: a table of them has a link to each pull request."""
        now = self._now()
        log = self.merge_log()
        lines = ["# TYPE autopilot_merges_recent gauge"]
        windows = (("24h", 86400.0), ("30d", 30 * 86400.0))
        for name, seconds in windows:
            counted = log.counts(now, seconds)
            for repo in sorted(self.config.repos):
                for verdict in VERDICTS:
                    n = counted.get((repo, verdict), 0)
                    lines.append(
                        f'autopilot_merges_recent{{repo="{_label(repo)}",verdict="{verdict}",window="{name}"}} {n}'
                    )
        lines.append("# TYPE autopilot_merges_by_gate gauge")
        for (repo, verdict, said), n in sorted(log.by_gate(now, 30 * 86400.0).items()):
            labels = f'repo="{_label(repo)}",verdict="{verdict}",gate="{_label(said)}",window="30d"'
            lines.append(f"autopilot_merges_by_gate{{{labels}}} {n}")
        lines.append("# TYPE autopilot_forced_merge_timestamp_seconds gauge")
        for merged in log.forced(now, 30 * 86400.0):
            labels = f'repo="{_label(merged.repo)}",pr="{merged.pr}",by="{_label(merged.by or "unknown")}"'
            lines.append(
                f'autopilot_forced_merge_timestamp_seconds{{{labels},missing="{_label(", ".join(merged.missing))}"}} '
                f"{merged.at:.0f}"
            )
        return lines

    def refresh_cost(self) -> None:
        """Read what the service costs (cost.py). A failure keeps the last good numbers and is said (``cost-error``): it
        is no part of the health of the service."""
        if self._cost_fn is None:
            return
        try:
            found = self._cost_fn()
        except costs.CostError as exc:
            self._say("cost-error", error=str(exc))
            return
        with self._lock:
            self._cost = found
        self._say(
            "cost",
            services=len({s for s, _ in found.month}),
            month=round(sum(v for (_, kind), v in found.month.items() if kind == "amortized"), 4),
        )

    def _cost_lines(self) -> list[str]:
        """The cost of the month so far and of yesterday by AWS service: ``unblended``, the usage before a Savings
        Plan's credit (which carries no tag, so a tag filter cannot see it), and ``amortized``, with the plan spread
        over the usage it covers. When it was read is 0 until it has been, so a panel can say it waits."""
        if self._cost_fn is None:
            return []
        with self._lock:
            found = self._cost
        lines = ["# TYPE autopilot_cost_usd gauge"]
        for window, values in (("month", found.month), ("yesterday", found.yesterday)):
            for (name, kind), amount in sorted(values.items()):
                lines.append(
                    f'autopilot_cost_usd{{service="{_label(name)}",kind="{kind}",window="{window}"}} {amount:.6f}'
                )
        lines += ["# TYPE autopilot_cost_updated_timestamp_seconds gauge",
                  f"autopilot_cost_updated_timestamp_seconds {found.read_at:.0f}"]  # fmt: skip
        return lines

    def _say(self, kind: str, **fields: Any) -> None:
        self.events[kind] += 1
        self._raw_say(kind, **fields)

    # --- deliveries -------------------------------------------------------------------------------------------------

    def receive(self, event: str, delivery: str, body: bytes, signature: str | None) -> int:
        """Check one delivery and queue its work. Returns the HTTP status to answer with."""
        if not signature_ok(self._secret, body, signature):
            self._say("refused", reason="bad signature", event=event, delivery=delivery)
            return 401
        if not delivery or not self.seen.first_time(delivery):
            self._say("duplicate", event=event, delivery=delivery)
            return 200
        try:
            payload = json.loads(body)
        except ValueError:
            self._say("refused", reason="not JSON", event=event, delivery=delivery)
            return 400
        if not isinstance(payload, Mapping):
            return 400
        self._observe(event, payload)
        # A job that is queued or starts changes nothing the service decides on (what ends does), and a pull request
        # with six jobs sends about twenty such events.
        if self._not_worth_a_look(event, payload):
            self._say("ignored", event=event, action=payload.get("action"), delivery=delivery)
            return 202
        command_key = self._command_key(event, payload)
        if command_key is not None:
            self._mark(command_key, delay=0)
            self._say("queued", event=event, action="command", delivery=delivery, repo=command_key[1])
        # A comment can hold a command and also a `/test` line: the command is queued above, and the comment is still
        # read for the work of `/test` (a comment with only a command has none).
        target = target_of(event, payload, self.config.app.login)
        if target is None or target.repo not in self.config.repos:
            if command_key is None:
                self._say("ignored", event=event, action=payload.get("action"), delivery=delivery)
            return 202
        self.mark(target, self.config.job_debounce_seconds if event in JOB_EVENTS else None)
        self._say("queued", event=event, action=payload.get("action"), delivery=delivery, repo=target.repo,
                  prs=list(target.numbers), sha=target.head_sha[:12])  # fmt: skip
        return 202

    def _observe(self, event: str, payload: Mapping[str, Any]) -> None:
        """Keep what a delivery says about requests and auto-merge and the queue (observe.py), whatever the service does
        with the delivery. It only records; a failure never changes the answer to GitHub."""
        try:
            for seen in observations(event, payload):
                if seen.repo not in self.config.repos:
                    continue
                if self.history is not None and not self.history.observe(
                    seen.repo, seen.kind, seen.pr, seen.sha, seen.key, seen.data
                ):
                    continue
                self._say(seen.kind, repo=seen.repo, pr=seen.pr, at=seen.at, **seen.data)
        except Exception as exc:  # noqa: BLE001 - an observation is a record, not a dependency
            self._say("observe-error", event=event, error=f"{type(exc).__name__}: {exc}")

    def _not_worth_a_look(self, event: str, payload: Mapping[str, Any]) -> bool:
        """A job or check that starts (or, for a plain CI run, a job that succeeds) decides nothing: what follows from
        it is decided when the job fails or the run ends, and each of those has an event of its own."""
        mode = self.config.job_events
        if mode == "all" or event not in JOB_EVENTS:
            return False
        if payload.get("action") != "completed":
            return True
        job = payload.get("workflow_job")
        if mode != "decisive" or event != "workflow_job" or not isinstance(job, Mapping):
            return False
        if job.get("conclusion") not in ("success", "skipped"):
            return False
        if on_queue(job):
            return True  # a queue entry's CI: the service's own E2E run is dispatched on the default branch, not here
        repository = payload.get("repository")
        repo = str(repository.get("full_name") or "") if isinstance(repository, Mapping) else ""
        with self._lock:
            known = self._run_keys.get((repo, job.get("run_id")))  # type: ignore[arg-type]
        return known is not None and known[0] == "sha"  # a run that is no pull request's E2E: plain CI

    def _mark(self, key: Key, *, delay: float | None = None, background: bool = False) -> None:
        if not background:
            with self._lock:
                self._urgent.add(key)
        self.dirty.mark(key, delay)

    def mark(self, target: Target, delay: float | None = None) -> None:
        for number in target.numbers:
            if target.early:
                with self._lock:
                    self._early[("pr", target.repo, number)] = target.early
            # The comment is made at once; the look that fills it in is not delayed either.
            self._mark(("pr", target.repo, number), delay=0 if target.early else delay)
        if target.entry and target.head_sha:
            self._mark(("entry", target.repo, target.head_sha), delay=delay)
        elif not target.numbers and target.run_id:
            with self._lock:
                known = self._run_keys.get((target.repo, target.run_id))
            # a run is named once: no request to find it again
            self._mark(known or ("run", target.repo, target.run_id), delay=delay)
        elif not target.numbers and target.head_sha:
            self._mark(("sha", target.repo, target.head_sha), delay=delay)

    def _remember(self, cache: OrderedDict[Any, Any], key: Any, value: Any) -> None:
        with self._lock:
            cache[key] = value
            cache.move_to_end(key)
            while len(cache) > LOOKUPS_KEPT:
                cache.popitem(last=False)

    # --- work -------------------------------------------------------------------------------------------------------

    def open_pulls(self, repo: str) -> list[Mapping[str, Any]]:
        client = self._clients.client_for(repo)
        return [p for p in paginate(client, f"/repos/{check_repo(repo)}/pulls", params={"state": "open"})]

    def _held_back(self, key: Key, urgent: bool) -> bool:
        """Whether the request budget says not to look now. Out of budget (or asked to stop by GitHub): everything waits
        until it is given back. Low on budget: only what an event or a queue entry asked for goes on, and the sweeps'
        own wait for the next sweep."""
        owner = str(key[1]).split("/")[0]
        wait = self.meter.pause(owner, self.config.budget_floor)
        if wait > 0:
            self._mark(key, delay=min(wait, PAUSE_MAX) + 1, background=not urgent)
            self._say("held", key=list(key), seconds=round(wait), why="out of requests")
            return True
        left = self.meter.remaining(owner)
        if not urgent and left is not None and left <= self.config.budget_reserve:
            self._say("held", key=list(key), left=left, why="low on requests: only events are looked at")
            return True
        return False

    def handle(self, key: Key) -> None:
        kind, repo, which = key
        with self._lock:
            urgent = key in self._urgent
            self._urgent.discard(key)
        if self._held_back(key, urgent):
            return
        if kind == "run":
            run = read_run(self._clients.client_for(repo), repo, int(which))
            if run is None:  # GitHub deleted it (the entry went away): there is nothing of it to look at
                self._say("found", repo=repo, run=int(which), gone=True)
                return
            name = str(run.get("display_title") or "")
            queued, title = QUEUE_RUN.fullmatch(name), RUN_TITLE.fullmatch(name)
            found: Key | None = None
            if queued:
                found = ("entry", repo, queued["sha"])
            elif title:
                found = ("pr", repo, int(title["number"]))
            elif SHA.fullmatch(str(run.get("head_sha") or "")):
                found = ("sha", repo, str(run["head_sha"]))
            if found is not None:
                self._remember(self._run_keys, (repo, int(which)), found)
                self._mark(found, background=not urgent)
            return
        if kind == "sha":
            with self._lock:
                numbers = list(self._sha_prs.get((repo, str(which))) or ())
            if not numbers:
                # The pulls of a commit (a fork's run names none): one request, not a listing of every open one.
                client = self._clients.client_for(repo)
                found_pulls = get(client, f"/repos/{check_repo(repo)}/commits/{which}/pulls")
                numbers = [
                    int(p["number"])
                    for p in found_pulls if isinstance(found_pulls, list) and isinstance(p, Mapping)
                    and p.get("state") == "open" and ((p.get("base") or {}).get("repo") or {}).get("full_name") == repo
                ]  # fmt: skip
                if numbers:
                    self._remember(self._sha_prs, (repo, str(which)), tuple(numbers))
            self._say("found", repo=repo, sha=str(which)[:12], prs=numbers)
            for number in numbers:
                self._mark(("pr", repo, number), background=not urgent)
            # A commit of no pull request is not taken for a queue entry: an entry is known by the branch its deliveries
            # name (webhook.py) and by the queue sweep. This is mostly the tip of the default branch, which every
            # workflow that runs there reports on.
            return
        if kind == "entry":
            self._entry(repo, str(which))
            return
        if kind == "cmd":
            self._command(repo, int(which))
            return
        settings = self.config.repos[repo]
        client = OneLook(self._clients.client_for(repo))
        with self._lock:
            early = self._early.pop(key, "")
        if early and settings.comment and not self.config.is_dry(repo):
            self._reserve_comment(Allowed(client), repo, int(which), fresh=early == "new")
        policy = self._policies.get(client, repo, settings.policy)
        started = self._now()
        plan = self._reconcile(client, repo, int(which), policy, settings, app_id=self.config.app.id)
        looked = Looked(started, plan.head_sha, settled(plan))
        self._note_merge(client, repo, int(which))
        plan, verdicts = self._with_flakes(repo, plan, policy.flakes)
        if self.config.is_dry(repo):
            self._say("plan", dry_run=True, **plan.as_dict())
            self._remember_look(repo, plan, (), verdicts)
            with self._lock:
                self._looked[(repo, int(which))] = looked
            return
        writer = Allowed(client)
        branch = self.default_branch(repo) if plan.start else ""
        done = self._apply(writer, plan, settings, self.config.app.id, branch)
        if settings.comment and plan.open:
            done = (*done, *self._comment(writer, repo, plan))
        self._say("applied", **plan.as_dict(), done=list(done))
        self._remember_look(repo, plan, done, verdicts)
        # Recorded as looked at only once the writes were made: a look whose gate update failed must not be taken for
        # done, or the sweep would leave the old result in place until the full one.
        with self._lock:
            self._looked[(repo, int(which))] = looked

    def _reserve_comment(self, writer: Allowed, repo: str, number: int, *, fresh: bool) -> None:
        """Make the panel comment now, with a short placeholder, so that it is the first comment of the pull request
        (a comment cannot be moved). The look that follows fills it in. A pull request that was just opened has no
        comment: it is posted without looking for one. One that came back may have it: it is found and left as it is."""
        key = (repo, number)
        with self._lock:
            known = self._comments.get(key)
        if known is not None:
            return
        try:
            _, now = put_comment(
                writer, repo, number, comment_body(PLACEHOLDER), self.config.app.login, None,
                create_only=True, nothing_there=fresh,
            )  # fmt: skip
        except GitHubError as exc:
            self._say("comment-error", repo=repo, pr=number, error=str(exc))
            return
        with self._lock:
            self._comments[key] = now

    def _comment(self, writer: Allowed, repo: str, plan: Any) -> tuple[str, ...]:
        """The panel comment of the pull request: made once, then changed in place when the panel changes."""
        key = (repo, plan.number)
        with self._lock:
            known = self._comments.get(key)
        try:
            how, now = put_comment(writer, repo, plan.number, comment_body(plan.comment), self.config.app.login, known)
        except GitHubError as exc:  # the comment is a view: its failure must not stop the look
            self._say("comment-error", repo=repo, pr=plan.number, error=str(exc))
            return ()
        with self._lock:
            self._comments[key] = now
            while len(self._comments) > LOOKUPS_KEPT:
                self._comments.pop(next(iter(self._comments)))
        return () if how == "kept" else (f"{how} the panel comment",)

    def _with_flakes(self, repo: str, plan: Any, cfg: Any) -> tuple[Any, dict[str, tuple[str, str]]]:
        """Say, under the panel, whether the jobs that failed (or passed on a re-run) look like flakes (see flakes.py).
        Returns the plan with the section added and the verdicts as states for the history. It needs the history."""
        if cfg is None or self.history is None or not plan.open or not plan.ended:
            return plan, {}
        try:
            self.history.load(repo)
            now = self._now()
            verdicts = []
            for job in plan.ended:
                if job.conclusion in FAIL:
                    verdicts.append(judge(self.history.index, name=job.name, step=job.failed_step, pr=plan.number,
                                          attempt=job.attempt, now=now, window_days=cfg.window_days,
                                          infra_steps=cfg.infra_steps, min_runs=cfg.min_runs, other_prs=cfg.other_prs,
                                          broken_prs=cfg.broken_prs, repo=repo))  # fmt: skip
                elif job.conclusion == "success":
                    found = recovered(self.history.index, name=job.name, sha=plan.head_sha, attempt=job.attempt,
                                      now=now, window_days=cfg.window_days, repo=repo)  # fmt: skip
                    if found is not None:
                        verdicts.append(found)
        except Exception as exc:  # noqa: BLE001 - a verdict is a view: its failure must not stop the look
            self._say("flakes-error", repo=repo, pr=plan.number, error=f"{type(exc).__name__}: {exc}")
            return plan, {}
        extra = section(verdicts)
        if not extra:
            return plan, {}
        checks = tuple(
            replace(c, summary=c.summary + extra) if c.name == GATE and c.summary else c for c in plan.checks
        )
        plan = replace(plan, checks=checks, comment=plan.comment + extra if plan.comment else "")
        return plan, {f"flake:{v.job}": (v.verdict, v.text()) for v in verdicts}

    def _note_merge(self, client: Any, repo: str, number: int) -> None:
        """A pull request that is merged: say who merged it and when, and whether a rule was passed (merges.py). It
        only reads, so it is done also in a dry run; it is recorded once. A failure never stops the look."""
        try:
            # The look read the pull request already: what it read is used, and GitHub is not asked for it again.
            seen = client.cached(f"/repos/{check_repo(repo)}/pulls/{number}")
            pull = seen.data if seen is not None and 200 <= seen.status < 300 else None
            merge = read_merge(client, repo, pull) if isinstance(pull, Mapping) and pull.get("merged") else None
            if merge is None:
                return
            states = self._states_at_merge(repo, merge)
            if states.get("gate_of") == "entry" and self.config.is_dry(repo):
                states = self._with_current_flow(client, repo, merge, states)
            first = self._first_time(repo, merge, states)
        except GitHubError as exc:
            self._say("merge-error", repo=repo, pr=number, error=str(exc))
            return
        if first:
            if self.history is None:  # with a history it is in the log already, as it was written
                at = epoch(merge.at) or self._now()
                self._own_merges.add(
                    Merged(
                        at,
                        repo,
                        merge.verdict,
                        merge.by,
                        merge.number,
                        merge.missing,
                        merge.sha,
                        REV,
                        states.get("gate", ""),
                    )  # fmt: skip
                )
            self._say("merge", repo=repo, pr=number, sha=merge.sha[:12], **merge.as_data(), **states)

    def _states_at_merge(self, repo: str, merge: Merge) -> dict[str, str]:
        """What the service last said before the merge: the gate, CI and E2E. It is the evidence that the gate agrees
        with what happened (a merge past a gate that said failed, or a gate that said passed on a commit that was not
        merged). A merge the queue made was tested as a queue entry, on the merge commit itself, so it is the entry's
        word that counts; any other merge is judged by the head commit of the pull request. Empty when the service
        never looked at that commit: the head commit of a queue merge is no stand-in for its entry."""
        if self.history is None:
            return {}
        self.history.load(repo)
        fields = ("gate", "ci", "e2e")
        if merge.verdict == "queue":
            for number in (merge.number, None):  # an entry is recorded with the pull request it is of, or with none
                entry = {f: self.history.last_state(repo, "entry", number, merge.sha, f) for f in fields}
                if any(entry.values()):
                    return {**{f: v for f, v in entry.items() if v}, "gate_of": "entry"}
            return {}
        found = {f: self.history.last_state(repo, "pr", merge.number, merge.head, f) for f in fields}
        return {field: value for field, value in found.items() if value}

    def _with_current_flow(self, client: Any, repo: str, merge: Merge, states: dict[str, str]) -> dict[str, str]:
        """Where the service only watches, it starts no E2E, so a queue entry that needs suites would wait for ever. The
        E2E of the entry is then the one the current flow wrote on the same commit, and the gate is what it would have
        said with that result: CI as the service judged it, and E2E as it ran."""
        if states.get("e2e") == "passed":
            return states
        result = results_on(client, repo, merge.sha).get(E2E_SUM)
        if result is None:
            return states
        e2e = "passed" if result in PASSING else "running" if result == "pending" else "failed"
        said, _ = gate(CiState(states.get("ci", "none")), e2e, False)
        return {**states, "e2e": e2e, "gate": said, "e2e_of": "current-flow"}

    def _first_time(self, repo: str, merge: Merge, states: Mapping[str, str] | None = None) -> bool:
        """Whether this merge is new: it is recorded in the history (which remembers across restarts) or, without one,
        noted in memory."""
        if self.history is not None:
            try:
                data = {**merge.as_data(), **(states or {})}
                return self.history.merge(repo, merge.number, merge.sha, merge.key, data)
            except Exception as exc:  # noqa: BLE001 - the history is a record: its failure must not stop the look
                self._say("history-error", repo=repo, error=f"{type(exc).__name__}: {exc}")
        key = f"{repo}:{merge.key}"
        with self._lock:
            if key in self._merged:
                return False
            self._merged[key] = None
            while len(self._merged) > LOOKUPS_KEPT:
                self._merged.popitem(last=False)
        return True

    def _remember_look(
        self, repo: str, plan: Any, done: Sequence[str], verdicts: Mapping[str, tuple[str, str]] | None = None
    ) -> None:
        """The history of one look at a pull request (see history.py). It never stops the look."""
        if self.history is None:
            return
        ci_why = f"failed: {', '.join(plan.ci.failed)}" if plan.ci.failed else ""
        states = {"ci": (plan.ci.state, ci_why), "e2e": (plan.e2e, plan.e2e_why), "gate": (plan.gate, plan.gate_why)}
        states |= verdicts or {}
        reasons = {"started": f"the E2E decision was {plan.decision}", "created": plan.gate_why,
                   "updated": plan.gate_why, "cancelled": "a newer commit made the run stale"}  # fmt: skip
        try:
            self.history.look(repo, "pr", plan.number, plan.head_sha, states, getattr(plan, "ended", ()), done, reasons)
        except Exception as exc:  # noqa: BLE001 - the history is a record: its failure must not stop the look
            self._say("history-error", repo=repo, error=f"{type(exc).__name__}: {exc}")

    def _remember_entry(self, repo: str, plan: Any, done: Sequence[str]) -> None:
        if self.history is None:
            return
        states = {
            "present": ("yes" if plan.present else "no", plan.gate_why),
            "ci": (plan.ci.state, ""),
            "e2e": (plan.e2e, plan.e2e_why),
            "gate": (plan.gate, plan.gate_why),
        }
        why = "the entry failed" if plan.gate == "failed" else "the entry left the queue"
        reasons = {"started": "the entry needs suites", "created": plan.gate_why, "updated": plan.gate_why,
                   "cancelled": why}  # fmt: skip
        try:
            self.history.look(
                repo, "entry", plan.number or None, plan.sha, states, getattr(plan, "ended", ()), done, reasons
            )
        except Exception as exc:  # noqa: BLE001
            self._say("history-error", repo=repo, error=f"{type(exc).__name__}: {exc}")

    def default_branch(self, repo: str) -> str:
        with self._lock:
            kept = self._branches.get(repo)
        if kept and self._now() - kept[1] < BRANCH_KEPT:
            return kept[0]
        client = self._clients.client_for(repo)
        branch = str(get(client, f"/repos/{check_repo(repo)}").get("default_branch") or "main")
        with self._lock:
            self._branches[repo] = (branch, self._now())
        return branch

    def _first_failure(self, repo: str, failure: Failure) -> bool:
        """Whether this failed entry is new: not told in this process, and not in the history (which outlives it)."""
        key = f"queue-failure:{failure.sha}"
        with self._lock:
            if key in self._told:
                return False
            self._told[key] = None
            while len(self._told) > LOOKUPS_KEPT:
                self._told.popitem(last=False)
        try:
            if self.history is not None and self.history.keeps("observations") and self.history.has(repo, key):
                return False
        except Exception as exc:  # noqa: BLE001 - the history is a record: its failure must not stop the look
            self._say("history-error", repo=repo, error=f"{type(exc).__name__}: {exc}")
        return True

    def _queue_failure(self, repo: str, plan: Any) -> None:
        """What a failed queue entry is told as: counted by kind of job, said in the log and recorded in the history
        (what failed and why, once), and sent to Slack when the repository asks for it. It never stops the look, and it
        is the same whether the repository is dry or not: it writes nothing to GitHub."""
        failure = failure_of(plan, repo)
        if failure is None or not self._first_failure(repo, failure):
            return
        self.failed_entries[repo] += 1
        for kind in failure.kinds:
            self.queue_failures[(repo, kind)] += 1
        data = failure.as_data()
        self._say("queue-failure", repo=repo, pr=failure.pr, entry=failure.sha[:12], **data)
        if self.history is not None:
            try:
                self.history.observe(
                    repo, "queue-failure", failure.pr, failure.sha, f"queue-failure:{failure.sha}", data
                )
            except Exception as exc:  # noqa: BLE001
                self._say("history-error", repo=repo, error=f"{type(exc).__name__}: {exc}")
        if self._slack is None or not self.config.notifies(repo) or self.config.notify is None:
            return
        names = watched_names(failure, self.config.notify.kinds)
        if not names:
            self.slack_posts["filtered"] += 1  # a kind that is not told: it is in the log and the numbers
            return
        said = self._cascade.judge(repo, failure.pr, names, self._now())
        if said.what == "quiet":
            self.slack_posts["grouped"] += 1
            self._say("queue-failure-grouped", repo=repo, pr=failure.pr, jobs=names)
            return
        if said.what == "group":
            self._say("queue-failure-cascade", repo=repo, jobs=list(said.jobs), prs=list(said.prs))
        body = group_message(repo, said, self._cascade_window) if said.what == "group" else message(failure)
        if self._bot is not None:
            ts, problem = self._bot.post(body)
            if not problem:
                self.slack_posts["sent"] += 1
                self._ask_chai(repo, failure, said, ts)
                return
            self._say("slack-error", repo=repo, pr=failure.pr, error=problem, via="bot")  # the webhook is the way back
        problem = self._slack.send(body)
        self.slack_posts["failed" if problem else "sent"] += 1
        if problem:
            self._say("slack-error", repo=repo, pr=failure.pr, error=problem)

    def _ask_chai(self, repo: str, failure: Failure, said: Any, ts: str) -> None:
        """Reply under the message that was posted and ask chai-bot to look at the failure (see ``notify.ASK``). It is
        one reply for each message, so a group of failures is one request. A reply that fails is counted and said and
        stops nothing."""
        assert self._bot is not None
        text = (
            chai_group_request(self._bot.mention, repo, said)
            if said.what == "group"
            else chai_request(self._bot.mention, failure)
        )
        problem = self._bot.reply(ts, text)
        self.chai_pings["failed" if problem else "sent"] += 1
        if problem:
            self._say("chai-ping-error", repo=repo, pr=failure.pr, error=problem)
        else:
            self._say("chai-ping", repo=repo, pr=failure.pr, group=said.what == "group")

    def _entry(self, repo: str, sha: str) -> None:
        settings = self.config.repos[repo]
        client = OneLook(self._clients.client_for(repo))
        policy = self._policies.get(client, repo, settings.policy)
        branch = self.default_branch(repo)
        plan = self._reconcile_entry(client, repo, sha, policy, settings, app_id=self.config.app.id, branch=branch)
        self._queue_failure(repo, plan)
        if self.config.is_dry(repo):
            self._say("entry-plan", dry_run=True, **plan.as_dict())
            self._remember_entry(repo, plan, ())
            return
        done = self._apply_entry(Allowed(client), plan, settings, self.config.app.id, branch)
        if done or plan.present:
            self._say("entry-applied", **plan.as_dict(), done=list(done))
        self._remember_entry(repo, plan, done)

    def failed(self, key: Key, exc: Exception) -> None:
        self._say("error", key=list(key), error=f"{type(exc).__name__}: {exc}")
        if isinstance(exc, GitHubError) and exc.status in (403, 429):
            # Refused for asking too much: try again when GitHub says it is over, not at the next sweep.
            wait = self.meter.pause(str(key[1]).split("/")[0])
            self._mark(key, delay=min(max(wait, 30.0), PAUSE_MAX))

    def sweep_queue(self) -> None:
        """Mark the entries of every repository's merge queue (one request each): new entries are not announced."""
        for repo in self.config.repos:
            try:
                client = self._clients.client_for(repo)
                for entry in queue_entries(client, repo, self.default_branch(repo)):
                    self._mark(("entry", repo, entry.sha), delay=0)
            except GitHubError as exc:
                self._say("error", key=["queue-sweep", repo], error=str(exc))

    def _needs_look(self, repo: str, pull: Mapping[str, Any], now: float) -> bool:
        """Whether a pull request of the open list needs a look: it has not had one (a start), it changed after the last
        one, or it is time for the net under a missed delivery."""
        number = int(pull["number"])
        looked = self._looked.get((repo, number))
        updated = epoch(pull.get("updated_at"))
        if looked is None:
            # After a start nothing has been looked at. What changed in the last day goes first; the rest is spread over
            # the full sweep, each pull request at a time of its own, so that a restart costs no more than any hour.
            if updated is None or now - updated < RECENT:
                return True
            return now - self._booted >= (number * 97) % self.config.full_sweep_seconds
        head = (pull.get("head") or {}).get("sha")
        if (head and head != looked.sha) or updated is None or updated > looked.at - SKEW:
            return True
        age = now - looked.at
        return age >= self.config.full_sweep_seconds or (not looked.settled and age >= self.config.unsettled_seconds)

    def sweep(self) -> None:
        """Catch up what a missed delivery left behind: list the open pull requests of every repository (a few
        requests) and look at those that changed since their last look, those with work in flight, and, rarely, the
        rest. The looks are spread over half a sweep, and wait when the request budget is low."""
        for repo in self.config.repos:
            try:
                now = self._now()
                pulls = self.open_pulls(repo)
                with self._lock:
                    self._looked = {
                        k: v
                        for k, v in self._looked.items()
                        if k[0] != repo or k[1] in {int(p["number"]) for p in pulls}
                    }
                    for pull in pulls:
                        head = (pull.get("head") or {}).get("sha")
                        if isinstance(head, str) and head:
                            self._sha_prs[(repo, head)] = (int(pull["number"]),)
                    while len(self._sha_prs) > LOOKUPS_KEPT:
                        self._sha_prs.popitem(last=False)
                    due = [int(p["number"]) for p in pulls if self._needs_look(repo, p, now)]
                spread = max(self.config.sweep_seconds / 2, 3.0 * len(due))
                for i, number in enumerate(due):
                    self._mark(("pr", repo, number), delay=spread * i / len(due), background=True)
                client = self._clients.client_for(repo)
                for entry in queue_entries(client, repo, self.default_branch(repo)):
                    self._mark(("entry", repo, entry.sha), delay=0)
                self._say("swept", repo=repo, open=len(pulls), marked=len(due), pending=self.dirty.pending())
            except GitHubError as exc:
                self._say("error", key=["sweep", repo], error=str(exc))
        self._swept = self._now()


def handler_for(service: Service) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        server_version = "osac-ci-autopilot"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - the name is the base class's
            pass  # every request is logged as JSON by the service instead

        def _answer(self, status: int, body: Mapping[str, Any] | None = None) -> None:
            data = json.dumps(body or {}).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:  # noqa: N802 - the name http.server calls
            if self.path == "/healthz":
                ok, state = service.health()
                self._answer(200 if ok else 503, state)
            elif self.path == "/metrics":
                data = service.metrics().encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; version=0.0.4")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            else:
                self._answer(404)

        def do_POST(self) -> None:  # noqa: N802 - the name http.server calls
            if self.path != "/webhook":
                self._answer(404)
                return
            length = self.headers.get("Content-Length", "")
            if not length.isdigit():
                self._answer(411)
                return
            if int(length) > MAX_BODY:
                self._answer(413)
                return
            body = self.rfile.read(int(length))
            status = service.receive(
                self.headers.get("X-GitHub-Event", ""),
                self.headers.get("X-GitHub-Delivery", ""),
                body,
                self.headers.get("X-Hub-Signature-256"),
            )
            self._answer(status)

    return Handler


def _issue_number(comment: Mapping[str, Any]) -> int | None:
    """The number of the pull request a comment is on, from the address of its issue."""
    tail = str(comment.get("issue_url") or "").rsplit("/", 1)[-1]
    return int(tail) if tail.isdigit() else None


def resident_bytes(status: Path = Path("/proc/self/status")) -> int:
    """The memory the process holds now (0 where the system does not say)."""
    try:
        for line in status.read_text().splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    return 0


def repeat(
    stop: threading.Event, what: str, seconds: float, work: Callable[[], None], say: Callable[..., None]
) -> None:
    """Do ``work`` every ``seconds`` until ``stop``. A round that fails is reported and the next one still comes: a
    sweep that raised once must not be a sweep that never happens again."""
    while not stop.wait(seconds):
        try:
            work()
        except Exception as exc:  # noqa: BLE001
            say("error", key=[what], error=f"{type(exc).__name__}: {exc}")


def first_then_repeat(
    stop: threading.Event, what: str, seconds: float, work: Callable[[], None], say: Callable[..., None]
) -> None:
    """Do ``work`` once at once (a start reads what it shows without waiting a whole period), then every ``seconds``.
    The first round is guarded like the others: one that raises must not end the thread, or nothing would ever read
    it again."""
    try:
        work()
    except Exception as exc:  # noqa: BLE001
        say("error", key=[what], error=f"{type(exc).__name__}: {exc}")
    repeat(stop, what, seconds, work, say)


def check_token_allowed(config: Config, token: str) -> None:
    """A person's token replaces the app's, so it may only be used where nothing is written: in every repository."""
    if token and not all(config.is_dry(r) for r in config.repos):
        raise ConfigError("a person's token is only for a dry run: the service acts as the app")
    if token and any(settings.commands for settings in config.repos.values()):
        raise ConfigError(
            "a person's token does not answer commands: the answers would be comments in that person's name"
        )


def bot_from(config: Config) -> SlackBot | None:
    """The bot of the ``notify.bot`` section, or ``None`` when there is none. A token or an id that is not one is an
    error now, not at the first failure."""
    if not config.notify or not config.notify.bot:
        return None
    asked = config.notify.bot
    try:
        return SlackBot(
            read_secret(asked.token_file).decode(),
            read_secret(asked.channel_id_file).decode(),
            read_secret(asked.chai_user_id_file).decode(),
        )
    except ValueError as exc:
        raise ConfigError(f"notify.bot: {exc}") from exc


def serve(config_path: Path, token: str = "") -> int:
    """Run until SIGTERM. ``token`` (a person's token) replaces the app's tokens for a local trial: allowed only with
    ``dry_run``, since such a run must not write anything as that person."""
    config = load_config(config_path)
    check_token_allowed(config, token)
    if config.history:
        for path in FileSink(config.history.path).prune(config.history.keep_months, time.time()):
            log("history-pruned", file=str(path))
    cache = EtagCache()
    clients: Clients = (
        FixedToken(token)
        if token
        else AppTokens(
            config.app.id,
            config.app.key_file,
            http=lambda secret: ConditionalClient(HttpClient(secret), cache),
            permissions=config.app.token_permissions,
            one_repository=config.app.token_for_one_repository,
        )
    )
    try:
        slack = Slack(read_secret(config.notify.slack_webhook_file).decode()) if config.notify else None
    except ValueError as exc:  # not a Slack address: say so now, not at the first failure
        raise ConfigError(f"notify.slack_webhook_file: {exc}") from exc
    service = Service(config, read_secret(config.webhook_secret_file), clients, slack=slack, bot=bot_from(config))
    service.etags = cache
    start_workers(service.dirty, config.workers, service.handle, service.failed)
    stop = threading.Event()

    def forever(what: str, seconds: float, work: Callable[[], None]) -> Callable[[], None]:
        return lambda: repeat(stop, what, seconds, work, log)

    sweeping = forever("sweep", config.sweep_seconds, service.sweep)

    threading.Thread(target=sweeping, name="sweep", daemon=True).start()

    sweeping_queue = forever("queue-sweep", config.queue_sweep_seconds, service.sweep_queue)
    threading.Thread(target=sweeping_queue, name="queue-sweep", daemon=True).start()
    catching_up = forever("catch-up", CATCH_UP_SECONDS, service.catch_up)
    threading.Thread(target=catching_up, name="catch-up", daemon=True).start()
    threading.Thread(
        target=lambda: first_then_repeat(stop, "capacity", CAPACITY_SECONDS, service.refresh_capacity, log),
        name="capacity",
        daemon=True,
    ).start()
    if (watch := config.quarantine) is not None:
        threading.Thread(
            target=lambda: first_then_repeat(
                stop, "quarantine", watch.refresh_seconds, service.refresh_quarantine, log
            ),
            name="quarantine",
            daemon=True,
        ).start()
    if (spend := config.cost) is not None:
        threading.Thread(
            target=lambda: first_then_repeat(stop, "cost", spend.refresh_hours * 3600, service.refresh_cost, log),
            name="cost",
            daemon=True,
        ).start()
    if config.relay_url:
        secret = read_secret(config.webhook_secret_file)
        threading.Thread(
            target=relay.run,
            args=(config.relay_url, secret, service.receive, log),
            kwargs={"stopped": stop.is_set},
            name="relay",
            daemon=True,
        ).start()
    httpd = ThreadingHTTPServer((config.listen.host, config.listen.port), handler_for(service))

    def shutdown(_signum: int, _frame: object) -> None:
        stop.set()
        service.dirty.close()
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    log("started", host=config.listen.host, port=config.listen.port, repos=sorted(config.repos), dry_run=config.dry_run,
        relay=bool(config.relay_url))  # fmt: skip
    service.preload_history()
    service.sweep()  # a start is a restart: look at everything once
    service.catch_up()  # and at what was merged while no task was listening
    if config.replay_hours and isinstance(clients, AppTokens):
        threading.Thread(
            target=lambda: replay_in_passes(
                stop, lambda: AppOnly(clients.as_app()), config.replay_hours, config.replay_delay_seconds, log
            ),
            name="replay",
            daemon=True,
        ).start()
    httpd.serve_forever()
    log("stopped")
    return 0
