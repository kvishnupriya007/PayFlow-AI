"""Hosted PayFlow: accounts, separate workspaces, the demo and the database layer."""

import os

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import create_app
from payflow import accounts, db
from payflow.config import server_settings

settings = server_settings()  # the real object, so monkeypatch can restore it

NEW = {"client_name": "Rohan Mehta", "client_email": "rohan@example.com", "service": "Logo", "amount": 9000, "due_date": "2026-12-01"}


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    for name in ("hindsight_api_key", "teams_webhook_url", "n8n_webhook_url", "app_access_token"):
        monkeypatch.setattr(settings, name, "")
    monkeypatch.setattr(settings, "models", {})


@pytest.fixture
def hosted(tmp_path):
    app = create_app(tmp_path / "t.db", hosted=True, account_store=accounts.AccountStore(str(tmp_path / "accounts.db")))
    return lambda: TestClient(app)


def sign_up(c, email="meg@example.com", password="a long password"):
    r = c.post("/api/auth/signup", json={"email": email, "password": password, "name": "Meg"})
    assert r.status_code == 200, r.text
    return c


def test_vercel_finds_a_fastapi_instance_named_app():
    import app as module
    assert isinstance(module.app, FastAPI)


def test_the_api_asks_for_sign_in(hosted):
    r = hosted().get("/api/state")
    assert r.status_code == 401 and r.json()["sign_in"] is True
    assert hosted().get("/api/health").status_code == 200


def test_the_demo_opens_without_an_account(hosted):
    c = hosted()
    assert c.get("/demo", follow_redirects=False).headers["location"] == "/app?tour=1"
    state = c.get("/api/state").json()
    assert len(state["invoices"]) == 8 and state["config"]["stage"] == "day30"
    assert c.get("/api/auth/me").json()["demo"] is True
    r = c.post("/api/settings", json={"owner_name": "Someone", "keep": True})
    assert r.status_code == 400 and "shared" in r.json()["detail"]


def test_each_account_sees_only_its_own_invoices(hosted):
    a, b = sign_up(hosted()), sign_up(hosted(), "sam@example.com")
    assert a.get("/api/state").json()["invoices"] == []  # a new account starts empty
    inv = a.post("/api/invoices", json=NEW).json()
    assert [i["client_name"] for i in a.get("/api/state").json()["invoices"]] == ["Rohan Mehta"]
    assert b.get("/api/state").json()["invoices"] == []
    assert b.post(f"/api/invoices/{inv['invoice_id']}/mark-paid").status_code == 404
    # the client's payment page works without signing in, and only for that workspace
    token = inv["pay_token"]
    assert token.split(".")[0].startswith("u")
    assert hosted().get(f"/api/pay/{token}").json()["client_name"] == "Rohan Mehta"
    assert hosted().get("/api/pay/demo.made-up").status_code == 404
    assert hosted().get("/api/pay/no-prefix").status_code == 404


def test_saved_keys_are_locked_and_kept_per_account(hosted, tmp_path):
    a, b = sign_up(hosted()), sign_up(hosted(), "sam@example.com")
    assert a.post("/api/models/groq", json={"key": "gsk_secret_value", "model": "llama", "keep": True, "first": True}).status_code == 200
    assert a.get("/api/state").json()["config"]["llm_configured"] is True
    assert b.get("/api/state").json()["config"]["llm_configured"] is False
    raw = (tmp_path / "accounts.db").read_bytes()
    assert b"gsk_secret_value" not in raw  # encrypted at rest
    assert "gsk_secret_value" not in a.get("/api/state").text
    assert a.delete("/api/models/groq").status_code == 200
    assert a.get("/api/state").json()["config"]["llm_configured"] is False


def test_sign_in_checks_the_password_and_slows_guessing(hosted):
    sign_up(hosted())
    c = hosted()
    bad = c.post("/api/auth/signin", json={"email": "meg@example.com", "password": "wrong password"})
    assert bad.status_code == 400 and "don't match" in bad.json()["detail"]
    assert c.post("/api/auth/signin", json={"email": "MEG@example.com", "password": "a long password"}).status_code == 200
    assert c.get("/api/auth/me").json()["user"]["email"] == "meg@example.com"
    codes = [c.post("/api/auth/signin", json={"email": "meg@example.com", "password": "nope nope"}).status_code for _ in range(10)]
    assert 429 in codes
    again = hosted().post("/api/auth/signup", json={"email": "meg@example.com", "password": "another long one"})
    assert again.status_code == 400 and "already" in again.json()["detail"]


def test_tampered_sessions_are_refused(hosted):
    c = sign_up(hosted())
    value = c.cookies.get(accounts.SESSION_COOKIE)
    body, mac = value.split(".")
    forged = accounts._b64(b'{"u":"demo","exp":9999999999}') + "." + mac
    assert hosted().get("/api/state", headers={"Cookie": f"{accounts.SESSION_COOKIE}={forged}"}).status_code == 401
    assert hosted().get("/api/state", headers={"Cookie": f"{accounts.SESSION_COOKIE}={value}"}).status_code == 200
    assert accounts.unsign(value)["u"].startswith("u")


