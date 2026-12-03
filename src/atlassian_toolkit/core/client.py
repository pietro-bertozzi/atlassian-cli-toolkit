"""HTTP client for the Jira Cloud REST API.

Responsibilities: base URL per auth mode, Basic auth, timeouts, retries, error mapping.
Nothing outside this module needs to know whether the profile is ``classic`` or ``scoped``.

Retry policy, following Atlassian's rate-limiting guidance
(https://developer.atlassian.com/cloud/jira/platform/rate-limiting/):

* 429 is retried only when the response carries ``Retry-After`` (the request was not
  processed, so this is safe for every method).
* Idempotent requests (GET, PUT): 502 / 503 / 504 and network errors are also retried with
  exponential backoff.
* Non-idempotent requests (POST: add a comment, transition an issue) are never retried on
  network errors or 5xx, because Jira may already have applied them: retrying could post the
  same comment twice. The error says so, so the user can check before trying again.
* Delay = max(Retry-After, base * 2**attempt) with 0.7-1.3x jitter, capped.

Logging never includes headers, so the ``Authorization`` header cannot leak.
"""

from __future__ import annotations

import logging
import random
import re
import time
from collections.abc import Callable
from types import TracebackType
from typing import Any

import httpx

from atlassian_toolkit import __version__
from atlassian_toolkit.core.config import JiraProfile
from atlassian_toolkit.core.errors import ApiError, AuthError, ConfigError, NotFoundError

logger = logging.getLogger("atl.http")

SCOPED_BASE_URL = "https://api.atlassian.com/ex/jira"
DEFAULT_TIMEOUT = 30.0
DEFAULT_MAX_RETRIES = 3
BASE_DELAY = 2.0
MAX_WAIT = 60.0
RETRYABLE_SERVER_ERRORS = frozenset({502, 503, 504})
MAX_ERROR_DETAIL = 300


def base_url_for(profile: JiraProfile) -> str:
    """Return the API base URL for a profile (the only place that depends on the auth mode)."""
    if profile.mode == "scoped":
        return f"{SCOPED_BASE_URL}/{profile.cloud_id}"
    return f"https://{profile.site}"


class JiraClient:
    """Small synchronous client for Jira Cloud. Use as a context manager."""

    def __init__(
        self,
        profile: JiraProfile,
        token: str,
        *,
        transport: httpx.BaseTransport | None = None,
        timeout: float = DEFAULT_TIMEOUT,
        max_retries: int = DEFAULT_MAX_RETRIES,
        sleep: Callable[[float], None] = time.sleep,
        jitter: Callable[[], float] = lambda: random.uniform(0.7, 1.3),
    ) -> None:
        self._base_url = base_url_for(profile)
        self._max_retries = max_retries
        self._sleep = sleep
        self._jitter = jitter
        self._http = httpx.Client(
            auth=httpx.BasicAuth(profile.email, token),
            headers={"Accept": "application/json", "User-Agent": f"atl/{__version__}"},
            timeout=timeout,
            transport=transport,
        )

    def __enter__(self) -> JiraClient:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        """Release the underlying connection pool."""
        self._http.close()

    def get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        """GET ``path`` (e.g. ``/rest/api/3/myself``) and return the decoded JSON body."""
        return self._request("GET", path, params=params, idempotent=True)

    def post(self, path: str, body: Any) -> Any:
        """POST a JSON ``body``. Not idempotent: never retried on network errors or 5xx.

        Returns the decoded JSON body, or None for an empty response (e.g. 204).
        """
        return self._request("POST", path, body=body, idempotent=False)

    def put(self, path: str, body: Any) -> Any:
        """PUT a JSON ``body`` (idempotent: same retry policy as GET)."""
        return self._request("PUT", path, body=body, idempotent=True)

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        body: Any = None,
        idempotent: bool,
    ) -> Any:
        url = f"{self._base_url}{path}"
        json_body = {} if body is None else {"json": body}
        for attempt in range(self._max_retries + 1):
            last_attempt = attempt == self._max_retries
            try:
                response = self._http.request(method, url, params=params, **json_body)
            except httpx.TransportError as exc:
                if not idempotent:
                    raise ApiError(
                        f"Network error calling Jira ({type(exc).__name__}). The change may or "
                        "may not have been applied: check in Jira before trying again."
                    ) from exc
                if last_attempt:
                    raise ApiError(
                        f"Network error calling Jira ({type(exc).__name__}). "
                        "Check your connection and the site name."
                    ) from exc
                self._backoff(attempt, None, f"network error {type(exc).__name__}")
                continue

            # Never log bodies or headers: they may hold content or credentials.
            logger.debug("%s %s -> %s", method, url, response.status_code)
            status = response.status_code
            retry_after = _parse_retry_after(response)
            if not last_attempt and _should_retry(status, retry_after, idempotent):
                self._backoff(attempt, retry_after, f"HTTP {status}")
                continue
            if not idempotent and status in RETRYABLE_SERVER_ERRORS:
                raise ApiError(
                    f"Jira returned HTTP {status}. The change may or may not have been applied: "
                    f"check in Jira before trying again.{_detail(response)}"
                )
            return self._handle(response)
        raise AssertionError("unreachable")  # pragma: no cover

    def _backoff(self, attempt: int, retry_after: float | None, reason: str) -> None:
        delay = max(retry_after or 0.0, BASE_DELAY * 2**attempt) * self._jitter()
        delay = min(delay, MAX_WAIT)
        logger.info("Retrying in %.1fs (%s)", delay, reason)
        self._sleep(delay)

    @staticmethod
    def _handle(response: httpx.Response) -> Any:
        status = response.status_code
        if status == 401 and "scope does not match" in response.text.casefold():
            # Scoped tokens: Atlassian answers a missing scope with 401, not 403.
            raise AuthError(
                "Access denied (HTTP 401, scope does not match): this API token does not have "
                "the scope this command needs. Write commands need 'write:jira-work'; reads need "
                "'read:jira-work' (and 'read:jira-user' for users); boards, sprints and backlog "
                "need Jira Software scopes. Create a token with the needed scopes and run "
                "'atl auth login'."
            )
        if status == 401:
            raise AuthError(
                "Authentication failed (HTTP 401): the API token may be expired or revoked, "
                "or the email does not match it. Create a new token and run 'atl auth login'."
            )
        if status == 403:
            raise AuthError(
                "Access denied (HTTP 403): the account or token scopes lack permission for "
                f"this resource.{_detail(response)}"
            )
        if status == 404:
            raise NotFoundError(f"Not found (HTTP 404).{_detail(response)}")
        if status == 429:
            raise ApiError("Rate limited by Jira (HTTP 429). Try again later.")
        if status >= 400:
            raise ApiError(f"Jira returned HTTP {status}.{_detail(response)}", status=status)
        if not response.content:
            return None  # e.g. 204 No Content after a transition or an assignment
        try:
            return response.json()
        except ValueError as exc:
            raise ApiError("Jira returned a response that is not valid JSON.") from exc


