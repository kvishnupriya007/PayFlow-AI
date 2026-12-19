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

from . import db, mailer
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


class NeedsVerification(Exception):
    """The email address hasn't been confirmed with a code yet."""


CODE_MINUTES, CODE_TRIES, RESEND_SECONDS = 10, 5, 45
LOCK_AFTER, LOCK_MINUTES = 6, 15
COMMON = set("""password password1 password123 12345678 123456789 1234567890 qwerty123 qwertyuiop iloveyou admin123 welcome1
letmein123 abc12345 11111111 00000000 87654321 passw0rd football baseball sunshine princess dragon123 monkey123
india123 india@123 bharat123 payflow payflow123 invoice123 asdfghjkl zxcvbnm123 qwerty12345 aa123456""".split())


def password_problem(password: str, email: str = "", name: str = "") -> str:
    """Why a password is too weak, in plain words, or "" when it's fine."""
    if len(password) < 10:
        return "Use at least 10 characters."
    if len(password) > 200:
        return "Use at most 200 characters."
    low = password.lower()
    if low in COMMON or len(set(low)) < 5:
        return "That password is too common. Choose another."
    for part in [email.split("@")[0].lower(), *name.lower().split()]:
        if len(part) >= 4 and part in low:
            return "Don't use your name or email address in your password."
    kinds = sum(bool(re.search(p, password)) for p in (r"[a-z]", r"[A-Z]", r"[0-9]", r"[^A-Za-z0-9]"))
    if kinds < 3 and len(password) < 16:
        return "Mix upper and lower case letters, numbers or symbols, or use 16 characters or more."
    return ""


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
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS auth_codes (
                    email TEXT NOT NULL,
                    purpose TEXT NOT NULL,
                    code_hash TEXT NOT NULL,
                    expires_at INTEGER NOT NULL,
                    attempts INTEGER DEFAULT 0,
                    sent_at INTEGER NOT NULL,
                    PRIMARY KEY (email, purpose)
                )
                """
            )
        for column in ("verified INTEGER DEFAULT 1", "session_version INTEGER DEFAULT 0", "failed_logins INTEGER DEFAULT 0", "locked_until INTEGER DEFAULT 0"):
            try:  # older databases get the new columns
                with db.connect(self.where) as conn:
                    conn.execute(f"ALTER TABLE users ADD COLUMN {column}")
            except Exception:  # noqa: BLE001 - the column is already there
                pass
        self._seen: dict[str, tuple[float, int]] = {}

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
        """Creates the account. With an email service set up, it stays unconfirmed until the emailed code is entered."""
        email = email.strip().lower()
        self._throttle("signup:" + ip, limit=10, window=3600)
        if not EMAIL_RE.match(email):
            raise ValueError("Enter a valid email address.")
        problem = password_problem(password, email, name)
        if problem:
            raise ValueError(problem)
        with db.connect(self.where) as conn:
            taken = conn.execute("SELECT provider, verified FROM users WHERE email = ?", (email,)).fetchone()
        if taken and taken["provider"] == "email" and not taken["verified"]:
            # never confirmed: whoever proves they own the address now gets to set the password
            with db.connect(self.where) as conn:
                conn.execute("UPDATE users SET password = ?, name = ? WHERE provider = 'email' AND subject = ?", (hash_password(password), name.strip()[:80] or email.split("@")[0], email))
            self.send_code(email, "verify", ip)
            return self._find("email", email)  # type: ignore[return-value]
        if taken:
            how = {"email": "your password", "google": "Google", "microsoft": "Microsoft"}.get(taken["provider"], "another way")
            raise ValueError(f"There's already an account for this email. Sign in with {how}.")
        try:
            user = self._create(email, name.strip() or email.split("@")[0], "email", email, hash_password(password))
        except db.IntegrityError:
            raise ValueError("There's already an account for this email. Sign in instead.") from None
        if mailer.mail_ready():
            with db.connect(self.where) as conn:
                conn.execute("UPDATE users SET verified = 0 WHERE id = ?", (user["id"],))
            self.send_code(email, "verify", ip)
            user["verified"] = 0
        return user

    def sign_in(self, email: str, password: str, ip: str) -> dict:
        email = email.strip().lower()
        self._throttle(f"signin:{ip}:{email}")
        user = self._find("email", email)
        if user and user["locked_until"] and user["locked_until"] > time.time():
            minutes = max(1, round((user["locked_until"] - time.time()) / 60))
            raise TooManyTries(f"Too many wrong passwords. Try again in {minutes} minutes, or reset your password.")
        # Same work and the same answer whether or not the account exists
        stored = user["password"] if user else "scrypt$AAAAAAAAAAAAAAAAAAAAAA$AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
        if not check_password(password, stored) or not user:
            if user:
                failed = (user["failed_logins"] or 0) + 1
                locked = int(time.time() + LOCK_MINUTES * 60) if failed >= LOCK_AFTER else 0
                with db.connect(self.where) as conn:
                    conn.execute("UPDATE users SET failed_logins = ?, locked_until = ? WHERE id = ?", (0 if locked else failed, locked, user["id"]))
            raise ValueError("That email and password don't match. Check them, or reset your password.")
        with db.connect(self.where) as conn:
            conn.execute("UPDATE users SET failed_logins = 0, locked_until = 0 WHERE id = ?", (user["id"],))
        if not user["verified"]:
            self.send_code(email, "verify", ip, quiet=True)
            raise NeedsVerification("Confirm your email first. We've sent you a 6-digit code.")
        self.touch(user["id"])
        return user

    # --- one-time codes, for confirming an email address and resetting a password ---

    def _code_hash(self, email: str, purpose: str, code: str) -> str:
        return hmac.new(secret_key(), f"{purpose}:{email}:{code}".encode(), hashlib.sha256).hexdigest()

    def send_code(self, email: str, purpose: str, ip: str, quiet: bool = False) -> None:
        """Emails a 6-digit code that works for 10 minutes. Codes are stored only as a keyed hash."""
        email = email.strip().lower()
        self._throttle(f"code:{ip}", limit=12, window=3600)
        now = int(time.time())
        with db.connect(self.where) as conn:
            row = conn.execute("SELECT sent_at FROM auth_codes WHERE email = ? AND purpose = ?", (email, purpose)).fetchone()
        if row and now - row["sent_at"] < RESEND_SECONDS:
            if quiet:
                return
            raise TooManyTries(f"A code was just sent. Wait {RESEND_SECONDS - (now - row['sent_at'])} seconds before asking for another.")
        code = f"{secrets.randbelow(1_000_000):06d}"
        with db.connect(self.where) as conn:
            conn.execute("DELETE FROM auth_codes WHERE email = ? AND purpose = ?", (email, purpose))
            conn.execute("INSERT INTO auth_codes (email, purpose, code_hash, expires_at, attempts, sent_at) VALUES (?, ?, ?, ?, 0, ?)",
                         (email, purpose, self._code_hash(email, purpose, code), now + CODE_MINUTES * 60, now))
        if purpose == "verify":
            sent = mailer.send(email, f"Your PayFlow code: {code}", "Confirm your email", [f"Enter this code in PayFlow to finish creating your account. It works for {CODE_MINUTES} minutes.", "If you didn't sign up, you can ignore this email."], code)
        else:
            sent = mailer.send(email, f"Your PayFlow reset code: {code}", "Reset your password", [f"Enter this code in PayFlow to choose a new password. It works for {CODE_MINUTES} minutes.", "If you didn't ask for this, ignore this email. Your password hasn't changed."], code)
        self.last_code = code  # only read by tests
        if not sent and not quiet:
            raise ValueError("The email couldn't be sent. Try again in a minute.")

    def _use_code(self, email: str, purpose: str, code: str) -> None:
        email, code = email.strip().lower(), re.sub(r"\D", "", code)
        with db.connect(self.where) as conn:
            row = conn.execute("SELECT * FROM auth_codes WHERE email = ? AND purpose = ?", (email, purpose)).fetchone()
        if not row or row["expires_at"] < time.time():
            raise ValueError("That code has expired. Ask for a new one.")
        if row["attempts"] >= CODE_TRIES:
            raise TooManyTries("Too many wrong codes. Ask for a new one.")
        if len(code) != 6 or not hmac.compare_digest(row["code_hash"], self._code_hash(email, purpose, code)):
            with db.connect(self.where) as conn:
                conn.execute("UPDATE auth_codes SET attempts = attempts + 1 WHERE email = ? AND purpose = ?", (email, purpose))
            left = CODE_TRIES - row["attempts"] - 1
            raise ValueError(f"That code isn't right. {left} {'try' if left == 1 else 'tries'} left." if left else "That code isn't right. Ask for a new one.")
        with db.connect(self.where) as conn:
            conn.execute("DELETE FROM auth_codes WHERE email = ? AND purpose = ?", (email, purpose))

    def verify(self, email: str, code: str) -> dict:
        self._use_code(email, "verify", code)
        with db.connect(self.where) as conn:
            conn.execute("UPDATE users SET verified = 1 WHERE provider = 'email' AND subject = ?", (email.strip().lower(),))
        user = self._find("email", email.strip().lower())
        if not user:
            raise ValueError("There's no account for this email. Sign up first.")
        self.touch(user["id"])
        return user

    def forgot(self, email: str, ip: str) -> None:
        """Sends a reset code if there's a password account for this email. The answer is the same either way."""
        email = email.strip().lower()
        user = self._find("email", email)
        if user:
            try:
                self.send_code(email, "reset", ip, quiet=True)
            except TooManyTries:
                pass

    def reset(self, email: str, code: str, password: str) -> dict:
        email = email.strip().lower()
        user = self._find("email", email)
        if not user:
            raise ValueError("That code has expired. Ask for a new one.")
        problem = password_problem(password, email, user["name"])
        if problem:
            raise ValueError(problem)
        self._use_code(email, "reset", code)
        with db.connect(self.where) as conn:  # every other session ends, and a reset also confirms the address
            conn.execute("UPDATE users SET password = ?, session_version = session_version + 1, failed_logins = 0, locked_until = 0, verified = 1 WHERE id = ?",
                         (hash_password(password), user["id"]))
        self._seen.pop(user["id"], None)
        return self.get(user["id"])  # type: ignore[return-value]

    def change_password(self, user_id: str, current: str, new: str) -> dict:
        user = self.get(user_id)
        if not user or user["provider"] != "email":
            raise ValueError("You sign in with Google or Microsoft, so there's no PayFlow password to change.")
        if not check_password(current, user["password"]):
            raise ValueError("Your current password isn't right.")
        problem = password_problem(new, user["email"], user["name"])
        if problem:
            raise ValueError(problem)
        with db.connect(self.where) as conn:
            conn.execute("UPDATE users SET password = ?, session_version = session_version + 1 WHERE id = ?", (hash_password(new), user_id))
        self._seen.pop(user_id, None)
        return self.get(user_id)  # type: ignore[return-value]

    def sign_out_everywhere(self, user_id: str) -> dict:
        with db.connect(self.where) as conn:
            conn.execute("UPDATE users SET session_version = session_version + 1 WHERE id = ?", (user_id,))
        self._seen.pop(user_id, None)
        return self.get(user_id)  # type: ignore[return-value]

    def session_ok(self, user_id: str, version: int) -> bool:
        """A session is valid while its version matches the account's. Checked at most every 10 seconds per server."""
        seen = self._seen.get(user_id)
        if not seen or time.monotonic() - seen[0] > 10:
            user = self.get(user_id)
            if not user or (user["provider"] == "email" and not user["verified"]):
                self._seen.pop(user_id, None)
                return False
            seen = self._seen[user_id] = (time.monotonic(), user["session_version"] or 0)
        return seen[1] == version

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
