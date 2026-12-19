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


def sign_up(c, email="meg@example.com", password="Green-Ledger-2026"):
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
    assert c.post("/api/auth/signin", json={"email": "MEG@example.com", "password": "Green-Ledger-2026"}).status_code == 200
    assert c.get("/api/auth/me").json()["user"]["email"] == "meg@example.com"
    codes = [c.post("/api/auth/signin", json={"email": "meg@example.com", "password": "nope nope"}).status_code for _ in range(10)]
    assert 429 in codes
    again = hosted().post("/api/auth/signup", json={"email": "meg@example.com", "password": "Another-Ledger-77"})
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
    mine = book.sign_up("meg@example.com", "Green-Ledger-2026", "Meg", "1.1.1.1")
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


@pytest.fixture
def mail(monkeypatch):
    """An email service that keeps what it would send."""
    sent = []
    monkeypatch.setattr(accounts.mailer, "mail_ready", lambda: True)
    monkeypatch.setattr(accounts.mailer, "send", lambda to, subject, heading, lines, code="": sent.append((to, subject, code)) or True)
    return sent


def test_weak_passwords_are_refused_with_a_reason():
    assert accounts.password_problem("short1A") == "Use at least 10 characters."
    assert "common" in accounts.password_problem("password123")
    assert "name" in accounts.password_problem("Meghana-2026!", "meghana@x.co", "Meghana")
    assert "Mix" in accounts.password_problem("alllowercasewo")
    assert accounts.password_problem("Green-Ledger-2026") == ""
    assert accounts.password_problem("a very long passphrase") == ""


def test_sign_up_needs_the_emailed_code(hosted, mail):
    c = hosted()
    r = c.post("/api/auth/signup", json={"email": "Meg@Example.com", "password": "Green-Ledger-2026", "name": "Meg"})
    assert r.json() == {"ok": True, "verify": True, "email": "meg@example.com"}
    assert c.get("/api/state").status_code == 401  # no session before the code
    code = mail[-1][2]
    assert len(code) == 6 and "code" in mail[-1][1]
    blocked = c.post("/api/auth/signin", json={"email": "meg@example.com", "password": "Green-Ledger-2026"})
    assert blocked.status_code == 403 and blocked.json()["verify"] is True
    wrong = c.post("/api/auth/verify", json={"email": "meg@example.com", "code": "000000" if code != "000000" else "111111"})
    assert wrong.status_code == 400 and "left" in wrong.json()["detail"]
    assert c.post("/api/auth/verify", json={"email": "meg@example.com", "code": code}).status_code == 200
    assert c.get("/api/state").status_code == 200
    assert c.post("/api/auth/verify", json={"email": "meg@example.com", "code": code}).status_code == 400  # used once only


def test_codes_expire_after_five_wrong_tries(hosted, mail):
    c = hosted()
    c.post("/api/auth/signup", json={"email": "kai@example.com", "password": "Green-Ledger-2026"})
    good = mail[-1][2]
    bad = "123456" if good != "123456" else "654321"
    for _ in range(5):
        c.post("/api/auth/verify", json={"email": "kai@example.com", "code": bad})
    assert c.post("/api/auth/verify", json={"email": "kai@example.com", "code": good}).status_code == 429
    assert c.post("/api/auth/resend", json={"email": "kai@example.com"}).status_code == 429  # wait before resending


def test_forgot_password_resets_and_signs_out_other_devices(hosted, mail):
    phone = hosted()
    phone.post("/api/auth/signup", json={"email": "sam@example.com", "password": "Green-Ledger-2026"})
    phone.post("/api/auth/verify", json={"email": "sam@example.com", "code": mail[-1][2]})
    assert phone.get("/api/state").status_code == 200
    laptop = hosted()
    same = laptop.post("/api/auth/forgot", json={"email": "nobody@example.com"}).json()
    assert laptop.post("/api/auth/forgot", json={"email": "sam@example.com"}).json() == same  # no hint who has an account
    code = mail[-1][2]
    assert "reset" in mail[-1][1]
    weak = laptop.post("/api/auth/reset", json={"email": "sam@example.com", "code": code, "password": "weakpass"})
    assert weak.status_code == 400 and "10 characters" in weak.json()["detail"]
    assert laptop.post("/api/auth/reset", json={"email": "sam@example.com", "code": code, "password": "Brand-New-Pass-88"}).status_code == 200
    assert laptop.get("/api/state").status_code == 200
    assert phone.get("/api/state").status_code == 401
    assert hosted().post("/api/auth/signin", json={"email": "sam@example.com", "password": "Green-Ledger-2026"}).status_code == 400
    assert hosted().post("/api/auth/signin", json={"email": "sam@example.com", "password": "Brand-New-Pass-88"}).status_code == 200


