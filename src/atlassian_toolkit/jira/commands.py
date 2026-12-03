"""``atl jira ...`` commands: parse arguments, call the service, render."""

import json
import re
from collections.abc import Mapping
from typing import Annotated, Any

import typer

from atlassian_toolkit.core.config import default_config_path
from atlassian_toolkit.core.context import GlobalOptions
from atlassian_toolkit.core.output import (
    OutputFormat,
    echo_err,
    emit,
    render_markdown,
    resolve_format,
)
from atlassian_toolkit.jira import board_commands, service, write_commands
from atlassian_toolkit.jira.connect import open_client, selected_profile
from atlassian_toolkit.jira.listing import (
    ColumnsOption,
    FieldOption,
    LimitOption,
    client_for,
    emit_issues,
    field_names,
    flatten_extra,
    resolve_fields,
    select_columns,
)
from atlassian_toolkit.jira.models import Issue

app = typer.Typer(help="Jira Cloud commands.", no_args_is_help=True)
issue_app = typer.Typer(help="Jira issues.", no_args_is_help=True)
app.add_typer(issue_app, name="issue")
app.add_typer(board_commands.board_app, name="board")
app.add_typer(board_commands.sprint_app, name="sprint")
app.command("backlog")(board_commands.backlog)


@app.command()
def search(
    ctx: typer.Context,
    jql: Annotated[str, typer.Argument(help='JQL query, e.g. "project = DEMO AND status = Open".')],
    limit: LimitOption = 50,
    field: FieldOption = None,
    columns: ColumnsOption = None,
) -> None:
    """Search issues with JQL (Jira Query Language)."""
    _run_search(ctx.obj, jql, limit, field_names(field), columns)


@app.command()
def mine(
    ctx: typer.Context,
    limit: LimitOption = 50,
    field: FieldOption = None,
    columns: ColumnsOption = None,
) -> None:
    """List your open issues (assigned to you, not done), most recently updated first."""
    _run_search(ctx.obj, service.MY_OPEN_ISSUES_JQL, limit, field_names(field), columns)


def _run_search(
    options: GlobalOptions,
    jql: str,
    limit: int,
    extra: tuple[str, ...],
    columns: list[str] | None,
) -> None:
    client, profile = client_for(options)
    with client:
        selected, extra = select_columns(columns, extra, profile)
        fields = resolve_fields(extra, profile)
        issues, more = service.search_issues(client, jql, profile.site, limit, fields)
    emit_issues(options, issues, extra, selected)
    if more:
        echo_err(f"Showing the first {limit} issues; more match. Use --limit to see more.")


CommentsLimitOption = Annotated[
    int, typer.Option("--limit", "-n", min=1, max=1000, help="Maximum number of comments.")
]
NewestFirstOption = Annotated[
    bool, typer.Option("--newest-first", help="Newest comments first (default: oldest first).")
]
COMMENT_COLUMNS = ("created", "author", "body")


@issue_app.command("get")
def issue_get(
    ctx: typer.Context,
    key: Annotated[str, typer.Argument(help="Issue key (e.g. DEMO-123) or numeric issue id.")],
    comments: Annotated[
        bool,
        typer.Option(
            "--comments",
            help="Also include the comments: everything about the issue in one call "
            "(recommended for coding agents, with -f markdown or -f json).",
        ),
    ] = False,
    limit: CommentsLimitOption = 100,
    newest_first: NewestFirstOption = False,
    field: FieldOption = None,
) -> None:
    """Show one issue: fields, subtasks, links, possible status changes, description
    (Markdown) and, with --comments, its comments."""
    options: GlobalOptions = ctx.obj
    extra = field_names(field)
    client, profile = client_for(options)
    more = False
    comment_records: list[dict[str, Any]] | None = None
    with client:
        issue = service.get_issue(client, key, profile.site, resolve_fields(extra, profile))
        if comments:
            found, more = service.get_comments(client, issue.key or key, limit, newest_first)
            comment_records = [c.to_record() for c in found]
    fmt = resolve_format(options.format)
    if fmt is OutputFormat.MARKDOWN:
        typer.echo(_issue_markdown(issue, comment_records))
    elif fmt is OutputFormat.TABLE:
        emit(_table_record(issue.to_record()), fmt)
        if comment_records is not None:
            emit(comment_records, fmt, columns=COMMENT_COLUMNS)
    elif comment_records is not None:
        emit({**issue.to_record(), "comments": comment_records}, fmt)
    else:
        emit(issue.to_record(), fmt)
    _warn_more_comments(more, limit)


def _warn_more_comments(more: bool, limit: int) -> None:
    if more:
        echo_err(f"Showing the first {limit} comments; more exist. Use --limit to see more.")


def _ref_line(ref: Mapping[str, Any]) -> str:
    """One line for a related issue: ``KEY [status] summary``."""
    status = f" [{ref['status']}]" if ref.get("status") else ""
    return " ".join(f"{ref['key']}{status} {ref['summary']}".split())


def _transition_line(transition: Mapping[str, Any]) -> str:
    """One line for an available transition: ``Name -> Status`` (plus a screen note)."""
    line = f"{transition['name']} -> {transition['to_status']}"
    return line + " (has a screen)" if transition["has_screen"] else line


def _table_record(record: dict[str, Any]) -> dict[str, Any]:
    """Make subtasks/links readable in a table: one ``KEY [status] summary`` line each."""
    display = flatten_extra(record)
    display["subtasks"] = "\n".join(_ref_line(s) for s in record["subtasks"])
    display["links"] = "\n".join(f"{x['relation']} {_ref_line(x)}" for x in record["links"])
    display["transitions"] = "\n".join(_transition_line(t) for t in record["transitions"])
    return display


