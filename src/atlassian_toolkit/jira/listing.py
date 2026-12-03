"""What the list commands share (``search``, ``mine``, ``backlog``): options and rendering."""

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


def emit_issues(
    options: GlobalOptions, issues: Sequence[IssueSummary], extra: Sequence[str]
) -> None:
    """Render a list of issues; ``extra`` are the requested field labels."""
    fmt = resolve_format(options.format)
    records = [issue.to_record() for issue in issues]
    if fmt is OutputFormat.JSON:
        emit(records, fmt)
    else:
        columns = (*SEARCH_COLUMNS, *(f for f in extra if f not in SEARCH_COLUMNS))
        emit([flatten_extra(r) for r in records], fmt, columns=columns)
