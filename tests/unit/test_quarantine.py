"""The watch on the list of quarantined flaky tests: its schema, what it keeps, its numbers and the service."""

from __future__ import annotations

import base64
import datetime
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from osac_ci.github.api import GitHubError, Response
from osac_ci.service import quarantine as q
from osac_ci.service import server
from osac_ci.service.config import ConfigError, parse_config

TODAY = datetime.date(2026, 12, 20)
GOOD = """
version: 1
tests:
  - suite: e2e
    test: "tests/e2e/vmaas/sanity/test_x.py::TestY::test_z"
    ticket: OSAC-8180
    owner: wg-vmaas
    since: 2026-12-17
    reason: races the teardown
  - suite: it-fulfillment-service
    test: "Billing delivery rejects Create"
    ticket: OSAC-8705
    owner: Metering
    since: "2026-11-01"
"""


def entry(**over: str) -> str:
    base = {"suite": "e2e", "test": "t", "ticket": "OSAC-1", "owner": "wg", "since": "2026-12-01"}
    return "version: 1\ntests:\n  - " + "\n    ".join(f"{k}: {v}" for k, v in {**base, **over}.items()) + "\n"


# --- the schema -------------------------------------------------------------------------------------------------------


def test_a_list_is_read_as_the_osac_gate_reads_it() -> None:
    first, second = q.parse(GOOD)
    assert (first.suite, first.ticket, first.owner, first.since) == (
        "e2e",
        "OSAC-8180",
        "wg-vmaas",
        datetime.date(2026, 12, 17),
    )
    assert first.reason == "races the teardown" and second.since == datetime.date(2026, 11, 1), "a date, quoted or not"
    assert first.age_days(TODAY) == 3 and second.age_days(TODAY) == 49
    assert first.age_days(datetime.date(2026, 12, 1)) == 0, "an entry dated in the future is not negative"


@pytest.mark.parametrize("text", ["version: 1\n", "version: 1\ntests:\n", "version: 1\ntests: []\n"])
def test_a_list_with_no_tests_is_valid_and_empty(text: str) -> None:
    assert q.parse(text) == ()


@pytest.mark.parametrize(
    ("text", "why"),
    [
        ("tests: []\n", "version: 1"),
        ("version: 2\ntests: []\n", "version: 1"),
        ("- a\n- b\n", "version: 1"),
        ("version: 1\ntests: nope\n", "must be a list"),
        ("version: 1\ntests: [1]\n", "must be a mapping"),
        (entry(ticket="'OSAC-12x'"), "ticket must look like"),
        (entry(ticket="JIRA-1"), "ticket must look like"),
        (entry(since="'yesterday'"), "YYYY-MM-DD"),
        (entry(since="2026-12-17T10:00:00Z"), "YYYY-MM-DD"),
        (entry(owner="''"), "missing: owner"),
        (
            "version: 1\ntests:\n  - suite: e2e\n    test: t\n    ticket: OSAC-1\n    since: 2026-12-01\n",
            "missing: owner",
        ),
        (entry() + "    extra: 1\n", "unknown keys: extra"),
        (entry() + "  - suite: e2e\n    test: t\n    ticket: OSAC-2\n    owner: x\n    since: 2026-12-02\n", "repeats"),
        ("version: 1\nversion: 1\ntests: []\n", "not valid YAML"),
        ("version: [1\n", "not valid YAML"),
        ("version: 1\ntests: []\n# " + "x" * 300_000, "bigger than"),
    ],
)
def test_a_list_the_gate_would_refuse_is_refused(text: str, why: str) -> None:
    with pytest.raises(q.QuarantineError, match=why):
        q.parse(text)


def test_the_same_test_name_in_another_suite_is_not_a_repeat() -> None:
    both = entry() + "  - suite: it-caas\n    test: t\n    ticket: OSAC-2\n    owner: x\n    since: 2026-12-02\n"
    assert [e.suite for e in q.parse(both)] == ["e2e", "it-caas"]


# --- reading the file -------------------------------------------------------------------------------------------------


