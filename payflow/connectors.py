"""Microsoft Teams, n8n, Outlook/Gmail compose links, and Excel/CSV import."""

from __future__ import annotations

import csv
import io
import re
from datetime import date, datetime
from typing import Any
from urllib.parse import quote

import httpx
import segno
from openpyxl import Workbook, load_workbook

from .config import settings
from .ledger import INVOICE_COLUMNS, _safe_cell

MAX_ROWS = 2000
_ALIASES = {
    "invoice": "invoice_id", "invoice_no": "invoice_id", "invoice_number": "invoice_id", "id": "invoice_id",
    "client": "client_name", "customer": "client_name", "customer_name": "client_name", "name": "client_name",
    "email": "client_email", "customer_email": "client_email", "description": "service", "item": "service",
    "total": "amount", "balance": "amount", "due": "due_date", "status": "payment_status",
}
_IMPORTABLE = ("invoice_id", "client_name", "company", "client_email", "service", "amount", "due_date", "payment_status", "reminder_count")


def message_body(draft: dict[str, Any], inv: dict[str, Any]) -> str:
    """The approved text, plus the client's payment page once PayFlow has a public address."""
    base = settings.client_link_base()
    return f"{draft['body']}\n\nPay, pick a date or tell us about a problem: {base}/pay/{inv['pay_token']}" if base else draft["body"]


def compose_links(draft: dict[str, Any], inv: dict[str, Any]) -> dict[str, str]:
    """Open the approved message ready to send. The owner still presses Send."""
    text = message_body(draft, inv)
    to, subject, body = (quote(v, safe="") for v in (draft["client_email"], draft["subject"], text))
    return {
        "outlook": f"https://outlook.office.com/mail/deeplink/compose?to={to}&subject={subject}&body={body}",
        "gmail": f"https://mail.google.com/mail/?view=cm&fs=1&to={to}&su={subject}&body={body}",
        "whatsapp": f"https://wa.me/?text={body}",
        "text": text,
    }


def upi_link(inv: dict[str, Any]) -> str:
    """Standard UPI intent with the amount and invoice number filled in."""
    parts = {"pa": settings.owner_upi_id, "pn": settings.owner_name, "am": f"{inv['amount']:.2f}", "cu": "INR", "tn": inv["invoice_id"]}
    return "upi://pay?" + "&".join(f"{k}={quote(str(v), safe='@')}" for k, v in parts.items())


def qr_image(text: str) -> str:
    return segno.make(text, error="m").svg_data_uri(scale=6, border=1, dark="#0c1b3a", light=None)


def send_via_n8n(draft: dict[str, Any], inv: dict[str, Any]) -> bool:
    """Hand an approved email to the n8n workflow, which sends it through Gmail."""
    headers = {"X-PayFlow-Secret": settings.n8n_webhook_secret} if settings.n8n_webhook_secret else {}
    payload = {k: draft[k] for k in ("draft_id", "invoice_id", "client_name", "client_email", "subject")}
    try:
        return httpx.post(settings.n8n_webhook_url, json={**payload, "body": message_body(draft, inv)}, headers=headers, timeout=12.0).is_success
    except httpx.HTTPError:
        return False


def teams_card(plan: dict[str, Any]) -> dict[str, Any]:
    """Adaptive Card with today's decisions, in the format Teams Workflows webhooks accept."""
    rows = [
        {
            "type": "Container",
            "separator": True,
            "items": [
                {"type": "TextBlock", "weight": "Bolder", "wrap": True, "text": f"{i['title']}: {i['client_name']} ({i['invoice_id']})"},
                {"type": "TextBlock", "isSubtle": True, "wrap": True, "spacing": "None", "text": i["reason"]},
            ],
        }
        for i in plan["items"][:8]
    ]
    card = {
        "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
        "type": "AdaptiveCard",
        "version": "1.4",
        "body": [{"type": "TextBlock", "size": "Large", "weight": "Bolder", "wrap": True, "text": plan["headline"]}, *rows],
        "actions": [{"type": "Action.OpenUrl", "title": "Review drafts", "url": settings.public_app_url}],
    }
    return {"type": "message", "attachments": [{"contentType": "application/vnd.microsoft.card.adaptive", "content": card}]}


def post_to_teams(plan: dict[str, Any]) -> bool:
    try:
        return httpx.post(settings.teams_webhook_url, json=teams_card(plan), timeout=10.0).is_success
    except httpx.HTTPError:
        return False


def _date_text(value: Any) -> str:
    if isinstance(value, (datetime, date)):
        return value.strftime("%Y-%m-%d")
    text = str(value or "").strip()
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%d %b %Y", "%d-%b-%Y"):
        try:
            return datetime.strptime(text, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return ""


def read_spreadsheet(data: bytes) -> list[dict[str, Any]]:
    """Rows from an .xlsx or .csv export, with common column names understood."""
    try:
        if data[:2] == b"PK":
            sheet = load_workbook(io.BytesIO(data), read_only=True, data_only=True).worksheets[0]
            table = [list(r) for r in sheet.iter_rows(max_row=MAX_ROWS + 1, max_col=40, values_only=True)]
        else:
            table = [r for _, r in zip(range(MAX_ROWS + 1), csv.reader(io.StringIO(data.decode("utf-8-sig"))))]
    except Exception as exc:  # openpyxl raises many types for a damaged file
        raise ValueError("That file couldn't be read. Save it as .xlsx or .csv and try again.") from exc
    if not table:
        raise ValueError("That file is empty.")
    heads = [re.sub(r"[^a-z0-9]+", "_", str(h or "").lower()).strip("_") for h in table[0]]
    heads = [_ALIASES.get(h, h) for h in heads]
    if "client_name" not in heads or "amount" not in heads:
        raise ValueError("The first row needs at least a Client Name and an Amount column.")
    rows = []
    for raw in table[1:]:
        row = {h: v for h, v in zip(heads, raw) if h in _IMPORTABLE and v not in (None, "")}
        if not row.get("client_name"):
            continue
        try:
            row["amount"] = float(re.sub(r"[^\d.]", "", str(row.get("amount", 0))) or 0)
            row["reminder_count"] = int(float(row.get("reminder_count", 0)))
        except ValueError:
            row["amount"], row["reminder_count"] = 0.0, 0
        row["due_date"] = _date_text(row.get("due_date"))
        row["payment_status"] = "Paid" if str(row.get("payment_status", "")).strip().lower() == "paid" else "Unpaid"
        row = {k: v if k in ("amount", "reminder_count") else str(v).strip()[:300] for k, v in row.items()}
        rows.append(row)
    return rows


def write_spreadsheet(rows: list[dict[str, Any]]) -> bytes:
    book = Workbook()
    sheet = book.active
    sheet.title = "Invoices"
    sheet.append(["_".join(w.upper() if w == "id" else w.title() for w in c.split("_")) for c in INVOICE_COLUMNS])
    for r in rows:
        sheet.append([_safe_cell(r[c]) for c in INVOICE_COLUMNS])
    sheet.freeze_panes = "A2"
    for col in sheet.columns:
        sheet.column_dimensions[col[0].column_letter].width = min(40, max(len(str(c.value or "")) for c in col) + 2)
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()


