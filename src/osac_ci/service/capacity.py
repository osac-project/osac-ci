"""What the task has and uses, and how many tasks the service runs, so that the dashboard shows the room that is left.

Two sources, both of ECS:

- the task metadata endpoint inside the task, which needs no permission: the CPU and memory the task has, and what its
  containers use of them;
- ``DescribeServices`` with the task's role: how many tasks are wanted, running and starting, and how the last rollout
  stands. The cluster and service names come from the environment (the stack sets them).

A read that fails leaves its numbers out; it never touches the health of the service.
"""

from __future__ import annotations

import datetime as dt
import http.client
import json
import os
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from osac_ci.service import cost

METADATA = "ECS_CONTAINER_METADATA_URI_V4"
CLUSTER, SERVICE = "AUTOPILOT_ECS_CLUSTER", "AUTOPILOT_ECS_SERVICE"
TARGET = "AmazonEC2ContainerServiceV20141113.DescribeServices"
CONTAINER = "autopilot"  # the container of the service in the task definition
MEBIBYTE = 1024 * 1024


class CapacityError(Exception):
    """ECS could not be read, or answered something that is not what was asked."""


@dataclass(frozen=True)
class TaskUse:
    cpu_limit: float  # vCPUs the task has
    cpu_seconds: float  # CPU seconds its containers have used since they started
    memory_limit: int  # bytes the task has
    memory_used: int  # bytes its containers hold, without the file cache that can be dropped
    started: float  # when the service's container started (epoch seconds)
    revision: str  # of the task definition
    image: str  # the tag of the image


@dataclass(frozen=True)
class ServiceState:
    desired: int
    running: int
    pending: int
    deployments: int  # more than one while a rollout is in progress
    rollout: str  # of the newest deployment: COMPLETED, IN_PROGRESS or FAILED
    read_at: float


def _json(opener: Callable[..., Any], request: urllib.request.Request, timeout: float) -> Mapping[str, Any]:
    try:
        with opener(request, timeout=timeout) as raw:
            answer = json.loads(raw.read())
    except urllib.error.HTTPError as exc:
        raise CapacityError(f"ECS answered HTTP {exc.code}") from exc
    except (urllib.error.URLError, OSError, http.client.HTTPException, ValueError) as exc:
        # http.client.IncompleteRead (an answer cut off) is neither an OSError nor a ValueError
        raise CapacityError(f"ECS could not be read ({type(exc).__name__})") from exc
    if not isinstance(answer, Mapping):
        raise CapacityError("ECS answered something that is not an object")
    return answer


def _number(value: object) -> float:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0.0


def _map(value: object) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _epoch(stamp: object) -> float:
    """An ECS timestamp (it has nanoseconds, which Python does not read)."""
    text = str(stamp or "")
    try:
        return dt.datetime.fromisoformat(text[:19]).replace(tzinfo=dt.UTC).timestamp()
    except ValueError:
        return 0.0


def task(
    environ: Mapping[str, str] = os.environ, opener: Callable[..., Any] = urllib.request.urlopen
) -> TaskUse | None:
    """What this task has and uses, or ``None`` outside ECS. Raises ``CapacityError``."""
    base = environ.get(METADATA, "")
    if not base.startswith("http://"):  # the endpoint is a local address of the task
        return None
    about = _json(opener, urllib.request.Request(f"{base}/task"), 2)  # noqa: S310
    stats = _json(opener, urllib.request.Request(f"{base}/task/stats"), 2)  # noqa: S310
    cpu = 0.0
    memory = 0.0
    for container in stats.values():  # a container that has ended has no numbers (null)
        found = _map(container)
        cpu += _number(_map(_map(found.get("cpu_stats")).get("cpu_usage")).get("total_usage")) / 1e9
        held = _map(found.get("memory_stats"))
        parts = _map(held.get("stats"))
        droppable = _number(parts.get("inactive_file", parts.get("total_inactive_file")))
        memory += max(_number(held.get("usage")) - droppable, 0.0)
    limits = _map(about.get("Limits"))
    ours = next((_map(c) for c in about.get("Containers") or [] if _map(c).get("Name") == CONTAINER), {})
    image = str(ours.get("Image") or "")
    return TaskUse(
        cpu_limit=_number(limits.get("CPU")),
        cpu_seconds=cpu,
        memory_limit=int(_number(limits.get("Memory")) * MEBIBYTE),
        memory_used=int(memory),
        started=_epoch(ours.get("StartedAt")),
        revision=str(about.get("Revision") or ""),
        image=image.rsplit(":", 1)[-1] if ":" in image else "",
    )


def service(
    environ: Mapping[str, str] = os.environ,
    *,
    get_credentials: Callable[[], cost.Credentials] = cost.credentials,
    opener: Callable[..., Any] = urllib.request.urlopen,
    clock: Callable[[], dt.datetime] = lambda: dt.datetime.now(dt.UTC),
) -> ServiceState | None:
    """How many tasks the service has, or ``None`` when the environment does not name it. Raises ``CapacityError``."""
    cluster, name = environ.get(CLUSTER, ""), environ.get(SERVICE, "")
    if not cluster or not name:
        return None
    region = environ.get("AWS_REGION") or environ.get("AWS_DEFAULT_REGION") or "us-east-1"
    host = f"ecs.{region}.amazonaws.com"
    payload = json.dumps({"cluster": cluster, "services": [name]}).encode()
    try:
        creds = get_credentials()
    except cost.CostError as exc:
        raise CapacityError(str(exc)) from exc
    headers = cost.sign(creds, service="ecs", region=region, host=host, target=TARGET, payload=payload, now=clock())
    request = urllib.request.Request(f"https://{host}/", data=payload, method="POST", headers=headers)  # noqa: S310
    found = _json(opener, request, 10).get("services") or []
    if not found or not isinstance(found[0], Mapping):
        raise CapacityError(f"ECS knows no service {name} in {cluster}")
    state = found[0]
    deployments = [_map(d) for d in state.get("deployments") or []]
    newest = next((d for d in deployments if d.get("status") == "PRIMARY"), {})
    return ServiceState(
        desired=int(_number(state.get("desiredCount"))),
        running=int(_number(state.get("runningCount"))),
        pending=int(_number(state.get("pendingCount"))),
        deployments=len(deployments),
        rollout=str(newest.get("rolloutState") or ""),
        read_at=clock().timestamp(),
    )
