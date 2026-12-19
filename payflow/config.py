"""Runtime configuration for PayFlow AI. Secrets come from .env or the Connections page."""

from __future__ import annotations

import copy
import hashlib
import ipaddress
import os
import re
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

from dotenv import load_dotenv

from .providers import AZURE_HOSTS, PROVIDERS

BASE_DIR = Path(__file__).resolve().parent.parent
ENV_FILE = BASE_DIR / ".env"
load_dotenv(ENV_FILE)

LOCAL_COMPOSER = "built-in composer"
# Hosted: sign-in, one workspace per account. Turned on by PAYFLOW_ACCOUNTS=on, and always on Vercel.
HOSTED = os.getenv("PAYFLOW_ACCOUNTS", "").strip().lower() in ("1", "on", "true", "yes") or bool(os.getenv("VERCEL"))
DATA_DIR = Path(os.getenv("PAYFLOW_DATA") or ("/tmp/payflow" if os.getenv("VERCEL") else BASE_DIR / "data"))
TEAMS_HOST_SUFFIXES = (".logic.azure.com", ".webhook.office.com", ".powerplatform.com", ".powerautomate.com")


def _env(name: str, default: str = ""):
    return field(default_factory=lambda: (os.getenv(name, default) or default).strip())


def _models_from_env() -> dict[str, dict[str, str]]:
    found = {}
    for pid, p in PROVIDERS.items():
        tag = pid.upper()
        one = {
            "key": os.getenv(f"{tag}_API_KEY", "").strip(),
            "model": os.getenv(f"{tag}_MODEL", "").strip() or p.default_model,
            "url": os.getenv(f"{tag}_BASE_URL", "").strip(),
        }
        if one["key"] or os.getenv(f"{tag}_MODEL") or one["url"]:
            found[pid] = one
    return found


@dataclass
class Settings:
    """Mutable runtime settings loaded from environment variables."""

    db_path: Path = field(default_factory=lambda: Path(os.getenv("PAYFLOW_DB") or BASE_DIR / "payflow_v5.db"))
    hindsight_api_url: str = _env("HINDSIGHT_API_URL", "https://api.hindsight.vectorize.io")
    hindsight_api_key: str = _env("HINDSIGHT_API_KEY")
    hindsight_bank_id: str = _env("HINDSIGHT_BANK_ID", "payflow-ai")
    first_model: str = _env("LLM_PROVIDER", "auto")
    models: dict[str, dict[str, str]] = field(default_factory=_models_from_env)
    owner_name: str = _env("OWNER_NAME", "Aditya")
    owner_email: str = _env("OWNER_EMAIL")
    owner_upi_id: str = _env("OWNER_UPI_ID", "payflow@okaxis")
    n8n_webhook_url: str = _env("N8N_WEBHOOK_URL")
    n8n_webhook_secret: str = _env("N8N_WEBHOOK_SECRET")
    teams_webhook_url: str = _env("TEAMS_WEBHOOK_URL")
    public_app_url: str = _env("PUBLIC_APP_URL", "http://127.0.0.1:8000")
    app_access_token: str = _env("APP_ACCESS_TOKEN")

    def client_link_base(self) -> str:
        """Clients can open a payment page only when PayFlow has a public address."""
        host = urlparse(self.public_app_url).hostname or ""
        return "" if host in ("", "localhost", "127.0.0.1") else self.public_app_url.rstrip("/")

    # --- models ---

    def model_url(self, pid: str) -> str:
        saved = self.models.get(pid, {}).get("url", "")
        if pid == "azure" and saved:
            return saved.rstrip("/").removesuffix("/openai/v1") + "/openai/v1"
        return (saved or PROVIDERS[pid].base_url).rstrip("/")

    def model_ready(self, pid: str) -> bool:
        one, p = self.models.get(pid), PROVIDERS.get(pid)
        return bool(one and p and one["model"] and self.model_url(pid) and (one["key"] or not p.needs_key))

    def llm_order(self) -> list[str]:
        """Connected models, the owner's first choice leading. The rest are backups."""
        ready = [pid for pid in PROVIDERS if self.model_ready(pid)]
        return sorted(ready, key=lambda pid: pid != self.first_model.lower())

    def active_llm_name(self) -> str:
        order = self.llm_order()
        return f"{PROVIDERS[order[0]].name}, {self.models[order[0]]['model']}" if order else LOCAL_COMPOSER

    def public_summary(self) -> dict:
        """Status for the UI. Never includes a secret value."""
        order = self.llm_order()
        return {
            "hindsight_key_configured": bool(self.hindsight_api_key),
            "llm_mode": self.active_llm_name(),
            "llm_configured": bool(order),
            "models": [
                {
                    "id": p.id, "name": p.name, "note": p.note, "needs_key": p.needs_key, "asks_url": p.asks_url,
                    "model": self.models.get(p.id, {}).get("model", p.default_model), "url": self.model_url(p.id) if p.asks_url else "",
                    "has_key": bool(self.models.get(p.id, {}).get("key")), "key_url": p.key_url, "ready": p.id in order, "first": bool(order) and order[0] == p.id,
                }
                for p in PROVIDERS.values()
            ],
            "owner_name": self.owner_name,
            "owner_upi_id": self.owner_upi_id,
            "n8n_configured": bool(self.n8n_webhook_url),
            "teams_configured": bool(self.teams_webhook_url),
            "public_url": self.public_app_url.rstrip("/"),
        }


