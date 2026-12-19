"""What the service costs, read from Cost Explorer: the signature, the credentials, the question, the answer, and what a
failure does (nothing to the health of the service)."""

from __future__ import annotations

import datetime as dt
import http.client
import io
import json
import urllib.error
from typing import Any

import pytest
from test_merges import Api, service

from osac_ci.service import cost
from osac_ci.service.config import ConfigError, parse_config

NOW = dt.datetime(2026, 12, 5, 14, 30, 7, tzinfo=dt.UTC)
FAKE_AWS_SECRET = "fake-aws-secret"


def test_the_signature_is_the_one_the_aws_sdk_makes_for_the_same_request() -> None:
    """The two signatures were made by botocore (SigV4Auth, its clock at NOW) for this request: the body, the time and
    the placeholder keys below. So a mistake in the signing cannot hide behind a test that agrees with itself. (The same
    harness gave, for the key of AWS's documentation, the signatures this test had before, to the last digit.)"""
    body = json.dumps(cost.request_body("autopilot-trial", dt.date(2026, 12, 5))).encode()
    plain = cost.sign(
        cost.Credentials("AKIDEXAMPLE", FAKE_AWS_SECRET),
        service="ce", region="us-east-1", host=cost.HOST, target=cost.TARGET, payload=body, now=NOW,
    )  # fmt: skip
    assert plain["authorization"].endswith("Signature=3f545c40a6c62c351da2de5659e3d1af78aeb78bfffc4400f4e366710efe4d48")
    assert "SignedHeaders=content-type;host;x-amz-date;x-amz-target," in plain["authorization"]
    assert plain["x-amz-date"] == "20261205T143007Z"
    fake_session_token = "fake-session-token"
    held = cost.sign(
        cost.Credentials("AKIDEXAMPLE", FAKE_AWS_SECRET, fake_session_token),
        service="ce", region="us-east-1", host=cost.HOST,
        target=cost.TARGET, payload=body, now=NOW,
    )  # fmt: skip
    assert held["authorization"].endswith("Signature=3383ad00639607d3639bbf0981d883ff0c131d545aafb3b6af1420d59444ed31")
    assert held["x-amz-security-token"] == fake_session_token and "x-amz-security-token" in held["authorization"]


def test_a_change_of_the_request_changes_the_signature() -> None:
    creds = cost.Credentials("AKIDEXAMPLE", FAKE_AWS_SECRET)
    args: dict[str, Any] = {"service": "ce", "region": "us-east-1", "host": cost.HOST, "target": cost.TARGET}
    first = cost.sign(creds, payload=b"{}", now=NOW, **args)["authorization"]
    assert cost.sign(creds, payload=b"{ }", now=NOW, **args)["authorization"] != first
    assert cost.sign(creds, payload=b"{}", now=NOW + dt.timedelta(seconds=1), **args)["authorization"] != first
    other = cost.Credentials("AKIDEXAMPLE", FAKE_AWS_SECRET + "x")
    assert cost.sign(other, payload=b"{}", now=NOW, **args)["authorization"] != first


class Raw:
    def __init__(self, data: object) -> None:
        self._data = json.dumps(data).encode() if not isinstance(data, bytes) else data

    def __enter__(self) -> Raw:
        return self

    def __exit__(self, *_a: object) -> None:
        return None

    def read(self) -> bytes:
        return self._data


def test_the_credentials_are_the_task_roles_from_the_container_endpoint() -> None:
    seen: list[str] = []

    def opener(request: Any, timeout: float = 0) -> Raw:
        seen.append(request.full_url)
        return Raw(
            {"AccessKeyId": "ASIAEXAMPLE", "SecretAccessKey": "s", "Token": "t", "Expiration": "2026-12-05T20:00:00Z"}
        )

    got = cost.credentials({"AWS_CONTAINER_CREDENTIALS_RELATIVE_URI": "/v2/credentials/abc"}, opener)
    assert (got.key, got.secret, got.token) == ("ASIAEXAMPLE", "s", "t")
    assert got.expires == dt.datetime(2026, 12, 5, 20, 0, tzinfo=dt.UTC).timestamp()
    assert seen == ["http://169.254.170.2/v2/credentials/abc"]


