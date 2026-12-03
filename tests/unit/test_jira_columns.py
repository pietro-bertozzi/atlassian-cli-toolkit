"""``--columns`` on the issue list commands."""

import json

import httpx
import pytest
from helpers import MemoryKeyring, runner

from atlassian_toolkit.cli import app
from atlassian_toolkit.core.config import default_config_path

BODY = {
    "issues": [
        {
            "key": "DEMO-1",
            "fields": {
                "summary": "One",
                "status": {"name": "To Do"},
                "priority": {"name": "High"},
                "customfield_10016": 8,
            },
        }
    ]
}
COLUMNS = "key,status,priority,summary"


@pytest.mark.parametrize(
    "command", [["mine"], ["search", "project = DEMO"], ["backlog", "--board", "7"]]
)
def test_columns_limit_and_order_keys(
    logged_in: MemoryKeyring,
    mock_jira,  # type: ignore[no-untyped-def]
    command: list[str],
) -> None:
    mock_jira(httpx.Response(200, json=BODY))
    args = ["jira", *command, "--columns", COLUMNS]
    result = runner.invoke(app, ["-f", "json", *args])
    assert result.exit_code == 0, result.output
    assert list(json.loads(result.stdout)[0]) == COLUMNS.split(",")
    markdown = runner.invoke(app, ["-f", "markdown", *args]).stdout
    assert markdown.startswith("| key | status | priority | summary |")
    assert "| DEMO-1 | To Do | High | One |" in markdown
    table = runner.invoke(app, ["-f", "table", *args]).stdout
    assert "DEMO-1" in table
    assert "issue_type" not in table


def test_configured_name_as_column_requests_the_field(
    logged_in: MemoryKeyring,
    mock_jira,  # type: ignore[no-untyped-def]
) -> None:
    path = default_config_path()
    path.write_text(
        path.read_text() + '\n[profiles.default.jira.fields]\npoints = "customfield_10016"\n'
    )
    seen = mock_jira(httpx.Response(200, json=BODY))
    result = runner.invoke(app, ["-f", "json", "jira", "mine", "--columns", "key,points"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == [{"key": "DEMO-1", "extra_fields": {"points": 8}}]
    assert "customfield_10016" in seen[0].url.params["fields"].split(",")


@pytest.mark.parametrize("columns", ["key,nope", "key,", "extra_fields"])
def test_unknown_column_is_usage_error_without_requests(
    logged_in: MemoryKeyring,
    mock_jira,  # type: ignore[no-untyped-def]
    columns: str,
) -> None:
    seen = mock_jira(httpx.Response(200, json=BODY))
    result = runner.invoke(app, ["jira", "mine", "--columns", columns])
    assert result.exit_code == 2
    assert seen == []
