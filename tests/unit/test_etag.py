"""Conditional reads: asked again with the ETag it was given, GitHub answers 304 and that costs nothing of the hourly
budget. The service keeps the last answer of each read and hands it back, so what a caller sees is always exactly what
GitHub has."""

from __future__ import annotations

import io
import urllib.error
import urllib.request
from collections.abc import Mapping
from typing import Any

import pytest

from osac_ci.github.api import HttpClient, Response
from osac_ci.service.etag import ConditionalClient, EtagCache, Kept, OneLook

pytestmark = pytest.mark.unit


class Github:
    """A read with a body that changes when ``version`` does, answered 304 to the ETag of the current version."""

    def __init__(self) -> None:
        self.version = 1
        self.seen: list[tuple[str, str, dict[str, str] | None]] = []
        self.etag = True

    def request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, str] | None = None,
        body: Any = None,
        headers: Mapping[str, str] | None = None,
    ) -> Response:
        self.seen.append((method, path, dict(headers) if headers else None))
        tag = f'"v{self.version}"'
        if self.etag and (headers or {}).get("If-None-Match") == tag:
            return Response(304, None, {"etag": tag, "x-ratelimit-remaining": "4999"})
        return Response(
            200, {"version": self.version}, {"etag": tag, "x-ratelimit-remaining": "4998"} if self.etag else {}
        )


def test_a_read_is_asked_again_with_its_etag_and_a_304_gives_back_the_answer_that_was_kept() -> None:
    gh, cache = Github(), EtagCache()
    client = ConditionalClient(gh, cache)
    first = client.request("GET", "/x", params={"page": "1"})
    again = client.request("GET", "/x", params={"page": "1"})
    assert first.data == again.data == {"version": 1} and again.status == 200
    assert [h for _, _, h in gh.seen] == [None, {"If-None-Match": '"v1"'}]
    assert again.headers["x-ratelimit-remaining"] == "4999", "the budget GitHub reports now, not the one kept"
    assert (cache.full, cache.not_modified) == (1, 1)


def test_an_answer_that_changed_replaces_the_kept_one() -> None:
    gh = Github()
    client = ConditionalClient(gh, EtagCache())
    client.request("GET", "/x")
    gh.version = 2
    assert client.request("GET", "/x").data == {"version": 2}
    assert client.request("GET", "/x").data == {"version": 2}
    assert [h for _, _, h in gh.seen][1:] == [{"If-None-Match": '"v1"'}, {"If-None-Match": '"v2"'}]


def test_reads_with_other_parameters_or_paths_are_kept_apart() -> None:
    gh = Github()
    client = ConditionalClient(gh, EtagCache())
    client.request("GET", "/x", params={"page": "1"})
    client.request("GET", "/x", params={"page": "2"})
    client.request("GET", "/y")
    assert [h for _, _, h in gh.seen] == [None, None, None]


def test_an_answer_without_an_etag_is_never_kept_and_a_write_is_never_conditional() -> None:
    gh = Github()
    gh.etag = False
    client = ConditionalClient(gh, EtagCache())
    client.request("GET", "/x")
    client.request("GET", "/x")
    client.request("POST", "/x", body={"a": 1})
    assert [h for _, _, h in gh.seen] == [None, None, None]


def test_an_error_answer_is_not_kept() -> None:
    class Failing:
        def request(self, method: str, path: str, **_: Any) -> Response:
            return Response(404, {"message": "no"}, {"etag": '"e"'})

    cache = EtagCache()
    ConditionalClient(Failing(), cache).request("GET", "/x")
    assert cache.get("/x?") is None


def test_the_cache_is_bounded_and_forgets_the_oldest() -> None:
    gh, cache = Github(), EtagCache(limit=2)
    client = ConditionalClient(gh, cache)
    for path in ("/a", "/b", "/c"):
        client.request("GET", path)
    gh.seen.clear()
    client.request("GET", "/a")
    client.request("GET", "/c")
    assert [h for _, _, h in gh.seen] == [None, {"If-None-Match": '"v1"'}]


def test_the_same_read_twice_in_a_look_is_made_once_and_a_write_forgets_it() -> None:
    gh = Github()
    look = OneLook(gh)
    assert look.request("GET", "/x", params={"a": "1"}).data == look.request("GET", "/x", params={"a": "1"}).data
    look.request("GET", "/x", params={"a": "2"})
    assert len(gh.seen) == 2
    look.request("POST", "/x")
    look.request("GET", "/x", params={"a": "1"})
    assert len(gh.seen) == 4, "after a write the read is made again"


# the client sends the header ----------------------------------------------------------------------------------------


class _Raw(io.BytesIO):
    status = 200
    headers: dict[str, str] = {}

    def __enter__(self) -> _Raw:
        return self

    def __exit__(self, *exc: object) -> None:
        return None


def test_the_http_client_sends_extra_headers_and_returns_a_304_as_it_is() -> None:
    seen: list[urllib.request.Request] = []

    def opener(request: urllib.request.Request, timeout: float) -> _Raw:
        seen.append(request)
        raise urllib.error.HTTPError(request.full_url, 304, "Not Modified", {"ETag": '"e1"'}, io.BytesIO(b""))  # type: ignore[arg-type]

    client = HttpClient("tok", opener=opener)
    answer = client.request("GET", "/x", headers={"If-None-Match": '"e1"'})
    assert seen[0].get_header("If-none-match") == '"e1"' and seen[0].get_header("Authorization") == "Bearer tok"
    assert answer.status == 304 and answer.data is None and answer.headers["etag"] == '"e1"'


def test_the_extra_headers_cannot_be_left_out_by_accident() -> None:
    seen: list[urllib.request.Request] = []

    def opener(request: urllib.request.Request, timeout: float) -> _Raw:
        seen.append(request)
        return _Raw(b"{}")

    HttpClient("tok", opener=opener).request("GET", "/x")
    assert seen[0].get_header("If-none-match") is None


def test_the_cache_is_limited_by_the_bytes_it_holds_and_the_oldest_answers_go_first() -> None:
    answers = {name: Kept.of(name, {"text": name * 4000}, {}) for name in "abc"}
    two = len(answers["a"].packed) + len(answers["b"].packed)
    cache = EtagCache(limit=100, limit_bytes=two + 1)
    for name, kept in answers.items():
        cache.put(name, kept)
    assert cache.get("a") is None and cache.get("b") is not None and cache.get("c") is not None
    assert cache.size() == (2, len(answers["b"].packed) + len(answers["c"].packed))
    cache.put("c", answers["a"])  # the same read answered again: counted once
    assert cache.size() == (2, two)
    assert len(answers["a"].packed) < 400, "4,000 characters of repetitive JSON are kept compressed"


def test_what_a_caller_does_with_a_kept_answer_does_not_change_what_is_kept() -> None:
    gh = Github()
    client = ConditionalClient(gh, EtagCache())
    client.request("GET", "/x")
    client.request("GET", "/x").data["version"] = 99
    assert client.request("GET", "/x").data == {"version": 1}
