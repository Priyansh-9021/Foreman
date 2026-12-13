"""Authenticate proxy requests and enforce task ownership."""

import os
import re
from dataclasses import dataclass, field
from ipaddress import ip_address
from secrets import compare_digest
from typing import Annotated
from urllib.parse import urlsplit
from uuid import UUID

import psycopg
from fastapi import Depends, HTTPException
from starlette.requests import HTTPConnection

from foreman.auth import check_origin, session_from_request
from foreman.auth_config import AuthConfig


_USER_HEADER = "x-foreman-user"
_KEY_HEADER = "x-foreman-proxy-key"
_OWNER_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._@-]{0,127}")


@dataclass(frozen=True, slots=True)
class ProxyAuthorization:
    key: str = field(repr=False)
    origin: str

    def __post_init__(self) -> None:
        if not re.fullmatch(r"[A-Za-z0-9_-]{32,}", self.key):
            raise ValueError("FOREMAN_AUTH_PROXY_KEY must be a URL-safe secret of at least 32 characters.")
        url = urlsplit(self.origin)
        if (
            url.scheme != "https" or not url.hostname or url.username is not None
            or self.origin != f"https://{url.netloc}" or re.search(r"\s", url.netloc)
        ):
            raise ValueError("FOREMAN_PUBLIC_ORIGIN must be an HTTPS origin without a path.")


class TaskAccessDenied(LookupError):
    """The requested task is absent or belongs to another owner."""


def task_authorization(database_url: str, *, task_id: UUID, owner_id: str) -> bool:
    """Check ownership using the verified principal and a persisted task ID."""
    if not _OWNER_ID.fullmatch(owner_id):
        return False
    with psycopg.connect(database_url) as connection:
        return connection.execute("""
            SELECT 1 FROM foreman.tasks WHERE id = %s AND owner_id = %s
        """, (task_id, owner_id)).fetchone() is not None


def proxy_authorization_from_env() -> ProxyAuthorization | None:
    key, origin = os.getenv("FOREMAN_AUTH_PROXY_KEY"), os.getenv("FOREMAN_PUBLIC_ORIGIN")
    if key is None and origin is None:
        return None
    if not key or not origin:
        raise ValueError("Set both FOREMAN_AUTH_PROXY_KEY and FOREMAN_PUBLIC_ORIGIN to enable proxy authorization.")
    return ProxyAuthorization(key=key, origin=origin)


def _loopback(host: str | None) -> bool:
    try:
        return ip_address(host).is_loopback if host is not None else False
    except ValueError:
        return False


def request_user(connection: HTTPConnection) -> str | None:
    config: AuthConfig | None = connection.app.state.jwt_auth
    if config is not None:
        check_origin(connection, config)
        session = session_from_request(connection, config, connection.app.state.database_url)
        if session is None:
            raise HTTPException(401, "Sign in to access Foreman.")
        connection.state.foreman_session = session
        return str(session.account.id)

    policy: ProxyAuthorization | None = connection.app.state.task_auth
    keys = connection.headers.getlist(_KEY_HEADER)
    users = connection.headers.getlist(_USER_HEADER)
    origins = connection.headers.getlist("origin")
    if policy is None:
        peer = connection.client.host if connection.client else None
        hostname = connection.url.hostname
        if keys or users or not _loopback(peer) or not (_loopback(hostname) or hostname == "localhost"):
            raise HTTPException(403, "Foreman only accepts local requests until proxy authorization is configured.")
        if origins:
            try:
                origin = urlsplit(origins[0])
                if len(origins) == 1 and origin.scheme in ("http", "https") and (
                    _loopback(origin.hostname) or origin.hostname == "localhost"
                ):
                    return None
            except ValueError:
                pass
            raise HTTPException(403, "This origin cannot access Foreman.")
        return None
    if (
        len(keys) != 1 or not compare_digest(keys[0].encode(), policy.key.encode())
        or len(users) != 1 or not _OWNER_ID.fullmatch(users[0])
    ):
        raise HTTPException(401, "A verified Foreman user is required.")
    if origins and origins != [policy.origin]:
        raise HTTPException(403, "This origin cannot access Foreman.")
    return users[0]


CurrentUser = Annotated[str | None, Depends(request_user)]


def require_task_access(task_id: UUID, connection: HTTPConnection, owner_id: CurrentUser) -> None:
    if owner_id is None:
        return
    database_url = connection.app.state.database_url
    if not database_url:
        raise HTTPException(503, "Task ownership is unavailable.")
    try:
        allowed = task_authorization(database_url, task_id=task_id, owner_id=owner_id)
    except psycopg.Error as exc:
        raise HTTPException(503, "Task ownership is unavailable.") from exc
    if not allowed:
        raise HTTPException(404, "Task not found.")
