"""``httpx`` auth flow that authenticates MCP requests to Integral Core with OAuth.

After the browser OAuth connect (see :mod:`jvagent.action.mcp_oauth.endpoints`),
Core issues an OAuth 2.1 access token scoped to the signed-in user.  The mounted
``/api/mcp`` endpoint accepts it as ``Authorization: Bearer <token>`` — the same
contract Core's resource-server auth middleware applies to any ``auth=True``
endpoint (``accept_oauth_bearer=True``).

``IntegralOAuthAuth`` loads the stored access token for a server/account, quietly
refreshes it when (near) expired, and stamps every request with the bearer.  An
optional ``X-Integral-Scope: ws:<id>`` header pins the workspace; Core honours it
only when the token's principal is a member, otherwise it fails closed to the
user's own default workspace.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, AsyncGenerator, Dict, Optional, Tuple

import httpx2 as httpx

from jvagent.action.mcp.redirect_trust import (
    is_trusted_url,
    make_redirect_validator,
    origin_of,
    strip_authorization_headers,
)
from jvagent.action.mcp_oauth.integral_provider import (
    DEFAULT_ACCOUNT,
    INTEGRAL_SERVER,
    INTEGRAL_SERVICE,
    discover_authorization_server,
    join_scopes,
    normalize_token_payload,
    payload_is_expired,
    refresh_access_token,
    resolve_mcp_url,
    resolve_scope,
)

logger = logging.getLogger(__name__)

DEFAULT_CONNECT_TIMEOUT = 10.0
DEFAULT_READ_TIMEOUT = 60.0


class IntegralOAuthNotConnectedError(RuntimeError):
    """Raised when no OAuth token is stored for the server/account."""


async def _load_token_node(
    server_name: str, account_name: str, owner_agent_id: str
) -> Tuple[Any, Optional[Dict[str, Any]]]:
    """Return ``(node, payload)`` for the stored token, or ``(None, None)``.

    Tolerates both storage shapes: a flat payload, and one nested under
    ``service_tokens`` (the shape ``apply_service_rebind`` writes).
    """
    import json

    from jvspatial.core.context import GraphContext
    from jvspatial.db import get_database_manager

    from jvagent.action.mcp_oauth.mcp_oauth_node import MCPOAuthToken

    if not owner_agent_id:
        raise IntegralOAuthNotConnectedError("Integral OAuth requires an owning agent")
    manager = get_database_manager()
    db = manager.get_database()
    ctx = GraphContext(db)
    nodes = await ctx.find_nodes(
        MCPOAuthToken,
        {
            "context.server_name": server_name,
            "context.account_name": account_name,
            "context.owner_agent_id": owner_agent_id,
        },
    )
    if len(nodes) > 1:
        raise IntegralOAuthNotConnectedError(
            "Multiple Integral OAuth credentials match this agent and account"
        )
    if not nodes:
        return None, None
    node = nodes[0]
    if not node.token_json:
        return node, None
    try:
        payload = json.loads(node.token_json)
    except Exception:
        return node, None
    if not isinstance(payload, dict):
        return node, None
    return node, _flatten_service_tokens(payload)


def _flatten_service_tokens(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Return a flat view of a token payload, unwrapping ``service_tokens``."""
    services = payload.get("mcp_services")
    if "mcp_services" in payload and (
        not isinstance(services, list) or INTEGRAL_SERVICE not in services
    ):
        return {}
    st = payload.get("service_tokens")
    if isinstance(st, dict):
        blob = st.get(INTEGRAL_SERVICE)
        return dict(blob) if isinstance(blob, dict) else {}
    return payload


async def _save_token_payload(node: Any, payload: Dict[str, Any]) -> None:
    import json

    from jvspatial import flush_deferred_entities

    stored = json.loads(node.token_json or "{}")
    if isinstance(stored.get("service_tokens"), dict):
        stored["service_tokens"][INTEGRAL_SERVICE] = payload
        payload = stored
    node.token_json = json.dumps(payload)
    node.updated = datetime.now(timezone.utc)
    await node.save()
    await flush_deferred_entities(node, strict=True)


