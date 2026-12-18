"""Accounts: sign up and sign in with email, Google or Microsoft. Each account gets its own workspace."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import time
from collections import defaultdict, deque
from datetime import datetime, timezone
from urllib.parse import urlencode

import httpx

from . import db
from .config import DATA_DIR, secret_key

SESSION_COOKIE = "pf_session"
SESSION_DAYS = 14
EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]+\.[^@\s]{2,}$")

OAUTH = {
    "google": {
        "name": "Google",
        "authorize": "https://accounts.google.com/o/oauth2/v2/auth",
        "token": "https://oauth2.googleapis.com/token",
        "userinfo": "https://openidconnect.googleapis.com/v1/userinfo",
        "scope": "openid email profile",
    },
    "microsoft": {
        "name": "Microsoft",
        "authorize": "https://login.microsoftonline.com/{tenant}/oauth2/v2.0/authorize",
        "token": "https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token",
        "userinfo": "https://graph.microsoft.com/oidc/userinfo",
        "scope": "openid email profile User.Read",
    },
}


def oauth_ready(provider: str) -> bool:
    tag = provider.upper()
    return bool(os.getenv(f"{tag}_CLIENT_ID", "").strip() and os.getenv(f"{tag}_CLIENT_SECRET", "").strip())


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


# --- signed values (sessions, OAuth state) ---


def sign(payload: dict, seconds: int) -> str:
    body = _b64(json.dumps({**payload, "exp": int(time.time()) + seconds}, separators=(",", ":")).encode())
    mac = _b64(hmac.new(secret_key(), body.encode(), hashlib.sha256).digest())
    return f"{body}.{mac}"


def unsign(value: str) -> dict | None:
    try:
        body, mac = value.split(".", 1)
        good = _b64(hmac.new(secret_key(), body.encode(), hashlib.sha256).digest())
        if not hmac.compare_digest(mac, good):
            return None
        data = json.loads(_unb64(body))
        return data if data.get("exp", 0) > time.time() else None
    except (ValueError, json.JSONDecodeError):
        return None


# --- passwords ---


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32)
    return f"scrypt${_b64(salt)}${_b64(digest)}"


def check_password(password: str, stored: str) -> bool:
    try:
        _, salt, digest = stored.split("$")
        got = hashlib.scrypt(password.encode(), salt=_unb64(salt), n=2**14, r=8, p=1, dklen=32)
        return hmac.compare_digest(_b64(got), digest)
    except ValueError:
        return False


# --- saved keys are locked with the server's secret ---


def _lock_key() -> bytes:
    return base64.urlsafe_b64encode(hashlib.sha256(b"payflow-settings:" + secret_key()).digest())


def lock(values: dict[str, str]) -> str:
    from cryptography.fernet import Fernet

    return Fernet(_lock_key()).encrypt(json.dumps(values).encode()).decode()


def unlock(text: str) -> dict[str, str]:
    if not text:
        return {}
    from cryptography.fernet import Fernet, InvalidToken

    try:
        return json.loads(Fernet(_lock_key()).decrypt(text.encode()))
    except InvalidToken:
        return {}  # the secret changed: saved keys must be entered again


class TooManyTries(Exception):
    pass


class AccountStore:
    def __init__(self, where: str | None = None):
        if where is None:
            DATA_DIR.mkdir(parents=True, exist_ok=True)
            where = "pg:payflow_accounts" if db.uses_postgres() else str(DATA_DIR / "accounts.db")
        self.where = where
        self._tries: dict[str, deque[float]] = defaultdict(deque)
        with db.connect(self.where) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS users (
                    id TEXT PRIMARY KEY,
                    email TEXT NOT NULL,
                    name TEXT DEFAULT '',
                    provider TEXT NOT NULL,
                    subject TEXT NOT NULL,
                    password TEXT DEFAULT '',
                    settings TEXT DEFAULT '',
                    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                    last_seen TEXT DEFAULT '',
                    UNIQUE (provider, subject)
                )
                """
            )

    def _throttle(self, key: str, limit: int = 8, window: int = 900) -> None:
        now, seen = time.monotonic(), self._tries[key]
        while seen and now - seen[0] > window:
            seen.popleft()
        if len(seen) >= limit:
            raise TooManyTries("Too many tries. Wait 15 minutes and try again.")
        seen.append(now)

    def _find(self, provider: str, subject: str) -> dict | None:
        with db.connect(self.where) as conn:
            row = conn.execute("SELECT * FROM users WHERE provider = ? AND subject = ?", (provider, subject)).fetchone()
        return dict(row) if row else None

    def get(self, user_id: str) -> dict | None:
        with db.connect(self.where) as conn:
            row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        return dict(row) if row else None

    def count(self) -> int:
        with db.connect(self.where) as conn:
            return conn.execute("SELECT COUNT(*) AS n FROM users").fetchone()["n"]

    def _create(self, email: str, name: str, provider: str, subject: str, password: str = "") -> dict:
        user_id = "u" + secrets.token_hex(6)
        with db.connect(self.where) as conn:
            conn.execute(
                "INSERT INTO users (id, email, name, provider, subject, password) VALUES (?, ?, ?, ?, ?, ?)",
                (user_id, email, name[:80], provider, subject, password),
            )
        return self.get(user_id)  # type: ignore[return-value]

    def sign_up(self, email: str, password: str, name: str, ip: str) -> dict:
        email = email.strip().lower()
        self._throttle("signup:" + ip, limit=10, window=3600)
        if not EMAIL_RE.match(email):
            raise ValueError("Enter a valid email address.")
        if len(password) < 8:
            raise ValueError("Use a password of at least 8 characters.")
        if password.lower() in ("password", "12345678", "123456789", "qwertyui", email):
            raise ValueError("That password is too easy to guess. Choose another.")
        with db.connect(self.where) as conn:
            taken = conn.execute("SELECT provider FROM users WHERE email = ?", (email,)).fetchone()
        if taken:
            how = {"email": "your password", "google": "Google", "microsoft": "Microsoft"}.get(taken["provider"], "another way")
            raise ValueError(f"There's already an account for this email. Sign in with {how}.")
        try:
            return self._create(email, name.strip() or email.split("@")[0], "email", email, hash_password(password))
        except db.IntegrityError:
            raise ValueError("There's already an account for this email. Sign in instead.") from None

    def sign_in(self, email: str, password: str, ip: str) -> dict:
        email = email.strip().lower()
        self._throttle(f"signin:{ip}:{email}")
        user = self._find("email", email)
        # Same work and the same answer whether or not the account exists
        stored = user["password"] if user else "scrypt$AAAAAAAAAAAAAAAAAAAAAA$AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
        if not check_password(password, stored) or not user:
            raise ValueError("That email and password don't match. Check them, or sign up.")
        self.touch(user["id"])
        return user

    def touch(self, user_id: str) -> None:
        with db.connect(self.where) as conn:
            conn.execute("UPDATE users SET last_seen = ? WHERE id = ?", (datetime.now(timezone.utc).isoformat(timespec="seconds"), user_id))

    def from_provider(self, provider: str, info: dict) -> dict:
        subject, email = str(info.get("sub", "")), str(info.get("email", "")).strip().lower()
        if not subject or not email:
            raise ValueError(f"{OAUTH[provider]['name']} didn't share an email address. Sign up with email instead.")
        if provider == "google" and info.get("email_verified") is False:
            raise ValueError("Confirm your Google email address first, then try again.")
        user = self._find(provider, subject)
        if not user:  # accounts are never joined by email alone, so nobody can claim yours first
            user = self._create(email, str(info.get("name", "")), provider, subject)
        self.touch(user["id"])
        return user

    def saved_settings(self, user_id: str) -> dict[str, str]:
        user = self.get(user_id)
        return unlock(user["settings"]) if user else {}

    def save_settings(self, user_id: str, values: dict[str, str]) -> None:
        merged = {**self.saved_settings(user_id), **values}
        with db.connect(self.where) as conn:
            conn.execute("UPDATE users SET settings = ? WHERE id = ?", (lock(merged), user_id))

    def delete(self, user_id: str) -> None:
        with db.connect(self.where) as conn:
            conn.execute("DELETE FROM users WHERE id = ?", (user_id,))

    def all_ids(self) -> list[str]:
        with db.connect(self.where) as conn:
            return [r["id"] for r in conn.execute("SELECT id FROM users").fetchall()]


