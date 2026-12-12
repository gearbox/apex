"""Small staging-only OAuth authorization server for the MCP experiment."""

from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import re
import secrets
import time
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

import structlog
from litestar import Request, Response, get, post
from litestar.exceptions import SerializationException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.config import get_settings
from src.core.redis import get_operational_redis_client
from src.db.models.user import User

logger = structlog.get_logger(__name__)
SCOPE = "studio:read"
MAX_CLIENT_NAME_LENGTH = 128
DENIED_SCHEMES = {
    "javascript",
    "data",
    "file",
    "vbscript",
    "about",
    "blob",
    "filesystem",
    "ws",
    "wss",
    "ftp",
}


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def key(kind: str, value: str) -> str:
    return f"mcp_spike:{kind}:{digest(value)}"


def valid_redirect(uri: str) -> bool:
    try:
        # urlsplit otherwise strips some control characters before parsing.
        if "#" in uri or any(ord(char) <= 32 or ord(char) == 127 for char in uri):
            return False
        p = urlsplit(uri)
        if p.fragment or p.username is not None or p.password is not None or not p.scheme:
            return False
        _ = p.port
        if p.scheme == "https":
            return bool(p.hostname)
        if p.scheme == "http":
            return p.hostname in {"localhost", "127.0.0.1"}
        return bool(
            re.fullmatch(r"[a-z][a-z0-9+.-]*", p.scheme)
            and p.scheme not in DENIED_SCHEMES
            and (p.netloc or p.path)
            and (not p.netloc or p.hostname)
        )
    except ValueError:
        return False


def redirect_matches(registered: str, actual: str) -> bool:
    if registered == actual:
        return True
    if not valid_redirect(actual):
        return False
    a, b = urlsplit(registered), urlsplit(actual)
    return bool(
        a.scheme == b.scheme == "http"
        and a.hostname in {"localhost", "127.0.0.1"}
        and a.hostname == b.hostname
        and a.path == b.path
        and a.query == b.query
    )


def redirect_to(uri: str, params: dict[str, str]) -> Response[Any]:
    p = urlsplit(uri)
    query = p.query + ("&" if p.query else "") + urlencode(params)
    return Response(
        content=None,
        status_code=302,
        headers={"Location": urlunsplit((p.scheme, p.netloc, p.path, query, ""))},
    )


def error(name: str = "invalid_request") -> Response[Any]:
    return Response({"error": name}, status_code=400, headers={"Cache-Control": "no-store"})


def reject(event_reason: str, **values: object) -> Response[Any]:
    error_name = values.pop("error_name", "invalid_request")
    logger.info("mcp_spike.rejected", reason=event_reason, **values)
    return error(str(error_name))


async def form(request: Request[Any, Any, Any]) -> dict[str, str]:
    body = (await request.body()).decode("utf-8", errors="replace")
    return {k: v[-1] for k, v in parse_qs(body, keep_blank_values=True).items()}


async def load(kind: str, value: str) -> dict[str, Any] | None:
    raw = await get_operational_redis_client().get(key(kind, value))
    return json.loads(raw) if raw else None


async def save(kind: str, value: str, data: dict[str, Any], ttl: int) -> None:
    await get_operational_redis_client().set(key(kind, value), json.dumps(data), ex=ttl)


@get(
    ["/.well-known/oauth-protected-resource/mcp", "/.well-known/oauth-protected-resource"],
    include_in_schema=False,
)
async def protected_resource() -> dict[str, Any]:
    s = get_settings()
    return {
        "resource": s.mcp_spike_public_url,
        "authorization_servers": [s.mcp_spike_issuer],
        "scopes_supported": [SCOPE],
        "bearer_methods_supported": ["header"],
    }


@get("/.well-known/oauth-authorization-server", include_in_schema=False)
async def authorization_server() -> dict[str, Any]:
    issuer = get_settings().mcp_spike_issuer
    return {
        "issuer": issuer,
        "authorization_endpoint": issuer + "/oauth/authorize",
        "token_endpoint": issuer + "/oauth/token",
        "registration_endpoint": issuer + "/oauth/register",
        "revocation_endpoint": issuer + "/oauth/revoke",
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": ["none"],
        "scopes_supported": [SCOPE],
    }


@get("/.well-known/openid-configuration", include_in_schema=False)
async def openid_configuration() -> Response[Any]:
    return Response(None, status_code=404)