class IntegralOAuthAuth(httpx.Auth):
    """Bears the stored Integral OAuth access token, refreshing when stale."""

    requires_request_body = False
    requires_response_body = False

    def __init__(
        self,
        *,
        owner_agent_id: str = "",
        server_name: str = INTEGRAL_SERVER,
        account_name: str = DEFAULT_ACCOUNT,
        scope_id: str = "",
        scope: str = "",
        issuer: str = "",
        mcp_url: str = "",
    ) -> None:
        self._owner_agent_id = owner_agent_id
        self._server_name = server_name
        self._account_name = account_name or DEFAULT_ACCOUNT
        self._scope_id = (scope_id or "").strip()
        self._scope = (scope or "").strip()
        self._issuer = (issuer or "").strip()
        self._mcp_url = (mcp_url or "").strip()

    def _token_origin_matches(self, payload: Dict[str, Any]) -> bool:
        """True when the stored token was issued by the configured Core origin."""
        token_origin = origin_of(str(payload.get("token_uri") or ""))
        resource = origin_of(resolve_mcp_url(self._mcp_url))
        bound = payload.get("resource_url")
        if bound and origin_of(str(bound)) != resource:
            return False
        expected = origin_of(self._issuer) if self._issuer else resource
        return (
            token_origin is not None
            and token_origin == expected
            and (bool(bound) or token_origin == resource)
        )

    async def _valid_token(self) -> str:
        from jvagent.core.async_locks import get_loop_lock

        async with get_loop_lock(
            f"integral-oauth:{self._owner_agent_id}:{self._server_name}:{self._account_name}"
        ):
            node, payload = await _load_token_node(
                self._server_name, self._account_name, self._owner_agent_id
            )
            if payload and not self._token_origin_matches(payload):
                raise IntegralOAuthNotConnectedError(
                    "Stored Integral OAuth token belongs to a different Core "
                    "origin. Reconnect via the agent's MCPs panel."
                )
            if payload and not payload_is_expired(payload):
                token = str(payload.get("access_token") or payload.get("token") or "")
                if token:
                    return token
            if not node or not payload:
                raise IntegralOAuthNotConnectedError(
                    f"No Integral OAuth token stored for "
                    f"{self._server_name}/{self._account_name}. "
                    "Connect via the agent's MCPs panel first."
                )
            return await self._refresh(node, payload)

    async def _refresh(self, node: Any, payload: Dict[str, Any]) -> str:
        refresh_token = str(payload.get("refresh_token") or "")
        client_id = str(payload.get("client_id") or "")
        if not refresh_token:
            raise IntegralOAuthNotConnectedError(
                "Stored Integral token has no refresh_token; reconnect via the "
                "agent's MCPs panel."
            )
        if not client_id:
            raise IntegralOAuthNotConnectedError(
                "Integral OAuth registration is missing; reconnect the account."
            )

        meta = await discover_authorization_server(
            mcp_url=self._mcp_url, issuer=self._issuer
        )
        if origin_of(str(meta.get("token_endpoint") or "")) != origin_of(
            str(payload.get("token_uri") or "")
        ):
            raise IntegralOAuthNotConnectedError(
                "Integral token endpoint origin changed; reconnect the account."
            )
        requested = self._scope or resolve_scope()
        recorded = join_scopes(payload.get("scopes"))
        scope = requested
        if "scopes" in payload:
            desired, previous = set(requested.split()), set(recorded.split())
            if not desired.issubset(previous):
                raise IntegralOAuthNotConnectedError(
                    "Integral OAuth scope changed; reconnect to grant additional scopes."
                )
            # RFC 6749 section 6 retains the original grant when scope is omitted.
            if desired == previous:
                scope = ""
        tokens = await refresh_access_token(
            meta,
            client_id=client_id,
            refresh_token=refresh_token,
            scope=scope,
        )
        new_payload = normalize_token_payload(
            tokens,
            client_id=client_id,
            token_uri=str(meta.get("token_endpoint") or payload.get("token_uri") or ""),
            account_name=self._account_name,
            scope=scope or recorded,
            previous=payload,
        )
        # Preserve display metadata from the original payload.
        for key in ("account_alias", "email", "mcp_services", "type", "resource_url"):
            if payload.get(key) is not None and new_payload.get(key) is None:
                new_payload[key] = payload[key]
        await _save_token_payload(node, new_payload)

        token = str(new_payload.get("access_token") or "")
        if not token:
            raise IntegralOAuthNotConnectedError(
                "Integral token refresh returned no access token."
            )
        logger.info(
            "Refreshed Integral OAuth token for %s/%s",
            self._server_name,
            self._account_name,
        )
        return token

    async def apply_auth(self, request: httpx.Request) -> None:
        """Set the bearer (and optional workspace scope) header on *request*."""
        token = await self._valid_token()
        request.headers["Authorization"] = f"Bearer {token}"
        if self._scope_id:
            request.headers["X-Integral-Scope"] = f"ws:{self._scope_id}"

    async def async_auth_flow(
        self, request: httpx.Request
    ) -> AsyncGenerator[httpx.Request, httpx.Response]:
        await self.apply_auth(request)
        yield request


