"""Account registration, session management, and recovery routes."""

import logging
from typing import Annotated

import psycopg
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, Response
from fastapi.exception_handlers import http_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, EmailStr, StringConstraints

from foreman.auth import (
    EMAIL_PROOF_PATTERN,
    check_origin,
    clear_cookie,
    hash_password,
    issue_session,
    limit_attempts,
    session_from_request,
    set_oauth_cookie,
    valid_password,
)
from foreman.auth_config import AuthConfig, GmailConfig
from foreman.auth_store import (
    Account,
    ProofPurpose,
    account_credentials,
    apply_email_proof,
    email_proof_is_live,
    google_account,
    issue_email_proof,
    revoke_session,
)
from foreman.google_auth import (
    GOOGLE_STATE_TTL,
    GoogleSignInError,
    google_identity,
    google_sign_in_url,
    send_account_email,
)


_LOG = logging.getLogger(__name__)


class _AccountRoute(APIRoute):
    def get_route_handler(self):
        handle = super().get_route_handler()

        async def auth_handler(request: Request) -> Response:
            try:
                response = await handle(request)
            except RequestValidationError:
                # The default validation response can include the submitted password or token.
                response = JSONResponse({"detail": "Check the information you entered."}, status_code=422)
            except psycopg.Error as exc:
                _LOG.warning("Account database operation failed (%s)", type(exc).__name__)
                response = JSONResponse({"detail": "Account services are temporarily unavailable."}, status_code=503)
            except HTTPException as exc:
                response = await http_exception_handler(request, exc)
            response.headers["Cache-Control"] = "no-store"
            response.headers["Referrer-Policy"] = "no-referrer"
            return response

        return auth_handler


router = APIRouter(prefix="/auth", route_class=_AccountRoute)


class _EmailInput(BaseModel):
    email: EmailStr


class _LoginInput(_EmailInput):
    password: Annotated[str, StringConstraints(min_length=1, max_length=128)]


class _EmailProofInput(BaseModel):
    token: Annotated[str, StringConstraints(min_length=43, max_length=43)]
    password: Annotated[str, StringConstraints(min_length=15, max_length=128)]


def _runtime(request: Request) -> tuple[AuthConfig, str]:
    config = request.app.state.jwt_auth
    if config is None:
        raise HTTPException(404, "Account authentication is disabled.")
    check_origin(request, config)
    return config, request.app.state.database_url


_Runtime = Annotated[tuple[AuthConfig, str], Depends(_runtime)]


def _public_user(account: Account) -> dict[str, str]:
    return {"id": str(account.id), "email": account.email}


@router.get("/session")
def get_session(request: Request) -> dict:
    config: AuthConfig | None = request.app.state.jwt_auth
    if config is None:
        return {"mode": "legacy", "user": None, "email_enabled": False, "google_enabled": False}
    check_origin(request, config)
    session = session_from_request(request, config, request.app.state.database_url)
    return {
        "mode": "jwt",
        "user": _public_user(session.account) if session is not None else None,
        "email_enabled": config.gmail is not None,
        "google_enabled": config.google is not None,
    }


def _mail_proof(gmail: GmailConfig, email: str, purpose: ProofPurpose, link: str) -> None:
    if purpose == "verify_email":
        subject = "Verify your email for Foreman"
        instructions = "Open this link within 24 hours to verify your email and choose a password:"
    else:
        subject = "Reset your Foreman password"
        instructions = "Open this link within 30 minutes to choose a new password:"
    try:
        send_account_email(
            gmail, email, subject=subject,
            text=f"{instructions}\n\n{link}\n\nIf you did not request this email, you can ignore it.",
        )
    except Exception as exc:
        # Provider responses may include credentials or recipient data.
        _LOG.warning("Account email delivery failed (%s, %s)", purpose, type(exc).__name__)


