"""PayFlow AI web server."""

from __future__ import annotations

import hmac
import json
import logging
import os
import queue
import sqlite3
import threading
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Literal

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.gzip import GZipMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware

from payflow import connectors
from payflow.agent import PayFlowAgent, replay
from payflow.config import BASE_DIR, remember, settings, validate_outbound_url
from payflow.hindsight_memory import HindsightMemory
from payflow.ledger import InvoiceLedger, enrich_invoice
from payflow.mcp_server import build_mcp, mcp_app
from payflow.providers import PROVIDERS
from payflow.rights import BANK_RATE, BANK_RATE_SINCE, late_payment_claim
from payflow.seed_data import INTERACTIONS, build_seed_invoices, ensure_seeded, reset_demo_state
from payflow.site import add_site_files
from payflow.trust import check_message

MAX_BODY = 2_000_000
WRITES_PER_MINUTE = 90
PUBLIC_PATHS = ("/api/health", "/api/showcase", "/api/showcase/check")
LOOPBACK = ("127.0.0.1", "::1", "testclient")
EMAIL = r"^$|^[^@\s]+@[^@\s]+\.[^@\s]+$"
DAY = r"^$|^\d{4}-\d{2}-\d{2}$"
SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'self'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
}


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


def _add_security(app: FastAPI) -> None:
    hosts = ["127.0.0.1", "localhost", "testserver", *filter(None, os.getenv("ALLOWED_HOSTS", "").split(","))]
    recent: dict[str, deque[float]] = defaultdict(deque)

    @app.middleware("http")
    async def guard(request: Request, call_next):
        client = request.client.host if request.client else ""
        path, writes = request.url.path, request.method not in ("GET", "HEAD")

        def stop(code: int, detail: str) -> JSONResponse:
            return JSONResponse({"detail": detail}, code, headers=SECURITY_HEADERS)

        if path.startswith(("/api/", "/mcp")) and path not in PUBLIC_PATHS and not path.startswith("/api/pay/"):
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


def create_app(db_path: Path | None = None, auto_seed: bool = True) -> FastAPI:
    ledger = InvoiceLedger(db_path or settings.db_path)
    memory = HindsightMemory(ledger)
    agent = PayFlowAgent(ledger, memory)
    if auto_seed:
        ensure_seeded(ledger, memory)

    running = threading.Lock()
    mcp = build_mcp(agent)
    mcp_asgi = mcp_app(mcp)

    def run_on_schedule(stop: threading.Event) -> None:
        """Runs the daily round by itself while PayFlow is open. It drafts and reports, and never sends."""
        while not stop.wait(20):
            plan = json.loads(ledger.get_meta("schedule", "{}"))
            now = datetime.now()
            due = plan.get("on") and now.weekday() in plan["days"] and now.strftime("%H:%M") >= plan["time"]
            if not due or ledger.get_meta("schedule_last") == now.date().isoformat() or not running.acquire(blocking=False):
                continue
            try:
                ledger.set_meta("schedule_last", now.date().isoformat())
                done = agent.run_round()
                ledger.record("Agent", "Ran the daily round", detail=done["headline"])
                if settings.teams_webhook_url:
                    connectors.post_to_teams(done)
            except Exception:
                logging.getLogger("payflow").exception("The scheduled round failed")
            finally:
                running.release()

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        stop = threading.Event()
        threading.Thread(target=run_on_schedule, args=(stop,), daemon=True).start()
        async with mcp.session_manager.run():
            yield
        stop.set()

    app = FastAPI(title="PayFlow AI", version="6.0.0", docs_url=None, redoc_url=None, lifespan=lifespan)
    app.state.mcp = mcp
    app.state.agent = agent
    _add_security(app)
    app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")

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
    def dashboard():
        return FileResponse(BASE_DIR / "static" / "app.html")

    @app.get("/api/showcase")
    def showcase():
        """Sample data only, for the landing page: the same replay the app runs, never the owner's ledger."""
        sample = enrich_invoice({**build_seed_invoices()[0], "broken_promises": 1})
        return {**replay(sample), "interactions": [{"client": c, "text": t} for _, c, t in INTERACTIONS]}

    @app.get("/api/health")
    def health():
        return {"status": "ok"}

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
        if not running.acquire(blocking=False):
            raise ValueError("The agent is already working. Wait for it to finish.")
        events: queue.Queue[dict | None] = queue.Queue()

        def work() -> None:
            try:
                agent.run_round(lambda step, text, **more: events.put({"step": step, "text": text, **more}))
            except Exception:
                logging.getLogger("payflow").exception("Round failed")
                events.put({"step": "error", "text": "The round stopped early. Run it again."})
            finally:
                running.release()
                events.put(None)

        threading.Thread(target=work, daemon=True).start()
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
            except sqlite3.IntegrityError:  # an Invoice ID that is already in the ledger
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
        inv = ledger.get_invoice_by_token(token)
        if not inv:
            raise LookupError("This link doesn't match an invoice. Check it, or reply to the email you received.")
        return inv

    @app.get("/api/pay/{token}")
    def pay_details(token: str):
        inv = invoice_for(token)
        link = connectors.upi_link(inv)
        paid = inv["payment_status"].lower() == "paid"
        return {
            **{k: inv[k] for k in ("invoice_id", "client_name", "service", "amount", "due_date", "days_overdue", "promise_date")},
            "owner": settings.owner_name, "upi_id": settings.owner_upi_id, "paid": paid,
            "status": "paid" if paid else "checking" if inv["claimed_paid"] else "problem" if inv["dispute"] else "open",
            "upi_link": link, "qr": connectors.qr_image(link),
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
        return {"message": agent.client_answer(inv, req.action, when, req.note)}

    @app.post("/api/demo/reset")
    def reset(req: ResetIn):
        ledger.set_meta("plan", "")
        ledger.set_meta("chat", "[]")
        return reset_demo_state(ledger, memory, req.stage)

    @app.post("/api/settings")
    def save_settings(req: SettingsIn):
        data = {k: v.strip() for k, v in req.model_dump(exclude={"keep"}).items() if v.strip()}
        for key, kind in (("teams_webhook_url", "teams"), ("n8n_webhook_url", "n8n")):
            if key in data:
                data[key] = validate_outbound_url(data[key], kind)
        for key, value in data.items():
            setattr(settings, key, value)
        if req.keep and data:
            remember({k.upper(): v for k, v in data.items()})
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
        known_model(pid)
        return {"models": agent.llm.list_models(pid, req.key.strip(), model_address(pid, req.url))}

    @app.post("/api/models/{pid}")
    def connect_model(pid: str, req: ModelIn):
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
        if req.keep:
            tag = pid.upper()
            remember({f"{tag}_API_KEY": one["key"], f"{tag}_MODEL": one["model"], f"{tag}_BASE_URL": one["url"], **({"LLM_PROVIDER": pid} if req.first else {})})
        ledger.record("Owner", "Connected an AI model", detail=f"{PROVIDERS[pid].name}, {one['model']}")
        return {"ok": agent.llm.check(pid), "name": PROVIDERS[pid].name}

    @app.delete("/api/models/{pid}")
    def disconnect_model(pid: str):
        known_model(pid)
        if settings.models.pop(pid, None):
            tag = pid.upper()
            remember({f"{tag}_API_KEY": "", f"{tag}_MODEL": "", f"{tag}_BASE_URL": ""})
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

    app.mount("/mcp", mcp_asgi)
    add_site_files(app)
    return app


if __name__ == "__main__":
    uvicorn.run(create_app(), host=os.getenv("HOST", "127.0.0.1"), port=int(os.getenv("PORT", "8000")), log_level="warning")