@post("/oauth/register", include_in_schema=False, status_code=201)
async def register(request: Request[Any, Any, Any]) -> Response[Any]:
    try:
        data = await request.json()
    except (ValueError, UnicodeDecodeError, SerializationException):
        return reject("body_not_json", path=request.url.path, error_name="invalid_client_metadata")
    if not isinstance(data, dict):
        return reject(
            "body_not_object", path=request.url.path, error_name="invalid_client_metadata"
        )
    redirects = data.get("redirect_uris")

    def metadata_string(field: str) -> str | None:
        value = data.get(field)
        return value if isinstance(value, str) else None

    def metadata_strings(field: str) -> list[str] | None:
        value = data.get(field)
        return (
            [item for item in value if isinstance(item, str)] if isinstance(value, list) else None
        )

    values = {
        "path": request.url.path,
        "fields": sorted(data),
        "redirect_uris": [
            {
                "uri": uri if isinstance(uri, str) else None,
                "valid": isinstance(uri, str) and valid_redirect(uri),
            }
            for uri in redirects
        ]
        if isinstance(redirects, list)
        else [],
        "token_endpoint_auth_method": metadata_string("token_endpoint_auth_method"),
        "grant_types": metadata_strings("grant_types"),
        "response_types": metadata_strings("response_types"),
        "scope": metadata_string("scope"),
        "client_name_length": len(data["client_name"])
        if isinstance(data.get("client_name"), str)
        else None,
    }
    if (
        not isinstance(redirects, list)
        or not 1 <= len(redirects) <= 5
        or not all(isinstance(x, str) and valid_redirect(x) for x in redirects)
    ):
        return reject("redirect_uris_invalid", error_name="invalid_redirect_uri", **values)
    if data.get("token_endpoint_auth_method", "none") != "none":
        return reject("auth_method_unsupported", error_name="invalid_client_metadata", **values)
    name = data.get("client_name")
    if name is not None and (not isinstance(name, str) or len(name) > MAX_CLIENT_NAME_LENGTH):
        return reject("client_name_invalid", error_name="invalid_client_metadata", **values)
    client_id = secrets.token_urlsafe(32)
    client = {
        **data,
        "client_id": client_id,
        "client_id_issued_at": int(time.time()),
        "token_endpoint_auth_method": "none",
    }
    await save("client", client_id, client, 86400)
    # Known metadata only; arbitrary client-supplied fields can contain credentials.
    logger.info(
        "mcp_spike.registration",
        fields=list(data),
        redirect_uris=redirects,
        client_name_length=len(name) if isinstance(name, str) else None,
        grant_types=metadata_strings("grant_types"),
        scope=metadata_string("scope"),
        token_endpoint_auth_method=metadata_string("token_endpoint_auth_method"),
    )
    return Response(client, status_code=201)


def consent(pending: str, data: dict[str, Any], wrong: bool = False) -> Response[Any]:
    name = html.escape(str(data.get("client_name", "Unknown client")))
    parsed = urlsplit(data["redirect_uri"])
    host = html.escape(
        (parsed.hostname or "") if parsed.scheme in {"http", "https"} else parsed.scheme
    )
    scope = html.escape(data["scope"])
    content = f"<h1>Authorize {name} (unverified)</h1><p>Redirect: {host}</p><p>Scope: {scope}</p>"
    if wrong:
        content += "<p>Incorrect secret.</p>"
    content += f'<form method="post" action="/oauth/authorize/decision"><input type="hidden" name="pending" value="{html.escape(pending, quote=True)}"><input type="password" name="secret" required><button name="decision" value="approve">Approve</button><button name="decision" value="deny" formnovalidate>Deny</button></form>'
    return Response(content, media_type="text/html", headers={"Cache-Control": "no-store"})


@get("/oauth/authorize", include_in_schema=False)
async def authorize(request: Request[Any, Any, Any]) -> Response[Any]:
    q = request.query_params
    client_id, uri = q.get("client_id", ""), q.get("redirect_uri", "")
    challenge, resource = q.get("code_challenge", ""), q.get("resource", "")
    scope_requested = q.get("scope")
    values = {
        "path": request.url.path,
        "response_type": q.get("response_type"),
        "code_challenge_method": q.get("code_challenge_method"),
        "challenge_length": len(challenge),
        "resource": resource,
        "scope": scope_requested,
        "redirect_uri": uri,
    }
    client = await load("client", client_id)
    if not client:
        return reject("client_unknown", **values)
    if not any(redirect_matches(r, uri) for r in client["redirect_uris"]):
        return reject("redirect_mismatch", **values)
    if q.get("response_type") != "code":
        return reject("response_type", **values)
    if q.get("code_challenge_method") != "S256":
        return reject("pkce_method", **values)
    if not re.fullmatch(r"[A-Za-z0-9_-]{43}", challenge):
        return reject("pkce_challenge_shape", **values)
    if resource and resource != get_settings().mcp_spike_public_url:
        return reject("resource_mismatch", **values)
    pending = secrets.token_urlsafe(32)
    data = {
        "client_id": client_id,
        "client_name": client.get("client_name", "Unknown client"),
        "redirect_uri": uri,
        "challenge": challenge,
        "resource": resource or get_settings().mcp_spike_public_url,
        "scope": SCOPE,
        "state": q.get("state", ""),
    }
    await save("pending", pending, data, 600)
    logger.info(
        "mcp_spike.authorize",
        resource_present=bool(resource),
        scope_requested=scope_requested,
        state_present="state" in q,
    )
    return consent(pending, data)