def remember(values: dict[str, str], path: Path | None = None) -> None:
    """Keep settings after a restart by writing them to .env, readable only by this user."""
    path = path or ENV_FILE
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    for name, value in values.items():
        if not re.fullmatch(r"[A-Z0-9_]+", name) or any(c in value for c in "\r\n"):
            raise ValueError("That value can't be saved. Remove any line breaks.")
        quoted = "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"
        lines = [line for line in lines if not line.startswith(f"{name}=")] + ([f"{name}={quoted}"] if value else [])
    path.touch(mode=0o600, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _is_public(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_global
    except ValueError:
        return "." in host and not host.endswith((".internal", ".local", ".localhost"))


def validate_outbound_url(url: str, kind: str) -> str:
    """Reject addresses that could be used to reach internal services."""
    url = url.strip()
    parsed = urlparse(url)
    host, local = (parsed.hostname or "").lower(), (parsed.hostname or "").lower() in ("localhost", "127.0.0.1", "::1")
    if not host or parsed.username or parsed.scheme not in ("http", "https"):
        raise ValueError("That address isn't complete. It should start with https://")
    if kind == "teams":
        if parsed.scheme != "https" or not host.endswith(TEAMS_HOST_SUFFIXES):
            raise ValueError("Use the https webhook address that Teams Workflows gave you.")
    elif kind == "azure":
        if parsed.scheme != "https" or not host.endswith(AZURE_HOSTS):
            raise ValueError("The Azure address looks like https://your-name.openai.azure.com")
    elif kind == "model":
        if not local and (parsed.scheme != "https" or not _is_public(host)):
            raise ValueError("Use an https address, or a model running on this computer (http://localhost).")
    elif local:
        if parsed.port != 5678:
            raise ValueError("A local n8n must be on its default port, 5678.")
    elif parsed.scheme != "https" or not _is_public(host):
        raise ValueError("The n8n webhook must be a public https address, or a local n8n on port 5678.")
    return url


def secret_key() -> bytes:
    """Signs sign-in cookies and locks saved keys. Set SECRET_KEY when hosted."""
    given = os.getenv("SECRET_KEY", "").strip()
    if given:
        return given.encode()
    seed = os.getenv("DATABASE_URL") or os.getenv("POSTGRES_URL") or str(BASE_DIR)
    return hashlib.sha256(b"payflow-fallback:" + seed.encode()).digest()


def shares_server_keys() -> bool:
    """Hosted accounts bring their own keys. Set SHARE_SERVER_KEYS=on to let them use the server's instead."""
    return os.getenv("SHARE_SERVER_KEYS", "").strip().lower() in ("1", "on", "true", "yes")


def account_base(base: Settings) -> Settings:
    """What a new account starts with: the server's settings without its keys, so nobody spends the owner's credits.
    The demo keeps the server's keys."""
    if shares_server_keys():
        return base
    out = copy.deepcopy(base)
    out.models, out.first_model = {}, "auto"
    out.hindsight_api_key = out.n8n_webhook_url = out.n8n_webhook_secret = out.teams_webhook_url = ""
    return out


def settings_with(base: Settings, saved: dict[str, str]) -> Settings:
    """A workspace's settings: the server's, with what the workspace saved on top."""
    out = copy.deepcopy(base)
    names = {"LLM_PROVIDER": "first_model"}
    parts = {f"{pid.upper()}_{part}": (pid, key) for pid in PROVIDERS for part, key in (("API_KEY", "key"), ("MODEL", "model"), ("BASE_URL", "url"))}
    for name, value in saved.items():
        if name in parts:
            pid, key = parts[name]
            one = out.models.setdefault(pid, {"key": "", "model": PROVIDERS[pid].default_model, "url": ""})
            one[key] = value
            continue
        field_name = names.get(name, name.lower())
        if field_name in out.__dataclass_fields__ and field_name not in ("db_path", "public_app_url", "app_access_token", "hindsight_api_url"):
            setattr(out, field_name, value)
    for pid in PROVIDERS:  # a model the workspace removed
        if saved.get(f"{pid.upper()}_API_KEY") == "" and saved.get(f"{pid.upper()}_MODEL") == "":
            out.models.pop(pid, None)
    return out


_server_settings = Settings()
current_settings: ContextVar[Settings | None] = ContextVar("payflow_settings", default=None)


class _SettingsForThisRequest:
    """Reads and changes the settings of the workspace serving this request, or the server's."""

    def __getattr__(self, name):
        return getattr(current_settings.get() or _server_settings, name)

    def __setattr__(self, name, value):
        setattr(current_settings.get() or _server_settings, name, value)

    def __delattr__(self, name):
        raise AttributeError("Settings can be changed, not removed.")


def server_settings() -> Settings:
    return _server_settings


settings: Settings = _SettingsForThisRequest()  # type: ignore[assignment]
