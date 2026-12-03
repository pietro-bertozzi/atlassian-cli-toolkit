"""Application logic for Jira use cases."""

from __future__ import annotations

import contextlib
import re
from collections.abc import Iterable, Mapping, Sequence

from atlassian_toolkit.core.client import JiraClient
from atlassian_toolkit.core.errors import ApiError, NotFoundError, UsageError
from atlassian_toolkit.jira import api
from atlassian_toolkit.jira.adf_write import markdown_to_adf
from atlassian_toolkit.jira.models import (
    Board,
    BoardConfiguration,
    BoardSprint,
    Comment,
    CurrentUser,
    Field,
    Issue,
    IssueSummary,
    Project,
    Transition,
    UserRef,
)

# Fields requested for `atl jira issue get`. Asking only for these keeps the response small and
# avoids custom fields, whose ids differ per site.
ISSUE_FIELDS = (
    "summary",
    "status",
    "issuetype",
    "priority",
    "project",
    "assignee",
    "reporter",
    "parent",
    "labels",
    "created",
    "updated",
    "duedate",
    "resolution",
    "subtasks",
    "issuelinks",
    "description",
)

# Fields requested per issue in search results (no description: keeps pages small).
SEARCH_FIELDS = ("summary", "status", "issuetype", "priority", "assignee", "updated", "parent")

# "My open work": assigned to the token's user, not in a Done-category status, newest first.
MY_OPEN_ISSUES_JQL = "assignee = currentUser() AND statusCategory != Done ORDER BY updated DESC"


def get_current_user(client: JiraClient) -> CurrentUser:
    """Return the user the configured API token belongs to."""
    return CurrentUser.from_api(api.get_myself(client))


def get_issue(
    client: JiraClient,
    issue_id_or_key: str,
    site: str,
    extra_fields: Mapping[str, str] | None = None,
) -> Issue:
    """Return one issue by key (e.g. ``DEMO-123``) or numeric id.

    ``extra_fields`` maps output labels to additional field ids to include.
    """
    extra_fields = extra_fields or {}
    fields = _with_extra(ISSUE_FIELDS, extra_fields.values())
    raw = api.get_issue(client, issue_id_or_key, fields, expand="transitions")
    return Issue.from_api(raw, site, extra_fields)


def search_issues(
    client: JiraClient,
    jql: str,
    site: str,
    limit: int,
    extra_fields: Mapping[str, str] | None = None,
) -> tuple[list[IssueSummary], bool]:
    """Run a JQL search; return up to ``limit`` issues and whether more were available."""
    extra_fields = extra_fields or {}
    fields = _with_extra(SEARCH_FIELDS, extra_fields.values())
    try:
        raw, more = api.search_issues(client, jql, fields, limit)
    except ApiError as exc:
        if exc.status == 400 and is_unbounded_jql(jql):
            raise ApiError(f"{exc} {UNBOUNDED_JQL_HINT}", status=400) from exc
        raise
    return [IssueSummary.from_api(item, site, extra_fields) for item in raw], more


# Seen on a real site: /search/jql answers 400 to a JQL with no condition (e.g. only ORDER BY),
# with a message in the user's Jira language. Jira's message is kept; this adds an English hint.
UNBOUNDED_JQL_HINT = (
    "Hint: this JQL has no search condition (it is empty or only has ORDER BY), and Jira "
    "refuses unbounded searches. Add one, e.g. 'project = DEMO ORDER BY updated DESC' or "
    "'updated >= -30d ORDER BY updated DESC'."
)
_ORDER_BY = re.compile(r"(?is)\border\s+by\b.*$")


def is_unbounded_jql(jql: str) -> bool:
    """True when ``jql`` has no condition: empty, or just an ``ORDER BY`` clause."""
    return not _ORDER_BY.sub("", jql).strip()


def _with_extra(base: Sequence[str], extra: Iterable[str]) -> tuple[str, ...]:
    """``base`` plus the extra field ids not already in it (order kept, no duplicates)."""
    return tuple(dict.fromkeys((*base, *extra)))


def get_comments(
    client: JiraClient, issue_id_or_key: str, limit: int, newest_first: bool = False
) -> tuple[list[Comment], bool]:
    """Return up to ``limit`` comments (oldest first by default) and whether more exist."""
    raw, more = api.get_comments(client, issue_id_or_key, limit, newest_first)
    return [Comment.from_api(item) for item in raw], more


def list_projects(
    client: JiraClient, site: str, query: str | None, limit: int
) -> tuple[list[Project], bool]:
    """Return up to ``limit`` viewable projects (optionally matching ``query``)."""
    raw, more = api.list_projects(client, query, limit)
    return [Project.from_api(item, site) for item in raw], more


def find_fields(client: JiraClient, search: str | None, custom_only: bool) -> list[Field]:
    """Return fields matching ``search`` (name, id or JQL name), sorted by name then id."""
    fields = [Field.from_api(item) for item in api.get_fields(client)]
    if custom_only:
        fields = [f for f in fields if f.custom]
    if search:
        fields = [f for f in fields if f.matches(search)]
    return sorted(fields, key=lambda f: (f.name.casefold(), f.id))


def list_boards(client: JiraClient, limit: int) -> tuple[list[Board], bool]:
    """Return up to ``limit`` viewable boards and whether more exist."""
    raw, more = api.list_boards(client, limit)
    return [Board.from_api(item) for item in raw], more