def test_the_credentials_fall_back_to_the_environment_and_otherwise_say_there_are_none() -> None:
    got = cost.credentials({"AWS_ACCESS_KEY_ID": "AKIA", "AWS_SECRET_ACCESS_KEY": "s", "AWS_SESSION_TOKEN": "t"})
    assert (got.key, got.token, got.expires) == ("AKIA", "t", 0.0)
    with pytest.raises(cost.CostError, match="no credentials"):
        cost.credentials({})

    def broken(*_a: Any, **_k: Any) -> Raw:
        raise OSError("connection refused")

    with pytest.raises(cost.CostError, match="task role"):
        cost.credentials({"AWS_CONTAINER_CREDENTIALS_RELATIVE_URI": "/x"}, broken)
    with pytest.raises(cost.CostError, match="task role"):
        cost.credentials({"AWS_CONTAINER_CREDENTIALS_RELATIVE_URI": "/x"}, lambda *_a, **_k: Raw({"nothing": 1}))


def test_the_question_is_the_month_so_far_by_service_for_the_two_tags_of_the_stack() -> None:
    body = cost.request_body("autopilot-trial", dt.date(2026, 12, 5))
    assert body["TimePeriod"] == {"Start": "2026-12-01", "End": "2026-12-06"}, "to tomorrow: the end is not included"
    assert body["Granularity"] == "DAILY" and body["Metrics"] == ["UnblendedCost", "AmortizedCost"]
    assert body["GroupBy"] == [{"Type": "DIMENSION", "Key": "SERVICE"}]
    assert body["Filter"] == {
        "Or": [
            {"Tags": {"Key": "Name", "Values": ["autopilot-trial"]}},
            {"Tags": {"Key": "aws:cloudformation:stack-name", "Values": ["autopilot-trial"]}},
        ]
    }
    first = cost.request_body("autopilot-trial", dt.date(2026, 12, 1))
    assert first["TimePeriod"]["Start"] == "2026-11-30", "on the first of a month yesterday is of the last one"


def day(start: str, **services: tuple[float, float]) -> dict[str, Any]:
    return {
        "TimePeriod": {"Start": start, "End": start},
        "Groups": [
            {"Keys": [name], "Metrics": {"UnblendedCost": {"Amount": str(u)}, "AmortizedCost": {"Amount": str(a)}}}
            for name, (u, a) in services.items()
        ],
    }


def test_the_answer_is_summed_for_the_month_and_for_yesterday_by_service_and_kind() -> None:
    page = {
        "ResultsByTime": [
            day("2026-12-03", Elb=(0.10, 0.10), Fargate=(0.0, 0.0)),
            day("2026-12-04", Elb=(0.55, 0.55), Fargate=(-1e-10, 0.25)),
        ]
    }
    got = cost.snapshot([page], dt.date(2026, 12, 5), 123.0)
    assert got.month[("Elb", "unblended")] == pytest.approx(0.65)
    assert got.month[("Fargate", "amortized")] == pytest.approx(0.25)
    assert got.month[("Fargate", "unblended")] == 0.0, "a Savings Plan leaves -1e-10: that is nothing"
    assert got.yesterday == {("Elb", "unblended"): 0.55, ("Elb", "amortized"): 0.55,
                             ("Fargate", "unblended"): 0.0, ("Fargate", "amortized"): 0.25}  # fmt: skip
    assert got.read_at == 123.0


