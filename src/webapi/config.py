"""Application settings from environment variables (and an optional .env file).

Secrets (API keys, OAuth client secrets, encryption keys) are read here and
never logged (repr=False). validate() refuses unknown or unsafe configurations.

Client IP behind a reverse proxy: the app uses request.client, which uvicorn
fills from X-Forwarded-For only for proxies listed in FORWARDED_ALLOW_IPS
(uvicorn --forwarded-allow-ips). The app never parses that header itself.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from agentcore.sources.meta_ads import DEFAULT_GRAPH_VERSION

ROOT = Path(__file__).resolve().parents[2]
ENVIRONMENTS = {"development", "test", "production"}
RUN_ACCESS = {"all", "admins"}


def _parse_value(value: str) -> str:
    """Unquote a .env value; allow only whitespace or a # comment after the closing quote."""
    if value[:1] in ("'", '"'):
        end = value.find(value[0], 1)
        if end > 0:
            rest = value[end + 1 :].strip()
            if rest == "" or rest.startswith("#"):
                return value[1:end]
    return value.split(" #", 1)[0].strip()


def load_env_file(path: Path) -> None:
    """Minimal .env loader: KEY=VALUE lines, optional `export `, quotes, # comments.

    Non-empty real environment variables win. A BOM is tolerated. Values are
    never printed, even on errors.
    """
    if not path.is_file():
        return
    try:
        text = path.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError:
        raise SystemExit(f"{path.name}: zapisz plik jako UTF-8") from None
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key, value = key.strip(), _parse_value(value.strip())
        if key and value and not os.environ.get(key):
            os.environ[key] = value


def _env(name: str, default: str | None = None) -> str | None:
    value = os.getenv(name)
    return value if value not in (None, "") else default


def _bool(name: str, default: bool) -> bool:
    value = _env(name)
    return default if value is None else value.strip().lower() in ("1", "true", "yes", "on")


def _int(name: str, default: int) -> int:
    value = _env(name)
    return default if value is None else int(value)


def _list(name: str) -> list[str]:
    return [x.strip() for x in (_env(name) or "").split(",") if x.strip()]


def _default_provider() -> str:
    explicit = _env("LLM_PROVIDER")
    if explicit:
        return explicit
    return "claude" if (_env("ANTHROPIC_API_KEY") or _env("ANTHROPIC_AUTH_TOKEN")) else "demo"


