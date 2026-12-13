import json
import os
import unittest
from base64 import urlsafe_b64decode
from datetime import datetime, timedelta, timezone
from email import policy
from email.parser import BytesParser
from urllib.parse import parse_qs, urlsplit
from unittest.mock import Mock, patch
from uuid import uuid4

import httpx
import jwt
from fastapi import HTTPException
from fastapi.testclient import TestClient
from starlette.requests import Request

from foreman.api import create_app
from foreman.auth import limit_attempts, session_from_request
from foreman.auth_config import AuthConfig, GmailConfig, GoogleConfig, auth_config_from_env
from foreman.auth_store import Account
from foreman.google_auth import send_account_email


ORIGIN = "https://foreman.example.test"
JWT_SECRET = "fixture-signing-key-with-more-than-32-bytes"
GOOGLE = GoogleConfig("client-id", "fixture-client-secret")
GMAIL = GmailConfig("sender-client", "fixture-sender-secret", "fixture-refresh-token", "sender@example.com")
CONFIG = AuthConfig(JWT_SECRET, ORIGIN, "redis://127.0.0.1:6379/0", GOOGLE, GMAIL)
DATABASE = "postgresql://foreman@127.0.0.1/foreman"


class AuthUnitTests(unittest.TestCase):
    def setUp(self):
        self.app = create_app(database_url=DATABASE, memory_embeddings=Mock(), authentication=CONFIG)
        self.client = TestClient(self.app, base_url=ORIGIN)
        self.addCleanup(self.client.close)

    def test_configuration_requires_a_secure_shared_origin_and_complete_provider_settings(self):
        with self.assertRaisesRegex(ValueError, "HTTPS origin"):
            AuthConfig(JWT_SECRET, "http://foreman.example.com", CONFIG.valkey_url)
        with self.assertRaisesRegex(ValueError, "32 bytes"):
            AuthConfig("short", ORIGIN, CONFIG.valkey_url)
        with patch.dict(os.environ, {"FOREMAN_JWT_SECRET": JWT_SECRET, "GOOGLE_CLIENT_ID": "only-id"}, clear=True):
            with self.assertRaisesRegex(ValueError, "GOOGLE_CLIENT_SECRET"):
                auth_config_from_env()
        local = AuthConfig(JWT_SECRET, "http://localhost:5173", CONFIG.valkey_url)
        self.assertFalse(local.secure_cookies)
        self.assertTrue(CONFIG.session_cookie.startswith("__Host-"))

    def test_cross_origin_auth_is_denied_and_invalid_password_values_are_redacted(self):
        body = {"email": "test@example.com", "password": "fixture-secret-password" * 8}
        with patch("foreman.auth_api.account_credentials") as lookup:
            for headers in ({}, {"Origin": "https://other.example.test"}):
                self.assertEqual(self.client.post("/auth/login", headers=headers, json=body).status_code, 403)
            response = self.client.post("/auth/login", headers={"Origin": ORIGIN}, json=body)
            self.assertEqual(response.status_code, 422)
            self.assertNotIn(body["password"], response.text)
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            lookup.assert_not_called()

    def test_jwt_claims_are_validated_before_postgresql_lookup(self):
        account, session_id = Account(uuid4(), "test@example.com", 2), uuid4()
        now = datetime.now(timezone.utc)
        claims = {
            "sub": str(account.id), "sid": str(session_id), "pv": 2, "iss": "foreman",
            "aud": "foreman-browser", "iat": now - timedelta(seconds=60), "exp": now + timedelta(hours=1),
        }

        def request(token):
            return Request({"type": "http", "headers": [(b"cookie", f"{CONFIG.session_cookie}={token}".encode())]})

        with patch("foreman.auth.session_account", return_value=account) as lookup:
            for changed in (
                {"aud": "foreman-google-sign-in"}, {"iss": "some-other-app"}, {"pv": True},
                {"exp": now - timedelta(seconds=1)}, {"sid": "invalid"},
            ):
                with self.subTest(changed=changed):
                    token = jwt.encode(claims | changed, JWT_SECRET, algorithm="HS256")
                    self.assertIsNone(session_from_request(request(token), CONFIG, DATABASE))
            signed_elsewhere = jwt.encode(claims, "different-fixture-signing-secret!23", algorithm="HS256")
            self.assertIsNone(session_from_request(request(signed_elsewhere), CONFIG, DATABASE))
            lookup.assert_not_called()
            session = session_from_request(request(jwt.encode(claims, JWT_SECRET, algorithm="HS256")), CONFIG, DATABASE)
            self.assertEqual(session.account, account)
            lookup.assert_called_once_with(DATABASE, account.id, session_id, 2)

    def test_rate_limiting_sets_a_window_and_never_uses_raw_emails_as_keys(self):
        request = Request({"type": "http", "headers": [], "client": ("127.0.0.1", 8000)})
        with patch("foreman.auth.Redis.from_url") as redis:
            pipeline = redis.return_value.__enter__.return_value.pipeline.return_value.__enter__.return_value
            pipeline.execute.return_value = [1, True, 11, False]
            with self.assertRaises(HTTPException) as raised:
                limit_attempts(request, CONFIG, "login", "test@example.com")
            self.assertEqual(raised.exception.status_code, 429)
            self.assertEqual(raised.exception.headers["Retry-After"], "900")
            for entry in pipeline.expire.call_args_list:
                self.assertEqual((entry.args[1], entry.kwargs), (900, {"nx": True}))
                self.assertNotIn("test@example.com", entry.args[0])

    def _google_start(self):
        redirect = self.client.get("/auth/google/start", follow_redirects=False)
        self.assertEqual(redirect.status_code, 303)
        location = urlsplit(redirect.headers["Location"])
        self.assertEqual(location.hostname, "accounts.google.com")
        params = {name: values[0] for name, values in parse_qs(location.query).items()}
        self.assertEqual(params["scope"], "openid email")
        self.assertEqual(params["code_challenge_method"], "S256")
        self.assertEqual(params["redirect_uri"], f"{ORIGIN}/auth/google/callback")
        self.assertIn("HttpOnly", redirect.headers["Set-Cookie"])
        self.assertIn("Secure", redirect.headers["Set-Cookie"])
        return params

    def test_google_callback_requires_matching_state_and_verified_identity(self):
        account = Account(uuid4(), "test@example.com", 1)
        token_response = httpx.Response(200, json={"id_token": "fixture-id-token"}, request=httpx.Request("POST", "https://oauth2.googleapis.com/token"))
        with (
            patch("foreman.auth_api.limit_attempts"),
            patch("foreman.google_auth.httpx.post", return_value=token_response) as exchange,
            patch("foreman.google_auth._google_identity") as identity,
            patch("foreman.auth_api.google_account", return_value=account) as lookup,
            patch("foreman.auth.add_session", return_value=True),
        ):
            self._google_start()
            reject = self.client.get("/auth/google/callback", params={"code": "fixture-code", "state": "A" * 43}, follow_redirects=False)
            self.assertIn("error=google", reject.headers["Location"])
            exchange.assert_not_called()

            for updates in ({"email_verified": False}, {"nonce": "other"}):
                params = self._google_start()
                identity.return_value = {
                    "sub": "google-subject", "email": "Test@example.com", "email_verified": True, "nonce": params["nonce"],
                } | updates
                reject = self.client.get("/auth/google/callback", params={"code": "fixture-code", "state": params["state"]}, follow_redirects=False)
                self.assertIn("error=google", reject.headers["Location"])
            lookup.assert_not_called()

            params = self._google_start()
            identity.return_value = {"sub": "google-subject", "email": "Test@example.com", "email_verified": True, "nonce": params["nonce"]}
            success = self.client.get("/auth/google/callback", params={"code": "fixture-code", "state": params["state"]}, follow_redirects=False)
            self.assertEqual(success.headers["Location"], f"{ORIGIN}/#monitor")
            lookup.assert_called_once_with(DATABASE, "google-subject", "test@example.com")
            self.assertTrue(exchange.call_args.kwargs["data"]["code_verifier"])
            identity.assert_called_with("fixture-id-token", GOOGLE.client_id)
            self.assertIn(CONFIG.session_cookie, self.client.cookies)
            self.assertNotIn(CONFIG.oauth_cookie, self.client.cookies)

    def test_gmail_refreshes_the_sender_and_sends_correct_mime(self):
        requests = []

        def provider(request):
            requests.append(request)
            if request.url.host == "oauth2.googleapis.com":
                return httpx.Response(200, json={"access_token": "fixture-access-token"})
            return httpx.Response(200, json={"id": "fixture-message"})

        transport = httpx.Client(transport=httpx.MockTransport(provider))
        link = ORIGIN + "/#verify-email?token=" + ("a" * 43)
        with patch("foreman.google_auth.httpx.Client", return_value=transport):
            send_account_email(GMAIL, "recipient@example.com", subject="Verify your email", text=link)
        oauth, send = requests
        self.assertEqual(parse_qs(oauth.content.decode())["grant_type"], ["refresh_token"])
        self.assertEqual(parse_qs(oauth.content.decode())["refresh_token"], [GMAIL.refresh_token])
        self.assertEqual(str(send.url), "https://gmail.googleapis.com/gmail/v1/users/me/messages/send")
        self.assertEqual(send.headers["Authorization"], "Bearer fixture-access-token")
        mime = BytesParser(policy=policy.default).parsebytes(urlsafe_b64decode(json.loads(send.content)["raw"]))
        self.assertEqual(str(mime["To"]), "recipient@example.com")
        self.assertEqual(str(mime["From"]), GMAIL.from_address)
        self.assertEqual(str(mime["Subject"]), "Verify your email")
        self.assertIn(link, mime.get_content())


if __name__ == "__main__":
    unittest.main()