def test_yesterday_of_the_first_of_a_month_is_not_in_the_month() -> None:
    page = {"ResultsByTime": [day("2026-11-30", Elb=(1.0, 1.0)), day("2026-12-01", Elb=(0.5, 0.5))]}
    got = cost.snapshot([page], dt.date(2026, 12, 1), 1.0)
    assert got.month == {("Elb", "unblended"): 0.5, ("Elb", "amortized"): 0.5}, "only December"
    assert got.yesterday == {("Elb", "unblended"): 1.0, ("Elb", "amortized"): 1.0}, "November 30"


def test_an_answer_with_nothing_in_it_is_an_empty_snapshot_not_an_error() -> None:
    got = cost.snapshot([{"ResultsByTime": []}, {}], dt.date(2026, 12, 5), 5.0)
    assert dict(got.month) == {} and dict(got.yesterday) == {} and got.read_at == 5.0


def reader(opener: Any) -> cost.CostSnapshot:
    return cost.read(
        "autopilot-trial",
        get_credentials=lambda: cost.Credentials("AKID", FAKE_AWS_SECRET),
        opener=opener,
        clock=lambda: NOW,
    )


def test_every_page_of_the_answer_is_read_and_the_requests_are_signed_posts() -> None:
    sent: list[Any] = []
    pages = [
        {"ResultsByTime": [day("2026-12-04", Elb=(0.5, 0.5))], "NextPageToken": "more"},
        {"ResultsByTime": [day("2026-12-04", Fargate=(0.0, 0.25))]},
    ]

    def opener(request: Any, timeout: float = 0) -> Raw:
        sent.append(request)
        return Raw(pages[len(sent) - 1])

    got = reader(opener)
    assert (
        len(sent) == 2
        and json.loads(sent[1].data)["NextPageToken"] == "more"
        and "NextPageToken" not in json.loads(sent[0].data)
    )
    assert sent[0].method == "POST" and sent[0].full_url == "https://ce.us-east-1.amazonaws.com/"
    headers = {k.lower(): v for k, v in sent[0].header_items()}
    assert headers["x-amz-target"] == cost.TARGET and headers["authorization"].startswith(
        "AWS4-HMAC-SHA256 Credential=AKID/"
    )
    assert set(got.month) == {
        ("Elb", "unblended"),
        ("Elb", "amortized"),
        ("Fargate", "unblended"),
        ("Fargate", "amortized"),
    }


def test_a_refusal_an_unreachable_service_and_a_strange_answer_are_cost_errors_that_leak_nothing() -> None:
    def denied(*_a: Any, **_k: Any) -> Raw:
        body = io.BytesIO(
            json.dumps({"__type": "com.amazonaws.ce#AccessDeniedException", "Message": "secret detail"}).encode()
        )
        raise urllib.error.HTTPError("https://ce", 400, "Bad Request", {}, body)  # type: ignore[arg-type]

    with pytest.raises(cost.CostError, match=r"HTTP 400 AccessDeniedException") as caught:
        reader(denied)
    assert "secret detail" not in str(caught.value) and FAKE_AWS_SECRET not in str(caught.value)

    def down(*_a: Any, **_k: Any) -> Raw:
        raise urllib.error.URLError("no route")

    with pytest.raises(cost.CostError, match="could not be read"):
        reader(down)

    class Cut(Raw):
        def read(self, *_a: Any) -> bytes:
            raise http.client.IncompleteRead(b"{", 100)

    with pytest.raises(cost.CostError, match="could not be read .IncompleteRead"):
        reader(lambda *_a, **_k: Cut({}))  # an answer cut off is neither an OSError nor a ValueError
    with pytest.raises(cost.CostError, match="no credentials from the task role .IncompleteRead"):
        cost.credentials({"AWS_CONTAINER_CREDENTIALS_RELATIVE_URI": "/v2/credentials/abc"}, lambda *_a, **_k: Cut({}))
    with pytest.raises(cost.CostError, match="not an object"):
        reader(lambda *_a, **_k: Raw([1, 2]))
    with pytest.raises(cost.CostError, match="could not be read"):
        reader(lambda *_a, **_k: Raw(b"not json"))
    endless = {"ResultsByTime": [], "NextPageToken": "again"}
    with pytest.raises(cost.CostError, match="more pages"):
        reader(lambda *_a, **_k: Raw(endless))


