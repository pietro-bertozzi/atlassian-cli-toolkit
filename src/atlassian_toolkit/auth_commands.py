"""``atl auth ...`` commands: create, inspect and remove profiles and their API tokens.

Secrets are never accepted as command-line arguments: the token is read from a hidden prompt,
from stdin (``--token-stdin``) or from a one-off file (``--token-file``, deleted after import),
then stored in the OS keyring. The config file never holds it.
"""

import os
import re
import sys
from dataclasses import replace
from pathlib import Path
from typing import Annotated

import typer

from atlassian_toolkit import __version__
from atlassian_toolkit.core.client import discover_cloud_id, token_works_on_site
from atlassian_toolkit.core.config import (
    PROFILE_ENV_VAR,
    AuthMode,
    JiraProfile,
    default_config_path,
    get_jira_profile,
    load_config,
    normalize_site,
    resolve_profile_name,
    save_config,
)
from atlassian_toolkit.core.context import GlobalOptions
from atlassian_toolkit.core.credentials import (
    JIRA_TOKEN_ENV_VAR,
    delete_jira_token,
    jira_token_source,
    require_keyring,
    save_jira_token,
)
from atlassian_toolkit.core.errors import ConfigError
from atlassian_toolkit.core.output import echo_err, emit, resolve_format
from atlassian_toolkit.jira import service as jira_service
from atlassian_toolkit.jira.connect import open_client, selected_profile
from atlassian_toolkit.setup_commands import installed_skill_version

DEFAULT_PROFILE_NAME = "default"
# Atlassian does not document the token alphabet. Tokens seen so far use base64url characters
# plus '='; anything outside base64/base64url is copy-paste debris (e.g. a chat app's "12:34"
# timestamp glued to the end) and would only fail later with a confusing 401.
_TOKEN_CHARS = re.compile(r"[A-Za-z0-9_\-=+/.]+")

app = typer.Typer(help="Manage profiles and API tokens.", no_args_is_help=True)


@app.command()
def login(
    ctx: typer.Context,
    site: Annotated[
        str | None, typer.Option("--site", help="Jira site, e.g. example.atlassian.net.")
    ] = None,
    email: Annotated[str | None, typer.Option("--email", help="Atlassian account email.")] = None,
    mode: Annotated[
        AuthMode, typer.Option("--mode", help="'classic' (unscoped token) or 'scoped'.")
    ] = AuthMode.CLASSIC,
    cloud_id: Annotated[
        str | None,
        typer.Option(
            "--cloud-id", help="Cloud ID of the site (scoped mode; found automatically if omitted)."
        ),
    ] = None,
    token_stdin: Annotated[
        bool, typer.Option("--token-stdin", help="Read the API token from stdin.")
    ] = False,
    read_only: Annotated[
        bool,
        typer.Option(
            "--read-only",
            help="Declare that this token only has read scopes (shown as can_write: false).",
        ),
    ] = False,
    can_write: Annotated[
        bool,
        typer.Option(
            "--can-write",
            help="Declare that this token may write (shown as can_write: true). Not verified.",
        ),
    ] = False,
    token_file: Annotated[
        Path | None,
        typer.Option(
            "--token-file",
            help="Read the API token from this file, store it in the keyring, delete the file.",
        ),
    ] = None,
) -> None:
    """Create or update a profile and store its API token in the OS keyring."""
    options: GlobalOptions = ctx.obj
    if token_stdin and token_file:
        raise ConfigError("Use either --token-stdin or --token-file, not both.")
    if read_only and can_write:
        raise ConfigError("Use either --read-only or --can-write, not both.")
    if token_stdin and not (site and email):
        raise ConfigError("With --token-stdin, --site and --email are required (no prompting).")

    require_keyring()  # fail before any prompt if the token could not be stored
    site = site or _ask("Jira site (e.g. example.atlassian.net)")
    email = email or _ask("Atlassian account email")
    if mode is AuthMode.SCOPED and not cloud_id:
        # Scoped tokens are called through api.atlassian.com/ex/jira/<cloudId>.
        cloud_id = discover_cloud_id(normalize_site(site))
        echo_err(f"Found the Cloud ID of {normalize_site(site)}: {cloud_id}")

    name = options.profile or os.environ.get(PROFILE_ENV_VAR) or DEFAULT_PROFILE_NAME
    previous = load_config().jira.get(name)
    if previous is not None:
        echo_err(
            f"Note: profile {name!r} already exists; it will be replaced (site, email, mode "
            "and token). Use --profile/-p NAME to create a different one."
        )
    # Field ids belong to a site: keep the names only when logging in to the same one.
    keep_fields = previous is not None and previous.site == normalize_site(site)
    profile = JiraProfile(
        fields=previous.fields if previous and keep_fields else {},
        site=normalize_site(site),
        email=email.strip(),
        mode=mode,
        access="read" if read_only else "write" if can_write else None,
        cloud_id=cloud_id,
    )
    if token_file is not None:
        token_file = token_file.expanduser()  # '~' is not expanded by every shell
        token = _read_token_file(token_file)
    elif token_stdin:
        token = sys.stdin.read()
    else:
        token = _ask("API token", hide_input=True)
    token = token.strip()
    if not token:
        raise ConfigError("The API token is empty. Nothing was saved.")
    if any(char.isspace() for char in token):
        raise ConfigError(
            "The API token contains spaces or line breaks; it must be the token only. "
            "Nothing was saved."
        )
    if not _TOKEN_CHARS.fullmatch(token):
        raise ConfigError(
            "The API token contains characters an API token does not have (e.g. ':'). Copy "
            "only the token: copying a whole chat message can add its time, like '12:34'. "
            "Nothing was saved."
        )

    save_jira_token(name, token)  # fails before touching the config if no keyring
    config = load_config()
    config.jira[name] = profile
    config.default_profile = config.default_profile or name
    path = save_config(config)
    echo_err(f"Profile {name!r} saved to {path}. Token stored in the OS keyring.")
    if mode is AuthMode.SCOPED and token_works_on_site(profile.site, profile.email, token):
        if read_only:
            config.jira[name] = replace(profile, access=None)
            save_config(config)
            echo_err("Warning: --read-only was not recorded, because this token is not limited.")
        echo_err(
            f"Warning: this token also works directly on https://{profile.site}, so it is a "
            "classic (unscoped) API token: it can do everything your account can, and "
            "--mode scoped does not limit it. For a read-only profile, create one with "
            "'Create API token with scopes' and log in again."
        )
    if token_file is not None:
        _delete_token_file(token_file)