def _resolve(value: str, env_name: str) -> str:
    import os

    if value:
        return value.strip()
    if env_name:
        return (os.getenv(env_name) or "").strip()
    return ""


def build_integral_oauth_client(
    *,
    owner_agent_id: str = "",
    server_name: str = INTEGRAL_SERVER,
    account: str = "",
    account_env: str = "INTEGRAL_MCP_ACCOUNT",
    scope_id: str = "",
    scope_id_env: str = "INTEGRAL_MCP_WORKSPACE_ID",
    scope: str = "",
    issuer: str = "",
    issuer_env: str = "INTEGRAL_OAUTH_ISSUER",
    mcp_url: str = "",
    connect_timeout: float = DEFAULT_CONNECT_TIMEOUT,
    read_timeout: float = DEFAULT_READ_TIMEOUT,
    transport: httpx.AsyncBaseTransport | None = None,
) -> httpx.AsyncClient:
    """Build an ``httpx.AsyncClient`` that bears the stored Integral OAuth token."""
    resolved_account = _resolve(account, account_env) or DEFAULT_ACCOUNT
    resolved_scope = _resolve(scope_id, scope_id_env)
    resolved_issuer = _resolve(issuer, issuer_env)
    timeout = httpx.Timeout(
        connect=connect_timeout, read=read_timeout, write=read_timeout, pool=None
    )
    auth = IntegralOAuthAuth(
        owner_agent_id=owner_agent_id,
        server_name=server_name,
        account_name=resolved_account,
        scope_id=resolved_scope,
        scope=scope,
        issuer=resolved_issuer,
        mcp_url=mcp_url,
    )
    trusted = origin_of(resolve_mcp_url(mcp_url))
    if trusted is None:
        raise ValueError("Integral OAuth requires an absolute HTTP(S) resource URL")

    async def _ensure_auth(request: httpx.Request) -> None:
        # httpx strips ``Authorization`` on *cross-origin* redirects and does
        # not re-run a custom Auth flow for that hop. Re-apply the bearer only
        # for the configured MCP origin; never restore it on an untrusted hop.
        url = str(request.url)
        if trusted is not None and not is_trusted_url(url, trusted):
            strip_authorization_headers(request)
            return
        if "authorization" in request.headers:
            return
        if trusted is None:
            # Without a configured mcp_url we cannot safely re-attach credentials.
            return
        await auth.apply_auth(request)

    kwargs: dict = {
        "auth": auth,
        "timeout": timeout,
        # The MCP SDK raises on any 3xx, so follow same-origin redirects;
        # untrusted targets are rejected by the response hook.
        "follow_redirects": True,
        "event_hooks": {
            "request": [_ensure_auth],
            "response": [make_redirect_validator(trusted)],
        },
    }
    if transport is not None:
        kwargs["transport"] = transport
    return httpx.AsyncClient(**kwargs)