# --- Google and Microsoft sign-in (OAuth 2.0 authorization code flow) ---


def _endpoint(provider: str, kind: str) -> str:
    return OAUTH[provider][kind].format(tenant=os.getenv("MICROSOFT_TENANT", "common").strip() or "common")


def authorize_url(provider: str, redirect_uri: str, state: str) -> str:
    params = {
        "client_id": os.getenv(f"{provider.upper()}_CLIENT_ID", "").strip(),
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": OAUTH[provider]["scope"],
        "state": state,
        "prompt": "select_account",
    }
    return _endpoint(provider, "authorize") + "?" + urlencode(params)


def finish_oauth(provider: str, code: str, redirect_uri: str) -> dict:
    tag = provider.upper()
    with httpx.Client(timeout=15) as http:
        token = http.post(_endpoint(provider, "token"), data={
            "client_id": os.getenv(f"{tag}_CLIENT_ID", "").strip(),
            "client_secret": os.getenv(f"{tag}_CLIENT_SECRET", "").strip(),
            "code": code, "grant_type": "authorization_code", "redirect_uri": redirect_uri,
        })
        if token.status_code != 200:
            raise ValueError(f"{OAUTH[provider]['name']} sign-in didn't finish. Try again.")
        info = http.get(_endpoint(provider, "userinfo"), headers={"Authorization": f"Bearer {token.json()['access_token']}"})
        if info.status_code != 200:
            raise ValueError(f"{OAUTH[provider]['name']} didn't share your profile. Try again.")
        return info.json()
