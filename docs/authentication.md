# Authentication and account recovery

Foreman uses a PostgreSQL account ID as the owner of each task. Sign in with a verified email and password or a Google account. Both methods create the same kind of Foreman session. The Gmail API sends the account verification and password reset messages.

## Enable JWT authentication

Install the updated Python dependencies and run `init_db_schema` against the existing application database before starting the new FastAPI release. See [Initialize the database](../README.md#initialize-the-database). This creates three account tables and preserves existing application records.

Generate a signing secret with `python -c "import secrets; print(secrets.token_urlsafe(48))"`. Place the output and the settings below in your server environment or in the root `.env` used by Uvicorn. Keep the same secret across FastAPI instances. Rotating it requires users to sign in again.

```dotenv
FOREMAN_JWT_SECRET=
FOREMAN_PUBLIC_ORIGIN=http://localhost:5173
GOOGLE_CLIENT_ID=
GOOGLE_CLIENT_SECRET=
GMAIL_CLIENT_ID=
GMAIL_CLIENT_SECRET=
GMAIL_REFRESH_TOKEN=
GMAIL_FROM_ADDRESS=
```

`DATABASE_URL` and `VALKEY_URL` are also required on the API. Continue to use the existing Celery settings on the API and worker. Use the exact origin you open in the browser without a trailing slash. For example, choose either `http://localhost:5173` or `http://127.0.0.1:5173` for local development. Configure HTTPS for a shared deployment and keep the application and API on the same origin. The Vite development server proxies `/auth`, `/tasks`, and `/memories` to the API.

With `FOREMAN_JWT_SECRET` configured, FastAPI accepts its own session cookies for protected endpoints. The existing local and [identity proxy modes](../README.md#authorize-a-shared-deployment) apply when the signing secret is absent. The [JWT Caddyfile](../deploy/Caddyfile.jwt) routes the public app and API together. Set `FOREMAN_PUBLIC_HOST` and run `caddy run --config deploy/Caddyfile.jwt` from the repository root after building the frontend. AWS deployments can use an equivalent HTTPS ingress and server-side secrets. Keep the API accessible through the ingress. Configure Uvicorn to trust forwarded client addresses only from that ingress so the peer rate limits use the browser's address. Exclude query strings from logging on the OAuth callback.

### Start locally

From the repository root, start FastAPI with `python -m uvicorn foreman.api:app --env-file .env --host 127.0.0.1 --port 8000`. Run `npm run dev` from `frontend` and open the origin you configured. If Vite chooses a different port, update `FOREMAN_PUBLIC_ORIGIN` and the Google redirect URI to match it.

## Set up Google sign-in

1. In Google Cloud, configure your OAuth consent screen and create an OAuth client with application type **Web application**.
2. Add each redirect URI you use to that client. A local example is `http://localhost:5173/auth/google/callback`. A production example is `https://foreman.example.com/auth/google/callback`.
3. Set `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET` on FastAPI and restart it. If your Google app is in testing, add your sign-in accounts as test users where required by your OAuth configuration.

Foreman requests `openid email`, exchanges the authorization code server-side, and verifies the ID token's signature, audience, issuer, expiry, nonce, and verified-email claim. State and PKCE tie the code exchange to the browser that initiated it. Foreman identifies returning Google users by Google's stable subject ID. An existing verified password account keeps its password sign-in when the same email is used with Google. Google-only accounts use Google for sign-in and recovery. [Google OpenID Connect](https://developers.google.com/identity/openid-connect/openid-connect)

## Set up Gmail delivery

1. Enable the **Gmail API** in Google Cloud. Create a separate OAuth client for the Gmail sender credentials and add the delegated Gmail account to your OAuth test users when applicable.
2. Authorize the sending mailbox with the `https://www.googleapis.com/auth/gmail.send` scope and request offline access. If using OAuth Playground, register `https://developers.google.com/oauthplayground` as a redirect URI for that client. In the Playground settings, select **Use your own OAuth credentials**, authorize the scope as the sending account, and exchange the code for tokens.
3. Set `GMAIL_CLIENT_ID`, `GMAIL_CLIENT_SECRET`, `GMAIL_REFRESH_TOKEN`, and `GMAIL_FROM_ADDRESS` on FastAPI. Use the authorized mailbox address or a configured Gmail send-as address. Foreman exchanges the refresh token for an access token when sending mail.
4. Open Foreman and create a test account. Follow the verification link, choose a password, sign in, and request a password reset. Watch the API logs for a delivery failure if a link does not arrive.

The Gmail client authorizes the sending mailbox once. Foreman users sign in separately and can receive links at their own email addresses. For an external OAuth app in **Testing**, Google generally expires refresh tokens after seven days when Gmail scopes are included. Use the appropriate Google consent and publishing setup for a production sender. [Gmail send scope](https://developers.google.com/workspace/gmail/api/auth/scopes) · [Gmail send guide](https://developers.google.com/workspace/gmail/api/guides/sending) · [Google refresh token expiration](https://developers.google.com/identity/protocols/oauth2#expiration)

## How account state and password versions work

- **Registration.** The user requests a verification link. The 24-hour link proves control of the mailbox and lets the user choose a password. Foreman hashes the password with Argon2id.
- **Sign-in.** Foreman sets an eight-hour, HttpOnly JWT cookie and opens a session in PostgreSQL. Shared HTTPS deployments use a Secure cookie. Logout revokes that session and clears the cookie.
- **Recovery.** The reset request returns the same response for eligible and unknown addresses. The 30-minute reset token is stored as a hash and is single use. Valkey limits account requests by address and by network peer.
- **Password version.** The JWT and the reset token are bound to the account's current version. A successful reset atomically replaces the password hash, increments that version, and revokes all account sessions and pending email links. HTTP requests check the session and current version before accessing workspace data. SSE and WebSocket streams recheck the session as events or heartbeats arrive.
- **Task access.** Task submission uses the account UUID. Live events, approvals, and task-scoped memory require ownership. Authenticated users can also browse and search the intentionally shared memory library. Existing tasks retain the owner value assigned in local or proxy mode. To carry a task over, verify its current owner and explicitly assign that user's new account UUID in `foreman.tasks.owner_id`.

## Account endpoints

The FastAPI factory accepts an optional `authentication: AuthConfig | None = None` argument. When omitted, it reads the server environment. In JWT mode, browsers send the session cookie automatically and account mutations require the configured `Origin`.

- `GET /auth/session` returns the current user and enabled sign-in methods.
- `POST /auth/register` and `POST /auth/forgot-password` take `email` and request a Gmail link.
- `POST /auth/verify-email` and `POST /auth/reset-password` take `token` and `password`.
- `POST /auth/login` takes `email` and `password`. `POST /auth/logout` revokes the current session.
- `GET /auth/google/start` begins Google sign-in. `GET /auth/google/callback` exchanges the code and sets the session cookie.

## Run the integration check

Run the backend unit tests with `python -m unittest discover -s backend/tests` and the frontend tests with `npm test` from `frontend`. To include the database integration tests, point `FOREMAN_TEST_DATABASE_URL` and `FOREMAN_TEST_VALKEY_URL` at dedicated test services before running the backend suite. The integration tests create test accounts and exercise JWT revocation and task ownership using real PostgreSQL and Valkey. Gmail delivery and Google identity are tested with fixtures. Verify the actual Google consent screen and mailbox after adding your own credentials.
