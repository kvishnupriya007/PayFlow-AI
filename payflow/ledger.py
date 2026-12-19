"""SQLite-backed Invoice Ledger matching the PayFlow AI Google Sheets schema."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import secrets
import sqlite3
import threading
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

from . import db


INVOICE_COLUMNS = [
    "invoice_id",
    "client_name",
    "company",
    "client_email",
    "service",
    "amount",
    "due_date",
    "payment_status",
    "contacted",
    "last_contacted",
    "next_reminder",
    "reminder_count",
]


def _today() -> date:
    return date.today()


def _parse_date(value: str | None) -> date | None:
    if not value:
        return None
    val = str(value).strip()
    if not val or val.upper().startswith("N/A") or val.lower() == "not contacted":
        return None
    try:
        return datetime.strptime(val[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def _safe_cell(value: Any) -> Any:
    """Stop Excel from running a client-supplied value as a formula."""
    return "'" + value if isinstance(value, str) and value[:1] in ("=", "+", "-", "@", "\t") else value


def enrich_invoice(row: dict[str, Any], ref_date: date | None = None) -> dict[str, Any]:
    """Attach computed fields (days_overdue, reminder_due, missing_fields) to an invoice."""
    today = ref_date or _today()
    due = _parse_date(row.get("due_date"))
    next_rem = _parse_date(row.get("next_reminder"))
    status = (row.get("payment_status") or "Unpaid").strip()
    is_paid = status.lower() == "paid"

    days_overdue = max(0, (today - due).days) if (due and not is_paid and due < today) else 0
    days_until_due = (due - today).days if (due and not is_paid) else None
    reminder_due = bool(
        not is_paid
        and (
            (next_rem is not None and next_rem <= today)
            or (next_rem is None and days_overdue > 0)
            or (row.get("contacted", "No") == "No" and due is not None and (due - today).days <= 3)
        )
    )

    missing = []
    if not str(row.get("client_email") or "").strip():
        missing.append("client_email")
    if not str(row.get("service") or "").strip():
        missing.append("service")
    if row.get("amount") in (None, "", 0, "0"):
        missing.append("amount")
    if not str(row.get("due_date") or "").strip():
        missing.append("due_date")

    enriched = dict(row)
    enriched["amount"] = float(row.get("amount") or 0)
    enriched["reminder_count"] = int(row.get("reminder_count") or 0)
    enriched["days_overdue"] = days_overdue
    enriched["days_until_due"] = days_until_due
    enriched["reminder_due"] = reminder_due
    enriched["missing_fields"] = missing
    return enriched


class InvoiceLedger:
    """Thread-safe SQLite ledger storing invoices, drafts, and activity logs."""

    def __init__(self, db_path: Path | str, workspace: str = ""):
        """db_path is a SQLite file, or "pg:<schema>" for Postgres. workspace keeps payment links and memory apart."""
        self.db_path = db_path if isinstance(db_path, str) and db_path.startswith("pg:") else Path(db_path)
        self.workspace = workspace
        self._record_lock = threading.Lock()
        self._init_db()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        with db.connect(self.db_path) as conn:
            yield conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    invoice_id TEXT NOT NULL,
                    client_name TEXT NOT NULL,
                    sender TEXT DEFAULT '',
                    body TEXT NOT NULL,
                    status TEXT DEFAULT 'new',
                    outcome TEXT DEFAULT '',
                    signals TEXT DEFAULT '[]',
                    received_at TEXT DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT, who TEXT, what TEXT, "
                "client TEXT, detail TEXT, amount REAL DEFAULT 0, seal TEXT)"
            )
            conn.execute("CREATE TABLE IF NOT EXISTS usage (model TEXT PRIMARY KEY, calls INTEGER, tokens INTEGER)")
            conn.execute("CREATE TABLE IF NOT EXISTS app_meta (key TEXT PRIMARY KEY, value TEXT)")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS invoices (
                    invoice_id TEXT PRIMARY KEY,
                    client_name TEXT NOT NULL,
                    company TEXT DEFAULT '',
                    client_email TEXT DEFAULT '',
                    service TEXT DEFAULT '',
                    amount REAL DEFAULT 0,
                    due_date TEXT DEFAULT '',
                    payment_status TEXT DEFAULT 'Unpaid',
                    contacted TEXT DEFAULT 'No',
                    last_contacted TEXT DEFAULT 'Not contacted',
                    next_reminder TEXT DEFAULT '',
                    reminder_count INTEGER DEFAULT 0,
                    promise_date TEXT DEFAULT '',
                    broken_promises INTEGER DEFAULT 0,
                    dispute TEXT DEFAULT '',
                    claimed_paid TEXT DEFAULT '',
                    pay_token TEXT UNIQUE,
                    created_at TEXT DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS drafts (
                    draft_id TEXT PRIMARY KEY,
                    invoice_id TEXT NOT NULL,
                    client_name TEXT NOT NULL,
                    client_email TEXT NOT NULL,
                    subject TEXT NOT NULL,
                    body TEXT NOT NULL,
                    baseline_subject TEXT DEFAULT '',
                    baseline_body TEXT DEFAULT '',
                    tone TEXT DEFAULT 'friendly',
                    recalled_memories_json TEXT DEFAULT '[]',
                    reflection_text TEXT DEFAULT '',
                    checks_json TEXT DEFAULT '[]',
                    baseline_checks_json TEXT DEFAULT '[]',
                    writer TEXT DEFAULT '',
                    amount REAL DEFAULT 0,
                    status TEXT DEFAULT 'pending',
                    revision_notes TEXT DEFAULT '',
                    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                    updated_at TEXT DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS local_memories (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    bank_id TEXT NOT NULL,
                    content TEXT NOT NULL,
                    source TEXT DEFAULT 'manual',
                    client TEXT DEFAULT '',
                    happened_on TEXT DEFAULT '',
                    created_at TEXT DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS memory_traces (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    op TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    endpoint TEXT NOT NULL,
                    query_or_content TEXT NOT NULL,
                    result_summary TEXT NOT NULL,
                    latency_ms INTEGER DEFAULT 0,
                    created_at TEXT DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            conn.commit()

    def list_invoices(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM invoices ORDER BY invoice_id ASC"
            ).fetchall()
        return [enrich_invoice(dict(r)) for r in rows]

    def get_invoice(self, invoice_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM invoices WHERE UPPER(invoice_id) = UPPER(?)",
                (invoice_id.strip(),),
            ).fetchone()
        return enrich_invoice(dict(row)) if row else None

    def get_invoice_by_token(self, token: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM invoices WHERE pay_token = ?", (token,)).fetchone()
        return enrich_invoice(dict(row)) if row else None

    def find_invoices_by_client(self, query: str) -> list[dict[str, Any]]:
        q = query.strip().lower()
        if not q:
            return []
        all_rows = self.list_invoices()
        return [
            r
            for r in all_rows
            if q in r["client_name"].lower()
            or q in r["company"].lower()
            or q == r["invoice_id"].lower()
        ]

    def next_invoice_id(self) -> str:
        with self._connect() as conn:
            rows = conn.execute("SELECT invoice_id FROM invoices").fetchall()
        max_num = 0
        for r in rows:
            parts = str(r["invoice_id"]).split("-")
            if len(parts) == 2 and parts[1].isdigit():
                max_num = max(max_num, int(parts[1]))
        return f"INV-{max_num + 1:03d}"

    @staticmethod
    def real_date(value: Any) -> str:
        """A due date the agent can count from: a real calendar day, or "" for none."""
        try:
            return date.fromisoformat(str(value or "")[:10]).isoformat()
        except ValueError:
            return ""

    def add_invoice(self, data: dict[str, Any]) -> dict[str, Any]:
        data = {**data, "due_date": self.real_date(data.get("due_date"))}
        invoice_id = (data.get("invoice_id") or "").strip() or self.next_invoice_id()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO invoices (
                    invoice_id, client_name, company, client_email, service,
                    amount, due_date, payment_status, contacted,
                    last_contacted, next_reminder, reminder_count, promise_date, broken_promises, pay_token
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    invoice_id,
                    (data.get("client_name") or "").strip(),
                    (data.get("company") or "").strip(),
                    (data.get("client_email") or "").strip(),
                    (data.get("service") or "").strip(),
                    float(data.get("amount") or 0),
                    (data.get("due_date") or "").strip(),
                    (data.get("payment_status") or "Unpaid").strip(),
                    (data.get("contacted") or "No").strip(),
                    (data.get("last_contacted") or "Not contacted").strip(),
                    (data.get("next_reminder") or "").strip(),
                    int(data.get("reminder_count") or 0),
                    (data.get("promise_date") or "").strip(),
                    int(data.get("broken_promises") or 0),
                    (f"{self.workspace}." if self.workspace else "") + secrets.token_urlsafe(18),
                ),
            )
            conn.commit()
        return self.get_invoice(invoice_id)  # type: ignore[return-value]

    def update_invoice(self, invoice_id: str, updates: dict[str, Any]) -> dict[str, Any] | None:
        existing = self.get_invoice(invoice_id)
        if not existing:
            return None
        allowed = {
            "client_name",
            "company",
            "client_email",
            "service",
            "amount",
            "due_date",
            "payment_status",
            "contacted",
            "last_contacted",
            "next_reminder",
            "reminder_count",
            "promise_date",
            "broken_promises",
            "dispute",
            "claimed_paid",
        }
        filtered = {k: v for k, v in updates.items() if k in allowed and v is not None}
        if "due_date" in filtered:
            filtered["due_date"] = self.real_date(filtered["due_date"])
        if not filtered:
            return existing
        set_clause = ", ".join(f"{k} = ?" for k in filtered)
        values = list(filtered.values()) + [existing["invoice_id"]]
        with self._connect() as conn:
            conn.execute(
                f"UPDATE invoices SET {set_clause} WHERE invoice_id = ?",
                values,
            )
            conn.commit()
        return self.get_invoice(existing["invoice_id"])

    def delete_invoice(self, invoice_id: str) -> bool:
        """Removes an invoice and its drafts and messages. The activity record keeps a line saying it happened."""
        with self._connect() as conn:
            gone = conn.execute("DELETE FROM invoices WHERE invoice_id = ?", (invoice_id,)).rowcount
            if gone:
                conn.execute("DELETE FROM drafts WHERE invoice_id = ?", (invoice_id,))
                conn.execute("DELETE FROM messages WHERE invoice_id = ?", (invoice_id,))
        return bool(gone)

    def mark_paid(self, invoice_id: str) -> dict[str, Any] | None:
        return self.update_invoice(
            invoice_id,
            {"payment_status": "Paid", "next_reminder": "N/A - Paid", "promise_date": "", "dispute": "", "claimed_paid": ""},
        )

    def mark_unpaid(self, invoice_id: str) -> dict[str, Any] | None:
        """Undo a payment marked by mistake: the invoice is open again and reminders resume."""
        existing = self.get_invoice(invoice_id)
        if not existing or existing["payment_status"] != "Paid":
            return None
        return self.update_invoice(invoice_id, {"payment_status": "Unpaid", "next_reminder": _today().isoformat()})

    def record_sent(self, invoice_id: str, today_str: str | None = None, gap_days: int = 3) -> dict[str, Any] | None:
        existing = self.get_invoice(invoice_id)
        if not existing:
            return None
        today_dt = _parse_date(today_str) or _today()
        next_rem = (today_dt + timedelta(days=gap_days)).isoformat()
        return self.update_invoice(
            invoice_id,
            {
                "contacted": "Yes",
                "last_contacted": today_dt.isoformat(),
                "next_reminder": next_rem,
                "reminder_count": int(existing["reminder_count"]) + 1,
            },
        )

    def export_csv(self) -> str:
        """Export ledger matching Google Sheets column names."""
        rows = self.list_invoices()
        buf = io.StringIO()
        headers = [
            "Invoice_ID",
            "Client_Name",
            "Company",
            "Client_Email",
            "Service",
            "Amount",
            "Due_Date",
            "Payment_Status",
            "Contacted",
            "Last_Contacted",
            "Next_Reminder",
            "Reminder_Count",
        ]
        writer = csv.writer(buf)
        writer.writerow(headers)
        for r in rows:
            writer.writerow([_safe_cell(r[col]) for col in INVOICE_COLUMNS])
        return buf.getvalue()

    def stats(self) -> dict[str, Any]:
        rows = self.list_invoices()
        unpaid = [r for r in rows if r["payment_status"].lower() != "paid"]
        overdue = [r for r in unpaid if r["days_overdue"] > 0]
        due_today = [r for r in unpaid if r["reminder_due"]]
        paid = [r for r in rows if r["payment_status"].lower() == "paid"]
        return {
            "total_invoices": len(rows),
            "unpaid_count": len(unpaid),
            "overdue_count": len(overdue),
            "due_today_count": len(due_today),
            "paid_count": len(paid),
            "total_outstanding": sum(r["amount"] for r in unpaid),
            "overdue_amount": sum(r["amount"] for r in overdue),
            "collected_amount": sum(r["amount"] for r in paid),
        }

    # --- Activity record ---

    @staticmethod
    def _seal(previous: str, row: tuple) -> str:
        return hashlib.sha256((previous + json.dumps(row, ensure_ascii=False)).encode()).hexdigest()

    def record(self, who: str, what: str, client: str = "", detail: str = "", amount: float = 0) -> None:
        """Add one line to the record. Each line is sealed with the one before, so later edits show."""
        with self._record_lock, self._connect() as conn:
            last = conn.execute("SELECT seal FROM events ORDER BY id DESC LIMIT 1").fetchone()
            row = (datetime.now().astimezone().isoformat(timespec="seconds"), who, what, client, detail, float(amount))
            conn.execute(
                "INSERT INTO events (at, who, what, client, detail, amount, seal) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (*row, self._seal(last["seal"] if last else "", row)),
            )

    def list_events(self, limit: int = 200) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if limit < 0:  # all of them
                rows = conn.execute("SELECT * FROM events ORDER BY id DESC").fetchall()
            else:
                rows = conn.execute("SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]

    def record_is_intact(self) -> bool:
        previous = ""
        for e in reversed(self.list_events(-1)):
            previous = self._seal(previous, (e["at"], e["who"], e["what"], e["client"], e["detail"], e["amount"]))
            if previous != e["seal"]:
                return False
        return True

    def export_events(self) -> str:
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(["When", "Who", "What", "Client", "Detail", "Amount", "Seal"])
        for e in reversed(self.list_events(-1)):
            writer.writerow([_safe_cell(e[k]) for k in ("at", "who", "what", "client", "detail", "amount", "seal")])
        return buf.getvalue()

    def count_usage(self, model: str, tokens: int) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO usage VALUES (?, 1, ?) ON CONFLICT(model) DO UPDATE SET calls = calls + 1, tokens = tokens + excluded.tokens",
                (model, tokens),
            )

    def list_usage(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            return [dict(r) for r in conn.execute("SELECT * FROM usage ORDER BY calls DESC").fetchall()]

    # --- Client messages ---

    def add_message(self, msg: dict[str, Any]) -> int:
        with self._connect() as conn:
            return conn.execute(
                "INSERT INTO messages (invoice_id, client_name, sender, body) VALUES (?, ?, ?, ?)",
                (msg["invoice_id"], msg["client_name"], msg["sender"], msg["body"]),
            ).lastrowid

    def list_messages(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM messages ORDER BY id DESC LIMIT 100").fetchall()
        return [{**dict(r), "signals": json.loads(r["signals"])} for r in rows]

    def update_message(self, message_id: int, status: str, outcome: str, signals: list[dict[str, str]]) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE messages SET status = ?, outcome = ?, signals = ? WHERE id = ?",
                (status, outcome, json.dumps(signals), message_id),
            )

    # --- App state ---

    def get_meta(self, key: str, default: str = "") -> str:
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM app_meta WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default

    def set_meta(self, key: str, value: str) -> None:
        with self._connect() as conn:
            conn.execute("INSERT OR REPLACE INTO app_meta (key, value) VALUES (?, ?)", (key, value))

    # --- Draft persistence ---

    _DRAFT_COLUMNS = (
        "draft_id", "invoice_id", "client_name", "client_email", "subject", "body",
        "baseline_subject", "baseline_body", "tone", "reflection_text", "status",
        "revision_notes", "writer", "amount",
    )
    _DRAFT_JSON = {"recalled_memories": "recalled_memories_json", "checks": "checks_json", "baseline_checks": "baseline_checks_json"}

    def save_draft(self, draft: dict[str, Any]) -> dict[str, Any]:
        row = {col: draft.get(col, "") for col in self._DRAFT_COLUMNS}
        row.update({col: json.dumps(draft.get(key, [])) for key, col in self._DRAFT_JSON.items()})
        names = ", ".join(row)
        marks = ", ".join("?" for _ in row)
        with self._connect() as conn:
            conn.execute(
                f"INSERT OR REPLACE INTO drafts ({names}, updated_at) "
                f"VALUES ({marks}, ?)",
                [*row.values(), datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]],
            )
        return self.get_draft(draft["draft_id"])  # type: ignore[return-value]

    def _load_draft(self, row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        for key, col in self._DRAFT_JSON.items():
            d[key] = json.loads(d.pop(col) or "[]")
        return d

    def get_draft(self, draft_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM drafts WHERE draft_id = ?", (draft_id,)).fetchone()
        return self._load_draft(row) if row else None

    def list_drafts(self, limit: int = 30) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM drafts ORDER BY updated_at DESC LIMIT ?", (limit,)).fetchall()
        return [self._load_draft(r) for r in rows]

    def discard_pending_drafts(self, invoice_id: str) -> None:
        """A newer draft, a payment or a promise makes older pending drafts wrong."""
        with self._connect() as conn:
            conn.execute("DELETE FROM drafts WHERE invoice_id = ? AND status = 'pending'", (invoice_id,))

    def claim_draft(self, draft_id: str) -> bool:
        """Atomically approve, so a double click can't count two reminders."""
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE drafts SET status = 'approved' WHERE draft_id = ? AND status = 'pending'", (draft_id,)
            )
            return cur.rowcount == 1
