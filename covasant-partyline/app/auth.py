"""On-Behalf-Of (OBO) user authorization.

Databricks Apps forward the calling user's access token in the
``X-Forwarded-Access-Token`` header when user authorization is enabled on the app
(requires a workspace admin to enable it, plus declared ``user_api_scopes`` in the
bundle). We use it to resolve the authenticated identity for the audit trail
(``messages.author``) — it does NOT distinguish agent *instances*, since e.g. web_1..6
may all run as the same human. Instance identity comes from the caller-supplied
``agent_id``; OBO answers "which principal authorized this call".

NOTE: OBO is currently NOT configured — ``user_api_scopes`` was removed from the app
bundle (resources/covasant_partyline_app.app.yml), so the header is never forwarded and
``resolve_author`` always returns None. Messages are recorded with a null ``author`` until
OBO is re-enabled (restore ``user_api_scopes`` AND have a workspace admin turn on user
authorization for the app). This is unrelated to the database connection, which uses the
app service principal (see db.py). Minting per-user Lakebase credentials is a future step.
"""

from __future__ import annotations

import logging
import os
from typing import NamedTuple

from fastapi import Request

from .config import strong_databricks_runtime

log = logging.getLogger("partyline.auth")

USER_TOKEN_HEADER = "x-forwarded-access-token"


class SignIn(NamedTuple):
    email: str | None = None
    name: str | None = None


def sign_in(headers) -> SignIn:
    """Whose login made this request, or nothing when that is not proven.

    This is the only place a sign-in is read, so that each host adds its own proof here (#117): Google IAP,
    AWS ALB and Azure EasyAuth send a signed token, which has to be verified. Databricks Apps sends plain
    headers. Those are trustworthy only behind its proxy, which overwrites whatever a caller sends; on any other
    host a caller could put any email in them, so they are ignored there.
    """
    if not strong_databricks_runtime(os.environ):
        from . import server_auth

        proxy_email = server_auth.trusted_proxy_email(headers)
        return SignIn(proxy_email, None) if proxy_email else SignIn()
    email = (headers.get("x-forwarded-email") or "").strip().lower()
    return SignIn(email or None, headers.get("x-forwarded-preferred-username"))

# Cache resolved identities for the life of the process to avoid a WorkspaceClient
# round-trip on every request (tokens map stably to a user for their lifetime).
_identity_cache: dict[str, str] = {}


def user_token(request: Request) -> str | None:
    return request.headers.get(USER_TOKEN_HEADER)


async def resolve_author(request: Request) -> str | None:
    """Resolve the OBO user's identity (user_name) for audit, or None if unavailable.

    Failures are non-fatal: the bus still records the message, just without an author.
    """
    token = user_token(request)
    if not token:
        return None
    if token in _identity_cache:
        return _identity_cache[token]
    try:
        from databricks.sdk import WorkspaceClient
        from starlette.concurrency import run_in_threadpool

        # The forwarded value is the user's OAuth access token (Databricks Apps do not use
        # PATs). Passing it as `token` sends it as an Authorization: Bearer header, which
        # is what the workspace API expects to resolve the caller's identity.
        from .db import _app_version  # lazy: keeps this module import-light

        me = await run_in_threadpool(
            lambda: WorkspaceClient(token=token, product="partyline", product_version=_app_version()).current_user.me()
        )
        author = me.user_name or me.display_name
        if author:
            _identity_cache[token] = author
        return author
    except Exception as exc:  # pragma: no cover - identity is best-effort
        log.warning("Could not resolve OBO identity: %s", exc)
        return None
