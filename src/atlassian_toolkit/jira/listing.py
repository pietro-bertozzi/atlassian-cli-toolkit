"""What the list commands share (``search``, ``mine``, ``backlog``): options and rendering."""

import dataclasses
from collections.abc import Mapping, Sequence
from typing import Annotated, Any

import typer

from atlassian_toolkit.core.client import JiraClient
from atlassian_toolkit.core.config import FIELD_ID_PATTERN, JiraProfile
from atlassian_toolkit.core.context import GlobalOptions
from atlassian_toolkit.core.output import OutputFormat, echo_err, emit, resolve_format
from atlassian_toolkit.jira.connect import open_client, selected_profile
from atlassian_toolkit.jira.models import IssueSummary


def client_for(options: GlobalOptions) -> tuple[JiraClient, JiraProfile]:
    """Build a client for the selected profile (profile -> token -> client)."""
    name, profile = selected_profile(options.profile)
    return open_client(name, profile), profile


SEARCH_COLUMNS = ("key", "status", "priority", "issue_type", "summary")
LimitOption = Annotated[
    int, typer.Option("--limit", "-n", min=1, max=1000, help="Maximum number of issues.")
]
FieldOption = Annotated[
    list[str] | None,
    typer.Option(
        "--field",
        help="Extra field to include: an id such as customfield_10016, or a name configured in "
        "the profile ('atl jira fields --suggest'). Repeat or comma-separate for several.",
    ),
]
SUGGESTED_NAMES = ("points", "sprint")


def field_names(values: Sequence[str] | None) -> tuple[str, ...]:
    """Split, validate and de-duplicate ``--field`` values (order kept)."""
    ids: list[str] = []
    for value in values or ():
        for part in value.split(","):
            field_id = part.strip()
            if not FIELD_ID_PATTERN.fullmatch(field_id):
                raise typer.BadParameter(
                    f"{field_id!r} is not a field id (e.g. customfield_10016). "
                    "Find ids with 'atl jira fields'.",
                    param_hint="--field",
                )
            if field_id not in ids:
                ids.append(field_id)
    return tuple(ids)


def resolve_fields(names: Sequence[str], profile: JiraProfile) -> dict[str, str]:
    """``{label: field id}``: a configured name is translated, anything else is an id."""
    for name in names:
        if name in SUGGESTED_NAMES and name not in profile.fields:
            echo_err(
                f"Warning: no field named {name!r} is configured for this profile, so it will "
                "be empty. Run 'atl jira fields --suggest'."
            )
    return {name: profile.fields.get(name, name) for name in names}


def flatten_extra(record: Mapping[str, Any]) -> dict[str, Any]:
    """For table/Markdown: show each requested field as its own key (JSON keeps them nested)."""
    flat = dict(record)
    sprints = flat.pop("sprints")
    if sprints is not None:
        flat["sprints"] = ", ".join(f"{s['name']} ({s['state']})" for s in sprints)
    for field_id, value in flat.pop("extra_fields").items():
        flat.setdefault(field_id, value)
    return flat


ColumnsOption = Annotated[
    list[str] | None,
    typer.Option(
        "--columns",
        help="Only these keys, in this order, e.g. key,status,priority,summary. Configured "
        "field names work too. With -f json it also limits the keys.",
    ),
]
_ISSUE_KEYS = tuple(f.name for f in dataclasses.fields(IssueSummary) if f.name != "extra_fields")


def select_columns(
    values: Sequence[str] | None, extra: tuple[str, ...], profile: JiraProfile
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Validate ``--columns``; return ``(columns, field labels to request)``.

    A column naming a configured field (or ``sprints``) requests that field too.
    """
    columns = tuple(dict.fromkeys(p.strip() for v in values or () for p in v.split(",")))
    wanted = list(extra)
    for column in columns:
        if column == "sprints" and "sprint" in profile.fields:
            wanted.append("sprint")
        elif column in profile.fields:
            wanted.append(column)
        elif column not in _ISSUE_KEYS and column not in extra:
            known = ", ".join((*_ISSUE_KEYS, *profile.fields, *extra))
            raise typer.BadParameter(
                f"unknown column {column!r}. Available: {known}.", param_hint="--columns"
            )
    return columns, tuple(dict.fromkeys(wanted))


def _only(record: Mapping[str, Any], columns: Sequence[str]) -> dict[str, Any]:
    """The record reduced to ``columns``; field values stay under ``extra_fields``."""
    extra = record["extra_fields"]
    selected = {c: record[c] for c in columns if c in _ISSUE_KEYS}
    values = {c: extra[c] for c in columns if c in extra}
    return {**selected, "extra_fields": values} if values else selected


def emit_issues(
    options: GlobalOptions,
    issues: Sequence[IssueSummary],
    extra: Sequence[str],
    columns: Sequence[str] = (),
) -> None:
    """Render a list of issues; ``extra`` are the requested field labels."""
    fmt = resolve_format(options.format)
    records = [issue.to_record() for issue in issues]
    if fmt is OutputFormat.JSON:
        emit([_only(r, columns) for r in records] if columns else records, fmt)
    else:
        columns = columns or (*SEARCH_COLUMNS, *(f for f in extra if f not in SEARCH_COLUMNS))
        emit([flatten_extra(r) for r in records], fmt, columns=columns)
