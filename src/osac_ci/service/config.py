"""The configuration of the service, one YAML file on the host. It names files that hold secrets, never the secrets.

What a repository wants (its suites, filters, the features it turns on) is not here: it is the repository's own policy,
read from its default branch, so a repository changes its rules with a reviewed pull request and not on the host.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from osac_ci import yamlio
from osac_ci.service import quarantine


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Listen(_Strict):
    host: str = "127.0.0.1"  # behind a reverse proxy on the same host; never 0.0.0.0 without one
    port: int = Field(default=8086, ge=1, le=65535)


# What a token of the service may be allowed to write. Anything else is read: the service never changes a file, a
# workflow, a setting or a secret, so a configuration that asks for that is refused, not obeyed.
WRITABLE = frozenset({"actions", "checks", "issues", "pull_requests", "statuses"})


class App(_Strict):
    id: str = Field(pattern=r"^[0-9]+$")
    key_file: Path
    # The app's own login (`<slug>[bot]`): the events it caused are ignored, so it never wakes itself up.
    login: str = Field(min_length=1, max_length=100)
    # Without these a token of the service carries everything the app holds on every repository it is installed on, and
    # the allowlist of the writer is the only thing that limits it. With them a token is asked for what is named, for
    # the one repository it is for. Absent: as before. An installation that does not hold a permission named here
    # refuses the token, and the service says so instead of running with a different one.
    token_permissions: dict[str, Literal["read", "write"]] | None = None
    token_for_one_repository: bool = False

    @field_validator("token_permissions")
    @classmethod
    def _only_what_it_may_write(
        cls, value: dict[str, Literal["read", "write"]] | None
    ) -> dict[str, Literal["read", "write"]] | None:
        if value is not None and not value:
            # GitHub reads an absent permissions field as the installation's own, everything the app holds: an
            # empty map would be forwarded as nothing, which is that.
            raise ValueError("token_permissions names at least one permission, or is left out")
        for name, level in (value or {}).items():
            if not re.fullmatch(r"[a-z_]+", name):
                raise ValueError(f"not a permission name: {name!r}")
            if level == "write" and name not in WRITABLE:
                raise ValueError(f"the service never needs to write {name}: ask for read")
        return value


class Repo(_Strict):
    policy: str = ".github/e2e-policy.yml"  # path of the policy in the repository, read from its default branch
    ci_workflow: str = "ci.yml"  # the one workflow of the cheap jobs (pull_request and merge_group)
    e2e_workflow: str = "e2e.yml"  # the one workflow of the suites, started by the service (workflow_dispatch)
    # The job of the CI workflow that adds the others up (today's `CI` job), if it has one: the service makes that sum
    # itself, so the job is not counted as one of the cheap jobs.
    ci_sum_job: str = "CI"
    # One comment on each pull request with the panel of the `CI Autopilot` check, written once and changed in place (an
    # edit notifies no one). Needs the app's `issues: write` permission. Off: the panel is only in the check.
    comment: bool = False
    # Whether the service only says what it would do in this repository (it writes nothing there). Absent: the service's
    # own `dry_run`, so one service can act on one repository and only watch another.
    dry_run: bool | None = None
    # Answer ``@ci-autopilot <command>`` in the comments of pull requests of this repository (see commands.py). It is
    # its own switch, not ``dry_run``: an answer is a comment, which a repository that is only watched has not had
    # before. ``retest`` re-runs jobs, so it is refused where the service is ``dry_run``.
    commands: bool = False

    @field_validator("policy")
    @classmethod
    def _relative(cls, value: str) -> str:
        if value.startswith("/") or ".." in Path(value).parts or not value.endswith((".yml", ".yaml")):
            raise ValueError("policy is a relative path to a YAML file of the repository")
        return value

    @field_validator("ci_workflow", "e2e_workflow")
    @classmethod
    def _workflow_file(cls, value: str) -> str:
        if not re.fullmatch(r"[A-Za-z0-9_.-]+\.ya?ml", value):
            raise ValueError("a workflow is named by its file name, such as ci.yml")
        return value


class HistoryConfig(_Strict):
    """The history log (see history.py). Absent from the configuration: nothing is recorded."""

    path: Path  # a directory the service may write: one folder per repository, one file per month
    events: list[Literal["jobs", "states", "actions", "merges", "observations"]] = [  # noqa: RUF012 - copied by pydantic
        "jobs",
        "states",
        "actions",
        "merges",
        "observations",
    ]
    keep_months: int = Field(default=18, ge=1)  # older monthly files are deleted when the service starts


class CostConfig(_Strict):
    """Read what the service costs from AWS Cost Explorer (see cost.py). Absent from the configuration: not read."""

    tag_value: str = "autopilot-trial"  # the resources of the stack carry it as the tag Name and as the stack name
    refresh_hours: float = Field(default=12, ge=1)  # Cost Explorer is a day behind, and each read costs $0.01


class BotConfig(_Strict):
    """A Slack app's bot token, so that the message can be threaded and chai-bot asked to look at the failure (see
    notify.py). Three files, because each is read from a secret: the token (xoxb-...), the id of the channel the
    message is posted to (not its name) and the Slack member id of chai-bot, for a real mention."""

    token_file: Path
    channel_id_file: Path
    chai_user_id_file: Path


class NotifyConfig(_Strict):
    """Tell Slack when a merge queue entry fails (see notify.py). Absent from the configuration: no message is sent (the
    failures are still counted and recorded). It works in a repository where the service only watches (``dry_run``): it
    writes nothing to GitHub."""

    slack_webhook_file: Path  # holds the incoming webhook address; it is a secret
    repos: list[str] | None = None  # which repositories, from ``repos``; absent: all of them
    # Which failures are sent (all of them are counted and recorded): the tests by default. ``other`` is a job that is
    # neither (a lint, a build), mostly the author's to fix; ``unknown`` is a failure that names no job.
    kinds: list[Literal["unit", "integration", "e2e", "other", "unknown"]] = [  # noqa: RUF012 - copied by pydantic
        "unit",
        "integration",
        "e2e",
        "unknown",
    ]
    # The same job failing on this many different pull requests within ``group_minutes`` is one message, and the
    # failures of that job that follow are not sent until it has stopped for that long.
    group_after: int = Field(default=3, ge=2)
    group_minutes: int = Field(default=30, ge=1)
    # Absent: the message is posted through the webhook and nobody is asked. Present: it is posted with the bot token
    # (the webhook is the way back if Slack refuses that) and chai-bot is asked, in a reply, to look at the failure.
    bot: BotConfig | None = None


class QuarantineConfig(_Strict):
    """Watch the list of quarantined flaky tests (see quarantine.py). Absent from the configuration: not watched."""

    repo: str = (
        "osac-project/osac-test-infra"  # the repository that holds the list; one of ``repos`` (its token reads it)
    )
    path: str = "quarantine/quarantine.yml"
    ref: str = "main"
    refresh_seconds: int = Field(default=300, ge=60)  # one request each time
    old_days: int = Field(
        default=30, ge=1
    )  # an entry older than this is counted as over its age (a quarantine is temporary)
    # The working groups the entries are counted under: a name and the other names its owners go by (``wg-`` and case
    # ignored). Absent: bmaas, vmaas, core, maas, networking (wg-connectivity), storage, caas, metering, infra. An owner
    # that matches none is counted as ``other``. Giving the key replaces that list.
    groups: dict[str, list[str]] | None = None

    @field_validator("groups")
    @classmethod
    def _distinct(cls, value: dict[str, list[str]] | None) -> dict[str, list[str]] | None:
        if value is not None:
            quarantine.check_groups(value)
        return value

    @field_validator("path")
    @classmethod
    def _relative(cls, value: str) -> str:
        if value.startswith("/") or ".." in Path(value).parts:
            raise ValueError("path is a relative path of the repository")
        return value


class Config(_Strict):
    listen: Listen = Listen()
    webhook_secret_file: Path
    app: App
    repos: dict[str, Repo] = Field(min_length=1)
    # The open pull requests are listed this often (a few requests) and the ones that need it are looked at again: those
    # that changed since their last look, and, as a net for a missed delivery, those with work in flight every
    # ``unsettled_seconds`` and all of them every ``full_sweep_seconds``. Looking at every pull request every time would
    # spend the whole hourly API budget of the app on a repository with hundreds of open pull requests.
    sweep_seconds: int = Field(default=300, ge=30)
    unsettled_seconds: int = Field(default=900, ge=60)
    full_sweep_seconds: int = Field(default=21600, ge=300)
    # Which events of a job start a look. ``all``: every one. ``completed``: the end of each. ``decisive``: the end of a
    # job that did not succeed, and the end of the run (which has its own event); a job of a plain CI run that succeeds
    # changes nothing the service decides on, and a run of six jobs sends about twenty events. The jobs of the E2E runs
    # the service starts always count: each suite's line is written as it ends. Check runs follow ``completed``.
    job_events: Literal["all", "completed", "decisive"] = "decisive"
    # A burst of events about one pull request becomes one look, this long after the first of them: 2 seconds for what
    # people do (a review, a push), longer for the jobs of a run, which end one after another for minutes.
    debounce_seconds: float = Field(default=2.0, ge=0, le=60)
    job_debounce_seconds: float = Field(default=20.0, ge=0, le=300)
    # Below this many requests left in the hour, only what an event or a queue entry asks for is looked at (the sweeps
    # wait); below the floor nothing is, until GitHub gives the budget back.
    budget_reserve: int = Field(default=1000, ge=0)
    budget_floor: int = Field(default=50, ge=0)
    # The merge queue is read this often (one request per repository) and its entries are looked at: GitHub tells an app
    # when an entry is destroyed but not when one is created, so a new entry is found by this.
    queue_sweep_seconds: int = Field(default=60, ge=15)
    workers: int = Field(default=4, ge=1, le=32)
    # At start the service asks GitHub for the deliveries of the last ``replay_hours`` that failed (it was down), so
    # that nothing sent while it was away is lost. 0: not at all. GitHub keeps them for 3 days.
    replay_hours: int = Field(default=6, ge=0, le=72)
    # How long after the start the replay waits: the load balancer sends nothing to a task before its health check has
    # passed (about 30 s), so what GitHub sends again sooner is refused again.
    replay_delay_seconds: int = Field(default=75, ge=0, le=600)
    # The service says it is unhealthy (`/healthz` answers 503, so a supervisor restarts it) when a look has gone on, or
    # a pull request has waited for one, this long: a look is seconds, so minutes means the workers are stuck.
    stuck_seconds: int = Field(default=300, ge=30)
    history: HistoryConfig | None = None
    cost: CostConfig | None = None
    notify: NotifyConfig | None = None
    quarantine: QuarantineConfig | None = None
    dry_run: bool = True  # the first step writes nothing: reconcile only says what it would do
    # A smee.io channel to read the deliveries from, for a host GitHub cannot reach (see relay.py). Absent: GitHub
    # posts to the endpoint.
    relay_url: str | None = Field(default=None, pattern=r"^https://smee\.io/[A-Za-z0-9]+$")

    def is_dry(self, repo: str) -> bool:
        """Whether nothing is written in ``repo``: its own setting, else the service's."""
        own = self.repos[repo].dry_run
        return self.dry_run if own is None else own

    @model_validator(mode="after")
    def _notified_repos(self) -> Config:
        unknown = [r for r in (self.notify.repos or []) if r not in self.repos] if self.notify else []
        if unknown:
            raise ValueError(f"notify names repositories the service does not serve: {', '.join(unknown)}")
        return self

    @model_validator(mode="after")
    def _quarantine_repo(self) -> Config:
        if self.quarantine and self.quarantine.repo not in self.repos:
            raise ValueError(f"quarantine.repo {self.quarantine.repo} is not a repository the service serves")
        return self

    def notifies(self, repo: str) -> bool:
        """Whether a failed queue entry of ``repo`` goes to Slack."""
        return self.notify is not None and (self.notify.repos is None or repo in self.notify.repos)

    @field_validator("repos")
    @classmethod
    def _repo_names(cls, value: dict[str, Repo]) -> dict[str, Repo]:
        for name in value:
            if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", name):
                raise ValueError(f"not a repository name: {name!r}")
        return value


class ConfigError(ValueError):
    pass


def parse_config(text: str) -> Config:
    try:
        raw = yamlio.load(text)
    except yaml.YAMLError as exc:
        raise ConfigError(f"the configuration is not valid YAML: {exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigError("the configuration must be a YAML mapping")
    try:
        return Config.model_validate(raw)
    except ValidationError as exc:
        raise ConfigError(str(exc)) from exc


def load_config(path: Path) -> Config:
    try:
        return parse_config(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ConfigError(f"cannot read the configuration {path}: {exc}") from exc


def read_secret(path: Path) -> bytes:
    """A secret file, without its trailing newline. An empty one is an error: an empty webhook secret would accept no
    delivery, which is safe but silent."""
    try:
        data = path.read_bytes().strip()
    except OSError as exc:
        raise ConfigError(f"cannot read the secret file {path}: {exc}") from exc
    if not data:
        raise ConfigError(f"the secret file {path} is empty")
    return data