def test_signing_out_and_deleting_an_account(hosted, tmp_path):
    c = sign_up(hosted())
    c.post("/api/invoices", json=NEW)
    assert c.post("/api/account/delete", json={"text": "wrong@example.com"}).status_code == 400
    assert c.post("/api/account/delete", json={"text": "meg@example.com"}).status_code == 200
    assert not list(tmp_path.glob("workspace_u*.db"))
    assert c.get("/api/state").status_code == 401
    d = sign_up(hosted(), "kai@example.com")
    assert d.post("/api/auth/signout").status_code == 200
    assert d.get("/api/state").status_code == 401


def test_agents_and_google_need_setup_when_hosted(hosted, monkeypatch):
    c = sign_up(hosted())
    assert c.post("/mcp", json={}).status_code == 403
    assert c.get("/auth/google", follow_redirects=False).headers["location"] == "/login?error=google"
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "secret")
    r = hosted().get("/auth/google", follow_redirects=False)
    assert r.headers["location"].startswith("https://accounts.google.com/") and "pf_oauth" in r.headers["set-cookie"]
    assert hosted().get("/auth/google/callback?code=x&state=y", follow_redirects=False).headers["location"] == "/login?error=expired"


def test_oauth_accounts_are_never_joined_by_email(tmp_path):
    book = accounts.AccountStore(str(tmp_path / "a.db"))
    mine = book.sign_up("meg@example.com", "a long password", "Meg", "1.1.1.1")
    other = book.from_provider("microsoft", {"sub": "abc", "email": "meg@example.com"})
    assert other["id"] != mine["id"]
    assert book.from_provider("microsoft", {"sub": "abc", "email": "meg@example.com"})["id"] == other["id"]
    with pytest.raises(ValueError):
        book.from_provider("google", {"sub": "g1", "email": "x@example.com", "email_verified": False})


def test_local_copy_needs_no_sign_in(tmp_path):
    c = TestClient(create_app(tmp_path / "t.db"))
    assert c.get("/api/state").status_code == 200
    assert c.get("/login", follow_redirects=False).headers["location"] == "/app"


def test_postgres_translation():
    sql = db.translate("INSERT OR REPLACE INTO app_meta (key, value) VALUES (?, ?)", True)
    assert sql == "INSERT INTO app_meta (key, value) VALUES (%s, %s) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value"
    assert db.translate("INSERT INTO events (at) VALUES (?)", True).endswith("RETURNING id")
    assert "%%" in db.translate("DELETE FROM app_meta WHERE key LIKE 'decided:%' AND key = ?", True)


@pytest.mark.skipif(not os.getenv("TEST_DATABASE_URL"), reason="set TEST_DATABASE_URL to test with Postgres")
def test_everything_works_on_postgres(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DATABASE_URL", os.environ["TEST_DATABASE_URL"])
    app = create_app(tmp_path / "t.db", hosted=True, account_store=accounts.AccountStore("pg:payflow_accounts"))
    c = TestClient(app)
    c.get("/demo")
    assert len(c.get("/api/state").json()["invoices"]) == 8
    assert c.post("/api/round").status_code == 200
    a = sign_up(TestClient(app), f"pg{os.getpid()}@example.com")
    inv = a.post("/api/invoices", json=NEW).json()
    assert a.post(f"/api/invoices/{inv['invoice_id']}/draft").status_code == 200
    assert a.post(f"/api/invoices/{inv['invoice_id']}/reply", json={"text": "I'll pay on Friday"}).status_code == 200
    assert a.get("/api/results").status_code == 200
    assert TestClient(app).get(f"/api/pay/{inv['pay_token']}").json()["amount"] == 9000
    assert a.post("/api/account/delete", json={"text": f"pg{os.getpid()}@example.com"}).status_code == 200


def test_a_new_account_never_shows_the_sample_upi_id(hosted):
    a = sign_up(hosted())
    inv = a.post("/api/invoices", json=NEW).json()
    page = hosted().get(f"/api/pay/{inv['pay_token']}").json()
    assert page["owner"] == "Meg" and page["upi_link"] == "" and page["qr"] == ""
    draft = a.post(f"/api/invoices/{inv['invoice_id']}/draft").json()["draft"]
    assert "payflow@okaxis" not in draft["body"] and "Aditya" not in draft["body"]
    a.post("/api/settings", json={"owner_upi_id": "meg@okhdfc", "keep": True})
    assert hosted().get(f"/api/pay/{inv['pay_token']}").json()["upi_link"].startswith("upi://pay?pa=meg@okhdfc")
