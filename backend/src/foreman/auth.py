"""JWT sessions, password hashing, and browser request validation."""

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from hashlib import sha256
from secrets import token_urlsafe
from uuid import UUID, uuid4

import jwt
import psycopg
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from fastapi import HTTPException, Response
from redis import Redis
from redis.exceptions import RedisError
from starlette.requests import HTTPConnection

from foreman.auth_config import AuthConfig
from foreman.auth_store import Account, add_session, session_account


SESSION_TTL = timedelta(hours=8)
JWT_ALGORITHM = "HS256"
JWT_ISSUER = "foreman"
_SESSION_AUDIENCE = "foreman-browser"
_HASHER = PasswordHasher()
_LIMIT_WINDOW = 900
_SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


@dataclass(frozen=True, slots=True)
class Session:
    account: Account
    id: UUID


def hash_password(password: str) -> str:
    return _HASHER.hash(password)


@lru_cache(maxsize=1)
def _dummy_hash() -> str:
    return hash_password(token_urlsafe(32))


def valid_password(password: str, password_hash: str | None) -> bool:
    try:
        return _HASHER.verify(password_hash or _dummy_hash(), password) and password_hash is not None
    except (VerificationError, InvalidHashError):
        return False


def check_origin(connection: HTTPConnection, config: AuthConfig) -> None:
    origins = connection.headers.getlist("origin")
    if connection.scope["type"] == "websocket":
        required = True
    else:
        required = connection.scope["method"] not in _SAFE_METHODS
    if (required or origins) and origins != [config.origin]:
        raise HTTPException(403, "This origin cannot access Foreman.")


def issue_session(database_url: str, config: AuthConfig, account: Account, response: Response) -> None:
    session_id = uuid4()
    now = datetime.now(timezone.utc).replace(microsecond=0)
    expiry = now + SESSION_TTL
    if not add_session(database_url, account, session_id, expiry):
        raise HTTPException(401, "Sign in again.")
    token = jwt.encode({
        "sub": str(account.id),
        "sid": str(session_id),
        "pv": account.password_version,
        "iat": now,
        "exp": expiry,
        "iss": JWT_ISSUER,
        "aud": _SESSION_AUDIENCE,
    }, config.secret, algorithm=JWT_ALGORITHM)
    _set_cookie(response, config, config.session_cookie, token, int(SESSION_TTL.total_seconds()))


def _set_cookie(response: Response, config: AuthConfig, name: str, token: str, max_age: int) -> None:
    response.set_cookie(
        name, token, max_age=max_age, path="/", secure=config.secure_cookies, httponly=True, samesite="lax",
    )


def set_oauth_cookie(response: Response, config: AuthConfig, token: str, max_age: int) -> None:
    _set_cookie(response, config, config.oauth_cookie, token, max_age)


def clear_cookie(response: Response, config: AuthConfig, name: str) -> None:
    response.delete_cookie(name, path="/", secure=config.secure_cookies, httponly=True, samesite="lax")


def session_from_request(connection: HTTPConnection, config: AuthConfig, database_url: str) -> Session | None:
    token = connection.cookies.get(config.session_cookie)
    if not token:
        return None
    try:
        claims = jwt.decode(
            token, config.secret, algorithms=[JWT_ALGORITHM], audience=_SESSION_AUDIENCE, issuer=JWT_ISSUER,
            options={"require": ["sub", "sid", "pv", "iat", "exp"], "strict_aud": True},
        )
        if type(claims["pv"]) is not int or claims["pv"] < 1:
            return None
        user_id, session_id = UUID(claims["sub"]), UUID(claims["sid"])
    except (jwt.InvalidTokenError, ValueError, TypeError, AttributeError):
        return None
    try:
        account = session_account(database_url, user_id, session_id, claims["pv"])
    except psycopg.Error as exc:
        raise HTTPException(503, "Sign-in status is temporarily unavailable.") from exc
    return Session(account, session_id) if account is not None else None


def limit_attempts(connection: HTTPConnection, config: AuthConfig, operation: str, email: str | None = None) -> None:
    peer = connection.client.host if connection.client else "unknown"
    limits = [(f"peer:{peer}", 45)]
    if email is not None:
        limits.append((f"email:{email}", 10 if operation == "login" else 5))
    try:
        with Redis.from_url(config.valkey_url, socket_connect_timeout=2, socket_timeout=2) as client:
            with client.pipeline() as updates:
                for key, _ in limits:
                    digest = sha256(key.encode()).hexdigest()
                    bucket = f"foreman:auth:rate:{operation}:{digest}"
                    updates.incr(bucket)
                    updates.expire(bucket, _LIMIT_WINDOW, nx=True)
                counts = updates.execute()[::2]
    except (RedisError, ValueError) as exc:
        raise HTTPException(503, "Sign-in is temporarily unavailable.") from exc
    if any(count > limit for count, (_, limit) in zip(counts, limits, strict=True)):
        raise HTTPException(429, "Too many attempts. Try again later.", headers={"Retry-After": str(_LIMIT_WINDOW)})


EMAIL_PROOF_PATTERN = re.compile(r"^[A-Za-z0-9_-]{43}$")
