"""PayFlow AI web server."""

from __future__ import annotations

import hmac
import json
import logging
import os
import contextvars
import queue
import re
import secrets
import threading
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import urlparse
from typing import Literal

import httpx
import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.gzip import GZipMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware

from payflow import accounts, connectors, db
from payflow.agent import PayFlowAgent, replay
from payflow.config import BASE_DIR, DATA_DIR, HOSTED, current_settings, remember, server_settings, settings, settings_with, validate_outbound_url
from payflow.hindsight_memory import HindsightMemory
from payflow.ledger import InvoiceLedger, enrich_invoice
from payflow.mcp_server import build_mcp, mcp_app
from payflow.providers import PROVIDERS
from payflow.rights import BANK_RATE, BANK_RATE_SINCE, late_payment_claim
from payflow.seed_data import INTERACTIONS, build_seed_invoices, reset_demo_state
from payflow.site import add_site_files
from payflow.trust import check_message

MAX_BODY = 2_000_000
WRITES_PER_MINUTE = 90
VERSION = "1.0.0"
PUBLIC_PATHS = ("/api/health", "/api/showcase", "/api/showcase/check", "/api/cron")
WORKSPACE_ID = re.compile(r"^(demo|u[0-9a-f]{12})$")
LOOPBACK = ("127.0.0.1", "::1", "testclient")
EMAIL = r"^$|^[^@\s]+@[^@\s]+\.[^@\s]+$"
DAY = r"^$|^\d{4}-\d{2}-\d{2}$"
SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'self'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
}


class SignUpIn(BaseModel):
    email: str = Field(..., max_length=254)
    password: str = Field(..., max_length=200)
    name: str = Field("", max_length=80)


class SignInIn(BaseModel):
    email: str = Field(..., max_length=254)
    password: str = Field(..., max_length=200)


class Text(BaseModel):
    text: str = Field(..., min_length=1, max_length=2000)

    @field_validator("text")
    @classmethod
    def not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Write something first.")
        return value.strip()


class ReplyIn(Text):
    sender: str = Field("", max_length=200)


class MessageIn(ReplyIn):
    invoice_id: str = Field(..., max_length=40)


class InvoiceIn(BaseModel):
    client_name: str = Field(..., min_length=1, max_length=120)
    company: str = Field("", max_length=160)
    client_email: str = Field("", max_length=200, pattern=EMAIL)
    service: str = Field("", max_length=200)
    amount: float = Field(0, ge=0, le=1e11, allow_inf_nan=False)
    due_date: str = Field("", pattern=DAY)


class InvoicePatch(BaseModel):
    client_name: str | None = Field(None, min_length=1, max_length=120)
    company: str | None = Field(None, max_length=160)
    client_email: str | None = Field(None, max_length=200, pattern=EMAIL)
    service: str | None = Field(None, max_length=200)
    amount: float | None = Field(None, ge=0, le=1e11, allow_inf_nan=False)
    due_date: str | None = Field(None, pattern=DAY)


class AnswerIn(BaseModel):
    action: Literal["paid", "promise", "problem"]
    date: str = Field("", pattern=DAY)
    note: str = Field("", max_length=600)


class ResetIn(BaseModel):
    stage: Literal["day1", "day30", "own"] = "day30"


class SettingsIn(BaseModel):
    hindsight_api_key: str = Field("", max_length=400)
    teams_webhook_url: str = Field("", max_length=1000)
    n8n_webhook_url: str = Field("", max_length=1000)
    owner_name: str = Field("", max_length=80)
    owner_upi_id: str = Field("", max_length=80, pattern=r"^$|^[\w.\-]{2,}@[A-Za-z]{2,}$")
    keep: bool = False


class ModelIn(BaseModel):
    key: str = Field("", max_length=600)
    model: str = Field("", max_length=200)
    url: str = Field("", max_length=300)
    first: bool = True
    keep: bool = False


class LimitsIn(BaseModel):
    gap_days: int = Field(3, ge=1, le=30)
    max_reminders: int = Field(5, ge=1, le=20)
    quiet_days: list[int] = Field(default_factory=list, max_length=6)

    @field_validator("quiet_days")
    @classmethod
    def real_days(cls, value: list[int]) -> list[int]:
        if any(d not in range(7) for d in value):
            raise ValueError("Pick days of the week.")
        return sorted(set(value))