def _issue_markdown(issue: Issue, comments: list[dict[str, Any]] | None = None) -> str:
    """Render an issue as a Markdown document.

    Sections: title, metadata list, description, subtasks, links and (when given) comments.
    """
    record = flatten_extra(issue.to_record())
    description = record.pop("description")
    subtasks = record.pop("subtasks")
    links = record.pop("links")
    transitions = record.pop("transitions")
    title = " ".join(f"{issue.key}: {issue.summary}".split())
    parts = [f"# {title}", render_markdown(record)]
    if description:
        parts.append(f"## Description\n\n{description}")
    if subtasks:
        parts.append("## Subtasks\n\n" + "\n".join(f"- {_ref_line(s)}" for s in subtasks))
    if links:
        lines = (f"- {x['relation']} {_ref_line(x)}" for x in links)
        parts.append("## Links\n\n" + "\n".join(lines))
    if transitions:
        lines = (f"- {_transition_line(t)}" for t in transitions)
        parts.append("## Possible status changes\n\n" + "\n".join(lines))
    if comments is not None:
        parts.append("## Comments\n\n" + _comments_markdown(comments, heading_level=3))
    return "\n\n".join(parts)


def _comments_markdown(comments: list[dict[str, Any]], heading_level: int) -> str:
    """Render comments as Markdown: one heading per comment (author · date), then its body."""
    if not comments:
        return "_No comments._"
    hashes = "#" * heading_level
    blocks = []
    for comment in comments:
        meta = [comment["author"] or "Unknown author", comment["created"] or ""]
        if comment["updated"] and comment["updated"] != comment["created"]:
            meta.append(f"edited {comment['updated']}")
        if comment["visibility"]:
            meta.append(f"visible to {comment['visibility']}")
        heading = " ".join(" · ".join(part for part in meta if part).split())
        blocks.append(f"{hashes} {heading}\n\n{comment['body'] or '_(empty)_'}")
    return "\n\n".join(blocks)


PROJECT_COLUMNS = ("key", "name", "project_type", "style")
FIELD_COLUMNS = ("id", "name", "type", "custom")


@app.command()
def projects(
    ctx: typer.Context,
    query: Annotated[
        str | None,
        typer.Option("--query", "-q", help="Only projects whose key or name contains this."),
    ] = None,
    limit: Annotated[
        int, typer.Option("--limit", "-n", min=1, max=1000, help="Maximum number of projects.")
    ] = 200,
) -> None:
    """List the projects you can view (key, name, type, company/team-managed)."""
    options: GlobalOptions = ctx.obj
    client, profile = client_for(options)
    with client:
        found, more = service.list_projects(client, profile.site, query, limit)
    emit([p.to_record() for p in found], resolve_format(options.format), columns=PROJECT_COLUMNS)
    if more:
        echo_err(f"Showing the first {limit} projects; more exist. Use --limit to see more.")


@app.command()
def fields(
    ctx: typer.Context,
    search: Annotated[
        str | None,
        typer.Option(
            "--search", "-s", help="Only fields whose name, id or JQL name contains this."
        ),
    ] = None,
    custom: Annotated[bool, typer.Option("--custom", help="Only custom fields.")] = False,
    suggest: Annotated[
        bool,
        typer.Option(
            "--suggest",
            help="Print the config block naming the story points and sprint fields.",
        ),
    ] = False,
) -> None:
    """List issue fields and their ids (e.g. find the story points custom field)."""
    options: GlobalOptions = ctx.obj
    if suggest:
        if search or custom:
            raise typer.BadParameter(
                "cannot be combined with --search or --custom", param_hint="--suggest"
            )
        _suggest_fields(options)
        return
    client, _ = client_for(options)
    with client:
        found = service.find_fields(client, search, custom)
    emit([f.to_record() for f in found], resolve_format(options.format), columns=FIELD_COLUMNS)


def _suggest_fields(options: GlobalOptions) -> None:
    """Print TOML to paste into the config file (JSON candidates with ``-f json``)."""
    name, profile = selected_profile(options.profile)
    with open_client(name, profile) as client:
        candidates = service.suggest_field_names(client)
    if options.format is OutputFormat.JSON:
        emit({k: [f.to_record() for f in v] for k, v in candidates.items()}, options.format)
        return
    table = name if re.fullmatch(r"[A-Za-z0-9_-]+", name) else json.dumps(name)
    lines = [f"[profiles.{table}.jira.fields]"]
    for alias, found in candidates.items():
        if not found:
            lines.append(f"# {alias}: no field found; look for it with 'atl jira fields -s ...'")
        for index, item in enumerate(found):
            # Field names come from Jira: collapse them to one line so they stay in the comment.
            label = " ".join(item.name.split())
            prefix = "" if index == 0 else "# "
            lines.append(f"{prefix}{alias} = {json.dumps(item.id)}  # {label}")
        if len(found) > 1:
            echo_err(f"Several candidates for {alias!r}: check which one your project uses.")
    typer.echo("\n".join(lines))
    echo_err(f"Add this to {default_config_path()}")


# Write commands live in write_commands.py (with their safety model); they are registered here
# so every `atl jira issue ...` command hangs off the same sub-app.
issue_app.command("comment")(write_commands.issue_comment)
issue_app.command("transition")(write_commands.issue_transition)
issue_app.command("assign")(write_commands.issue_assign)
