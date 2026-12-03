"""``atl jira board|sprint|backlog`` against a mocked Jira (no network)."""

import json

import httpx
import pytest
from helpers import MemoryKeyring, route_jira, runner

from atlassian_toolkit.cli import app

CONFIG = {
    "id": 7,
    "name": "Demo board",
    "type": "scrum",
    "filter": {"id": "100"},
    "columnConfig": {
        "columns": [
            {"name": "To Do", "statuses": [{"id": "1"}, {"id": "99"}]},
            {"name": "Done", "statuses": [{"id": "3"}], "max": 5},
        ]
    },
}
BOARDS = [
    {"id": n, "name": f"Board {n}", "type": "scrum", "location": {"projectKey": "DEMO"}}
    for n in (1, 2, 3)
]
SPRINT = {"id": 4, "name": "S4", "state": "active", "startDate": "2026-01-01T00:00:00.000Z",
          "endDate": "2026-01-14T00:00:00.000Z", "goal": "Ship"}  # fmt: skip


def serve(monkeypatch: pytest.MonkeyPatch, filter_status: int = 200) -> list[httpx.Request]:
    """A small fake Jira Software: pages of 2 boards, 1 sprint, 2 backlog pages."""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        path, params = request.url.path, request.url.params
        if path == "/rest/agile/1.0/board":
            start = int(params["startAt"])
            page = BOARDS[start : start + min(2, int(params["maxResults"]))]
            return httpx.Response(200, json={"values": page, "isLast": start + len(page) >= 3})
        if path == "/rest/agile/1.0/board/7/configuration":
            return httpx.Response(200, json=CONFIG)
        if path == "/rest/api/3/filter/100":
            body = {"name": "Demo filter", "jql": "project = DEMO ORDER BY Rank"}
            return httpx.Response(filter_status, json=body)
        if path == "/rest/api/3/status":
            return httpx.Response(
                200, json=[{"id": "1", "name": "Open"}, {"id": "3", "name": "Ok"}]
            )
        if path == "/rest/agile/1.0/board/7/sprint":
            return httpx.Response(200, json={"values": [SPRINT], "isLast": True})
        if path == "/rest/software/1.0/board/7/backlog":
            second = params.get("nextPageToken") == "p2"
            issue = {"key": f"DEMO-{2 if second else 1}", "fields": {"parent": {"key": "DEMO-9"}}}
            body = {"issues": [issue]} if second else {"issues": [issue], "nextPageToken": "p2"}
            return httpx.Response(200, json=body)
        return httpx.Response(500)

    route_jira(monkeypatch, handler)
    return seen


def run(*args: str):  # type: ignore[no-untyped-def]
    return runner.invoke(app, ["-f", "json", "jira", *args])


def test_board_list_pages_and_limits(logged_in: MemoryKeyring, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    seen = serve(monkeypatch)
    result = run("board", "list")
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert data[0] == {"id": 1, "name": "Board 1", "type": "scrum", "project_key": "DEMO"}
    assert [b["id"] for b in data] == [1, 2, 3]
    assert [r.url.params["startAt"] for r in seen] == ["0", "2"]
    limited = run("board", "list", "-n", "2")
    assert len(json.loads(limited.stdout)) == 2
    assert "more exist" in limited.stderr


def test_board_show_resolves_filter_and_statuses(logged_in: MemoryKeyring, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    serve(monkeypatch)
    result = run("board", "show", "7")
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert data["filter_jql"] == "project = DEMO ORDER BY Rank"
    assert data["sub_query"] is None
    assert data["columns"][0]["statuses"] == [
        {"id": "1", "name": "Open"},
        {"id": "99", "name": None},
    ]
    assert data["columns"][1]["max"] == 5
    text = runner.invoke(app, ["-f", "markdown", "jira", "board", "show", "7"]).stdout
    assert "To Do: Open, 99; Done: Ok" in text


def test_board_show_with_invisible_filter(logged_in: MemoryKeyring, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    serve(monkeypatch, filter_status=404)
    result = run("board", "show", "7")
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["filter_jql"] is None
    assert "not visible to you" in result.stderr


def test_sprint_list_with_state(logged_in: MemoryKeyring, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    seen = serve(monkeypatch)
    result = run("sprint", "list", "--board", "7", "--state", "active")
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == [
        {"id": 4, "name": "S4", "state": "active", "start": SPRINT["startDate"],
         "end": SPRINT["endDate"], "goal": "Ship"}
    ]  # fmt: skip
    assert seen[0].url.params["state"] == "active"
    assert run("sprint", "list", "--board", "7", "--state", "old").exit_code == 2


def test_backlog_follows_tokens(logged_in: MemoryKeyring, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    seen = serve(monkeypatch)
    result = run("backlog", "--board", "7")
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert [i["key"] for i in data] == ["DEMO-1", "DEMO-2"]
    assert data[0]["parent_key"] == "DEMO-9"
    assert "parent" in seen[0].url.params["fields"].split(",")


@pytest.mark.parametrize(
    ("args", "scope"),
    [
        (("board", "list"), "read:board-scope:jira-software"),
        (("board", "show", "7"), "read:board-scope.admin:jira-software"),
        (("sprint", "list", "--board", "7"), "read:sprint:jira-software"),
        (("backlog", "--board", "7"), "read:issue-details:jira"),
    ],
)
def test_missing_scope_is_named(
    logged_in: MemoryKeyring,
    mock_jira,  # type: ignore[no-untyped-def]
    args: tuple[str, ...],
    scope: str,
) -> None:
    mock_jira(httpx.Response(401))
    result = run(*args)
    assert result.exit_code == 4
    assert scope in result.stderr