class ScheduleIn(BaseModel):
    on: bool
    time: str = Field("09:00", pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    days: list[int] = Field(default_factory=lambda: [0, 1, 2, 3, 4], min_length=1, max_length=7)


class RightsIn(BaseModel):
    accepted: date
    written_terms: bool
    bank_rate: float = Field(BANK_RATE, gt=0, le=25)


class SignInNeeded(Exception):
    pass


class Workspace:
    """One business's ledger, memory and agent. Locally there is one; hosted, one per account plus the demo."""

    def __init__(self, wid: str, where: Path | str):
        self.id = wid
        self.ledger = InvoiceLedger(where, workspace=wid)
        self.memory = HindsightMemory(self.ledger)
        self.agent = PayFlowAgent(self.ledger, self.memory)
        self.running = threading.Lock()
        self.settings = None
        self.settings_read = 0.0


current_workspace: contextvars.ContextVar[Workspace | None] = contextvars.ContextVar("payflow_workspace", default=None)


class _Here:
    """Stands for the ledger, memory or agent of the workspace serving this request."""

    def __init__(self, part: str, find):
        object.__setattr__(self, "_part", part)
        object.__setattr__(self, "_find", find)

    def __getattr__(self, name):
        return getattr(getattr(self._find(), self._part), name)


def client_ip(request: Request) -> str:
    if os.getenv("VERCEL"):
        return request.headers.get("x-real-ip") or request.headers.get("x-forwarded-for", "").split(",")[0].strip()
    return request.client.host if request.client else ""


def _add_security(app: FastAPI, hosted: bool, open_workspace) -> None:
    hosts = ["127.0.0.1", "localhost", "testserver", *filter(None, os.getenv("ALLOWED_HOSTS", "").split(","))]
    for name in ("VERCEL_URL", "VERCEL_BRANCH_URL", "VERCEL_PROJECT_PRODUCTION_URL"):
        hosts += [os.getenv(name)] if os.getenv(name) else []
    if urlparse(settings.public_app_url).hostname:
        hosts.append(urlparse(settings.public_app_url).hostname)
    recent: dict[str, deque[float]] = defaultdict(deque)

    @app.middleware("http")
    async def guard(request: Request, call_next):
        client = client_ip(request)
        path, writes = request.url.path, request.method not in ("GET", "HEAD")

        def stop(code: int, detail: str, **more) -> JSONResponse:
            return JSONResponse({"detail": detail, **more}, code, headers=SECURITY_HEADERS)

        open_path = path in PUBLIC_PATHS or path.startswith(("/api/pay/", "/api/auth/"))
        if hosted and path.startswith("/mcp"):
            return stop(403, "AI agents connect to a self-hosted PayFlow for now. See the README.")
        if hosted and path.startswith("/api/") and not open_path:
            session = accounts.unsign(request.cookies.get(accounts.SESSION_COOKIE, ""))
            try:
                ws = open_workspace(session["u"]) if session else None
            except LookupError:
                ws = None
            if not ws:
                return stop(401, "Sign in to continue.", sign_in=True)
            current_workspace.set(ws)
            current_settings.set(ws.settings)
        elif path.startswith(("/api/", "/mcp")) and not open_path:
            token = settings.app_access_token
            given = request.headers.get("x-access-token") or request.headers.get("authorization", "").removeprefix("Bearer ")
            if token and not hmac.compare_digest(given.encode(), token.encode()):
                return stop(401, "Enter the access token to continue.")
            if not token and client not in LOOPBACK:
                return stop(403, "Set APP_ACCESS_TOKEN before opening PayFlow to other computers.")
        if writes:
            origin = request.headers.get("origin")
            if origin and origin.split("://")[-1] != request.headers.get("host"):
                return stop(403, "This request came from another website.")
            if not request.headers.get("content-length", "0").isdigit() or int(request.headers.get("content-length", "0")) > MAX_BODY:
                return stop(413, "That file is too large. The limit is 2 MB.")
            if "chunked" in request.headers.get("transfer-encoding", ""):
                return stop(411, "Send the request with a content length.")
            now, seen = time.monotonic(), recent[client]
            while seen and now - seen[0] > 60:
                seen.popleft()
            if len(seen) >= WRITES_PER_MINUTE:
                return stop(429, "Too many requests. Wait a minute and try again.")
            seen.append(now)
        response = await call_next(request)
        for name, value in SECURITY_HEADERS.items():
            response.headers[name] = value
        if path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        elif path.startswith("/static/"):
            lasting = path.startswith(("/static/fonts/", "/static/img/"))
            response.headers["Cache-Control"] = "public, max-age=604800" if lasting else "no-cache"
        return response

    class McpPath:
        """Accept /mcp as well as /mcp/, because a redirect would make agents drop their token."""

        def __init__(self, inner):
            self.inner = inner

        async def __call__(self, scope, receive, send):
            if scope["type"] == "http" and scope["path"] == "/mcp":
                scope = {**scope, "path": "/mcp/", "raw_path": b"/mcp/"}
            await self.inner(scope, receive, send)

    app.add_middleware(McpPath)
    app.add_middleware(GZipMiddleware, minimum_size=1000)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=hosts)


