"""Minimal GitHub REST/GraphQL transport.

Standard library only (no new dependency). The ``GitHubClient`` protocol is what the snapshot code needs; tests
use a fake that implements it, and ``HttpClient`` is the real one. HTTP statuses are returned, not raised, so a
caller can treat 404 as an answer (for example "not an org member"); only transport failures raise.
"""

from __future__ import annotations

import http.client
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol

API_ROOT = "https://api.github.com"
_REPO = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
DEFAULT_PER_PAGE = 100
MAX_PAGES = 50  # same cap as the legacy readiness script, to avoid looping on a bad pagination answer
READ_ATTEMPTS = 3  # a GET that fails in transit or with a server error is tried this many times in all
RETRY_STATUSES = frozenset({500, 502, 503, 504})  # GitHub failing: a 500 on a read is as transient as a gateway error
RETRY_DELAY = 1.0  # seconds before the second try; doubled before the third


class GitHubError(RuntimeError):
    """A request failed (transport error or an unexpected HTTP status). ``status`` is 0 for transport errors."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(f"GitHub API error (HTTP {status}): {message}")
        self.status = status


class TransportError(GitHubError):
    """The request or its answer did not get through (a dropped connection, a timeout, an answer cut short): status 0,
    and the same request may well work again. Other ``GitHubError``s say that GitHub answered, or that the caller asked
    for too much."""

    def __init__(self, message: str) -> None:
        super().__init__(0, message)


@dataclass(frozen=True)
class Response:
    status: int
    data: Any = None
    headers: Mapping[str, str] = field(default_factory=dict)  # lower-case names


class GitHubClient(Protocol):
    def request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, str] | None = None,
        body: Any = None,
    ) -> Response: ...


def rate_remaining(client: object) -> int | None:
    """Requests left in the client's rate-limit window as of its last response, or ``None`` when it does not know
    (a fake client, or no response seen yet)."""
    ask = getattr(client, "rate_limit_remaining", None)
    left = ask() if callable(ask) else None
    return left if isinstance(left, int) else None


def check_repo(repo: str) -> str:
    """Repo names end up in URL paths: accept only owner/name made of safe characters."""
    if not _REPO.match(repo):
        raise ValueError(f"invalid repo name: {repo!r}")
    return repo


def get(client: GitHubClient, path: str, params: Mapping[str, str] | None = None) -> Any:
    response = client.request("GET", path, params=params)
    if not 200 <= response.status < 300:
        raise GitHubError(response.status, f"GET {path}")
    return response.data


def paginate(
    client: GitHubClient,
    path: str,
    *,
    key: str | None = None,
    params: Mapping[str, str] | None = None,
    per_page: int = DEFAULT_PER_PAGE,
) -> Iterator[Any]:
    """Yield items page by page. ``key`` names the list inside an object response (for example ``check_runs``)."""
    for page in range(1, MAX_PAGES + 1):
        data = get(client, path, {**(params or {}), "per_page": str(per_page), "page": str(page)})
        items = data[key] if key else data
        yield from items
        if len(items) < per_page:
            return
    raise GitHubError(0, f"too many pages for {path} (more than {MAX_PAGES})")


class HttpClient:
    """Real transport. The token is read by the caller (from the environment) and never logged."""

    def __init__(
        self,
        token: str,
        *,
        anonymous: bool = False,
        root: str = API_ROOT,
        timeout: float = 30.0,
        opener: Callable[..., Any] = urllib.request.urlopen,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if not token and not anonymous:
            raise ValueError("a GitHub token is required")
        self._token = token
        self._root = root.rstrip("/")
        self._timeout = timeout
        self._opener = opener
        self._sleep = sleep
        self._remaining: dict[str, int] = {}

    def rate_limit_remaining(self, resource: str = "core") -> int | None:
        """Requests left in one rate-limit bucket as of the last response that reported it. GitHub keeps separate
        buckets (REST is ``core``, the merge-queue lookup is ``graphql``), so a GraphQL answer must never be mistaken
        for the REST quota the sweep spends."""
        return self._remaining.get(resource)

    def _note_rate_limit(self, headers: Mapping[str, str]) -> None:
        value = headers.get("x-ratelimit-remaining")
        if value is not None and value.isascii() and value.isdigit():  # "²".isdigit() is true and int("²") raises
            self._remaining[headers.get("x-ratelimit-resource", "core")] = int(value)

    def request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, str] | None = None,
        body: Any = None,
        headers: Mapping[str, str] | None = None,
    ) -> Response:
        """``headers`` are added to the request (a conditional ``If-None-Match``, for the service's cache)."""
        if not path.startswith("/") or path.startswith("//") or "://" in path:
            raise ValueError(f"path must be an absolute API path, got {path!r}")
        url = self._root + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        data = json.dumps(body).encode() if body is not None else None
        sent = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "osac-ci",
        }
        if self._token:  # an anonymous client (public data only) sends no credential at all
            sent["Authorization"] = f"Bearer {self._token}"
        if data is not None:
            sent["Content-Type"] = "application/json"
        sent.update(headers or {})
        request = urllib.request.Request(url, data=data, headers=sent, method=method)  # noqa: S310 - https root only
        # Only a read is tried again: a write that failed in transit may have been applied, and writing it twice is
        # worse than failing. A connection that drops once (RemoteDisconnected) must not end a run that follows a
        # suite for an hour.
        attempts = READ_ATTEMPTS if method == "GET" else 1
        for attempt in range(1, attempts + 1):
            try:
                response = self._send(request, f"{method} {path}")
            except GitHubError:
                if attempt == attempts:
                    raise
            else:
                if response.status not in RETRY_STATUSES or attempt == attempts:
                    return response
            self._sleep(RETRY_DELAY * 2 ** (attempt - 1))
        raise AssertionError("unreachable")  # pragma: no cover - the last attempt returns or raises

    def _send(self, request: urllib.request.Request, what: str) -> Response:
        try:
            try:
                with self._opener(request, timeout=self._timeout) as raw:
                    seen = _headers(getattr(raw, "headers", None))
                    self._note_rate_limit(seen)
                    return Response(raw.status, _parse(raw.read()), seen)
            except urllib.error.HTTPError as exc:
                seen = _headers(exc.headers)
                self._note_rate_limit(seen)
                return Response(exc.code, _parse(exc.read()), seen)
        # Reading the answer fails like sending the request does, and an answer cut short (IncompleteRead) is an
        # HTTPException, not an OSError, so it is named here. The outer try also covers reading an error answer.
        except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError) as exc:
            raise TransportError(f"{what}: {type(exc).__name__}") from exc


def _headers(raw: Any) -> dict[str, str]:
    """Response headers with lower-case names; an object without headers (a test double) gives none."""
    if raw is None or not hasattr(raw, "items"):
        return {}
    return {str(k).lower(): str(v) for k, v in raw.items()}


def _parse(raw: bytes) -> Any:
    if not raw:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return raw.decode("utf-8", errors="replace")[:200]