def get_board_configuration(client: JiraClient, board_id: int) -> BoardConfiguration:
    """Return a board's configuration with the filter JQL and status names resolved.

    A filter the user may not see (404) leaves ``filter_name``/``filter_jql`` None.
    """
    config = api.get_board_configuration(client, board_id)
    filter_ref = config.get("filter")
    filter_id = filter_ref.get("id") if isinstance(filter_ref, dict) else None
    saved_filter: dict[str, object] = {}
    if isinstance(filter_id, str):
        with contextlib.suppress(NotFoundError):
            saved_filter = api.get_filter(client, filter_id)
    names = {str(s.get("id")): str(s.get("name")) for s in api.get_statuses(client)}
    return BoardConfiguration.from_api(config, saved_filter, names)


def list_sprints(
    client: JiraClient, board_id: int, state: str | None, limit: int
) -> tuple[list[BoardSprint], bool]:
    """Return up to ``limit`` sprints of a board and whether more exist."""
    raw, more = api.list_sprints(client, board_id, state, limit)
    return [BoardSprint.from_api(item) for item in raw], more


def get_backlog(
    client: JiraClient,
    board_id: int,
    site: str,
    limit: int,
    extra_fields: Mapping[str, str] | None = None,
) -> tuple[list[IssueSummary], bool]:
    """Return up to ``limit`` backlog issues of a board and whether more exist."""
    extra_fields = extra_fields or {}
    fields = _with_extra(SEARCH_FIELDS, extra_fields.values())
    raw, more = api.get_backlog(client, board_id, fields, limit)
    return [IssueSummary.from_api(item, site, extra_fields) for item in raw], more


SPRINT_FIELD_TYPE = "com.pyxis.greenhopper.jira:gh-sprint"
POINTS_FIELD_NAMES = ("story points", "story point estimate")


def suggest_field_names(client: JiraClient) -> dict[str, list[Field]]:
    """Candidate fields for the usual configured names (``points``, ``sprint``)."""
    fields = [Field.from_api(item) for item in api.get_fields(client)]
    return {
        "points": [
            f
            for f in fields
            if f.custom and f.type == "number" and f.name.casefold() in POINTS_FIELD_NAMES
        ],
        "sprint": [f for f in fields if f.custom_type == SPRINT_FIELD_TYPE],
    }


# --- writes -----------------------------------------------------------------------------------


def comment_request(markdown: str) -> dict[str, object]:
    """The JSON body sent to add a comment written in Markdown."""
    return {"body": markdown_to_adf(markdown)}


def add_comment(client: JiraClient, issue_id_or_key: str, markdown: str) -> Comment:
    """Add a comment written in Markdown (converted to ADF) and return it."""
    return Comment.from_api(api.add_comment(client, issue_id_or_key, markdown_to_adf(markdown)))


def list_transitions(client: JiraClient, issue_id_or_key: str) -> list[Transition]:
    """Return the transitions available on the issue right now."""
    return [Transition.from_api(item) for item in api.get_transitions(client, issue_id_or_key)]


def choose_transition(transitions: Sequence[Transition], target: str) -> Transition:
    """Pick the transition named ``target`` or leading to the status ``target`` (any case).

    A transition name wins over a status name. Raises UsageError when nothing or more than one
    transition matches, listing what is available.
    """
    wanted = target.strip().casefold()
    by_name = [t for t in transitions if t.name.casefold() == wanted]
    matches = by_name or [t for t in transitions if (t.to_status or "").casefold() == wanted]
    if len(matches) == 1:
        return matches[0]
    options = "; ".join(f"{t.name!r} -> {t.to_status}" for t in transitions) or "none"
    if not matches:
        raise UsageError(f"No transition named or leading to {target!r}. Available: {options}.")
    raise UsageError(f"{target!r} matches several transitions; use one of: {options}.")


def transition_issue(client: JiraClient, issue_id_or_key: str, transition_id: str) -> None:
    """Perform the transition with id ``transition_id`` (from :func:`choose_transition`)."""
    api.transition_issue(client, issue_id_or_key, transition_id)


def find_assignee(client: JiraClient, issue_id_or_key: str, who: str) -> UserRef:
    """Resolve ``who`` to one assignable user: ``me``, or a name/email to search.

    Exactly one candidate is required: an exact (case-insensitive) display name or email match
    among the results wins; otherwise a single result. Raises UsageError otherwise.
    """
    if who.strip().casefold() == "me":
        return UserRef.from_api(api.get_myself(client))
    users = [
        UserRef.from_api(item) for item in api.find_assignable_users(client, issue_id_or_key, who)
    ]
    users = [u for u in users if u.active and u.account_id]
    wanted = who.strip().casefold()
    exact = [u for u in users if wanted in {u.display_name.casefold(), (u.email or "").casefold()}]
    candidates = exact or users
    if len(candidates) == 1:
        return candidates[0]
    if not candidates:
        raise UsageError(f"No assignable user matches {who!r} for this issue.")
    names = "; ".join(f"{u.display_name} ({u.account_id})" for u in candidates[:10])
    raise UsageError(
        f"{who!r} matches several users: {names}. Use a more specific name or --account-id."
    )


def assign_issue(client: JiraClient, issue_id_or_key: str, account_id: str | None) -> None:
    """Assign the issue to ``account_id`` (None = unassign)."""
    api.assign_issue(client, issue_id_or_key, account_id)
