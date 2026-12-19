"""Tokens for the service: the app's installation token for a repository, or one fixed token for a local dry run.

The app signs a short JSON Web Token (RS256) with its private key, and trades it for an installation token of the
repository's installation, which lasts an hour. The signature is made by ``openssl`` (already on every host) so that the
package needs no cryptography dependency. The key never leaves its file: it is passed to openssl by path.
"""

from __future__ import annotations

import base64
import json
import subprocess
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Protocol

from osac_ci.github.api import GitHubClient, GitHubError, HttpClient, check_repo

JWT_LIFE = 540  # seconds; GitHub accepts at most 10 minutes
CLOCK_SKEW = 60  # the token is dated this much in the past, for a clock that runs ahead of GitHub's
RENEW_BEFORE = 300  # an installation token is renewed when it has less than this many seconds left


class Clients(Protocol):
    def client_for(self, repo: str) -> GitHubClient: ...


@dataclass(frozen=True)
class FixedToken:
    """One token for every repository (a person's token, for a local run that only reads)."""

    token: str

    def client_for(self, repo: str) -> GitHubClient:
        check_repo(repo)
        return HttpClient(self.token)


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def openssl_sign(key_path: Path, data: bytes) -> bytes:
    """RS256 signature of ``data`` with the PEM key at ``key_path``."""
    done = subprocess.run(  # noqa: S603 - a fixed program and arguments; the key is passed by path
        ["openssl", "dgst", "-sha256", "-sign", str(key_path)],  # noqa: S607 - openssl from the host's PATH
        input=data,
        capture_output=True,
        check=False,
    )
    if done.returncode != 0 or not done.stdout:
        raise GitHubError(0, f"openssl could not sign with the app key (exit {done.returncode})")
    return done.stdout


def app_jwt(app_id: str, key_path: Path, now: float, sign: Callable[[Path, bytes], bytes] = openssl_sign) -> str:
    header = _b64(json.dumps({"alg": "RS256", "typ": "JWT"}, separators=(",", ":")).encode())
    issued = int(now) - CLOCK_SKEW
    claims = {"iat": issued, "exp": issued + JWT_LIFE, "iss": app_id}
    payload = _b64(json.dumps(claims, separators=(",", ":")).encode())
    signing_input = f"{header}.{payload}".encode()
    return f"{header}.{payload}.{_b64(sign(key_path, signing_input))}"


class AppTokens:
    """Installation tokens of the app, one per repository, kept until shortly before they expire."""

    def __init__(
        self,
        app_id: str,
        key_path: Path,
        *,
        now: Callable[[], float] = time.time,
        sign: Callable[[Path, bytes], bytes] = openssl_sign,
        http: Callable[[str], GitHubClient] = HttpClient,
        permissions: Mapping[str, str] | None = None,
        one_repository: bool = False,
    ) -> None:
        if not app_id.isdigit():
            raise ValueError("the app id is a number")
        self._app_id, self._key, self._now, self._sign, self._http = app_id, key_path, now, sign, http
        if permissions is not None and not permissions:
            raise ValueError("permissions names at least one permission, or is None: an empty map asks for them all")
        self._permissions, self._one_repository = dict(permissions) if permissions else None, one_repository
        self._tokens: dict[str, tuple[str, float]] = {}
        self._lock = threading.Lock()

    def token_for(self, repo: str) -> str:
        repo = check_repo(repo)
        with self._lock:
            kept = self._tokens.get(repo)
            if kept and kept[1] - self._now() > RENEW_BEFORE:
                return kept[0]
            as_app = self._http(app_jwt(self._app_id, self._key, self._now(), self._sign))
            found = as_app.request("GET", f"/repos/{repo}/installation")
            if found.status != 200 or not isinstance(found.data, dict) or not isinstance(found.data.get("id"), int):
                raise GitHubError(found.status, f"the app is not installed on {repo}")
            # What the token may do and where: the permissions named, and only this repository, when the
            # configuration says so (else the installation's own: everything the app holds, everywhere it is installed).
            asked: dict[str, object] = {}
            if self._permissions:
                asked["permissions"] = self._permissions
            if self._one_repository:
                asked["repositories"] = [repo.split("/", 1)[1]]
            made = as_app.request("POST", f"/app/installations/{found.data['id']}/access_tokens", body=asked or None)
            data = made.data if isinstance(made.data, dict) else {}
            token, expires = data.get("token"), data.get("expires_at")
            if made.status != 201 or not isinstance(token, str) or not isinstance(expires, str):
                raise GitHubError(made.status, f"no installation token for {repo}")
            until = datetime.fromisoformat(expires.replace("Z", "+00:00")).timestamp()
            self._tokens[repo] = (token, until)
            return token

    def client_for(self, repo: str) -> GitHubClient:
        return self._http(self.token_for(repo))

    def as_app(self) -> GitHubClient:
        """A client that acts as the app itself (a signed token, good for a few minutes), not as an installation."""
        return self._http(app_jwt(self._app_id, self._key, self._now(), self._sign))