class Files:
    def __init__(self) -> None:
        self.text: str | bytes = GOOD
        self.sha = "a" * 40
        self.status = 200
        self.calls: list[str] = []
        self.shape: dict[str, Any] | None = None

    def request(self, method: str, path: str, *, params: Mapping[str, str] | None = None, body: Any = None) -> Response:
        self.calls.append(f"{method} {path} {dict(params or {})}")
        if self.status != 200:
            return Response(self.status, {}, {})
        raw = self.text.encode() if isinstance(self.text, str) else self.text
        data = self.shape or {"encoding": "base64", "content": base64.b64encode(raw).decode(), "sha": self.sha}
        return Response(200, data, {})


def watch(old_days: int = 30) -> q.Quarantine:
    return q.Quarantine("o/infra", "quarantine/quarantine.yml", "main", old_days)


def test_the_file_is_read_from_the_named_branch_of_the_named_repository() -> None:
    files = Files()
    text, sha = q.read(files, "o/infra", "quarantine/quarantine.yml", "main")  # type: ignore[arg-type]
    assert text == GOOD and sha == "a" * 40
    assert files.calls == ["GET /repos/o/infra/contents/quarantine/quarantine.yml {'ref': 'main'}"]


@pytest.mark.parametrize("shape", [{"type": "dir"}, {"encoding": "none", "content": ""}])
def test_something_that_is_not_a_file_is_an_error(shape: dict[str, Any]) -> None:
    files = Files()
    files.shape = shape
    with pytest.raises(GitHubError):
        q.read(files, "o/infra", "quarantine/quarantine.yml", "main")  # type: ignore[arg-type]


def test_a_file_that_is_not_text_is_an_error() -> None:
    files = Files()
    files.text = b"\xff\xfe\x00"
    with pytest.raises(GitHubError, match="decoded"):
        q.read(files, "o/infra", "quarantine/quarantine.yml", "main")  # type: ignore[arg-type]


# --- what is kept -----------------------------------------------------------------------------------------------------


def test_the_first_reading_says_nothing_changed_and_a_later_one_says_what_was_added_and_removed() -> None:
    files, watching = Files(), watch()
    problem, added, removed = watching.refresh(files, 1000.0)  # type: ignore[arg-type]
    assert (problem, added, removed) == ("", (), ()) and len(watching.entries()) == 2
    files.text, files.sha = entry(ticket="OSAC-9", test="new"), "b" * 40
    problem, added, removed = watching.refresh(files, 2000.0)  # type: ignore[arg-type]
    assert problem == "" and [e.ticket for e in added] == ["OSAC-9"]
    assert sorted(e.ticket for e in removed) == ["OSAC-8180", "OSAC-8705"]


def test_a_list_that_does_not_validate_or_cannot_be_read_keeps_the_last_good_one_and_is_a_problem() -> None:
    files, watching = Files(), watch()
    watching.refresh(files, 1000.0)  # type: ignore[arg-type]
    files.text = "version: 3\n"
    problem, added, removed = watching.refresh(files, 2000.0)  # type: ignore[arg-type]
    assert problem.startswith("invalid:") and (added, removed) == ((), ())
    assert len(watching.entries()) == 2, "what should have been quarantined is still what is shown"
    files.status = 502
    assert watching.refresh(files, 3000.0)[0].startswith("unreadable:")  # type: ignore[arg-type]
    files.status, files.text = 200, GOOD
    assert watching.refresh(files, 4000.0)[0] == "" and watching.problem == ""  # type: ignore[arg-type]


def test_the_time_of_a_change_moves_only_when_the_file_does() -> None:
    files, watching = Files(), watch()
    watching.refresh(files, 1000.0)  # type: ignore[arg-type]
    watching.refresh(files, 2000.0)  # type: ignore[arg-type]
    assert "changed_timestamp_seconds 1000" in "\n".join(watching.lines(TODAY, 2500.0))
    files.sha = "c" * 40
    watching.refresh(files, 3000.0)  # type: ignore[arg-type]
    assert "changed_timestamp_seconds 3000" in "\n".join(watching.lines(TODAY, 3500.0))


# --- the numbers ------------------------------------------------------------------------------------------------------


