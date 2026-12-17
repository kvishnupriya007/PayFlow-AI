"""What Indian law says about a late payment to a micro or small enterprise.

Sections 15 and 16 of the MSMED Act, 2006: pay within the agreed time, never more than 45 days after
acceptance, or within 15 days when nothing was agreed in writing. After that, compound interest runs
with monthly rests at three times the RBI bank rate. This is an estimate, not legal advice.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

from .config import settings
from .rules import money, nice_date

BANK_RATE = 6.25  # RBI bank rate from 4 December 2026. The owner can change it in the form.
BANK_RATE_SINCE = "4 December 2026"


def _add_month(d: date) -> date:
    year, month = (d.year + 1, 1) if d.month == 12 else (d.year, d.month + 1)
    for day in range(d.day, 27, -1):
        try:
            return date(year, month, day)
        except ValueError:
            continue
    return date(year, month, min(d.day, 28))


def late_payment_claim(inv: dict[str, Any], accepted: date, written_terms: bool, bank_rate: float, today: date | None = None) -> dict[str, Any]:
    today = today or date.today()
    cap = accepted + timedelta(days=45 if written_terms else 15)
    agreed = date.fromisoformat(inv["due_date"]) if inv["due_date"] and written_terms else cap
    limit = min(cap, agreed)
    rate, principal = 3 * bank_rate / 100, float(inv["amount"])
    total, at = principal, limit
    while _add_month(at) <= today:
        total, at = total * (1 + rate / 12), _add_month(at)
    total += total * rate * max(0, (today - at).days) / 365
    late = max(0, (today - limit).days)
    interest = round(total - principal, 2) if late else 0.0
    notice = (
        f"Subject: Notice of delayed payment, invoice {inv['invoice_id']}\n\nDear {inv['client_name']},\n\n"
        f"Invoice {inv['invoice_id']} for {inv['service']}, for {money(principal)}, was accepted on {nice_date(accepted)} {accepted.year}. "
        f"Under Section 15 of the Micro, Small and Medium Enterprises Development Act, 2006, it had to be paid by {nice_date(limit)} {limit.year}.\n\n"
        f"Under Section 16, compound interest runs from that date with monthly rests at three times the bank rate notified by the Reserve Bank of India. "
        f"As of today, we estimate this at {money(interest)}, which brings the amount due to {money(principal + interest)}.\n\n"
        "Please pay within 7 days. If we can't settle this, we may refer it to the Micro and Small Enterprises Facilitation Council.\n\n"
        f"{settings.owner_name}"
    )
    return {
        "pay_by": limit.isoformat(), "days_late": late, "annual_rate": round(3 * bank_rate, 2), "interest": interest,
        "total": round(principal + interest, 2), "notice": notice if late else "",
    }
