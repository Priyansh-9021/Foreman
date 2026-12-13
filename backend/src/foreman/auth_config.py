"""Configuration for Foreman's built-in authentication."""

import os
from dataclasses import dataclass, field
from ipaddress import ip_address
from urllib.parse import urlsplit


@dataclass(frozen=True, slots=True)
class GoogleConfig:
    client_id: str
    client_secret: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class GmailConfig:
    client_id: str
    client_secret: str = field(repr=False)
    refresh_token: str = field(repr=False)
    from_address: str


@dataclass(frozen=True, slots=True)
class AuthConfig:
    secret: str = field(repr=False)
    origin: str
    valkey_url: str = field(repr=False)
    google: GoogleConfig | None = None
    gmail: GmailConfig | None = None

    def __post_init__(self) -> None:
        if len(self.secret.encode()) < 32:
            raise ValueError("FOREMAN_JWT_SECRET must be at least 32 bytes.")
        url = urlsplit(self.origin)
        loopback = url.hostname == "localhost"
        if url.hostname and not loopback:
            try:
                loopback = ip_address(url.hostname).is_loopback
            except ValueError:
                pass
        authority = url.hostname or ""
        if ":" in authority:
            authority = f"[{authority}]"
        port = url.port
        if port is not None and port != {"http": 80, "https": 443}.get(url.scheme):
            authority += f":{port}"
        if (
            not url.hostname
            or any(char.isspace() or char in "\\%" for char in self.origin)
            or (url.scheme != "https" and not (url.scheme == "http" and loopback))
            or self.origin != f"{url.scheme}://{authority}"
        ):
            raise ValueError("FOREMAN_PUBLIC_ORIGIN must be an HTTPS origin without a path, or a loopback HTTP origin.")
        if not self.valkey_url:
            raise ValueError("Set VALKEY_URL to enable built-in authentication.")

    @property
    def secure_cookies(self) -> bool:
        return self.origin.startswith("https://")

    @property
    def session_cookie(self) -> str:
        return "__Host-foreman_session" if self.secure_cookies else "foreman_session"

    @property
    def oauth_cookie(self) -> str:
        return "__Host-foreman_oauth" if self.secure_cookies else "foreman_oauth"


def _config_values(*names: str) -> tuple[str, ...] | None:
    values = tuple(os.getenv(name, "") for name in names)
    if not any(values):
        return None
    if not all(values):
        raise ValueError(f"Set all of {', '.join(names)} to enable the provider.")
    return values


def auth_config_from_env() -> AuthConfig | None:
    secret = os.getenv("FOREMAN_JWT_SECRET")
    if secret is None:
        return None
    google = _config_values("GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET")
    gmail = _config_values("GMAIL_CLIENT_ID", "GMAIL_CLIENT_SECRET", "GMAIL_REFRESH_TOKEN", "GMAIL_FROM_ADDRESS")
    return AuthConfig(
        secret=secret,
        origin=os.getenv("FOREMAN_PUBLIC_ORIGIN", ""),
        valkey_url=os.getenv("VALKEY_URL", ""),
        google=GoogleConfig(*google) if google else None,
        gmail=GmailConfig(*gmail) if gmail else None,
    )