@post("/oauth/authorize/decision", include_in_schema=False, status_code=200)
async def decision(request: Request[Any, Any, Any], session: AsyncSession) -> Response[Any]:
    fields = await form(request)
    pending = fields.get("pending", "")
    data = await load("pending", pending)
    if not data:
        return reject("pending_unknown", path=request.url.path)
    if fields.get("decision") == "deny":
        await get_operational_redis_client().delete(key("pending", pending))
        return redirect_to(data["redirect_uri"], {"error": "access_denied", "state": data["state"]})
    secret = get_settings().mcp_spike_approve_secret
    if (
        fields.get("decision") != "approve"
        or not secret
        or not hmac.compare_digest(fields.get("secret", "").encode(), secret.encode())
    ):
        return consent(pending, data, wrong=True)
    user = (
        await session.execute(
            select(User).where(
                User.product_id == "synthara",
                User.email == get_settings().mcp_spike_user_email,
                User.is_active.is_(True),
            )
        )
    ).scalar_one_or_none()
    if not user:
        return reject("user_not_found", path=request.url.path)
    raw = await get_operational_redis_client().getdel(key("pending", pending))
    if not raw:
        return reject("pending_unknown", path=request.url.path)
    code = secrets.token_urlsafe(32)
    data["user_id"] = str(user.id)
    await save("code", code, data, 60)
    return redirect_to(
        data["redirect_uri"],
        {"code": code, "state": data["state"], "iss": get_settings().mcp_spike_issuer},
    )


@post("/oauth/token", include_in_schema=False, status_code=200)
async def token(request: Request[Any, Any, Any]) -> Response[Any]:
    start = time.perf_counter()
    fields = await form(request)
    grant = fields.get("grant_type", "")
    try:
        return await exchange(fields)
    finally:
        logger.info(
            "mcp_spike.token",
            grant_type=grant if grant in {"authorization_code", "refresh_token"} else "other",
            parameters=sorted(fields),
            duration_ms=round((time.perf_counter() - start) * 1000, 2),
        )


async def exchange(fields: dict[str, str]) -> Response[Any]:
    grant = fields.get("grant_type", "")
    redis = get_operational_redis_client()
    kind = (
        "code" if grant == "authorization_code" else "refresh" if grant == "refresh_token" else ""
    )
    values = {
        "path": "/oauth/token",
        "grant_type": grant,
        "resource": fields.get("resource"),
        "redirect_uri": fields.get("redirect_uri"),
        "client_id_present": bool(fields.get("client_id")),
        "parameters": sorted(fields),
    }
    if not kind:
        return reject("grant_unsupported", error_name="unsupported_grant_type", **values)
    presented = fields.get("code" if kind == "code" else "refresh_token", "")
    data = await load(kind, presented)
    if not data:
        return reject("grant_unknown", error_name="invalid_grant", **values)
    if data["client_id"] != fields.get("client_id"):
        return reject("client_mismatch", error_name="invalid_grant", **values)
    if fields.get("resource") and fields["resource"] != data["resource"]:
        return reject("resource_mismatch", error_name="invalid_grant", **values)
    if kind == "code":
        verifier = fields.get("code_verifier", "")
        challenge = (
            base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
            .decode()
            .rstrip("=")
        )
        if fields.get("redirect_uri") != data["redirect_uri"]:
            return reject("redirect_mismatch", error_name="invalid_grant", **values)
        if not re.fullmatch(r"[A-Za-z0-9._~-]{43,128}", verifier):
            return reject("verifier_shape", error_name="invalid_grant", **values)
        if not hmac.compare_digest(challenge, data["challenge"]):
            return reject("pkce_failed", error_name="invalid_grant", **values)
    # GETDEL makes code consumption and refresh rotation single-use across workers.
    if not await redis.getdel(key(kind, presented)):
        return reject("already_used", error_name="invalid_grant", **values)
    family = data.get("family") or secrets.token_urlsafe(32)
    data["family"] = family
    if await redis.get(key("revoked", family)):
        return reject("family_revoked", error_name="invalid_grant", **values)
    access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    ttl = get_settings().mcp_spike_access_ttl_seconds
    await save("access", access, data, ttl)
    await save("refresh", refresh, data, 30 * 86400)
    return Response(
        {
            "access_token": access,
            "token_type": "Bearer",
            "expires_in": ttl,
            "refresh_token": refresh,
            "scope": data["scope"],
        },
        headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
    )


@post("/oauth/revoke", include_in_schema=False, status_code=200)
async def revoke(request: Request[Any, Any, Any]) -> Response[Any]:
    fields = await form(request)
    presented = fields.get("token", "")
    data = await load("refresh", presented) or await load("access", presented)
    if data and data.get("client_id") == fields.get("client_id"):
        await save("revoked", data["family"], {"revoked": True}, 30 * 86400)
    logger.info("mcp_spike.revoke", parameters=sorted(fields))
    return Response(None, status_code=200, headers={"Cache-Control": "no-store"})


routes = [
    protected_resource,
    authorization_server,
    openid_configuration,
    register,
    authorize,
    decision,
    token,
    revoke,
]