def _ask(question: str, hide_input: bool = False) -> str:
    """Prompt; when there is no terminal to answer, say what to do instead of 'Aborted.'."""
    try:
        return str(typer.prompt(question, hide_input=hide_input))
    except typer.Abort:
        if sys.stdin.isatty():
            raise
        raise ConfigError(
            "No interactive terminal to ask for the site, email and token. Pass --site and "
            "--email together with --token-file (or --token-stdin), or run this in a terminal."
        ) from None


def _read_token_file(path: Path) -> str:
    """Return the file's content. ``utf-8-sig`` drops the BOM some Windows editors add."""
    try:
        return path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        raise ConfigError(f"Token file not found: {path}") from None
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigError(f"Cannot read token file {path} ({type(exc).__name__}).") from None


def _delete_token_file(path: Path) -> None:
    """Remove the plaintext copy once the token is safely in the keyring."""
    try:
        path.unlink()
    except OSError as exc:
        echo_err(f"Warning: could not delete {path} ({type(exc).__name__}). Delete it yourself.")
    else:
        echo_err(f"Deleted {path}; the token now lives only in the OS keyring.")


@app.command()
def status(
    ctx: typer.Context,
    check: Annotated[
        bool,
        typer.Option(
            "--check", help="Also ask Jira who the token belongs to (tests site, email, token)."
        ),
    ] = False,
) -> None:
    """Show the selected profile and where its token comes from (never the token)."""
    options: GlobalOptions = ctx.obj
    name, profile = selected_profile(options.profile)
    record: dict[str, object] = {
        "profile": name,
        "site": profile.site,
        "email": profile.email,
        "mode": str(profile.mode),
        "cloud_id": profile.cloud_id,
        "token_source": jira_token_source(name),
        "config_path": str(default_config_path()),
    }
    can_write, source = profile.write_access()
    record.update(can_write=can_write, can_write_source=source)
    if check:
        # Live check: GET /rest/api/3/myself. Errors keep their exit codes (4 auth, 6 network).
        with open_client(name, profile) as client:
            user = jira_service.get_current_user(client)
        record.update(check="ok", account_id=user.account_id, display_name=user.display_name)
    emit(record, resolve_format(options.format))
    skill_version = installed_skill_version()
    if skill_version is not None and skill_version != __version__:
        echo_err(
            f"Note: the installed atl-jira skill is from atl {skill_version}, this is atl "
            f"{__version__}. Update it with 'atl setup claude-skill --force'."
        )


@app.command()
def logout(ctx: typer.Context) -> None:
    """Delete the selected profile and its stored API token."""
    options: GlobalOptions = ctx.obj
    config = load_config()
    name = resolve_profile_name(options.profile, config)
    get_jira_profile(name, config)  # error if unknown

    try:
        delete_jira_token(name)
    except ConfigError as exc:
        echo_err(f"Warning: {exc}")
    del config.jira[name]
    if config.default_profile == name:
        config.default_profile = None
    save_config(config)
    echo_err(f"Profile {name!r} removed.")
    if os.environ.get(JIRA_TOKEN_ENV_VAR):
        echo_err(f"Note: {JIRA_TOKEN_ENV_VAR} is still set in your environment.")