def _should_retry(status: int, retry_after: float | None, idempotent: bool) -> bool:
    if status == 429:
        return retry_after is not None and retry_after <= MAX_WAIT
    return idempotent and status in RETRYABLE_SERVER_ERRORS


def _parse_retry_after(response: httpx.Response) -> float | None:
    """Parse ``Retry-After`` given in seconds; HTTP-date values are ignored."""
    value = response.headers.get("Retry-After")
    if value is None:
        return None
    try:
        return max(float(value), 0.0)
    except ValueError:
        return None


def _detail(response: httpx.Response) -> str:
    """Extract Jira's error messages (if any) from an error body, truncated."""
    try:
        body = response.json()
    except ValueError:
        return ""
    if not isinstance(body, dict):
        return ""
    parts: list[str] = [str(m) for m in body.get("errorMessages") or []]
    errors = body.get("errors")
    if isinstance(errors, dict):
        parts.extend(f"{key}: {value}" for key, value in errors.items())
    if not parts:
        return ""
    text = "; ".join(parts)
    if len(text) > MAX_ERROR_DETAIL:
        text = text[:MAX_ERROR_DETAIL] + "..."
    return f" Jira says: {text}"


def token_works_on_site(
    site: str, email: str, token: str, *, transport: httpx.BaseTransport | None = None
) -> bool | None:
    """Whether ``token`` authenticates directly on ``https://<site>`` (``GET /myself``).

    Observed behaviour (not stated in Atlassian's docs): classic tokens work both on the site
    URL and through api.atlassian.com, while scoped tokens are rejected on the site URL. So
    True means the token is a classic, unscoped one. Returns None when the check could not be
    made (network error or an unexpected status). Headers are never logged.
    """
    try:
        with httpx.Client(
            timeout=DEFAULT_TIMEOUT,
            transport=transport,
            auth=httpx.BasicAuth(email, token),
            headers={"Accept": "application/json", "User-Agent": f"atl/{__version__}"},
        ) as http:
            response = http.get(f"https://{site}/rest/api/3/myself")
    except httpx.TransportError:
        return None
    logger.debug("GET https://%s/rest/api/3/myself -> %s", site, response.status_code)
    if response.status_code == 200:
        return True
    if response.status_code in (401, 403):
        return False
    return None


CLOUD_ID_HELP = "https://support.atlassian.com/jira/kb/retrieve-my-atlassian-sites-cloud-id/"
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def discover_cloud_id(site: str, *, transport: httpx.BaseTransport | None = None) -> str:
    """Return the site's Cloud ID from ``https://<site>/_edge/tenant_info``.

    Documented by Atlassian (see ``CLOUD_ID_HELP``): a plain GET that returns
    ``{"cloudId": "..."}``. No credentials are sent. Raises ConfigError with a pointer to the
    manual methods when the lookup fails.
    """
    url = f"https://{site}/_edge/tenant_info"
    hint = f"Pass it with --cloud-id; how to find it: {CLOUD_ID_HELP}"
    try:
        with httpx.Client(
            timeout=DEFAULT_TIMEOUT,
            transport=transport,
            headers={"Accept": "application/json", "User-Agent": f"atl/{__version__}"},
        ) as http:
            response = http.get(url)
    except httpx.TransportError as exc:
        raise ConfigError(
            f"Could not look up the Cloud ID of {site} ({type(exc).__name__}). {hint}"
        ) from exc
    logger.debug("GET %s -> %s", url, response.status_code)
    try:
        cloud_id = response.json().get("cloudId") if response.status_code == 200 else None
    except (ValueError, AttributeError):
        cloud_id = None
    if not isinstance(cloud_id, str) or not _UUID.fullmatch(cloud_id):
        raise ConfigError(
            f"Could not find the Cloud ID of {site} (HTTP {response.status_code}). {hint}"
        )
    return cloud_id
