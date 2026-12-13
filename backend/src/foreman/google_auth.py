"""Google OpenID Connect sign-in and Gmail API mail delivery."""

from base64 import urlsafe_b64encode
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from hashlib import sha256
from secrets import compare_digest, token_urlsafe
from urllib.parse import urlencode

import httpx
import jwt
from google.auth.exceptions import GoogleAuthError
from google.auth.transport.requests import Request as GoogleRequest
from google.oauth2.id_token import verify_oauth2_token
from pydantic import EmailStr, TypeAdapter, ValidationError
from requests.exceptions import RequestException

from foreman.auth import JWT_ALGORITHM, JWT_ISSUER
from foreman.auth_config import AuthConfig, GmailConfig


GOOGLE_STATE_TTL = 600
_GOOGLE_AUDIENCE = "foreman-google-sign-in"
_GOOGLE_TOKEN = "https://oauth2.googleapis.com/token"
_GMAIL_SEND = "https://gmail.googleapis.com/gmail/v1/users/me/messages/send"
_EMAIL = TypeAdapter(EmailStr)


class GoogleSignInError(ValueError):
    """Google could not authenticate the request."""


def google_sign_in_url(config: AuthConfig) -> tuple[str, str]:
    google = config.google
    if google is None:
        raise GoogleSignInError("Google sign-in is disabled.")
    now = datetime.now(timezone.utc)
    state, nonce, verifier = (token_urlsafe(32) for _ in range(3))
    challenge = urlsafe_b64encode(sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    params = urlencode({
        "client_id": google.client_id,
        "redirect_uri": f"{config.origin}/auth/google/callback",
        "response_type": "code",
        "scope": "openid email",
        "state": state,
        "nonce": nonce,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    })
    cookie = jwt.encode({
        "state": state,
        "nonce": nonce,
        "verifier": verifier,
        "iat": now,
        "exp": now + timedelta(seconds=GOOGLE_STATE_TTL),
        "iss": JWT_ISSUER,
        "aud": _GOOGLE_AUDIENCE,
    }, config.secret, algorithm=JWT_ALGORITHM)
    return f"https://accounts.google.com/o/oauth2/v2/auth?{params}", cookie


def _google_identity(token: str, client_id: str) -> dict:
    transport = GoogleRequest()

    def request(url, method="GET", body=None, headers=None, **_kwargs):
        return transport(url=url, method=method, body=body, headers=headers, timeout=10)

    return verify_oauth2_token(token, request, client_id)


def google_identity(config: AuthConfig, cookie: str, *, code: str, state: str) -> tuple[str, str]:
    google = config.google
    if google is None:
        raise GoogleSignInError("Google sign-in is disabled.")
    try:
        proof = jwt.decode(
            cookie, config.secret, algorithms=[JWT_ALGORITHM], audience=_GOOGLE_AUDIENCE, issuer=JWT_ISSUER,
            options={"require": ["state", "nonce", "verifier", "iat", "exp"], "strict_aud": True},
        )
        if not compare_digest(proof["state"].encode(), state.encode()):
            raise GoogleSignInError("Google sign-in state did not match.")
        response = httpx.post(_GOOGLE_TOKEN, timeout=10, data={
            "client_id": google.client_id,
            "client_secret": google.client_secret,
            "code": code,
            "code_verifier": proof["verifier"],
            "grant_type": "authorization_code",
            "redirect_uri": f"{config.origin}/auth/google/callback",
        })
        response.raise_for_status()
        tokens = response.json()
        claims = _google_identity(tokens["id_token"], google.client_id)
        nonce, subject = claims.get("nonce"), claims.get("sub")
        if (
            not isinstance(nonce, str) or not compare_digest(nonce.encode(), proof["nonce"].encode())
            or not isinstance(subject, str) or not 1 <= len(subject) <= 255 or claims.get("email_verified") is not True
        ):
            raise GoogleSignInError("Google sign-in identity did not match.")
        return subject, str(_EMAIL.validate_python(claims["email"])).casefold()
    except GoogleSignInError:
        raise
    except (jwt.InvalidTokenError, httpx.HTTPError, GoogleAuthError, RequestException,
            ValidationError, KeyError, ValueError, TypeError, AttributeError) as exc:
        raise GoogleSignInError("Google sign-in could not be completed.") from exc


def send_account_email(config: GmailConfig, recipient: str, *, subject: str, text: str) -> None:
    message = EmailMessage()
    message["To"] = recipient
    message["From"] = config.from_address
    message["Subject"] = subject
    message.set_content(text)
    with httpx.Client(timeout=10) as client:
        token = client.post(_GOOGLE_TOKEN, data={
            "client_id": config.client_id,
            "client_secret": config.client_secret,
            "refresh_token": config.refresh_token,
            "grant_type": "refresh_token",
        })
        token.raise_for_status()
        access_token = token.json()["access_token"]
        if not isinstance(access_token, str) or not access_token:
            raise ValueError("Gmail did not return an access token.")
        result = client.post(
            _GMAIL_SEND,
            headers={"Authorization": f"Bearer {access_token}"},
            json={"raw": urlsafe_b64encode(message.as_bytes()).decode()},
        )
        result.raise_for_status()