def test_change_password_and_sign_out_everywhere(hosted):
    a = sign_up(hosted())
    b = hosted(); b.post("/api/auth/signin", json={"email": "meg@example.com", "password": "Green-Ledger-2026"})
    wrong = a.post("/api/account/password", json={"current": "nope-nope-nope", "password": "Fresh-Ledger-2027"})
    assert wrong.status_code == 400
    assert a.post("/api/account/password", json={"current": "Green-Ledger-2026", "password": "Fresh-Ledger-2027"}).status_code == 200
    assert a.get("/api/state").status_code == 200 and b.get("/api/state").status_code == 401
    c = hosted(); c.post("/api/auth/signin", json={"email": "meg@example.com", "password": "Fresh-Ledger-2027"})
    assert a.post("/api/account/signout-all").status_code == 200
    assert a.get("/api/state").status_code == 200 and c.get("/api/state").status_code == 401


def test_too_many_wrong_passwords_lock_the_account(tmp_path):
    book = accounts.AccountStore(str(tmp_path / "a.db"))
    book.sign_up("lee@example.com", "Green-Ledger-2026", "Lee", "1.1.1.1")
    for n in range(accounts.LOCK_AFTER):
        with pytest.raises(ValueError):
            book.sign_in("lee@example.com", "wrong-password-x", f"9.9.9.{n}")
    with pytest.raises(accounts.TooManyTries):
        book.sign_in("lee@example.com", "Green-Ledger-2026", "8.8.8.8")


def test_hindsight_retries_before_calling_itself_offline(client, monkeypatch):
    import httpx
    memory = client.app.state.agent.memory
    monkeypatch.setattr(settings, "hindsight_api_key", "test")
    calls = []

    def flaky(request):
        calls.append(1)
        return httpx.Response(503) if len(calls) == 1 else httpx.Response(200, json={"results": []})

    memory._http = httpx.Client(transport=httpx.MockTransport(flaky))
    monkeypatch.setattr("payflow.hindsight_memory.time.sleep", lambda s: None)
    assert memory._call("POST", "/memories/recall", {}) == {"results": []} and len(calls) == 2
    memory._http = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(503)))
    memory._call("POST", "/x", {}); memory._call("POST", "/x", {})
    assert memory.mode == "hindsight-cloud"  # still trying after two failures
    memory._call("POST", "/x", {})
    assert "unreachable" in memory.mode and memory.problem
    memory._http = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(401)))
    memory._down_until = 0
    memory._call("POST", "/x", {})
    assert memory.problem == "Hindsight rejected the API key"


@pytest.fixture
def client(tmp_path):
    return TestClient(create_app(tmp_path / "t.db"))


def test_form_mistakes_get_plain_words(hosted):
    a = sign_up(hosted())
    cases = {
        (("amount", 0),): "Enter an amount above zero.",
        (("client_name", "   "),): "Enter the client's name.",
        (("due_date", "2026-02-30"),): "That date doesn't exist. Check the day and month.",
        (("due_date", "18/12/2026"),): "Enter the due date as a calendar date.",
        (("client_email", "nope"),): "Check the email address: it isn't in the right format.",
        (("amount", "abc"),): "Enter the amount as a number.",
    }
    for change, words in cases.items():
        r = a.post("/api/invoices", json={**NEW, **dict(change)})
        assert r.status_code == 422 and r.json()["detail"] == words, (change, r.text)


def test_invoices_can_be_deleted_and_sample_data_never_replaces_them(hosted):
    a = sign_up(hosted())
    inv = a.post("/api/invoices", json=NEW).json()
    r = a.post("/api/demo/reset", json={"stage": "day30"})
    assert r.status_code == 409 and "replace your 1 invoice" in r.json()["detail"]
    assert len(a.get("/api/state").json()["invoices"]) == 1
    assert a.delete(f"/api/invoices/{inv['invoice_id']}").status_code == 200
    assert a.get("/api/state").json()["invoices"] == []
    assert a.delete(f"/api/invoices/{inv['invoice_id']}").status_code == 404
    assert "Deleted invoice" in a.get("/api/record.csv").text


def test_a_reply_finds_its_invoice_from_the_sender(hosted):
    a = sign_up(hosted())
    a.post("/api/invoices", json=NEW)
    r = a.post("/api/messages", json={"text": "I'll pay on Friday", "sender": "Rohan@Example.com"})
    assert r.status_code == 200, r.text
    r = a.post("/api/messages", json={"text": "Hello", "sender": "stranger@example.com"})
    assert r.status_code == 404 and "Pick the invoice" in r.json()["detail"]


def test_a_payment_marked_by_mistake_can_be_undone(hosted):
    a = sign_up(hosted())
    inv = a.post("/api/invoices", json=NEW).json()["invoice_id"]
    assert a.post(f"/api/invoices/{inv}/mark-unpaid").status_code == 400
    a.post(f"/api/invoices/{inv}/mark-paid")
    assert a.post(f"/api/invoices/{inv}/mark-unpaid").status_code == 200
    row = next(r for r in a.get("/api/state").json()["invoices"] if r["invoice_id"] == inv)
    assert row["payment_status"] == "Unpaid"
    res = a.get("/api/results").json()
    assert res["collected"] == 0 and res["paid_count"] == 0


