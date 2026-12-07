"""``atl jira board|sprint|backlog``: Jira Software boards, read-only."""

from collections.abc import Mapping
from enum import StrEnum
from typing import Annotated, Any

import typer

from atlassian_toolkit.core.context import GlobalOptions
from atlassian_toolkit.core.output import OutputFormat, echo_err, emit, resolve_format
from atlassian_toolkit.jira import service
from atlassian_toolkit.jira.listing import (
    ColumnsOption,
    FieldOption,
    LimitOption,
    client_for,
    emit_issues,
    field_names,
    resolve_fields,
    select_columns,
)

board_app = typer.Typer(help="Jira Software boards.", no_args_is_help=True)
sprint_app = typer.Typer(help="Sprints of a board.", no_args_is_help=True)


class SprintState(StrEnum):
    """Accepted ``--state`` values."""

    ACTIVE = "active"
    FUTURE = "future"
    CLOSED = "closed"


BoardOption = Annotated[
    int, typer.Option("--board", "-b", min=1, help="Board id (see 'atl jira board list').")
]
ListLimitOption = Annotated[
    int, typer.Option("--limit", "-n", min=1, max=1000, help="Maximum number of results.")
]
BOARD_COLUMNS = ("id", "name", "type", "project_key")
SPRINT_COLUMNS = ("id", "name", "state", "start", "end", "goal")


@board_app.command("list")
def board_list(ctx: typer.Context, limit: ListLimitOption = 200) -> None:
    """List the boards you can view (id, name, type, project)."""
    options: GlobalOptions = ctx.obj
    client, _ = client_for(options)
    with client:
        boards, more = service.list_boards(client, limit)
    emit([b.to_record() for b in boards], resolve_format(options.format), columns=BOARD_COLUMNS)
    if more:
        echo_err(f"Showing the first {limit} boards; more exist. Use --limit to see more.")


@board_app.command("show")
def board_show(
    ctx: typer.Context,
    board_id: Annotated[int, typer.Argument(min=1, help="Board id.")],
) -> None:
    """Show a board's filter JQL, sub-query and columns with their statuses.

    The API does not say whether the board displays sub-tasks.
    """
    options: GlobalOptions = ctx.obj
    client, _ = client_for(options)
    with client:
        board = service.get_board_configuration(client, board_id)
    if board.filter_id and board.filter_jql is None:
        echo_err(
            f"Warning: filter {board.filter_id} is not visible to you (it must be yours or "
            "shared with you), so its JQL is missing."
        )
    fmt = resolve_format(options.format)
    record = board.to_record()
    if fmt is not OutputFormat.JSON:
        record["columns"] = "; ".join(_column_line(c) for c in record["columns"])
    emit(record, fmt)


def _column_line(column: Mapping[str, Any]) -> str:
    """``Name: status, status`` (an unknown status is shown as its id)."""
    names = ", ".join(s["name"] or s["id"] for s in column["statuses"])
    return f"{column['name']}: {names or '(no status)'}"


@sprint_app.command("list")
def sprint_list(
    ctx: typer.Context,
    board: BoardOption,
    state: Annotated[
        SprintState | None, typer.Option("--state", help="Only sprints in this state.")
    ] = None,
    limit: ListLimitOption = 200,
) -> None:
    """List a board's sprints (id, name, state, start, end, goal)."""
    options: GlobalOptions = ctx.obj
    client, _ = client_for(options)
    with client:
        sprints, more = service.list_sprints(client, board, state, limit)
    emit([s.to_record() for s in sprints], resolve_format(options.format), columns=SPRINT_COLUMNS)
    if more:
        echo_err(f"Showing the first {limit} sprints; more exist. Use --limit to see more.")


def backlog(
    ctx: typer.Context,
    board: BoardOption,
    limit: LimitOption = 200,
    field: FieldOption = None,
    columns: ColumnsOption = None,
) -> None:
    """List the issues in a board's backlog, in rank order (sub-tasks come where they rank)."""
    options: GlobalOptions = ctx.obj
    extra = field_names(field)
    client, profile = client_for(options)
    with client:
        selected, extra = select_columns(columns, extra, profile)
        fields = resolve_fields(extra, profile)
        issues, more = service.get_backlog(client, board, profile.site, limit, fields)
    emit_issues(options, issues, extra, selected)
    if more:
        echo_err(
            f"Showing the first {limit} issues; more exist, and sub-tasks may be among them "
            "(the backlog is in rank order). Use --limit (up to 1000) to see more."
        )
