"""The configuration of the service, one YAML file on the host. It names files that hold secrets, never the secrets.

What a repository wants (its suites, filters, the features it turns on) is not here: it is the repository's own policy,
read from its default branch, so a repository changes its rules with a reviewed pull request and not on the host.
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from osac_ci import yamlio


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Listen(_Strict):
    host: str = "127.0.0.1"  # behind a reverse proxy on the same host; never 0.0.0.0 without one
    port: int = Field(default=8086, ge=1, le=65535)


class App(_Strict):
    id: str = Field(pattern=r"^[0-9]+$")
    key_file: Path
    # The app's own login (`<slug>[bot]`): the events it caused are ignored, so it never wakes itself up.
    login: str = Field(min_length=1, max_length=100)


class Repo(_Strict):
    policy: str = ".github/e2e-policy.yml"  # path of the policy in the repository, read from its default branch
    ci_workflow: str = "ci.yml"  # the one workflow of the cheap jobs (pull_request and merge_group)
    e2e_workflow: str = "e2e.yml"  # the one workflow of the suites, started by the service (workflow_dispatch)
    # The job of the CI workflow that adds the others up (today's `CI` job), if it has one: the service makes that sum
    # itself, so the job is not counted as one of the cheap jobs.
    ci_sum_job: str = "CI"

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


class Config(_Strict):
    listen: Listen = Listen()
    webhook_secret_file: Path
    app: App
    repos: dict[str, Repo] = Field(min_length=1)
    sweep_seconds: int = Field(default=300, ge=30)  # every open pull request is looked at again this often
    # The merge queue is read this often (one request per repository) and its entries are looked at: GitHub tells an app
    # when an entry is destroyed but not when one is created, so a new entry is found by this.
    queue_sweep_seconds: int = Field(default=60, ge=15)
    workers: int = Field(default=4, ge=1, le=32)
    dry_run: bool = True  # the first step writes nothing: reconcile only says what it would do
    # A smee.io channel to read the deliveries from, for a host GitHub cannot reach (see relay.py). Absent: GitHub
    # posts to the endpoint.
    relay_url: str | None = Field(default=None, pattern=r"^https://smee\.io/[A-Za-z0-9]+$")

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
