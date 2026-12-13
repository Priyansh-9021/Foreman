"""Account, one-time email proof, and session state in PostgreSQL."""

from dataclasses import dataclass, field
from datetime import datetime
from hashlib import sha256
from secrets import token_urlsafe
from typing import Literal
from uuid import UUID

import psycopg
from psycopg.rows import class_row


ProofPurpose = Literal["verify_email", "reset_password"]


@dataclass(frozen=True, slots=True)
class Account:
    id: UUID
    email: str
    password_version: int


@dataclass(frozen=True, slots=True)
class Credentials(Account):
    password_hash: str = field(repr=False)


def account_credentials(database_url: str, email: str) -> Credentials | None:
    with psycopg.connect(database_url, connect_timeout=3, row_factory=class_row(Credentials)) as db:
        return db.execute("""
            SELECT id, email, password_version, password_hash FROM foreman.auth_users
            WHERE email = %s AND email_verified_at IS NOT NULL AND password_hash IS NOT NULL
        """, (email,)).fetchone()


def _digest(token: str) -> str:
    return sha256(token.encode()).hexdigest()


def issue_email_proof(database_url: str, email: str, purpose: ProofPurpose) -> str | None:
    token = token_urlsafe(32)
    with psycopg.connect(database_url, connect_timeout=3) as db:
        if purpose == "verify_email":
            db.execute("""
                INSERT INTO foreman.auth_users (email) VALUES (%s) ON CONFLICT (email) DO NOTHING
            """, (email,))
        # Serialize with password changes so every new proof captures the current version.
        user = db.execute("""
            SELECT id, password_version FROM foreman.auth_users WHERE email = %s AND (
                (%s = 'verify_email' AND email_verified_at IS NULL)
                OR (%s = 'reset_password' AND email_verified_at IS NOT NULL AND password_hash IS NOT NULL)
            ) FOR UPDATE
        """, (email, purpose, purpose)).fetchone()
        if user is None:
            return None
        user_id, version = user
        db.execute("DELETE FROM foreman.auth_email_proofs WHERE user_id = %s AND expires_at <= now()", (user_id,))
        ttl_seconds = 86_400 if purpose == "verify_email" else 1_800
        db.execute("""
            INSERT INTO foreman.auth_email_proofs (token_hash, user_id, purpose, password_version, expires_at)
            VALUES (%s, %s, %s, %s, now() + make_interval(secs => %s))
        """, (_digest(token), user_id, purpose, version, ttl_seconds))
    return token


def email_proof_is_live(database_url: str, token: str, purpose: ProofPurpose) -> bool:
    with psycopg.connect(database_url, connect_timeout=3) as db:
        return db.execute("""
            SELECT 1 FROM foreman.auth_email_proofs AS proof
            JOIN foreman.auth_users AS users ON users.id = proof.user_id
            WHERE proof.token_hash = %s AND proof.purpose = %s AND proof.expires_at > now()
                AND users.password_version = proof.password_version
        """, (_digest(token), purpose)).fetchone() is not None


def apply_email_proof(database_url: str, token: str, purpose: ProofPurpose, password_hash: str) -> bool:
    """Activate an account or replace its password exactly once per proof."""
    with psycopg.connect(database_url, connect_timeout=3) as db:
        changed = db.execute("""
            UPDATE foreman.auth_users AS users SET
                password_hash = %s,
                email_verified_at = COALESCE(users.email_verified_at, now()),
                password_version = users.password_version + CASE WHEN proof.purpose = 'reset_password' THEN 1 ELSE 0 END
            FROM foreman.auth_email_proofs AS proof
            WHERE proof.token_hash = %s AND proof.purpose = %s AND proof.expires_at > now()
                AND users.id = proof.user_id AND users.password_version = proof.password_version AND (
                    (proof.purpose = 'verify_email' AND users.email_verified_at IS NULL)
                    OR (proof.purpose = 'reset_password' AND users.email_verified_at IS NOT NULL
                        AND users.password_hash IS NOT NULL)
                )
            RETURNING users.id
        """, (password_hash, _digest(token), purpose)).fetchone()
        if changed is None:
            return False
        (user_id,) = changed
        db.execute("DELETE FROM foreman.auth_email_proofs WHERE user_id = %s", (user_id,))
        if purpose == "reset_password":
            db.execute("DELETE FROM foreman.auth_sessions WHERE user_id = %s", (user_id,))
        return True


def google_account(database_url: str, subject: str, email: str) -> Account | None:
    with psycopg.connect(database_url, connect_timeout=3, row_factory=class_row(Account)) as db:
        # Concurrent callbacks for the same Google account must resolve to one Foreman account.
        db.execute(
            "SELECT pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended(%s, 0))",
            (f"foreman.google:{subject}",),
        )
        account = db.execute("""
            SELECT id, email, password_version FROM foreman.auth_users WHERE google_subject = %s
        """, (subject,)).fetchone()
        if account is not None:
            return account
        return db.execute("""
            INSERT INTO foreman.auth_users (email, email_verified_at, google_subject)
            VALUES (%s, now(), %s)
            ON CONFLICT (email) DO UPDATE SET email_verified_at = now(), google_subject = EXCLUDED.google_subject
            WHERE foreman.auth_users.email_verified_at IS NULL AND foreman.auth_users.password_hash IS NULL
            RETURNING id, email, password_version
        """, (email, subject)).fetchone()


def add_session(database_url: str, account: Account, session_id: UUID, expires_at: datetime) -> bool:
    with psycopg.connect(database_url, connect_timeout=3) as db:
        # Take the account lock before writing a session so reset and login have a consistent order.
        user = db.execute("""
            SELECT 1 FROM foreman.auth_users WHERE id = %s AND password_version = %s
                AND email_verified_at IS NOT NULL FOR UPDATE
        """, (account.id, account.password_version)).fetchone()
        if user is None:
            return False
        db.execute("DELETE FROM foreman.auth_sessions WHERE user_id = %s AND expires_at <= now()", (account.id,))
        db.execute("""
            INSERT INTO foreman.auth_sessions (id, user_id, expires_at) VALUES (%s, %s, %s)
        """, (session_id, account.id, expires_at))
        return True


def session_account(database_url: str, user_id: UUID, session_id: UUID, version: int) -> Account | None:
    with psycopg.connect(database_url, connect_timeout=3, row_factory=class_row(Account)) as db:
        return db.execute("""
            SELECT users.id, users.email, users.password_version FROM foreman.auth_sessions AS sessions
            JOIN foreman.auth_users AS users ON users.id = sessions.user_id
            WHERE sessions.id = %s AND sessions.user_id = %s AND sessions.expires_at > now()
                AND users.password_version = %s AND users.email_verified_at IS NOT NULL
        """, (session_id, user_id, version)).fetchone()


def revoke_session(database_url: str, user_id: UUID, session_id: UUID) -> None:
    with psycopg.connect(database_url, connect_timeout=3) as db:
        db.execute("DELETE FROM foreman.auth_sessions WHERE user_id = %s AND id = %s", (user_id, session_id))
