"""When will the money arrive? Each date comes from how that client has behaved, with the reason shown."""

from __future__ import annotations

import re
from datetime import date, timedelta
from typing import Any

from .replies import WEEKDAYS
from .rules import Policy, nice_date


def expect_payment(inv: dict[str, Any], policy: Policy, memories: list[dict[str, Any]]) -> dict[str, Any]:
    today = date.today()
    own = [m["text"] for m in memories if m.get("client")]
    due = date.fromisoformat(inv["due_date"]) if inv["due_date"] else today

    def result(when: date | None, chance: str, why: str) -> dict[str, Any]:
        day = max(when, today + timedelta(days=1)) if when else None
        return {"invoice_id": inv["invoice_id"], "client_name": inv["client_name"], "amount": inv["amount"],
                "date": day.isoformat() if day else "", "chance": chance, "why": why}

    if inv["dispute"]:
        return result(None, "at risk", "There is an open problem to solve first.")
    if inv["claimed_paid"]:
        return result(today + timedelta(days=1), "maybe", "The client says it's paid. Confirm it in your bank.")
    if inv["promise_date"]:
        kept = any(re.search(r"kept (?:a|it|the|his|her|their|second)\b|and kept it", t, re.I) for t in own)
        when = date.fromisoformat(inv["promise_date"])
        if inv["broken_promises"]:
            return result(when, "maybe", "Promised this date, but broke a promise before.")
        return result(when, "likely" if kept else "maybe", "Promised this date, and kept past promises." if kept else "Promised this date. No track record yet.")
    if inv["broken_promises"] or policy.has("firm"):
        return result(None, "at risk", " and ".join(
            (["broke a promise"] if inv["broken_promises"] else []) + (["ignores polite reminders"] if policy.has("firm") else [])).capitalize() + ".")
    for text in own:
        if day := next((i for i, d in enumerate(WEEKDAYS) if re.search(rf"pay\w*\b.*\b{d}s\b", text, re.I)), None):
            when = today + timedelta(days=((day - today.weekday()) % 7) or 7)
            if when < today + timedelta(days=2):
                when += timedelta(days=7)  # the reminder only goes out today
            return result(when, "maybe", f"Their accounts team pays on {WEEKDAYS[day].title()}s.")
    if policy.has("pre_due") or policy.has("repeat"):
        when = max(due, today) + timedelta(days=0 if not inv["days_overdue"] else 2)
        return result(when, "likely", "Pays on time when reminded early." if policy.has("pre_due") else "Repeat client who usually pays within days.")
    return result(None, "unknown", "No payment history with this client yet.")


def summarise(rows: list[dict[str, Any]]) -> dict[str, Any]:
    rows = sorted(rows, key=lambda r: (r["date"] or "9999", -r["amount"]))
    total = {c: sum(r["amount"] for r in rows if r["chance"] == c) for c in ("likely", "maybe", "at risk", "unknown")}
    last = max((r["date"] for r in rows if r["chance"] == "likely"), default="")
    return {"rows": rows, "totals": total, "likely_by": nice_date(last) if last else ""}
