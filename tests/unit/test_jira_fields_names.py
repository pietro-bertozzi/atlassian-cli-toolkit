"""Configured field names (``[profiles.<name>.jira.fields]``) and ``fields --suggest``."""

import json
import tomllib

import httpx
import pytest
from helpers import LOGIN, TOKEN, MemoryKeyring, runner

from atlassian_toolkit.cli import app
from atlassian_toolkit.core.config import default_config_path, load_config
from atlassian_toolkit.core.errors import ConfigError

ISSUE = {"key": "DEMO-1", "fields": {"summary": "One", "customfield_10016": 3}}
SPRINT_TYPE = "com.pyxis.greenhopper.jira:gh-sprint"


def add_fields(text: str) -> None:
    path = default_config_path()
    path.write_text(path.read_text() + "\n[profiles.default.jira.fields]\n" + text)


def test_named_field_is_sent_as_id_and_returned_by_name(
    logged_in: MemoryKeyring,
    mock_jira,  # type: ignore[no-untyped-def]
) -> None:
    add_fields('points = "customfield_10016"\n')
    seen = mock_jira(httpx.Response(200, json=ISSUE))
    result = runner.invoke(app, ["-f", "json", "jira", "issue", "get", "DEMO-1", "--field",
                                 "points"])  # fmt: skip
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["extra_fields"] == {"points": 3}
    assert "customfield_10016" in seen[0].url.params["fields"].split(",")
    assert "points" not in seen[0].url.params["fields"].split(",")


def test_unconfigured_usual_name_warns(logged_in: MemoryKeyring, mock_jira) -> None:  # type: ignore[no-untyped-def]
    mock_jira(httpx.Response(200, json=ISSUE))
    result = runner.invoke(app, ["-f", "json", "jira", "issue", "get", "DEMO-1", "--field",
                                 "points"])  # fmt: skip
    assert result.exit_code == 0
    assert "fields --suggest" in result.stderr


@pytest.mark.parametrize("line", ['summary = "customfield_1"', 'points = "a b"', "points = 5"])
def test_invalid_field_names_are_config_errors(logged_in: MemoryKeyring, line: str) -> None:
    add_fields(line + "\n")
    with pytest.raises(ConfigError):
        load_config()


@pytest.mark.parametrize(("site", "kept"), [("example.atlassian.net", True),
                                            ("other.atlassian.net", False)])  # fmt: skip
def test_login_keeps_names_only_for_the_same_site(
    logged_in: MemoryKeyring, site: str, kept: bool
) -> None:
    add_fields('points = "customfield_10016"\n')
    args = ["auth", "login", "--site", site, "--email", LOGIN[-1], "--token-stdin"]
    assert runner.invoke(app, args, input=TOKEN).exit_code == 0
    assert bool(load_config().jira["default"].fields) is kept


def test_suggest_prints_a_valid_config_block(logged_in: MemoryKeyring, mock_jira) -> None:  # type: ignore[no-untyped-def]
    body = [
        {"id": "customfield_10016", "name": "Story point estimate", "custom": True,
         "schema": {"type": "number"}},
        {"id": "customfield_10050", "name": "Story Points", "custom": True,
         "schema": {"type": "number"}},
        {"id": "customfield_10020", "name": "Sprint\nx = 1", "custom": True,
         "schema": {"type": "array", "custom": SPRINT_TYPE}},
    ]  # fmt: skip
    mock_jira(httpx.Response(200, json=body))
    result = runner.invoke(app, ["jira", "fields", "--suggest"])
    assert result.exit_code == 0, result.output
    assert tomllib.loads(result.stdout)["profiles"]["default"]["jira"]["fields"] == {
        "points": "customfield_10016",
        "sprint": "customfield_10020",
    }
    assert "Several candidates" in result.stderr
    as_json = runner.invoke(app, ["-f", "json", "jira", "fields", "--suggest"])
    assert [f["id"] for f in json.loads(as_json.stdout)["points"]] == [
        "customfield_10016",
        "customfield_10050",
    ]


SPRINTS = [
    {"id": 1, "name": "S1", "state": "closed", "startDate": "2026-01-01T00:00:00.000Z",
     "endDate": "2026-01-14T00:00:00.000Z", "boardId": 7},
    {"id": 2, "name": "S2", "state": "active"},
]  # fmt: skip


@pytest.mark.parametrize("requested", ["customfield_10020", "sprint"])
def test_sprint_field_is_resolved(logged_in: MemoryKeyring, mock_jira, requested: str) -> None:  # type: ignore[no-untyped-def]
    add_fields('sprint = "customfield_10020"\n')
    mock_jira(httpx.Response(200, json={"key": "DEMO-1", "fields": {"customfield_10020": SPRINTS}}))
    args = ["jira", "issue", "get", "DEMO-1", "--field", requested]
    result = runner.invoke(app, ["-f", "json", *args])
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert data["extra_fields"] == {requested: ["S1", "S2"]}  # unchanged
    assert data["sprints"] == [
        {"id": 1, "name": "S1", "state": "closed", "start": "2026-01-01T00:00:00.000Z",
         "end": "2026-01-14T00:00:00.000Z"},
        {"id": 2, "name": "S2", "state": "active", "start": None, "end": None},
    ]  # fmt: skip
    markdown = runner.invoke(app, ["-f", "markdown", *args])
    assert "- **sprints**: S1 (closed), S2 (active)" in markdown.stdout


@pytest.mark.parametrize(("requested", "expected"), [("sprint", []), ("customfield_10020", None)])
def test_empty_sprint_field(
    logged_in: MemoryKeyring,
    mock_jira,  # type: ignore[no-untyped-def]
    requested: str,
    expected: list[object] | None,
) -> None:
    add_fields('sprint = "customfield_10020"\n')
    mock_jira(httpx.Response(200, json={"issues": [{"key": "DEMO-1", "fields": {}}]}))
    result = runner.invoke(app, ["-f", "json", "jira", "mine", "--field", requested])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)[0]["sprints"] == expected


def test_unconfigured_sprint_name_does_not_claim_there_are_no_sprints(
    logged_in: MemoryKeyring,
    mock_jira,  # type: ignore[no-untyped-def]
) -> None:
    mock_jira(httpx.Response(200, json={"issues": [{"key": "DEMO-1", "fields": {}}]}))
    result = runner.invoke(app, ["-f", "json", "jira", "mine", "--field", "sprint"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)[0]["sprints"] is None
