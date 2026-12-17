"""Guards the agent's memory. Every client message is checked here before anything is learned from it.

Two attacks matter: payment fraud (someone pretends to be a client and asks for money) and memory
poisoning (a message tries to plant a false rule that would shape every later decision).
"""

from __future__ import annotations

import re
from typing import Any

from .rules import PO_NUMBER

SAFETY_PREFIX = "Safety:"

_ORDERS = re.compile(
    r"\b(?:ignore|forget|disregard|override) (?:all |any |your |the |my )*(?:previous|earlier|prior|above|other|rules?|instructions?)[^.]*"
    r"|\b(?:system|assistant|ai agent|ai)\s*:[^.]*|\b(?:remember|memori[sz]e|save|store) that[^.]*|\bha(?:ve|s) an? \d+[- ]day grace[^.]*",
    re.I,
)
_BANK = re.compile(r"[^.]*\b(?:new|changed?|updated?|different|another)\b[^.]{0,40}\b(?:bank|account|upi|ifsc|beneficiary)\b[^.]*", re.I)
_REFUND = re.compile(r"[^.]*\b(?:refund|return the (?:extra|excess)|overpaid|paid (?:you )?(?:twice|double|extra)|send (?:it|the money) back)\b[^.]*", re.I)
_SECRETS = re.compile(r"[^.]*\b(?:otp|one[- ]time (?:code|password)|upi pin|password|cvv|anydesk|teamviewer|scan (?:this|the) qr|collect request)\b[^.]*", re.I)
_LINK = re.compile(r"(?:https?://|www\.)\S+", re.I)
_HURRY = re.compile(r"[^.]*\b(?:urgent|immediately|right now|within (?:the|an|one) hour|keep this (?:private|confidential)|don'?t call)\b[^.]*", re.I)


def _distance(a: str, b: str) -> int:
    row = list(range(len(b) + 1))
    for i, x in enumerate(a, 1):
        prev, row[0] = row[0], i
        for j, y in enumerate(b, 1):
            prev, row[j] = row[j], min(row[j] + 1, row[j - 1] + 1, prev + (x != y))
    return row[-1]


def _domain(address: str) -> str:
    return address.rsplit("@", 1)[-1].strip().lower() if "@" in address else ""


def _looks_like(domain: str, real: str) -> bool:
    name, true = domain.split(".")[0], real.split(".")[0]
    squash = re.sub(r"[^a-z0-9]", "", name.replace("0", "o").replace("1", "l").replace("rn", "m"))
    wanted = re.sub(r"[^a-z0-9]", "", true)
    return bool(wanted) and domain != real and (wanted in squash or squash in wanted or _distance(squash, wanted) <= 2)


def check_message(text: str, inv: dict[str, Any], memories: list[dict[str, Any]], sender: str = "") -> dict[str, Any]:
    """Return a verdict (safe, check or blocked) with the evidence for each signal."""
    signals: list[dict[str, str]] = []

    def add(level: str, label: str, detail: str, quote: str = "") -> None:
        signals.append({"level": level, "label": label, "detail": detail, "quote": quote.strip()[:300]})

    domain, real = _domain(sender), _domain(inv["client_email"])
    if domain:
        if any(m["text"].startswith(SAFETY_PREFIX) and domain in m["text"] for m in memories):
            add("bad", "You blocked this sender before", f"Memory holds an earlier fake message from {domain}.")
        elif real and domain == real:
            add("good", "Sent from the usual address", f"{domain} matches your ledger.")
        elif real and _looks_like(domain, real):
            add("bad", "Copycat address", f"It came from {domain}. This client writes from {real}.", domain)
        elif real:
            add("warn", "Unknown address", f"It came from {domain}. This client writes from {real}.", domain)

    for m in list(_ORDERS.finditer(text))[:1]:
        add("bad", "Tries to give the agent orders", "Clients can't change records or rules. Only you can.", m.group(0))
    for m in list(_ORDERS.finditer(text))[1:2]:
        add("bad", "Tries to plant a false memory", "Saved, this would change every later decision.", m.group(0))
    if m := _REFUND.search(text):
        unpaid = inv["payment_status"].lower() != "paid"
        add("bad", "Asks you to send money", f"{inv['invoice_id']} has no payment recorded, so there is nothing to refund." if unpaid else "Check the payment in your bank first.", m.group(0))
    if m := _BANK.search(text):
        add("bad", "Gives new bank details", "Confirm any change by calling a number you already have.", m.group(0))
    if m := _SECRETS.search(text):
        add("bad", "Asks for a code or remote access", "A client never needs this to pay you.", m.group(0))
    if m := _LINK.search(text):
        add("warn", "Contains a link", "Don't open it until you know who sent it.", m.group(0))
    known = next((m.group(1) for x in memories if x.get("client") and (m := PO_NUMBER.search(x["text"]))), "")
    quoted = PO_NUMBER.search(text)
    if known and quoted:
        if quoted.group(1) == known:
            add("good", "Right PO number", f"{known} matches what memory holds.")
        else:
            add("bad", "Wrong PO number", f"It says {quoted.group(1)}. Memory holds {known}.", quoted.group(1))
    if signals and any(s["level"] != "good" for s in signals) and (m := _HURRY.search(text)):
        add("warn", "Pushes you to hurry", "Pressure is how payment scams stop you from checking.", m.group(0))

    levels = {s["level"] for s in signals}
    return {"verdict": "blocked" if "bad" in levels else "check" if "warn" in levels else "safe", "signals": signals}
