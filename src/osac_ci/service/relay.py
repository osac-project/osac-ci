"""Deliveries through a smee.io channel, for a host GitHub cannot reach (no public name, no open port).

GitHub posts each delivery to the channel; this reads the channel as a stream of server-sent events over an outgoing
connection and hands each delivery to the service as if GitHub had posted it. The channel gives the body as parsed JSON,
not the bytes GitHub signed, so the body is written again in GitHub's compact form and the signature is checked on that:
a delivery that does not match in any form is refused, exactly as a forged one would be. Anyone who knows the channel
can read the deliveries (the events of a public repository) and post to it, but cannot sign.
"""

from __future__ import annotations

import json
import time
import urllib.request
from collections.abc import Callable, Iterable, Iterator, Mapping
from typing import Any

from osac_ci.service.webhook import signature_ok

RECONNECT_FIRST = 2.0  # seconds before connecting again after the stream ended or failed
RECONNECT_MAX = 60.0


def events(lines: Iterable[str]) -> Iterator[Mapping[str, Any]]:
    """The JSON objects of the ``data:`` lines of a server-sent event stream (one event may span several lines)."""
    data: list[str] = []
    for line in lines:
        line = line.rstrip("\r\n")
        if line.startswith("data:"):
            data.append(line[5:].lstrip())
        elif not line and data:
            text = "\n".join(data)
            data = []
            try:
                found = json.loads(text)
            except ValueError:
                continue
            if isinstance(found, Mapping):
                yield found


def signed_body(event: Mapping[str, Any], secret: bytes) -> bytes | None:
    """The body as GitHub signed it, if one of its compact forms matches the signature; None otherwise."""
    body, signature = event.get("body"), event.get("x-hub-signature-256")
    if not isinstance(body, Mapping) or not isinstance(signature, str):
        return None
    for ascii_only in (False, True):
        raw = json.dumps(body, separators=(",", ":"), ensure_ascii=ascii_only).encode()
        if signature_ok(secret, raw, signature):
            return raw
    return None


def forward(
    stream: Iterable[str],
    secret: bytes,
    receive: Callable[[str, str, bytes, str | None], int],
    say: Callable[..., None],
) -> None:
    for event in events(stream):
        name = event.get("x-github-event")
        if not isinstance(name, str):
            continue  # the channel's own messages (ready, ping of the stream)
        delivery = str(event.get("x-github-delivery") or "")
        raw = signed_body(event, secret)
        if raw is None:
            say("refused", reason="relayed body does not match the signature", event=name, delivery=delivery)
            continue
        receive(name, delivery, raw, str(event.get("x-hub-signature-256")))


def open_stream(url: str, timeout: float = 90.0) -> Iterator[str]:
    request = urllib.request.Request(url, headers={"Accept": "text/event-stream", "User-Agent": "osac-ci-autopilot"})
    with urllib.request.urlopen(request, timeout=timeout) as answer:  # noqa: S310 - an https URL from the config
        for raw in answer:
            yield raw.decode("utf-8", errors="replace")


def run(
    url: str,
    secret: bytes,
    receive: Callable[[str, str, bytes, str | None], int],
    say: Callable[..., None],
    *,
    stopped: Callable[[], bool],
    connect: Callable[[str], Iterable[str]] = open_stream,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Read the channel until ``stopped``, connecting again (with a growing pause) when the stream ends or fails.
    Deliveries missed while disconnected are caught up by the sweep."""
    pause = RECONNECT_FIRST
    while not stopped():
        try:
            say("relay", state="connecting")
            forward(connect(url), secret, receive, say)
            pause = RECONNECT_FIRST
        except OSError as exc:
            say("relay", state="failed", error=f"{type(exc).__name__}: {exc}")
        if stopped():
            return
        sleep(pause)
        pause = min(pause * 2, RECONNECT_MAX)