def create_app(db_path: Path | None = None, auto_seed: bool = True, app: FastAPI | None = None, hosted: bool | None = None,
               account_store: accounts.AccountStore | None = None, lazy: bool = False) -> FastAPI:
    """Locally: one workspace, no sign-in. Hosted: sign-in, a workspace per account, and a shared demo."""
    hosted = HOSTED if hosted is None else hosted
    spaces: dict[str, Workspace] = {}
    spaces_lock = threading.Lock()
    store: list[accounts.AccountStore] = [account_store] if account_store else []

    def account_book() -> accounts.AccountStore:
        if not store:
            store.append(accounts.AccountStore())
        return store[0]

    def where(wid: str) -> Path | str:
        if not wid:
            return db_path or settings.db_path
        if db.uses_postgres():
            return f"pg:ws_{wid}"
        folder = (Path(db_path).parent if db_path else DATA_DIR)
        folder.mkdir(parents=True, exist_ok=True)
        return folder / f"workspace_{wid}.db"

    def open_workspace(wid: str) -> Workspace:
        """The workspace for an account, the demo, or (locally) the only one. Raises LookupError for a deleted account."""
        if wid and (not hosted or not WORKSPACE_ID.match(wid)):
            raise LookupError("There's no such workspace.")
        ws = spaces.get(wid)
        if not ws:
            if wid.startswith("u") and not account_book().get(wid):
                raise LookupError("That account was deleted.")
            with spaces_lock:
                ws = spaces.get(wid)
                if not ws:
                    ws = Workspace(wid, where(wid))
                    if auto_seed and not ws.ledger.get_meta("stage"):
                        reset_demo_state(ws.ledger, ws.memory, "own" if wid.startswith("u") else "day30")
                    spaces[wid] = ws
        if hosted and time.monotonic() - ws.settings_read > 30:  # another server may have saved a change
            saved = {}
            if wid.startswith("u"):  # a new account starts with its own name and no payment details
                user = account_book().get(wid) or {}
                saved = {"OWNER_NAME": user.get("name") or user.get("email", "").split("@")[0], "OWNER_EMAIL": user.get("email", ""),
                         "OWNER_UPI_ID": "", **account_book().saved_settings(wid)}
            ws.settings, ws.settings_read = settings_with(server_settings(), saved), time.monotonic()
        return ws

    def here() -> Workspace:
        ws = current_workspace.get()
        if ws:
            return ws
        if hosted:
            raise SignInNeeded()
        return open_workspace("")

    ledger, memory, agent = _Here("ledger", here), _Here("memory", here), _Here("agent", here)
    if not hosted and not lazy:
        open_workspace("")
    mcp = build_mcp(agent)
    mcp_asgi = mcp_app(mcp)

    def run_scheduled(ws: Workspace, force_time: bool = False) -> bool:
        """The daily round, run by itself. It drafts and reports, and never sends."""
        plan = json.loads(ws.ledger.get_meta("schedule", "{}"))
        now = datetime.now()
        due = plan.get("on") and now.weekday() in plan["days"] and (force_time or now.strftime("%H:%M") >= plan["time"])
        if not due or ws.ledger.get_meta("schedule_last") == now.date().isoformat() or not ws.running.acquire(blocking=False):
            return False
        try:
            ws.ledger.set_meta("schedule_last", now.date().isoformat())
            done = ws.agent.run_round()
            ws.ledger.record("Agent", "Ran the daily round", detail=done["headline"])
            if settings.teams_webhook_url:
                connectors.post_to_teams(done)
            return True
        except Exception:
            logging.getLogger("payflow").exception("The scheduled round failed")
            return False
        finally:
            ws.running.release()

    def run_on_schedule(stop: threading.Event) -> None:
        while not stop.wait(20):
            run_scheduled(open_workspace(""))

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        stop = threading.Event()
        if not hosted:
            threading.Thread(target=run_on_schedule, args=(stop,), daemon=True).start()
        async with mcp.session_manager.run():
            yield
        stop.set()

    if app is None:
        app = FastAPI(title="PayFlow AI", version=VERSION, docs_url=None, redoc_url=None)
    app.router.lifespan_context = lifespan
    app.state.mcp = mcp
    app.state.agent = agent
    app.state.open_workspace = open_workspace
    _add_security(app, hosted, open_workspace)
    app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")

    @app.exception_handler(SignInNeeded)
    async def sign_in_needed(_: Request, __: SignInNeeded):
        return JSONResponse({"detail": "Sign in to continue.", "sign_in": True}, 401)

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException):
        wants_page = request.method == "GET" and not request.url.path.startswith(("/api/", "/static/", "/mcp"))
        if exc.status_code == 404 and wants_page:
            return FileResponse(BASE_DIR / "static" / "404.html", 404)
        return JSONResponse({"detail": exc.detail}, exc.status_code)

    @app.exception_handler(LookupError)
    async def not_found(_: Request, exc: LookupError):
        return JSONResponse({"detail": str(exc.args[0])}, 404)

    @app.exception_handler(ValueError)
    async def not_allowed(_: Request, exc: ValueError):
        return JSONResponse({"detail": str(exc)}, 400)

    @app.get("/app")
    def dashboard(request: Request):
        if hosted and not signed_in(request):
            return RedirectResponse("/login", 303)
        return FileResponse(BASE_DIR / "static" / "app.html")

    @app.get("/api/showcase")
    def showcase():
        """Sample data only, for the landing page: the same replay the app runs, never the owner's ledger."""
        sample = enrich_invoice({**build_seed_invoices()[0], "broken_promises": 1})
        return {**replay(sample), "interactions": [{"client": c, "text": t} for _, c, t in INTERACTIONS]}

    @app.get("/api/health")
    def health():
        storage = "postgres" if db.uses_postgres() else "temporary" if os.getenv("VERCEL") else "sqlite"
        return {"status": "ok", "version": VERSION, "accounts": hosted, "storage": storage}

    @app.get("/api/state")
    def state():
        plan = ledger.get_meta("plan")
        by_id = {i["invoice_id"]: i for i in ledger.list_invoices()}
        return {
            "stats": ledger.stats(),
            "invoices": list(by_id.values()),
            "drafts": [
                {**d, "links": connectors.compose_links(d, by_id[d["invoice_id"]]) if d["status"] == "approved" and d["invoice_id"] in by_id else None}
                for d in ledger.list_drafts()
            ],
            "plan": json.loads(plan) if plan else None,
            "messages": ledger.list_messages(),
            "memories": memory.list_memories(),
            "traces": memory.list_traces(),
            "config": {
                **settings.public_summary(), "memory_mode": memory.mode, "bank": memory.bank, "stage": ledger.get_meta("stage"),
                "limits": agent.limits(), "schedule": json.loads(ledger.get_meta("schedule", "{}")), "schedule_last": ledger.get_meta("schedule_last"),
                "bank_rate": BANK_RATE, "bank_rate_since": BANK_RATE_SINCE,
            },
        }

    @app.post("/api/round")
    def run_round():
        return agent.run_round()

    @app.post("/api/round/live")
    def run_round_live():
        """The same round, streamed one JSON line per step as the agent works."""
        ws = here()
        if not ws.running.acquire(blocking=False):
            raise ValueError("The agent is already working. Wait for it to finish.")
        events: queue.Queue[dict | None] = queue.Queue()

        def work() -> None:
            try:
                ws.agent.run_round(lambda step, text, **more: events.put({"step": step, "text": text, **more}))
            except Exception:
                logging.getLogger("payflow").exception("Round failed")
                events.put({"step": "error", "text": "The round stopped early. Run it again."})
            finally:
                ws.running.release()
                events.put(None)

        threading.Thread(target=contextvars.copy_context().run, args=(work,), daemon=True).start()
        lines = (json.dumps(e) + "\n" for e in iter(events.get, None))
        return StreamingResponse(lines, media_type="application/x-ndjson", headers={"Content-Encoding": "identity"})

    @app.post("/api/messages")
    def check_new_message(req: MessageIn):
        invoice = ledger.get_invoice(req.invoice_id)
        if not invoice:
            raise LookupError(f"There's no invoice {req.invoice_id} in the ledger.")
        msg = {"invoice_id": invoice["invoice_id"], "client_name": invoice["client_name"], "sender": req.sender.strip(), "body": req.text, "signals": []}
        msg["id"] = ledger.add_message(msg)
        return {"id": msg["id"], **agent.read_message(msg)}

    @app.post("/api/showcase/check")
    def showcase_check(req: ReplyIn):
        """Lets a visitor try to fool the safety check. Uses sample data and saves nothing."""
        known = [{"text": t, "client": c} for _, c, t in INTERACTIONS if c == "Kavya Reddy"]
        sample = next(i for i in build_seed_invoices() if i["client_name"] == "Kavya Reddy")
        return check_message(req.text, sample, known, req.sender)

    @app.post("/api/messages/{message_id}/trust")
    def trust(message_id: int):
        return agent.trust_message(message_id)

    @app.post("/api/round/teams")
    def share_round():
        plan = ledger.get_meta("plan")
        if not plan:
            raise ValueError("Run today's round first.")
        if not settings.teams_webhook_url:
            raise ValueError("Add your Teams webhook address under Connections first.")
        if not connectors.post_to_teams(json.loads(plan)):
            raise HTTPException(502, "Teams didn't accept the message. Check the webhook address.")
        return {"ok": True}

    @app.get("/api/round/teams-card")
    def teams_card():
        plan = ledger.get_meta("plan")
        if not plan:
            raise ValueError("Run today's round first.")
        return connectors.teams_card(json.loads(plan))

    @app.get("/api/learning/{invoice_id}")
    def learning(invoice_id: str):
        return agent.learning_curve(invoice_id)

    @app.post("/api/chat")
    def chat(req: Text):
        return agent.chat(req.text)

    @app.post("/api/invoices", status_code=201)
    def add_invoice(req: InvoiceIn):
        return ledger.add_invoice(req.model_dump())

    @app.patch("/api/invoices/{invoice_id}")
    def edit_invoice(invoice_id: str, req: InvoicePatch):
        updated = ledger.update_invoice(invoice_id, req.model_dump(exclude_none=True))
        if not updated:
            raise LookupError(f"There's no invoice {invoice_id} in the ledger.")
        ledger.discard_pending_drafts(updated["invoice_id"])
        return updated

    @app.post("/api/invoices/import")
    async def import_invoices(request: Request):
        rows = connectors.read_spreadsheet(await request.body())
        added, skipped = 0, 0
        for row in rows:
            try:
                ledger.add_invoice(row)
                added += 1
            except db.IntegrityError:  # an Invoice ID that is already in the ledger
                skipped += 1
        return {"added": added, "skipped": skipped}

    @app.get("/api/invoices/export.{kind}")
    def export(kind: Literal["csv", "xlsx"]):
        rows = ledger.list_invoices()
        body = ledger.export_csv() if kind == "csv" else connectors.write_spreadsheet(rows)
        media = "text/csv" if kind == "csv" else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        return Response(body, media_type=media, headers={"Content-Disposition": f"attachment; filename=payflow_invoices.{kind}"})

    @app.post("/api/invoices/{invoice_id}/draft")
    def draft(invoice_id: str):
        return agent.draft(invoice_id)

    @app.post("/api/invoices/{invoice_id}/reply")
    def reply(invoice_id: str, req: ReplyIn):
        return agent.log_reply(invoice_id, req.text, req.sender)

    @app.post("/api/invoices/{invoice_id}/mark-paid")
    def mark_paid(invoice_id: str):
        return agent.mark_paid(invoice_id)

    @app.post("/api/invoices/{invoice_id}/clear-dispute")
    def clear_dispute(invoice_id: str):
        return agent.clear_dispute(invoice_id)

    @app.post("/api/drafts/{draft_id}/approve")
    def approve(draft_id: str):
        return agent.approve(draft_id)

    @app.post("/api/drafts/{draft_id}/changes")
    def changes(draft_id: str, req: Text):
        return agent.request_changes(draft_id, req.text)

    @app.post("/api/memories")
    def retain(req: Text):
        return memory.retain(req.text, source="owner")

    @app.delete("/api/memories/{memory_id}")
    def forget(memory_id: int):
        if not memory.forget(memory_id):
            raise LookupError("That memory is already gone.")
        return {"ok": True}

    @app.get("/pay/{token}")
    def pay_page(token: str):
        return FileResponse(BASE_DIR / "static" / "pay.html", headers={"X-Robots-Tag": "noindex"})

    def invoice_for(token: str) -> dict:
        wid = token.split(".", 1)[0] if "." in token else ""
        if hosted and not WORKSPACE_ID.match(wid):
            raise LookupError("This link doesn't match an invoice. Check it, or reply to the email you received.")
        try:
            ws = open_workspace(wid)
        except LookupError:
            raise LookupError("This link doesn't match an invoice. Check it, or reply to the email you received.") from None
        current_workspace.set(ws)
        current_settings.set(ws.settings)
        inv = ws.ledger.get_invoice_by_token(token)
        if not inv:
            raise LookupError("This link doesn't match an invoice. Check it, or reply to the email you received.")
        return inv

    @app.get("/api/pay/{token}")
    def pay_details(token: str):
        inv = invoice_for(token)
        link = connectors.upi_link(inv) if settings.owner_upi_id else ""
        paid = inv["payment_status"].lower() == "paid"
        return {
            **{k: inv[k] for k in ("invoice_id", "client_name", "service", "amount", "due_date", "days_overdue", "promise_date")},
            "owner": settings.owner_name, "upi_id": settings.owner_upi_id, "paid": paid,
            "status": "paid" if paid else "checking" if inv["claimed_paid"] else "problem" if inv["dispute"] else "open",
            "upi_link": link, "qr": connectors.qr_image(link) if link else "",
        }

    @app.post("/api/pay/{token}")
    def pay_answer(token: str, req: AnswerIn):
        inv, when = invoice_for(token), None
        if req.action == "promise":
            try:
                when = date.fromisoformat(req.date)
            except ValueError:
                raise ValueError("Pick the day you'll pay.") from None
            if not date.today() <= when <= date.today() + timedelta(days=60):
                raise ValueError("Pick a day in the next 60 days.")
        if req.action == "problem" and not req.note.strip():
            raise ValueError("Tell us briefly what's wrong.")
        return {"message": here().agent.client_answer(inv, req.action, when, req.note)}

    @app.post("/api/demo/reset")
    def reset(req: ResetIn):
        ledger.set_meta("plan", "")
        ledger.set_meta("chat", "[]")
        return reset_demo_state(ledger, memory, req.stage)

    def keep(values: dict[str, str]) -> None:
        """Locally, settings go to .env. Hosted, they are locked and saved with the account."""
        ws = here()
        if not hosted:
            remember(values)
        elif ws.id.startswith("u"):
            account_book().save_settings(ws.id, values)
            ws.settings_read = 0.0

    def not_in_demo() -> None:
        if hosted and here().id == "demo":
            raise ValueError("The demo is shared, so keys and settings can't be changed here. Sign up free to connect your own.")

    @app.post("/api/settings")
    def save_settings(req: SettingsIn):
        not_in_demo()
        data = {k: v.strip() for k, v in req.model_dump(exclude={"keep"}).items() if v.strip()}
        for key, kind in (("teams_webhook_url", "teams"), ("n8n_webhook_url", "n8n")):
            if key in data:
                data[key] = validate_outbound_url(data[key], kind)
        for key, value in data.items():
            setattr(settings, key, value)
        if (req.keep or hosted) and data:
            keep({k.upper(): v for k, v in data.items()})
        return {"hindsight": memory.check() if "hindsight_api_key" in data else None}

    def known_model(pid: str) -> None:
        if pid not in PROVIDERS:
            raise LookupError("PayFlow doesn't know that AI service. Use \"Any other service\" instead.")

    def model_address(pid: str, url: str) -> str:
        if not url.strip():
            return ""
        if not PROVIDERS[pid].asks_url:
            raise ValueError("This service has a fixed address.")
        return validate_outbound_url(url, "azure" if pid == "azure" else "model").rstrip("/")

    @app.post("/api/models/{pid}/list")
    def list_models(pid: str, req: ModelIn):
        not_in_demo()
        known_model(pid)
        return {"models": agent.llm.list_models(pid, req.key.strip(), model_address(pid, req.url))}

    @app.post("/api/models/{pid}")
    def connect_model(pid: str, req: ModelIn):
        not_in_demo()
        known_model(pid)
        old = settings.models.get(pid, {})
        one = {"key": req.key.strip() or old.get("key", ""), "model": req.model.strip() or old.get("model", "") or PROVIDERS[pid].default_model, "url": model_address(pid, req.url) or old.get("url", "")}
        settings.models[pid] = one
        if not settings.model_ready(pid):
            settings.models.pop(pid) if not old else settings.models.update({pid: old})
            need = [n for n, missing in (("an API key", PROVIDERS[pid].needs_key and not one["key"]), ("a model name", not one["model"]), ("an address", not (one["url"] or PROVIDERS[pid].base_url))) if missing]
            raise ValueError(f"{PROVIDERS[pid].name} still needs {' and '.join(need)}.")
        if req.first:
            settings.first_model = pid
        if req.keep or hosted:
            tag = pid.upper()
            keep({f"{tag}_API_KEY": one["key"], f"{tag}_MODEL": one["model"], f"{tag}_BASE_URL": one["url"], **({"LLM_PROVIDER": pid} if req.first else {})})
        ledger.record("Owner", "Connected an AI model", detail=f"{PROVIDERS[pid].name}, {one['model']}")
        return {"ok": agent.llm.check(pid), "name": PROVIDERS[pid].name}

    @app.delete("/api/models/{pid}")
    def disconnect_model(pid: str):
        not_in_demo()
        known_model(pid)
        if settings.models.pop(pid, None):
            tag = pid.upper()
            keep({f"{tag}_API_KEY": "", f"{tag}_MODEL": "", f"{tag}_BASE_URL": ""})
            ledger.record("Owner", "Removed an AI model", detail=PROVIDERS[pid].name)
        return {"ok": True}

    @app.post("/api/limits")
    def set_limits(req: LimitsIn):
        return agent.set_limits(req.model_dump())

    @app.post("/api/schedule")
    def set_schedule(req: ScheduleIn):
        plan = req.model_dump()
        ledger.set_meta("schedule", json.dumps(plan))
        if plan["on"] and datetime.now().strftime("%H:%M") >= plan["time"]:
            ledger.set_meta("schedule_last", date.today().isoformat())  # start tomorrow, not this minute
        ledger.record("Owner", "Turned the daily round " + ("on" if plan["on"] else "off"), detail=f"At {plan['time']}" if plan["on"] else "")
        return plan

    @app.get("/api/results")
    def results():
        return agent.results()

    @app.get("/api/record.csv")
    def export_record():
        return Response(ledger.export_events(), media_type="text/csv", headers={"Content-Disposition": "attachment; filename=payflow_activity.csv"})

    @app.post("/api/invoices/{invoice_id}/rights")
    def rights(invoice_id: str, req: RightsIn):
        inv = ledger.get_invoice(invoice_id)
        if not inv:
            raise LookupError(f"There's no invoice {invoice_id} in the ledger.")
        if not date(2006, 10, 2) <= req.accepted <= date.today():
            raise ValueError("Pick the day the client accepted the work. It can't be in the future.")
        return late_payment_claim(inv, req.accepted, req.written_terms, req.bank_rate)

    # --- accounts, sign-in and the demo ---

    def public_base(request: Request) -> str:
        return settings.client_link_base() or str(request.base_url).rstrip("/")

    def start_session(request: Request, response: Response, user_id: str) -> Response:
        secure = request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"
        response.set_cookie(accounts.SESSION_COOKIE, accounts.sign({"u": user_id}, accounts.SESSION_DAYS * 86400),
                            max_age=accounts.SESSION_DAYS * 86400, httponly=True, secure=secure, samesite="lax", path="/")
        return response

    def signed_in(request: Request) -> str:
        session = accounts.unsign(request.cookies.get(accounts.SESSION_COOKIE, ""))
        return session["u"] if session else ""

    def auth_page(name: str, request: Request):
        if not hosted:
            return RedirectResponse("/app", 303)
        if signed_in(request).startswith("u"):
            return RedirectResponse("/app", 303)
        return FileResponse(BASE_DIR / "static" / f"{name}.html")

    @app.get("/login")
    def login_page(request: Request):
        return auth_page("login", request)

    @app.get("/signup")
    def signup_page(request: Request):
        return auth_page("signup", request)

    @app.get("/demo")
    def demo(request: Request):
        """Opens the shared demo workspace: eight sample clients and 30 days of memory. No sign-up needed."""
        if not hosted:
            return RedirectResponse("/app?tour=1", 303)
        open_workspace("demo")
        return start_session(request, RedirectResponse("/app?tour=1", 303), "demo")

    @app.get("/api/auth/me")
    def me(request: Request):
        wid = signed_in(request)
        user = account_book().get(wid) if hosted and wid.startswith("u") else None
        return {
            "hosted": hosted,
            "user": {"email": user["email"], "name": user["name"], "provider": user["provider"]} if user else None,
            "demo": hosted and wid == "demo",
            "providers": {p: accounts.oauth_ready(p) for p in accounts.OAUTH} if hosted else {},
        }

    @app.post("/api/auth/signup")
    def sign_up(req: SignUpIn, request: Request):
        if not hosted:
            raise ValueError("Accounts are part of the hosted version. This copy runs on your own computer, so no sign-in is needed.")
        try:
            user = account_book().sign_up(req.email, req.password, req.name, client_ip(request))
        except accounts.TooManyTries as exc:
            raise HTTPException(429, str(exc)) from None
        open_workspace(user["id"])
        return start_session(request, JSONResponse({"ok": True}), user["id"])

    @app.post("/api/auth/signin")
    def sign_in(req: SignInIn, request: Request):
        if not hosted:
            raise ValueError("Accounts are part of the hosted version. This copy runs on your own computer, so no sign-in is needed.")
        try:
            user = account_book().sign_in(req.email, req.password, client_ip(request))
        except accounts.TooManyTries as exc:
            raise HTTPException(429, str(exc)) from None
        return start_session(request, JSONResponse({"ok": True}), user["id"])

    @app.post("/api/auth/signout")
    def sign_out():
        response = JSONResponse({"ok": True})
        response.delete_cookie(accounts.SESSION_COOKIE, path="/")
        return response

    @app.get("/auth/{provider}")
    def oauth_start(provider: str, request: Request):
        if not hosted or provider not in accounts.OAUTH or not accounts.oauth_ready(provider):
            return RedirectResponse("/login?error=" + provider, 303)
        state = secrets.token_urlsafe(24)
        response = RedirectResponse(accounts.authorize_url(provider, f"{public_base(request)}/auth/{provider}/callback", state), 303)
        response.set_cookie("pf_oauth", accounts.sign({"s": state, "p": provider}, 600), max_age=600, httponly=True,
                            secure=request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https", samesite="lax", path="/auth")
        return response

    @app.get("/auth/{provider}/callback")
    def oauth_done(provider: str, request: Request, code: str = "", state: str = ""):
        saved = accounts.unsign(request.cookies.get("pf_oauth", ""))
        if not hosted or not code or not saved or saved.get("p") != provider or not hmac.compare_digest(saved.get("s", ""), state):
            return RedirectResponse("/login?error=expired", 303)
        try:
            info = accounts.finish_oauth(provider, code, f"{public_base(request)}/auth/{provider}/callback")
            user = account_book().from_provider(provider, info)
        except (ValueError, KeyError, httpx.HTTPError):
            logging.getLogger("payflow").exception("Sign-in with %s failed", provider)
            return RedirectResponse("/login?error=" + provider, 303)
        open_workspace(user["id"])
        response = start_session(request, RedirectResponse("/app", 303), user["id"])
        response.delete_cookie("pf_oauth", path="/auth")
        return response

    @app.post("/api/account/delete")
    def delete_account(req: Text, request: Request):
        """Deletes the account and every invoice, draft, message and memory in its workspace."""
        ws = here()
        if not ws.id.startswith("u"):
            raise ValueError("Only a signed-in account can be deleted.")
        user = account_book().get(ws.id)
        if not user or req.text.strip().lower() != user["email"]:
            raise ValueError("Type your email address exactly to confirm.")
        with spaces_lock:
            spaces.pop(ws.id, None)
        if db.uses_postgres():
            with db.connect("pg:payflow_accounts") as conn:
                conn.execute(f'DROP SCHEMA IF EXISTS "ws_{ws.id}" CASCADE')
        else:
            for f in Path(where(ws.id)).parent.glob(f"workspace_{ws.id}.db*"):
                f.unlink(missing_ok=True)
        account_book().delete(ws.id)
        response = JSONResponse({"ok": True})
        response.delete_cookie(accounts.SESSION_COOKIE, path="/")
        return response

    @app.get("/api/cron")
    def cron(request: Request):
        """Vercel Cron calls this once a day to run the rounds people scheduled. It drafts and never sends."""
        secret = os.getenv("CRON_SECRET", "")
        given = request.headers.get("authorization", "").removeprefix("Bearer ")
        if not secret or not hmac.compare_digest(given.encode(), secret.encode()):
            raise HTTPException(401, "Not allowed.")
        ran = 0
        for wid in (account_book().all_ids() if hosted else [""]):
            ws = open_workspace(wid)
            current_settings.set(ws.settings)
            ran += run_scheduled(ws, force_time=True)
        return {"ran": ran}

    app.mount("/mcp", mcp_asgi)
    add_site_files(app)
    return app


# Vercel and other hosts look for this FastAPI instance named "app". Workspaces open on the first request.
app = FastAPI(title="PayFlow AI", version=VERSION, docs_url=None, redoc_url=None)
create_app(app=app, lazy=True)

if __name__ == "__main__":
    uvicorn.run(app, host=os.getenv("HOST", "127.0.0.1"), port=int(os.getenv("PORT", "8000")), log_level="warning")