def test_each_demo_visitor_gets_a_private_copy(hosted, monkeypatch):
    make = hosted()
    judge_a, judge_b = make, TestClient(make.app)
    judge_a.get("/demo"), judge_b.get("/demo")
    assert len(judge_b.get("/api/state").json()["invoices"]) == 8
    assert judge_a.post("/api/demo/reset", json={"stage": "own"}).status_code == 200
    assert judge_a.get("/api/state").json()["invoices"] == []
    assert len(judge_b.get("/api/state").json()["invoices"]) == 8  # untouched
    first = judge_b.cookies.get("pf_session")
    judge_b.get("/demo")  # coming back reuses the same copy
    judge_b.post("/api/invoices/INV-001/mark-paid")
    judge_b.get("/demo")
    assert next(r for r in judge_b.get("/api/state").json()["invoices"] if r["invoice_id"] == "INV-001")["payment_status"] == "Paid"
    assert first


def test_demo_copies_are_limited_and_cleaned_up(hosted, monkeypatch):
    import app as module
    c = hosted()
    monkeypatch.setattr(module, "DEMO_COPIES_PER_HOUR", 2)
    for _ in range(2):
        TestClient(c.app).get("/demo")
    assert TestClient(c.app).get("/demo").status_code == 429
    monkeypatch.setenv("CRON_SECRET", "s3cret-value")
    assert c.get("/api/cron", headers={"Authorization": "Bearer s3cret-value"}).json()["demos_removed"] == 0
    monkeypatch.setattr(module, "DEMO_KEEP_HOURS", -1)
    assert c.get("/api/cron", headers={"Authorization": "Bearer s3cret-value"}).json()["demos_removed"] == 2
    assert c.get("/api/cron", headers={"Authorization": "Bearer s3cret-value"}).json()["demos_removed"] == 0


def test_accounts_bring_their_own_keys_and_the_demo_uses_the_servers(hosted, monkeypatch):
    from payflow.config import server_settings
    srv = server_settings()
    monkeypatch.setattr(srv, "models", {"groq": {"key": "gsk_server", "model": "openai/gpt-oss-120b", "url": ""}})
    monkeypatch.setattr(srv, "hindsight_api_key", "hs-server")
    c = hosted()
    owner = sign_up(c)
    cfg = owner.get("/api/state").json()["config"]
    assert not cfg["llm_configured"] and not cfg["hindsight_key_configured"]
    assert all(not m["ready"] for m in cfg["models"])
    demo = TestClient(c.app); demo.get("/demo")
    assert demo.get("/api/state").json()["config"]["llm_configured"]
    monkeypatch.setenv("SHARE_SERVER_KEYS", "on")
    other = sign_up(TestClient(c.app), email="other@example.com")
    assert other.get("/api/state").json()["config"]["llm_configured"]


def test_n8n_setup_explains_mixups_and_tests_the_connection(hosted, monkeypatch):
    import httpx
    from payflow import connectors
    a = sign_up(hosted())
    secret = a.get("/api/n8n/setup").json()["secret"]
    assert len(secret) > 20 and a.get("/api/n8n/setup").json()["secret"] == secret
    for bad, words in (("https://x.app.n8n.cloud/workflow/89hB", "editor"), ("https://x.app.n8n.cloud/webhook-test/payflow", "Test URL")):
        r = a.post("/api/settings", json={"n8n_webhook_url": bad})
        assert r.status_code == 400 and words in r.json()["detail"]
    assert a.post("/api/n8n/test").status_code == 400
    assert a.post("/api/settings", json={"n8n_webhook_url": "https://x.app.n8n.cloud/webhook/payflow-approved"}).status_code == 200
    sent = []
    for code, words in ((200, "n8n answered"), (403, "X-PayFlow-Secret"), (404, "Active")):
        monkeypatch.setattr(connectors.httpx, "post", lambda url, json, headers, timeout, code=code: sent.append((json, headers)) or httpx.Response(code))
        r = a.post("/api/n8n/test").json()
        assert r["ok"] == (code == 200) and words in r["detail"]
    assert sent[0][0]["test"] is True and sent[0][1]["X-PayFlow-Secret"] == secret
    new = a.post("/api/n8n/secret").json()["secret"]
    assert new != secret
    flow = a.get("/api/n8n/workflow.json").json()
    assert {n["type"] for n in flow["nodes"]} >= {"n8n-nodes-base.webhook", "n8n-nodes-base.gmail"}
    assert a.delete("/api/n8n").status_code == 200 and not a.get("/api/state").json()["config"]["n8n_configured"]
