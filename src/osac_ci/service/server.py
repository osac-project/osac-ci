"""The service process: an HTTP endpoint for GitHub's webhooks, the workers that look at pull requests, and the sweep.

A delivery is checked (signature, size, a delivery seen before) and answered at once; the work happens after. The answer
never depends on the work: GitHub only needs to know the delivery arrived. Every line the process logs is one JSON
object, so the log can be read with ``jq`` and kept as the record of what the service saw and decided.
"""

from __future__ import annotations

import json
import signal
import threading
from collections import OrderedDict
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from osac_ci.github.api import GitHubError, check_repo, get, paginate
from osac_ci.service import relay
from osac_ci.service.auth import AppTokens, Clients, FixedToken
from osac_ci.service.config import Config, ConfigError, load_config, read_secret
from osac_ci.service.queue import apply_entry, queue_entries, reconcile_entry
from osac_ci.service.reconcile import Policies, apply, reconcile
from osac_ci.service.webhook import QUEUE_RUN, RUN_TITLE, SHA, Target, signature_ok, target_of
from osac_ci.service.work import Dirty, start_workers
from osac_ci.service.writer import Allowed

MAX_BODY = 25 * 1024 * 1024  # GitHub caps a delivery at 25 MB
DELIVERIES_KEPT = 10_000  # how many delivery ids are remembered to drop a delivery sent twice