@dataclass
class Settings:
    environment: str = field(default_factory=lambda: (_env("APP_ENV", "development") or "development").strip().lower())
    provider: str = field(default_factory=_default_provider)
    database_url: str = field(
        default_factory=lambda: _env("DATABASE_URL") or f"sqlite:///{(ROOT / 'data' / 'app.db').as_posix()}",
        repr=False,
    )
    public_base_url: str = field(default_factory=lambda: (_env("PUBLIC_BASE_URL") or "http://localhost:8000").rstrip("/"))
    extra_allowed_hosts: list[str] = field(default_factory=lambda: _list("ALLOWED_HOSTS"))
    cors_origins: list[str] = field(default_factory=lambda: _list("CORS_ORIGINS"))

    # Encryption of stored secrets (OAuth tokens, API keys). Comma-separated
    # Fernet keys; the first encrypts, all decrypt (rotation: see auth.rekey).
    encryption_keys: list[str] = field(default_factory=lambda: _list("APP_ENCRYPTION_KEYS"), repr=False)
    dev_key_file: Path = field(default_factory=lambda: ROOT / "data" / "encryption.key")

    # Accounts and sessions
    session_idle_hours: int = field(default_factory=lambda: _int("SESSION_IDLE_HOURS", 72))
    session_absolute_days: int = field(default_factory=lambda: _int("SESSION_ABSOLUTE_DAYS", 30))
    registration_open: bool = field(default_factory=lambda: _bool("REGISTRATION_OPEN", True))
    registration_explicit: bool = field(default_factory=lambda: _env("REGISTRATION_OPEN") is not None)
    # E-mails that become administrators when they register (production bootstrap)
    admin_emails: list[str] = field(default_factory=lambda: [e.lower() for e in _list("ADMIN_EMAILS")])

    # Paid model runs: who may run them and how many
    run_access: str = field(default_factory=lambda: (_env("RUN_ACCESS", "") or "").strip().lower())
    max_runs_per_user_per_day: int = field(default_factory=lambda: _int("MAX_RUNS_PER_USER_PER_DAY", 20))
    max_runs_per_day: int = field(default_factory=lambda: _int("MAX_RUNS_PER_DAY", 200))
    max_concurrent_runs: int = field(default_factory=lambda: _int("MAX_CONCURRENT_RUNS", 2))
    max_body_bytes: int = field(default_factory=lambda: _int("MAX_BODY_BYTES", 512_000))

    # OAuth apps (registered by the operator in Google Cloud / Meta for Developers)
    google_client_id: str | None = field(default_factory=lambda: _env("GOOGLE_OAUTH_CLIENT_ID"))
    google_client_secret: str | None = field(default_factory=lambda: _env("GOOGLE_OAUTH_CLIENT_SECRET"), repr=False)
    meta_app_id: str | None = field(default_factory=lambda: _env("META_APP_ID"))
    meta_app_secret: str | None = field(default_factory=lambda: _env("META_APP_SECRET"), repr=False)
    meta_graph_version: str = field(
        default_factory=lambda: _env("META_GRAPH_VERSION", DEFAULT_GRAPH_VERSION) or DEFAULT_GRAPH_VERSION
    )

    frontend_dir: Path = field(default_factory=lambda: ROOT / "frontend")

    @property
    def is_production(self) -> bool:
        return self.environment == "production"

    @property
    def effective_run_access(self) -> str:
        """Who may start runs with the real (paid) model: "all" or "admins"."""
        if self.run_access in RUN_ACCESS:
            return self.run_access
        return "admins" if self.is_production else "all"

    @property
    def cookie_secure(self) -> bool:
        return urlsplit(self.public_base_url).scheme == "https"

    @property
    def session_cookie_name(self) -> str:
        # __Host- prefix: Secure, Path=/, no Domain -> cannot be set by subdomains
        return "__Host-session" if self.cookie_secure else "agent_session"

    @property
    def device_cookie_name(self) -> str:
        return "__Host-device" if self.cookie_secure else "agent_device"

    @property
    def public_host(self) -> str:
        return urlsplit(self.public_base_url).hostname or "localhost"

    @property
    def is_local(self) -> bool:
        return self.public_host in ("localhost", "127.0.0.1")

    @property
    def public_origin(self) -> str:
        parts = urlsplit(self.public_base_url)
        return f"{parts.scheme}://{parts.netloc}"

    @property
    def allowed_hosts(self) -> list[str]:
        hosts = {self.public_host, *self.extra_allowed_hosts}
        if not self.is_production:
            hosts |= {"localhost", "127.0.0.1", "testserver"}
        return sorted(hosts)

    @property
    def allowed_origins(self) -> set[str]:
        origins = {self.public_origin, *self.cors_origins}
        parts = urlsplit(self.public_base_url)
        if not self.is_production and self.is_local:
            # Local development: the GUI may be opened as localhost or 127.0.0.1
            port = f":{parts.port}" if parts.port else ""
            origins |= {f"{parts.scheme}://localhost{port}", f"{parts.scheme}://127.0.0.1{port}"}
        return origins

    def validate(self) -> None:
        """Refuse unknown or unsafe settings (called at startup)."""
        if self.environment not in ENVIRONMENTS:
            raise RuntimeError(f"APP_ENV must be one of {sorted(ENVIRONMENTS)}")
        if self.run_access and self.run_access not in RUN_ACCESS:
            raise RuntimeError(f"RUN_ACCESS must be one of {sorted(RUN_ACCESS)}")
        if not self.is_production:
            return
        problems = []
        if not self.cookie_secure:
            problems.append("PUBLIC_BASE_URL must use https in production")
        if not self.encryption_keys:
            problems.append("APP_ENCRYPTION_KEYS must be set in production")
        if not self.registration_explicit:
            problems.append("set REGISTRATION_OPEN explicitly (true or false) in production")
        if any(o == "*" or not o.startswith("https://") for o in self.cors_origins):
            problems.append("CORS_ORIGINS must list https origins only (no *) in production")
        if problems:
            raise RuntimeError("Unsafe production configuration: " + "; ".join(problems))