def _request_proof(
    request: Request, runtime: _Runtime, email: str, purpose: ProofPurpose, background: BackgroundTasks,
) -> dict[str, str]:
    config, database_url = runtime
    if config.gmail is None:
        raise HTTPException(503, "Account email is unavailable.")
    limit_attempts(request, config, purpose, email)
    token = issue_email_proof(database_url, email, purpose)
    if token:
        page = "verify-email" if purpose == "verify_email" else "reset-password"
        background.add_task(_mail_proof, config.gmail, email, purpose, f"{config.origin}/#{page}?token={token}")
    return {"message": "If this email address is eligible, Foreman will send a link."}


@router.post("/register", status_code=202)
def register(body: _EmailInput, request: Request, background: BackgroundTasks, runtime: _Runtime) -> dict[str, str]:
    return _request_proof(request, runtime, str(body.email).casefold(), "verify_email", background)


@router.post("/forgot-password", status_code=202)
def forgot_password(
    body: _EmailInput, request: Request, background: BackgroundTasks, runtime: _Runtime,
) -> dict[str, str]:
    return _request_proof(request, runtime, str(body.email).casefold(), "reset_password", background)


def _apply_proof(request: Request, runtime: _Runtime, body: _EmailProofInput, purpose: ProofPurpose) -> None:
    config, database_url = runtime
    limit_attempts(request, config, f"consume:{purpose}")
    if (
        not EMAIL_PROOF_PATTERN.fullmatch(body.token)
        or not email_proof_is_live(database_url, body.token, purpose)
        or not apply_email_proof(database_url, body.token, purpose, hash_password(body.password))
    ):
        raise HTTPException(400, "This link is invalid or has expired. Request a new one.")


@router.post("/verify-email", status_code=204)
def verify_email(body: _EmailProofInput, request: Request, runtime: _Runtime) -> None:
    _apply_proof(request, runtime, body, "verify_email")


@router.post("/reset-password", status_code=204)
def reset_password(body: _EmailProofInput, request: Request, runtime: _Runtime) -> None:
    _apply_proof(request, runtime, body, "reset_password")


@router.post("/login")
def login(body: _LoginInput, request: Request, response: Response, runtime: _Runtime) -> dict[str, str]:
    config, database_url = runtime
    email = str(body.email).casefold()
    limit_attempts(request, config, "login", email)
    account = account_credentials(database_url, email)
    if not valid_password(body.password, account.password_hash if account is not None else None) or account is None:
        raise HTTPException(401, "Email or password is incorrect.")
    issue_session(database_url, config, account, response)
    return _public_user(account)


@router.post("/logout", status_code=204)
def logout(request: Request, runtime: _Runtime) -> Response:
    config, database_url = runtime
    session = session_from_request(request, config, database_url)
    if session is not None:
        revoke_session(database_url, session.account.id, session.id)
    response = Response(status_code=204)
    clear_cookie(response, config, config.session_cookie)
    return response


@router.get("/google/start")
def google_start(request: Request, runtime: _Runtime) -> RedirectResponse:
    config, _ = runtime
    if config.google is None:
        raise HTTPException(404, "Google sign-in is disabled.")
    limit_attempts(request, config, "google")
    url, cookie = google_sign_in_url(config)
    response = RedirectResponse(url, status_code=303)
    set_oauth_cookie(response, config, cookie, GOOGLE_STATE_TTL)
    return response


@router.get("/google/callback")
def google_callback(request: Request, runtime: _Runtime) -> RedirectResponse:
    config, database_url = runtime
    if config.google is None:
        raise HTTPException(404, "Google sign-in is disabled.")
    cookie = request.cookies.get(config.oauth_cookie)
    code, state = request.query_params.get("code"), request.query_params.get("state")
    account = None
    if cookie and code and len(code) <= 4096 and state and len(state) == 43 and "error" not in request.query_params:
        try:
            subject, email = google_identity(config, cookie, code=code, state=state)
            account = google_account(database_url, subject, email)
        except GoogleSignInError:
            pass
    page = "#monitor" if account else "#sign-in?error=google"
    response = RedirectResponse(f"{config.origin}/{page}", status_code=303)
    clear_cookie(response, config, config.oauth_cookie)
    if account is not None:
        issue_session(database_url, config, account, response)
    return response