def test_the_numbers_say_whether_the_list_is_fine_what_is_on_it_and_how_old() -> None:
    files, watching = Files(), watch(old_days=30)
    before = "\n".join(watching.lines(TODAY, 0.0))
    assert "autopilot_quarantine_list_ok 0" in before, "not read yet is not fine"
    watching.refresh(files, 1000.0)  # type: ignore[arg-type]
    text = "\n".join(watching.lines(TODAY, 1000.0))
    assert "autopilot_quarantine_list_ok 1" in text
    assert 'autopilot_quarantine_tests{suite="e2e",owner="wg-vmaas",group="vmaas"} 1' in text
    assert 'autopilot_quarantine_tests{suite="it-fulfillment-service",owner="Metering",group="metering"} 1' in text
    ages = [line for line in text.splitlines() if line.startswith("autopilot_quarantine_entry_age_days{")]
    assert sorted(line.rsplit(" ", 1)[1] for line in ages) == ["3", "49"]
    assert all('ticket="OSAC-' in line and 'id="' in line for line in ages)
    assert "autopilot_quarantine_oldest_age_days 49" in text and "autopilot_quarantine_over_age 1" in text
    assert "autopilot_quarantine_age_limit_days 30" in text
    files.text = "nonsense: [\n"
    watching.refresh(files, 2000.0)  # type: ignore[arg-type]
    assert "autopilot_quarantine_list_ok 0" in "\n".join(watching.lines(TODAY, 2000.0))


def test_two_entries_of_one_suite_and_ticket_are_two_series_and_odd_text_cannot_break_a_label() -> None:
    twice = (
        entry(ticket="OSAC-5", test="one")
        + "  - suite: e2e\n    test: two\n    ticket: OSAC-5\n    owner: 'a\"b'\n    since: 2026-12-01\n"
    )
    files, watching = Files(), watch()
    files.text = twice
    watching.refresh(files, 1.0)  # type: ignore[arg-type]
    ages = [line for line in watching.lines(TODAY, 1.0) if line.startswith("autopilot_quarantine_entry_age_days{")]
    assert len({line.rsplit(" ", 1)[0] for line in ages}) == 2
    assert 'owner="a\\"b"' in "\n".join(ages)


def test_an_empty_list_is_fine_and_has_no_entries() -> None:
    files, watching = Files(), watch()
    files.text = "version: 1\n"
    watching.refresh(files, 1.0)  # type: ignore[arg-type]
    text = "\n".join(watching.lines(TODAY, 1.0))
    assert "autopilot_quarantine_list_ok 1" in text and "autopilot_quarantine_oldest_age_days 0" in text
    assert "autopilot_quarantine_tests{" not in text and "entry_age_days{" not in text


# --- the service ------------------------------------------------------------------------------------------------------

CONFIG = """
webhook_secret_file: /run/secret
app: {id: "123", key_file: /run/key.pem, login: "autopilot-poc[bot]"}
repos:
  o/infra: {}
  o/r: {}
quarantine: {repo: o/infra, old_days: 10}
"""


class Clients:
    def __init__(self, files: Files) -> None:
        self.files = files

    def client_for(self, repo: str) -> Any:
        assert repo == "o/infra", "the list is read with the token of the repository that holds it"
        return self.files


def service(files: Files, said: list[dict[str, Any]], config: str = CONFIG) -> server.Service:
    return server.Service(
        parse_config(config),
        b"s",
        Clients(files),  # type: ignore[arg-type]
        say=lambda kind, **fields: said.append({"kind": kind, **fields}),
        clock=lambda: datetime.datetime(2026, 12, 20, 12, tzinfo=datetime.UTC).timestamp(),
    )


def test_a_problem_with_the_list_is_said_once_and_so_is_its_end() -> None:
    files, said = Files(), []
    watching = service(files, said)
    watching.refresh_quarantine()
    assert [s["kind"] for s in said] == ["quarantine-ok"] and said[0]["tests"] == 2
    files.text = "version: 9\n"
    for _ in range(3):
        watching.refresh_quarantine()
    errors = [s for s in said if s["kind"] == "quarantine-error"]
    assert len(errors) == 1 and "version: 1" in errors[0]["error"]
    files.text = GOOD
    watching.refresh_quarantine()
    assert [s["kind"] for s in said][-1] == "quarantine-ok"