# the service ------------------------------------------------------------------------------------------------------


ELB, ECS = "Amazon Elastic Load Balancing", "Amazon Elastic Container Service"


def snap(read_at: float = 1796481000.0) -> cost.CostSnapshot:
    return cost.CostSnapshot(
        {
            (ELB, "unblended"): 0.43,
            (ELB, "amortized"): 0.43,
            (ECS, "unblended"): 0.0,
            (ECS, "amortized"): 0.25,
        },
        {(ECS, "amortized"): 0.2495},
        read_at,
    )


def test_the_cost_is_in_the_metrics_by_service_kind_and_window_and_says_when_it_was_read() -> None:
    made, said = service(None, Api([]), {})
    assert "autopilot_cost" not in made.metrics(), "without a cost setting nothing is said about cost"
    made._cost_fn = snap
    assert "autopilot_cost_updated_timestamp_seconds 0" in made.metrics(), "until it is read, a panel can say it waits"
    made.refresh_cost()
    text = made.metrics()
    assert (
        'autopilot_cost_usd{service="Amazon Elastic Container Service",kind="amortized",window="month"} 0.250000'
        in text
    )
    assert (
        'autopilot_cost_usd{service="Amazon Elastic Container Service",kind="unblended",window="month"} 0.000000'
        in text
    )
    assert (
        'autopilot_cost_usd{service="Amazon Elastic Load Balancing",kind="amortized",window="month"} 0.430000' in text
    )
    assert (
        'autopilot_cost_usd{service="Amazon Elastic Container Service",kind="amortized",window="yesterday"} 0.249500'
        in text
    )
    assert "autopilot_cost_updated_timestamp_seconds 1796481000" in text
    assert any(s["kind"] == "cost" for s in said)


def test_a_failed_read_keeps_the_last_good_numbers_says_so_and_does_not_touch_the_health() -> None:
    made, said = service(None, Api([]), {})
    calls = {"n": 0}

    def flaky() -> cost.CostSnapshot:
        calls["n"] += 1
        if calls["n"] == 2:
            raise cost.CostError("Cost Explorer answered HTTP 400 AccessDeniedException")
        return snap()

    made._cost_fn = flaky
    made.refresh_cost()
    made.refresh_cost()  # the second one fails
    errors = [s for s in said if s["kind"] == "cost-error"]
    assert len(errors) == 1 and "AccessDeniedException" in errors[0]["error"]
    assert 'window="month"} 0.430000' in made.metrics(), "the numbers of the first read are still there"
    assert made.health()[0] is True, "a billing question is no part of whether the service works"


def test_a_service_without_a_cost_setting_reads_nothing() -> None:
    made, said = service(None, Api([]), {})
    made.refresh_cost()
    assert not any(s["kind"] in ("cost", "cost-error") for s in said)


def test_the_cost_setting_has_a_default_tag_and_a_refresh_that_is_not_more_often_than_hourly() -> None:
    base = "webhook_secret_file: /s\napp: {id: '1', key_file: /k, login: b}\nrepos: {o/r: {}}\n"
    assert parse_config(base).cost is None
    got = parse_config(base + "cost: {}\n").cost
    assert got is not None and (got.tag_value, got.refresh_hours) == ("autopilot-trial", 12)
    assert parse_config(base + "cost: {tag_value: other, refresh_hours: 6}\n").cost.refresh_hours == 6  # type: ignore[union-attr]
    for bad in ("cost: {refresh_hours: 0.5}", "cost: {refresh: 3}"):
        with pytest.raises(ConfigError):
            parse_config(base + bad + "\n")
