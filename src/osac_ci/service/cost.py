"""What the service costs, read from AWS Cost Explorer with the task's own role, so that the dashboard shows the bill
and not a guess.

The resources of the stack carry tags (``Name`` and the stack name), so the cost of everything with them is one
filter away: the month so far and yesterday, by AWS service. Two figures are read, and neither is the invoice: a tag
filter sees only the lines that carry tags, and a Savings Plan's credit and the account's discounts carry none.
``unblended`` is the usage at the rates it is billed before that credit (the Fargate task shows its full price although
the plan covers it); ``amortized`` spreads the plan over the usage it covers, and is the closest to what the service
costs, a little above it since the account's discounts are not in it.

Cost Explorer is about a day behind, and a call costs $0.01: it is read every few hours, and a failure (no permission
yet, the service down) keeps the last good numbers and says so; it never touches the health of the service.

The request is signed with Signature Version 4 here, with the standard library, so that the image needs no AWS SDK. The
credentials are the task role's, from the container credentials endpoint ECS provides, or from the environment for a
trial. Nothing of them is logged.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import hashlib
import hmac
import http.client
import json
import os
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

REGION = "us-east-1"  # Cost Explorer has one endpoint
HOST = "ce.us-east-1.amazonaws.com"
TARGET = "AWSInsightsIndexService.GetCostAndUsage"
CREDENTIALS_HOST = "169.254.170.2"  # the container credentials endpoint of ECS
KINDS = {"UnblendedCost": "unblended", "AmortizedCost": "amortized"}
TAGS = ("Name", "aws:cloudformation:stack-name")  # a task carries the first, the rest of the stack the second


class CostError(Exception):
    """The cost could not be read: no credentials, a refusal, an answer that is not one."""


@dataclass(frozen=True)
class Credentials:
    key: str
    secret: str
    token: str = ""
    expires: float = 0.0  # epoch seconds; 0: does not expire (a key of the environment)


@dataclass(frozen=True)
class CostSnapshot:
    """The cost of the tagged resources: (AWS service, kind) -> dollars, for the month so far and for yesterday."""

    month: Mapping[tuple[str, str], float] = field(default_factory=dict)
    yesterday: Mapping[tuple[str, str], float] = field(default_factory=dict)
    read_at: float = 0.0


# --- Signature Version 4 ---------------------------------------------------------------------------------------------


def _hmac(key: bytes, text: str) -> bytes:
    return hmac.new(key, text.encode(), hashlib.sha256).digest()


def sign(
    creds: Credentials, *, service: str, region: str, host: str, target: str, payload: bytes, now: dt.datetime
) -> dict[str, str]:
    """The headers of a signed JSON POST to ``/``: the request itself is built by the caller."""
    stamp, day = now.strftime("%Y%m%dT%H%M%SZ"), now.strftime("%Y%m%d")
    headers = {"content-type": "application/x-amz-json-1.1", "host": host, "x-amz-date": stamp, "x-amz-target": target}
    if creds.token:
        headers["x-amz-security-token"] = creds.token
    names = sorted(headers)
    canonical = "\n".join(
        [
            "POST", "/", "",
            "".join(f"{name}:{headers[name].strip()}\n" for name in names),
            ";".join(names),
            hashlib.sha256(payload).hexdigest(),
        ]
    )  # fmt: skip
    scope = f"{day}/{region}/{service}/aws4_request"
    to_sign = "\n".join(["AWS4-HMAC-SHA256", stamp, scope, hashlib.sha256(canonical.encode()).hexdigest()])
    key = _hmac(_hmac(_hmac(_hmac(f"AWS4{creds.secret}".encode(), day), region), service), "aws4_request")
    signature = hmac.new(key, to_sign.encode(), hashlib.sha256).hexdigest()
    headers["authorization"] = (
        f"AWS4-HMAC-SHA256 Credential={creds.key}/{scope}, SignedHeaders={';'.join(names)}, Signature={signature}"
    )
    return headers


# --- credentials -----------------------------------------------------------------------------------------------------


def credentials(
    environ: Mapping[str, str] = os.environ,
    opener: Callable[..., Any] = urllib.request.urlopen,
    now: Callable[[], float] = lambda: dt.datetime.now(dt.UTC).timestamp(),
) -> Credentials:
    """The task role's credentials from ECS, or a key of the environment."""
    path = environ.get("AWS_CONTAINER_CREDENTIALS_RELATIVE_URI")
    if path:
        try:
            with opener(urllib.request.Request(f"http://{CREDENTIALS_HOST}{path}"), timeout=5) as raw:
                found = json.loads(raw.read())
            when = dt.datetime.fromisoformat(str(found["Expiration"]).replace("Z", "+00:00")).timestamp()
            return Credentials(
                str(found["AccessKeyId"]), str(found["SecretAccessKey"]), str(found.get("Token") or ""), when
            )
        except (OSError, http.client.HTTPException, ValueError, KeyError) as exc:  # a cut-off answer is one of them
            raise CostError(f"no credentials from the task role ({type(exc).__name__})") from exc
    if environ.get("AWS_ACCESS_KEY_ID") and environ.get("AWS_SECRET_ACCESS_KEY"):
        return Credentials(
            environ["AWS_ACCESS_KEY_ID"], environ["AWS_SECRET_ACCESS_KEY"], environ.get("AWS_SESSION_TOKEN", "")
        )
    raise CostError("no credentials: the service has no task role and no key in its environment")