def test_a_change_of_the_list_is_said_with_the_tickets_and_owners_not_the_test_names() -> None:
    files, said = Files(), []
    watching = service(files, said)
    watching.refresh_quarantine()
    files.text, files.sha = entry(ticket="OSAC-9", test="secret test name"), "b" * 40
    watching.refresh_quarantine()
    changed = next(s for s in said if s["kind"] == "quarantine-changed")
    assert changed["added"] == [{"suite": "e2e", "ticket": "OSAC-9", "owner": "wg", "since": "2026-12-01"}]
    assert sorted(r["ticket"] for r in changed["removed"]) == ["OSAC-8180", "OSAC-8705"]
    assert "secret test name" not in str(changed)


def test_the_metrics_carry_the_numbers_of_the_list_with_the_age_of_today() -> None:
    files, said = Files(), []
    watching = service(files, said)
    watching.refresh_quarantine()
    text = watching.metrics()
    assert "autopilot_quarantine_list_ok 1" in text and "autopilot_quarantine_over_age 1" in text
    assert "autopilot_quarantine_age_limit_days 10" in text


def test_without_the_section_nothing_is_read_and_there_are_no_numbers() -> None:
    files, said = Files(), []
    plain = service(files, said, CONFIG.replace("quarantine: {repo: o/infra, old_days: 10}\n", ""))
    plain.refresh_quarantine()
    assert files.calls == [] and "autopilot_quarantine" not in plain.metrics()


def test_the_section_names_a_repository_the_service_serves_and_a_relative_path() -> None:
    with pytest.raises(ConfigError, match="x/y"):
        parse_config(CONFIG.replace("o/infra, old_days", "x/y, old_days"))
    with pytest.raises(ConfigError, match="relative"):
        parse_config(CONFIG.replace("old_days: 10", "path: /etc/passwd"))
    with pytest.raises(ConfigError):
        parse_config(CONFIG.replace("old_days: 10", "refresh_seconds: 5"))
    assert parse_config(CONFIG.replace("{repo: o/infra, old_days: 10}", "{repo: o/infra}")).quarantine is not None


def test_the_defaults_name_the_list_of_osac_test_infra(tmp_path: Path) -> None:
    config = parse_config(CONFIG.replace("o/infra", "osac-project/osac-test-infra"))
    assert config.quarantine is not None
    assert (config.quarantine.path, config.quarantine.ref) == ("quarantine/quarantine.yml", "main")


def test_an_entry_is_over_its_age_the_day_after_the_limit_not_on_it() -> None:
    files, watching = Files(), watch(old_days=30)
    on_it = (TODAY - datetime.timedelta(days=30)).isoformat()
    after = (TODAY - datetime.timedelta(days=31)).isoformat()
    files.text = (
        entry(test="a", since=on_it)
        + f"  - suite: e2e\n    test: b\n    ticket: OSAC-2\n    owner: x\n    since: {after}\n"
    )
    watching.refresh(files, 1.0)  # type: ignore[arg-type]
    text = "\n".join(watching.lines(TODAY, 1.0))
    assert "autopilot_quarantine_over_age 1" in text
    assert 'autopilot_quarantine_group_over_age{group="other"} 1' in text, "the group counts it on the same day"
    assert 'autopilot_quarantine_group_tests{group="other"} 2' in text


# --- the working groups -----------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("owner", "group"),
    [
        ("wg-vmaas", "vmaas"),
        ("Metering", "metering"),
        ("WG-BMaaS", "bmaas"),
        ("  wg_core ", "core"),
        ("wg-connectivity", "networking"),
        ("networking", "networking"),
        ("wg-ui", "other"),
        ("team-fulfillment", "other"),
        ("wgvmaas", "other"),
        ("vmaas-ish", "other"),
    ],
)
def test_an_owner_is_counted_under_the_group_it_names_by_case_and_wg_prefix_else_other(owner: str, group: str) -> None:
    assert q.group_of(owner, q.DEFAULT_GROUPS) == group


def test_the_default_groups_are_the_nine_working_groups() -> None:
    assert list(q.DEFAULT_GROUPS) == [
        "bmaas", "vmaas", "core", "maas", "networking", "storage", "caas", "metering", "infra",
    ]  # fmt: skip
    q.check_groups(q.DEFAULT_GROUPS)