# A key of work: ("pr", repo, number) to look at a pull request, ("entry", repo, sha) to look at a merge queue entry,
# ("sha", repo, sha) to find the pull requests of a commit first, or ("run", repo, run id) to find the pull request or
# entry of a run by its name (a lookup is a request to GitHub, so it is done by a worker and not while GitHub waits).
Key = tuple[str, str, int | str]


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
    ) -> None:
        self.config, self._secret, self._clients = config, secret, clients
        self._policies = policies or Policies()
        self._reconcile, self._apply, self._say = reconcile_fn, apply_fn, say
        self._reconcile_entry, self._apply_entry = reconcile_entry_fn, apply_entry_fn
        self.dirty: Dirty[Key] = Dirty()
        self.seen = Seen()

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
        target = target_of(event, payload, self.config.app.login)
        if target is None or target.repo not in self.config.repos:
            self._say("ignored", event=event, action=payload.get("action"), delivery=delivery)
            return 202
        self.mark(target)
        self._say("queued", event=event, action=payload.get("action"), delivery=delivery, repo=target.repo,
                  prs=list(target.numbers), sha=target.head_sha[:12])  # fmt: skip
        return 202

    def mark(self, target: Target) -> None:
        for number in target.numbers:
            self.dirty.mark(("pr", target.repo, number))
        if target.entry and target.head_sha:
            self.dirty.mark(("entry", target.repo, target.head_sha))
        elif not target.numbers and target.run_id:
            self.dirty.mark(("run", target.repo, target.run_id))
        elif not target.numbers and target.head_sha:
            self.dirty.mark(("sha", target.repo, target.head_sha))

    # --- work -------------------------------------------------------------------------------------------------------

    def open_pulls(self, repo: str) -> list[Mapping[str, Any]]:
        client = self._clients.client_for(repo)
        return [p for p in paginate(client, f"/repos/{check_repo(repo)}/pulls", params={"state": "open"})]

    def handle(self, key: Key) -> None:
        kind, repo, which = key
        if kind == "run":
            run = get(self._clients.client_for(repo), f"/repos/{check_repo(repo)}/actions/runs/{int(which)}")
            name = str(run.get("display_title") or "")
            queued, title = QUEUE_RUN.fullmatch(name), RUN_TITLE.fullmatch(name)
            if queued:
                self.dirty.mark(("entry", repo, queued["sha"]))
            elif title:
                self.dirty.mark(("pr", repo, int(title["number"])))
            elif SHA.fullmatch(str(run.get("head_sha") or "")):
                self.dirty.mark(("sha", repo, str(run["head_sha"])))
            return
        if kind == "sha":
            numbers = [int(p["number"]) for p in self.open_pulls(repo) if (p.get("head") or {}).get("sha") == which]
            self._say("found", repo=repo, sha=str(which)[:12], prs=numbers)
            for number in numbers:
                self.dirty.mark(("pr", repo, number))
            if not numbers:
                # The commit of a merge queue entry (or of no one): the look at the entry says which.
                self.dirty.mark(("entry", repo, which))
            return
        if kind == "entry":
            self._entry(repo, str(which))
            return
        settings = self.config.repos[repo]
        client = self._clients.client_for(repo)
        policy = self._policies.get(client, repo, settings.policy)
        plan = self._reconcile(client, repo, int(which), policy, settings, app_id=self.config.app.id)
        if self.config.dry_run:
            self._say("plan", dry_run=True, **plan.as_dict())
            return
        writer = Allowed(client)
        branch = str(get(client, f"/repos/{check_repo(repo)}").get("default_branch") or "main") if plan.start else ""
        done = self._apply(writer, plan, settings, self.config.app.id, branch)
        self._say("applied", **plan.as_dict(), done=list(done))

    def default_branch(self, repo: str) -> str:
        client = self._clients.client_for(repo)
        return str(get(client, f"/repos/{check_repo(repo)}").get("default_branch") or "main")

    def _entry(self, repo: str, sha: str) -> None:
        settings = self.config.repos[repo]
        client = self._clients.client_for(repo)
        policy = self._policies.get(client, repo, settings.policy)
        branch = self.default_branch(repo)
        plan = self._reconcile_entry(client, repo, sha, policy, settings, app_id=self.config.app.id, branch=branch)
        if self.config.dry_run:
            self._say("entry-plan", dry_run=True, **plan.as_dict())
            return
        done = self._apply_entry(Allowed(client), plan, settings, self.config.app.id, branch)
        if done or plan.present:
            self._say("entry-applied", **plan.as_dict(), done=list(done))

    def failed(self, key: Key, exc: Exception) -> None:
        self._say("error", key=list(key), error=f"{type(exc).__name__}: {exc}")

    def sweep_queue(self) -> None:
        """Mark the entries of every repository's merge queue (one request each): new entries are not announced."""
        for repo in self.config.repos:
            try:
                client = self._clients.client_for(repo)
                for entry in queue_entries(client, repo, self.default_branch(repo)):
                    self.dirty.mark(("entry", repo, entry.sha))
            except GitHubError as exc:
                self._say("error", key=["queue-sweep", repo], error=str(exc))

    def sweep(self) -> None:
        """Mark every open pull request of every repository, so that a missed delivery is caught up."""
        for repo in self.config.repos:
            try:
                for pull in self.open_pulls(repo):
                    self.dirty.mark(("pr", repo, int(pull["number"])))
                client = self._clients.client_for(repo)
                for entry in queue_entries(client, repo, self.default_branch(repo)):
                    self.dirty.mark(("entry", repo, entry.sha))
            except GitHubError as exc:
                self._say("error", key=["sweep", repo], error=str(exc))
        self._say("swept", pending=self.dirty.pending())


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
                self._answer(200, {"pending": service.dirty.pending()})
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


def serve(config_path: Path, token: str = "") -> int:
    """Run until SIGTERM. ``token`` (a person's token) replaces the app's tokens for a local trial: allowed only with
    ``dry_run``, since such a run must not write anything as that person."""
    config = load_config(config_path)
    if token and not config.dry_run:
        raise ConfigError("a person's token is only for a dry run: the service acts as the app")
    clients: Clients = FixedToken(token) if token else AppTokens(config.app.id, config.app.key_file)
    service = Service(config, read_secret(config.webhook_secret_file), clients)
    start_workers(service.dirty, config.workers, service.handle, service.failed)
    stop = threading.Event()

    def sweeping() -> None:
        while not stop.wait(config.sweep_seconds):
            service.sweep()

    threading.Thread(target=sweeping, name="sweep", daemon=True).start()

    def sweeping_queue() -> None:
        while not stop.wait(config.queue_sweep_seconds):
            service.sweep_queue()

    threading.Thread(target=sweeping_queue, name="queue-sweep", daemon=True).start()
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
    service.sweep()  # a start is a restart: look at everything once
    httpd.serve_forever()
    log("stopped")
    return 0
