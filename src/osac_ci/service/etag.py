"""Conditional reads: a request GitHub answers with "not modified" costs nothing of the hourly budget.

Most of the reads of a look at a pull request return what the look before it already read (the pull request, its
reviews, its files, the policy, who is in which team): measured on osac, 69 of 89 reads two looks a minute apart. GitHub
sends an ``ETag`` with each answer; asked again with ``If-None-Match``, it answers 304 with no body, and a 304 is not
counted against the rate limit. The cache keeps the last answer of each read and hands it back on a 304, so the answer
is always exactly what GitHub has: nothing is ever stale. It lives in memory and losing it only costs the first reads.

An answer is kept as compressed JSON and parsed again when GitHub says it did not change. Parsed, an answer takes about
150 KB on average (the jobs of a run take 740 KB), so 5,000 of them would not fit in the task; compressed they take a
small part of that, and the cache is limited by their size as well as by their number.
"""

from __future__ import annotations

import json
import threading
import zlib
from collections import OrderedDict
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from osac_ci.github.api import Response

KEPT = 5_000  # how many answers are kept
KEPT_BYTES = 64 * 1024 * 1024  # and how many bytes of compressed answers


@dataclass(frozen=True)
class Kept:
    etag: str
    packed: bytes  # the answer as compressed JSON
    headers: Mapping[str, str]

    @classmethod
    def of(cls, etag: str, data: Any, headers: Mapping[str, str]) -> Kept:
        text = json.dumps(data, separators=(",", ":"))
        return cls(etag, zlib.compress(text.encode(), 1), headers)

    @property
    def data(self) -> Any:
        """A new copy of the answer at each call: what a caller does with it cannot change what is kept."""
        return json.loads(zlib.decompress(self.packed))


class EtagCache:
    def __init__(self, limit: int = KEPT, limit_bytes: int = KEPT_BYTES) -> None:
        self._limit, self._limit_bytes = limit, limit_bytes
        self._bytes = 0
        self._kept: OrderedDict[str, Kept] = OrderedDict()
        self._lock = threading.Lock()
        self.not_modified = 0  # answers served by GitHub's 304, which cost nothing
        self.full = 0

    def get(self, key: str) -> Kept | None:
        with self._lock:
            kept = self._kept.get(key)
            if kept is not None:
                self._kept.move_to_end(key)
            return kept

    def put(self, key: str, kept: Kept) -> None:
        with self._lock:
            before = self._kept.pop(key, None)
            if before is not None:
                self._bytes -= len(before.packed)
            self._kept[key] = kept
            self._bytes += len(kept.packed)
            while self._kept and (len(self._kept) > self._limit or self._bytes > self._limit_bytes):
                _, oldest = self._kept.popitem(last=False)
                self._bytes -= len(oldest.packed)

    def size(self) -> tuple[int, int]:
        """How many answers are kept, and the bytes they take."""
        with self._lock:
            return len(self._kept), self._bytes

    def count(self, not_modified: bool) -> None:
        with self._lock:
            if not_modified:
                self.not_modified += 1
            else:
                self.full += 1


class ConditionalClient:
    """A client whose reads are conditional. Anything that is not a GET, and any answer without an ETag, goes through as
    it is."""

    def __init__(self, inner: Any, cache: EtagCache) -> None:
        self._inner, self._cache = inner, cache

    def request(self, method: str, path: str, *, params: Mapping[str, str] | None = None, body: Any = None) -> Response:
        if method != "GET":
            return self._inner.request(method, path, params=params, body=body)
        key = path + "?" + "&".join(f"{k}={v}" for k, v in sorted((params or {}).items()))
        kept = self._cache.get(key)
        sent = {"If-None-Match": kept.etag} if kept else None
        answer = self._inner.request(method, path, params=params, body=body, headers=sent)
        if answer.status == 304 and kept is not None:
            self._cache.count(True)
            return Response(
                200,
                kept.data,
                {**kept.headers, **{k: v for k, v in answer.headers.items() if k.startswith("x-ratelimit")}},
            )
        self._cache.count(False)
        etag = answer.headers.get("etag")
        if answer.status == 200 and etag:
            self._cache.put(key, Kept.of(etag, answer.data, answer.headers))
        return answer


class OneLook:
    """The reads of one look: the same read twice in a look is made once. A write forgets them, so that what is read
    after it is what GitHub has then."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self._seen: dict[str, Response] = {}

    def cached(self, path: str) -> Response | None:
        """What this look has already read at ``path`` (no parameters), or None: it never asks GitHub."""
        return self._seen.get(path + "?")

    def request(self, method: str, path: str, *, params: Mapping[str, str] | None = None, body: Any = None) -> Response:
        if method != "GET":
            self._seen.clear()
            return self._inner.request(method, path, params=params, body=body)
        key = path + "?" + "&".join(f"{k}={v}" for k, v in sorted((params or {}).items()))
        if key not in self._seen:
            self._seen[key] = self._inner.request(method, path, params=params, body=body)
        return self._seen[key]
