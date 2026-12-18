"""Turns recalled memories into checkable rules, writes emails that follow them, and scores drafts."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

from .config import settings


@dataclass
class Rule:
    key: str
    label: str
    memory: str
    value: Any = None


@dataclass
class Policy:
    """What memory says about how to treat this client."""

    rules: dict[str, Rule] = field(default_factory=dict)
    grace_days: int = 0
    grace_memory: str = ""

    def add(self, key: str, label: str, memory: str, value: Any = None) -> None:
        self.rules.setdefault(key, Rule(key, label, memory, value))

    def has(self, key: str) -> bool:
        return key in self.rules

    def value(self, key: str) -> Any:
        return self.rules[key].value if key in self.rules else None


LANGUAGES = {
    "hindi": "\u0900-\u097f", "marathi": "\u0900-\u097f", "telugu": "\u0c00-\u0c7f", "tamil": "\u0b80-\u0bff", "kannada": "\u0c80-\u0cff",
    "malayalam": "\u0d00-\u0d7f", "bengali": "\u0980-\u09ff", "gujarati": "\u0a80-\u0aff", "punjabi": "\u0a00-\u0a7f", "urdu": "\u0600-\u06ff",
}
LANGUAGE = re.compile(rf"\b(?:in|prefers?|likes?|use|speaks?|reads?)\s+({'|'.join(LANGUAGES)})\b", re.I)
ENGLISH_ONLY = ("deadline", "firm", "friendly", "instalments", "greeting")  # checks that look for English words
FIRM = re.compile(r"ignored|firm(?:er|ly)?\b|did not keep|didn't keep|broke (?:a|the|his|her|their) promise|no reply to", re.I)
FRIENDLY = re.compile(r"friendly|warm|responds well", re.I)
REPEAT = re.compile(r"repeat client|regular client|long-standing|pays on time", re.I)
PREDUE = re.compile(r"before the due date|ahead of the due date", re.I)
PO_NUMBER = re.compile(r"\bPO (?:number )?(?:is )?([A-Z]{2,}-\d+)")
MAX_SENTENCES = re.compile(r"(under|max(?:imum)?(?: of)?|at most|within|only|no more than)\s+(\d+)\s+(?:sentences|lines)", re.I)
SIGN_OFF = re.compile(r"sign(?:ed)?[\s-]*(?:off)?\s+(?:as|with)\s+[\"']?([A-Za-z][\w .&-]{1,40}?)[\"']?(?:[.,;]|$)", re.I)
GREETING = re.compile(r"(?:start|open|begin|greet)\w*\s+(?:\w+\s+){0,3}?with\s+(?:an?\s+)?[\"']?(namaste|namaskaram|hello|dear|vanakkam)", re.I)


def derive_policy(memories: list[dict[str, Any]]) -> Policy:
    p = Policy()
    client = [m["text"] for m in memories if m.get("client")]
    owner = [m["text"] for m in memories if not m.get("client")]

    for text in owner:
        low = text.lower()
        if "upi" in low:
            p.add("upi", "Includes the owner's UPI ID", text)
        if re.search(r"late[ -]fee|penalt", low) and re.search(r"never|no |not|don't|avoid", low):
            p.add("no_late_fees", "No late-fee threats", text)
        if m := MAX_SENTENCES.search(text):
            limit = max(1, int(m.group(2)) - (m.group(1).lower() == "under"))
            p.add("short", f"At most {limit} sentences", text, limit)
        if "deadline" in low:
            p.add("deadline", "Gives a clear payment date", text)
        if m := SIGN_OFF.search(text):
            p.add("sign_off", f"Signed as {m.group(1).strip()}", text, m.group(1).strip())
        if m := GREETING.search(text):
            p.add("greeting", f"Opens with {m.group(1).title()}", text, m.group(1).title())
        if re.search(r"instal?lment|two parts|part payment", low):
            p.add("instalments", "Offers payment in two parts", text)
        if m := re.search(r"(\d+)[\s-]day grace", low):
            p.grace_days, p.grace_memory = int(m.group(1)), text

    firm = next((t for t in client if FIRM.search(t)), None)
    friendly = next((t for t in client if FRIENDLY.search(t)), None)
    if firm:
        p.add("firm", "Firm tone, because polite reminders failed", firm)
    elif friendly:
        p.add("friendly", "Friendly tone, because it works here", friendly)
    for text in client:
        if REPEAT.search(text):
            p.add("repeat", "Repeat client", text)
        if PREDUE.search(text):
            p.add("pre_due", "Reminded before the due date", text)
        if m := PO_NUMBER.search(text):
            p.add("po", f"PO number {m.group(1)} in the subject", text, m.group(1))
    for text in client + owner:
        if m := LANGUAGE.search(text):
            p.add("language", f"Written in {m.group(1).title()}", text, m.group(1).lower())
    return p


def next_working_day(days: int = 2) -> date:
    d = date.today() + timedelta(days=days)
    while d.weekday() >= 5:
        d += timedelta(days=1)
    return d


def nice_date(value: date | str) -> str:
    d = date.fromisoformat(value) if isinstance(value, str) else value
    return f"{d.strftime('%A')}, {d.day} {d.strftime('%B')}"


def money(amount: float) -> str:
    whole, paise = f"{amount:.2f}".split(".")
    head, tail = whole[:-3], whole[-3:]
    groups = []
    while head:
        groups.insert(0, head[-2:])
        head = head[:-2]
    return "INR " + ",".join(groups + [tail]) + ("" if paise == "00" else f".{paise}")


def sheet_tone(inv: dict[str, Any]) -> str:
    """The tone ladder an agent without memory has to rely on."""
    if inv["reminder_count"] >= 3 or inv["days_overdue"] >= 14:
        return "final notice"
    if inv["reminder_count"] == 2 or inv["days_overdue"] >= 7:
        return "firm"
    return "gentle" if inv["days_overdue"] or inv["reminder_count"] else "first invoice"


def compose_baseline(inv: dict[str, Any]) -> dict[str, str]:
    """What a stateless agent writes from the ledger row alone."""
    tone, ref, amt = sheet_tone(inv), inv["invoice_id"], money(inv["amount"])
    if tone == "first invoice":
        subject = f"Invoice {ref} - {inv['service']}"
        text = f"Please find invoice {ref} for {inv['service']} totaling {amt}, due on {inv['due_date']}.\n\nPlease let me know once payment is processed."
    elif tone == "final notice":
        subject = f"URGENT: Overdue invoice {ref}"
        text = f"This is an urgent notice regarding invoice {ref} for {inv['service']} ({amt}), due on {inv['due_date']}.\n\nKindly settle this balance immediately to avoid late fees or escalation."
    elif tone == "firm":
        subject = f"Second reminder: invoice {ref}"
        text = f"Following up on invoice {ref} for {inv['service']} ({amt}), due on {inv['due_date']}.\n\nPlease settle this at the earliest to avoid late fees."
    else:
        subject = f"Reminder: invoice {ref}"
        text = f"Just a quick reminder regarding invoice {ref} for {inv['service']} ({amt}), due on {inv['due_date']}.\n\nPlease pay at your convenience."
    return {"subject": subject, "body": f"Hi {inv['client_name']},\n\n{text}\n\nRegards,\n{settings.owner_name}", "tone": tone}


def compose_with_memory(inv: dict[str, Any], p: Policy) -> dict[str, str]:
    """Deterministic writer: every sentence comes from the ledger or from a recalled rule."""
    if not p.rules:
        return compose_baseline(inv)
    ref, amt, overdue = inv["invoice_id"], money(inv["amount"]), inv["days_overdue"]
    first = inv["client_name"].split()[0]
    firm, friendly = p.has("firm"), p.has("friendly") or p.has("pre_due") or p.has("repeat")
    pay_by = nice_date(next_working_day())

    if overdue:
        days = f"{overdue} day{'s' if overdue != 1 else ''}"
        fact = f"Invoice {ref} for {inv['service']} ({amt}) is now {days} overdue."
        subject = f"Payment needed for invoice {ref}, {days} overdue" if firm else f"Invoice {ref}: a quick follow-up"
        ask = f"Please confirm the transfer by {pay_by}." if firm else f"Could you send it across by {pay_by}?"
    else:
        fact = f"Invoice {ref} for {inv['service']} ({amt}) is due on {nice_date(inv['due_date'])}."
        subject = f"Invoice {ref} is due on {nice_date(inv['due_date'])}"
        ask = f"A transfer by {nice_date(inv['due_date'])} would be perfect."
    if not p.has("deadline") and not firm:
        ask = "Please let me know once the payment is on its way."

    sentences = []
    if firm and inv.get("broken_promises"):
        sentences.append("You had told us this would be paid by now, and it hasn't reached us.")
    elif friendly and not firm:
        sentences.append("Hope your week is going well.")
    sentences += [fact, ask]
    if p.has("instalments") and overdue:
        sentences.append("If it helps, you can pay this in two parts.")
    has_upi = p.has("upi") and bool(settings.owner_upi_id)
    if has_upi:
        sentences.append(f"You can pay by UPI to {settings.owner_upi_id}.")
    limit = p.value("short")
    if limit and len(sentences) > limit and sentences[0].startswith("Hope"):
        sentences.pop(0)
    if limit and len(sentences) > limit and has_upi:  # join, rather than drop a payment detail
        end = "?" if sentences[-2].endswith("?") else "."
        sentences[-2:] = [sentences[-2].rstrip(".?") + f", by UPI to {settings.owner_upi_id}{end}"]
    if limit and len(sentences) > limit and sentences[0].startswith("You had told"):
        sentences.pop(0)

    if p.has("po"):
        subject = f"PO {p.value('po')}: {subject}"
    greeting = p.value("greeting") or "Hi"
    sign = p.value("sign_off") or settings.owner_name
    closing = "Regards" if firm else "Warm regards"
    tone = "firm" if firm else ("heads-up" if not overdue else "friendly" if friendly else "polite")
    return {"subject": subject, "body": f"{greeting} {first},\n\n" + "\n\n".join(sentences) + f"\n\n{closing},\n{sign}", "tone": tone}


def _core_sentences(body: str) -> list[str]:
    paragraphs = [x.strip() for x in body.split("\n") if x.strip()]
    if paragraphs and paragraphs[0].endswith(","):
        paragraphs = paragraphs[1:]
    for i, line in enumerate(paragraphs):
        if re.match(r"(?:warm |best |kind )?regards|best,|thanks|thank you,|sincerely", line, re.I) and len(line) < 30:
            paragraphs = paragraphs[:i]
            break
    return [s for s in re.split(r"(?<=[.!?])\s+", " ".join(paragraphs)) if s.strip()]


def _find(pattern: str, sentences: list[str]) -> str:
    return next((s for s in sentences if re.search(pattern, s, re.I)), "")


_DATE_WORDS = r"\bby (?:EOD |end of day )?(?:mon|tue|wed|thu|fri|sat|sun|tomorrow|today|\d{1,2} |\d{4}-)"


def check_draft(draft: dict[str, str], p: Policy, late: bool = True) -> list[dict[str, Any]]:
    """Check a draft against each remembered rule. Plain code, so the score can't be talked up."""
    subject, body = draft["subject"], draft["body"]
    full = f"{subject}\n{body}"
    sentences = _core_sentences(body)
    harsh = re.search(r"urgent|immediately|escalat|final notice|legal", full, re.I)
    deadline = _find(_DATE_WORDS, sentences)
    results = []
    script = LANGUAGES.get(p.value("language") or "", "")
    translated = bool(script) and len(re.findall(f"[{script}]", body)) > 20
    for rule in p.rules.values():
        snippet = ""
        if translated and rule.key in ENGLISH_ONLY:
            continue
        if rule.key == "upi" and not settings.owner_upi_id:
            continue  # no UPI ID set yet, so there's nothing to add
        if rule.key == "upi":
            snippet = _find(re.escape(settings.owner_upi_id), sentences)
            ok = bool(snippet)
        elif rule.key == "no_late_fees":
            ok = not re.search(r"late[ -]fee|penalt|interest charge", full, re.I)
        elif rule.key == "short":
            ok = len(sentences) <= rule.value
        elif rule.key == "deadline":
            ok, snippet = bool(deadline), deadline
        elif rule.key == "sign_off":
            ok, snippet = rule.value.lower() in body[-80:].lower(), rule.value
        elif rule.key == "greeting":
            ok, snippet = body.lower().startswith(rule.value.lower()), rule.value
        elif rule.key == "instalments":
            snippet = _find(r"two parts|instal?lment|part payment", sentences)
            if not late:
                continue  # only offered once an invoice is late
            ok = bool(snippet)
        elif rule.key == "firm":
            snippet = _find(r"told us|promis|must|needed|confirm the transfer", sentences) or deadline
            ok = bool(deadline) and not re.search(r"no rush|at your convenience|whenever", full, re.I)
        elif rule.key == "friendly":
            snippet = _find(r"hope|thank|appreciate|glad", sentences)
            ok = bool(snippet) and not harsh
        elif rule.key == "language":
            ok = translated
        elif rule.key == "po":
            ok, snippet = rule.value in subject, f"PO {rule.value}"
        else:
            continue  # "repeat" and "pre_due" steer timing, not wording
        results.append({"key": rule.key, "label": rule.label, "memory": rule.memory, "passed": ok, "snippet": snippet if ok else ""})
    return results


def verify_facts(draft: dict[str, str], inv: dict[str, Any]) -> list[str]:
    """Compare a model-written draft with the ledger. Any problem means the draft is not used."""
    full = f"{draft['subject']}\n{draft['body']}"
    problems = []
    if inv["invoice_id"].lower() not in full.lower():
        problems.append("invoice number is missing")
    amounts = [float(a.replace(",", "")) for a in re.findall(r"(?:INR|Rs\.?|₹|\$)\s?(\d[\d,]*(?:\.\d+)?)", full)]
    if any(abs(a - inv["amount"]) > 0.005 for a in amounts):
        problems.append("amount doesn't match the ledger")
    if re.search(r"https?://|www\.", full, re.I):
        problems.append("contains a link")
    handles = {h.rstrip(".").lower() for h in re.findall(r"[\w.+-]+@[\w.-]+", full)}
    allowed = {settings.owner_upi_id.lower(), settings.owner_email.lower(), inv["client_email"].lower()}
    if handles - allowed:
        problems.append("contains an unknown payment ID or email")
    return problems