@pytest.mark.parametrize(
    ("groups", "why"),
    [
        ({"other": []}, "other"),
        ({"Has Space": []}, "lower case"),
        ({"a": ["x"], "b": ["wg-X"]}, "claimed by groups"),
        ({"a": [], "wg-a": []}, "lower case|claimed"),
        ({"a": ["b"], "b": []}, "claimed by groups"),
    ],
)
def test_groups_that_cannot_be_told_apart_are_refused(groups: dict[str, list[str]], why: str) -> None:
    with pytest.raises(ValueError, match=why):
        q.check_groups(groups)


def test_every_group_has_a_series_also_at_zero_and_an_unknown_owner_is_other() -> None:
    files, watching = Files(), watch(old_days=30)
    files.text = GOOD + "  - suite: e2e\n    test: u\n    ticket: OSAC-9\n    owner: wg-ui\n    since: 2026-12-17\n"
    watching.refresh(files, 1.0)  # type: ignore[arg-type]
    text = "\n".join(watching.lines(TODAY, 1.0))
    for name in (*q.DEFAULT_GROUPS, "other"):
        for metric in ("tests", "oldest_age_days", "over_age"):
            assert f'autopilot_quarantine_group_{metric}{{group="{name}"}} ' in text, (name, metric)
    assert 'autopilot_quarantine_group_tests{group="vmaas"} 1' in text
    assert 'autopilot_quarantine_group_tests{group="metering"} 1' in text
    assert 'autopilot_quarantine_group_tests{group="other"} 1' in text
    assert 'autopilot_quarantine_group_tests{group="bmaas"} 0' in text
    assert 'autopilot_quarantine_group_oldest_age_days{group="metering"} 49' in text
    assert 'autopilot_quarantine_group_oldest_age_days{group="storage"} 0' in text
    assert 'autopilot_quarantine_group_over_age{group="metering"} 1' in text
    assert 'autopilot_quarantine_group_over_age{group="vmaas"} 0' in text
    ages = [line for line in text.splitlines() if line.startswith("autopilot_quarantine_entry_age_days{")]
    assert any('owner="wg-ui",group="other"' in line for line in ages)


def test_before_the_list_is_read_the_groups_are_all_zero() -> None:
    text = "\n".join(watch().lines(TODAY, 0.0))
    assert text.count("autopilot_quarantine_group_tests{") == len(q.DEFAULT_GROUPS) + 1
    assert all(line.endswith(" 0") for line in text.splitlines() if line.startswith("autopilot_quarantine_group_"))


def test_the_configured_groups_replace_the_default_and_must_be_distinct() -> None:
    custom = parse_config(CONFIG.replace("old_days: 10", "old_days: 10, groups: {ui: [frontend], ops: []}"))
    assert custom.quarantine is not None and custom.quarantine.groups == {"ui": ["frontend"], "ops": []}
    files, said = Files(), []
    svc = service(files, said, CONFIG.replace("old_days: 10", "old_days: 10, groups: {metering: [Billing]}"))
    svc.refresh_quarantine()
    text = svc.metrics()
    assert 'autopilot_quarantine_group_tests{group="metering"} 1' in text
    assert 'autopilot_quarantine_group_tests{group="vmaas"}' not in text and 'group="other"} 1' in text
    with pytest.raises(ConfigError, match="claimed by groups"):
        parse_config(CONFIG.replace("old_days: 10", "old_days: 10, groups: {a: [x], b: [X]}"))
    assert parse_config(CONFIG).quarantine is not None and parse_config(CONFIG).quarantine.groups is None  # type: ignore[union-attr]


def test_a_name_or_a_ticket_with_a_newline_at_the_end_is_not_a_match() -> None:
    """`$` matches before a final newline: the name goes into a label of /metrics unescaped, and breaks it."""
    for name in ("core\n", "core\n\n", "a b"):
        with pytest.raises(ValueError, match="lower case label"):
            q.check_groups({name: []})
    with pytest.raises(q.QuarantineError, match="OSAC-1234"):
        q.parse(entry(ticket='"OSAC-1\\n"'))
    q.check_groups({"core": []})