# --- the question and the answer -------------------------------------------------------------------------------------


def request_body(tag_value: str, today: dt.date) -> dict[str, Any]:
    """The month so far, day by day (at most 31 days: one answer), by AWS service, for the tagged resources."""
    yesterday = today - dt.timedelta(days=1)
    start = min(today.replace(day=1), yesterday)  # on the first of a month yesterday is still of the last one
    return {
        "TimePeriod": {"Start": start.isoformat(), "End": (today + dt.timedelta(days=1)).isoformat()},
        "Granularity": "DAILY",
        "Metrics": list(KINDS),
        "Filter": {"Or": [{"Tags": {"Key": key, "Values": [tag_value]}} for key in TAGS]},
        "GroupBy": [{"Type": "DIMENSION", "Key": "SERVICE"}],
    }


def _dollars(value: object) -> float:
    try:
        amount = float(str(value))
    except ValueError:
        return 0.0
    return 0.0 if abs(amount) < 1e-6 else amount  # a Savings Plan leaves -1e-10 where it covers everything


def snapshot(pages: list[Mapping[str, Any]], today: dt.date, read_at: float) -> CostSnapshot:
    """The answers of Cost Explorer as the cost of this month so far and of yesterday."""
    month: dict[tuple[str, str], float] = {}
    yesterday: dict[tuple[str, str], float] = {}
    first, last = today.replace(day=1).isoformat(), (today - dt.timedelta(days=1)).isoformat()
    for page in pages:
        for day in page.get("ResultsByTime") or []:
            start = str((day.get("TimePeriod") or {}).get("Start") or "")
            for group in day.get("Groups") or []:
                keys = group.get("Keys") or [""]
                for metric, kind in KINDS.items():
                    amount = _dollars(((group.get("Metrics") or {}).get(metric) or {}).get("Amount"))
                    key = (str(keys[0]), kind)
                    if start >= first:
                        month[key] = month.get(key, 0.0) + amount
                    if start == last:
                        yesterday[key] = yesterday.get(key, 0.0) + amount
    return CostSnapshot(month, yesterday, read_at)


def read(
    tag_value: str,
    *,
    get_credentials: Callable[[], Credentials] = credentials,
    opener: Callable[..., Any] = urllib.request.urlopen,
    clock: Callable[[], dt.datetime] = lambda: dt.datetime.now(dt.UTC),
) -> CostSnapshot:
    """Ask Cost Explorer (all the pages of the answer) and return the cost. Raises ``CostError``."""
    creds = get_credentials()
    today = clock().date()
    body = request_body(tag_value, today)
    pages: list[Mapping[str, Any]] = []
    for _ in range(20):  # a month by service is one page; the loop is a stop for an answer that never ends
        payload = json.dumps(body).encode()
        headers = sign(creds, service="ce", region=REGION, host=HOST, target=TARGET, payload=payload, now=clock())
        request = urllib.request.Request(f"https://{HOST}/", data=payload, method="POST", headers=headers)  # noqa: S310
        try:
            with opener(request, timeout=20) as raw:
                page = json.loads(raw.read())
        except urllib.error.HTTPError as exc:
            detail = ""
            with contextlib.suppress(ValueError, OSError):
                detail = str(json.loads(exc.read()).get("__type", "")).rsplit("#", 1)[-1]
            raise CostError(f"Cost Explorer answered HTTP {exc.code} {detail}".strip()) from exc
        except (urllib.error.URLError, OSError, http.client.HTTPException, ValueError) as exc:
            raise CostError(f"Cost Explorer could not be read ({type(exc).__name__})") from exc
        if not isinstance(page, dict):
            raise CostError("Cost Explorer answered something that is not an object")
        pages.append(page)
        if not page.get("NextPageToken"):
            return snapshot(pages, today, clock().timestamp())
        body = {**body, "NextPageToken": page["NextPageToken"]}
    raise CostError("Cost Explorer sent more pages than a month can have")
