"""Hindsight memory: retain / recall / reflect, scoped per client, with a local mirror.

Every memory carries one tag, ``client:<slug>`` or ``scope:owner``. Recall always filters on
the client being written to plus the owner's rules, so one client's history can never change
the email another client receives.
"""

from __future__ import annotations

import hashlib
import logging
import re
import contextvars
import threading
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any

import httpx

from .config import settings
from .ledger import InvoiceLedger

log = logging.getLogger("payflow.memory")

OWNER_TAG = "scope:owner"
CLOUD = "hindsight-cloud"
LOCAL = "local-mirror"
RETRY_AFTER_SECONDS = 20  # after three failures in a row
FAILURES_BEFORE_PAUSE = 3
WHY = {401: "Hindsight rejected the API key", 403: "Hindsight rejected the API key", 402: "Hindsight is out of credits", 429: "Hindsight asked PayFlow to slow down"}
BANK_MISSION = (
    "You help a small business owner collect unpaid invoices without harming client relationships. "
    "Remember how each client behaves when reminded, what they promise and whether they keep it, "
    "and every writing rule the owner gives."
)

_STOPWORDS = set(
    "a an and are as at be by for from has how in is it of on or that the this to what who with about client".split()
)
_AMOUNT = re.compile(r"(?:INR|Rs\.?|₹|USD|\$)\s?\d[\d,]*(?:\.\d+)?", re.I)
_EMAIL = re.compile(r"\b[\w.+-]+@[\w-]+(?:\.[\w-]+)+\b")


def client_tag(name: str) -> str:
    return "client:" + re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")


def document_id(content: str) -> str:
    return "pf-" + hashlib.sha256(content.encode()).hexdigest()[:24]


def scrub_facts(text: str) -> str:
    """Amounts and emails belong to the ledger. Strip them so memory can't hold a stale copy."""
    return _EMAIL.sub("[email in ledger]", _AMOUNT.sub("[amount in ledger]", text))


def _tokens(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]+", text.lower()) if len(w) > 1 and w not in _STOPWORDS}


class HindsightMemory:
    """Calls Hindsight Cloud when a key is set. The local mirror keeps the app working without one."""

    def __init__(self, ledger: InvoiceLedger):
        self.ledger = ledger
        self._http = httpx.Client(timeout=httpx.Timeout(20.0, connect=8.0))
        self._down_until = 0.0
        self._failures = 0
        self.problem = ""  # why the cloud isn't being used, in words for the owner
        self._ready_banks: set[str] = set()
        self._bank_lock = threading.Lock()

    # --- connection ---

    @property
    def bank(self) -> str:
        space = f"-{self.ledger.workspace}" if self.ledger.workspace else ""
        return settings.hindsight_bank_id + space + self.ledger.get_meta("bank_suffix")

    @property
    def mode(self) -> str:
        if not settings.hindsight_api_key:
            return LOCAL
        return CLOUD if time.monotonic() >= self._down_until else f"{LOCAL} (cloud unreachable)"

    def _call(self, method: str, suffix: str, body: dict[str, Any] | None) -> dict[str, Any] | None:
        """One Hindsight request, retried once for a network blip, a busy server or a rate limit.
        The cloud is paused only after several failures in a row, so one hiccup never shows as offline."""
        if self.mode != CLOUD:
            return None
        url = f"{settings.hindsight_api_url.rstrip('/')}/v1/default/banks/{self.bank}{suffix}"
        for attempt in (1, 2):
            try:
                resp = self._http.request(method, url, headers={"Authorization": f"Bearer {settings.hindsight_api_key}"}, json=body)
                if resp.status_code in (429, 500, 502, 503, 504) and attempt == 1:
                    time.sleep(min(2.0, float(resp.headers.get("retry-after", "0.5") or 0.5)))
                    continue
                resp.raise_for_status()
                self._failures, self.problem = 0, ""
                return resp.json() if resp.content else {}
            except httpx.ReadTimeout:  # a slow answer (reflect runs a model) doesn't mean the service is down
                log.warning("Hindsight %s was too slow, using the local answer", suffix or "/bank")
                self.problem = "Hindsight was slow to answer, so the local copy was used once"
                return None
            except (httpx.ConnectError, httpx.ConnectTimeout, httpx.RemoteProtocolError) as exc:
                if attempt == 1:
                    time.sleep(0.4)
                    continue
                return self._failed(suffix, 0, type(exc).__name__)
            except (httpx.HTTPError, ValueError) as exc:
                code = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else 0
                return self._failed(suffix, code, type(exc).__name__)
        return None

    def _failed(self, suffix: str, code: int, kind: str) -> None:
        log.warning("Hindsight %s failed: %s", suffix or "/bank", code or kind)
        if code in (401, 402, 403):  # nothing will change until the key or plan does
            self.problem = WHY[code]
            self._down_until = time.monotonic() + 60
        elif code == 0 or code == 429 or code >= 500:
            self._failures += 1
            self.problem = WHY.get(code, "Hindsight couldn't be reached")
            if self._failures >= FAILURES_BEFORE_PAUSE:
                self._down_until, self._failures = time.monotonic() + RETRY_AFTER_SECONDS, 0
        else:
            self.problem = f"Hindsight refused a request ({code})"
        return None

    def forget(self, memory_id: int) -> bool:
        """The owner stays in charge of what is remembered: remove it here and in Hindsight."""
        with self.ledger._connect() as conn:
            row = conn.execute("SELECT content FROM local_memories WHERE id = ? AND bank_id = ?", (memory_id, self.bank)).fetchone()
            if not row:
                return False
            conn.execute("DELETE FROM local_memories WHERE id = ?", (memory_id,))
        started = time.perf_counter()
        gone = self._call("DELETE", f"/documents/{document_id(row['content'])}", None)
        self._trace("forget", CLOUD if gone is not None else self.mode, "/documents", row["content"], "Removed at the owner's request", started)
        return True

    def _ensure_bank(self) -> None:
        with self._bank_lock:
            if self.bank not in self._ready_banks and self.mode == CLOUD:
                if self._call("PUT", "", {"name": self.bank, "mission": BANK_MISSION}) is not None:
                    self._ready_banks.add(self.bank)

    def check(self) -> dict[str, Any]:
        """Really call Hindsight, so the UI never reports an untested key as connected."""
        if not settings.hindsight_api_key:
            return {"configured": False, "ok": False}
        self._down_until, self._failures = 0.0, 0
        self._ensure_bank()
        ok = self._call("POST", "/memories/recall", self.recall_payload("owner rules", [OWNER_TAG])) is not None
        if ok:
            threading.Thread(target=contextvars.copy_context().run, args=(self.sync_to_cloud,), daemon=True).start()
        return {"configured": True, "ok": ok, "problem": "" if ok else self.problem}

    # --- request bodies, kept separate so tests can check them against the official client ---

    @staticmethod
    def retain_payload(items: list[dict[str, str]]) -> dict[str, Any]:
        return {
            "async": True,
            "items": [
                {
                    "content": i["content"],
                    "context": f"invoice follow-up, {i['source']}",
                    "document_id": document_id(i["content"]),
                    "tags": [client_tag(i["client"]) if i["client"] else OWNER_TAG],
                    "timestamp": f"{i['happened_on']}T09:00:00Z",
                }
                for i in items
            ],
        }

    @staticmethod
    def recall_payload(query: str, tags: list[str]) -> dict[str, Any]:
        return {"query": query, "budget": "low", "max_tokens": 1200, "tags": tags, "tags_match": "any_strict"}

    @staticmethod
    def reflect_payload(query: str, context: str, tags: list[str] | None) -> dict[str, Any]:
        body: dict[str, Any] = {"query": query, "context": context, "budget": "low", "max_tokens": 500}
        if tags:
            body.update(tags=tags, tags_match="any_strict")
        return body

    # --- retain / recall / reflect ---

    def retain(self, content: str, source: str = "agent", client: str = "", happened_on: str = "") -> dict[str, Any]:
        """Store one behaviour or rule. Leave ``client`` empty for a rule that applies to everyone."""
        clean = scrub_facts(" ".join(content.split()))
        if not clean:
            return {"ok": False, "mode": "none", "content": ""}
        started = time.perf_counter()
        item = {"content": clean, "source": source, "client": client, "happened_on": happened_on or date.today().isoformat()}
        with self.ledger._connect() as conn:
            if not conn.execute(
                "SELECT 1 FROM local_memories WHERE bank_id = ? AND content = ?", (self.bank, clean)
            ).fetchone():
                conn.execute(
                    "INSERT INTO local_memories (bank_id, content, source, client, happened_on) VALUES (?, ?, ?, ?, ?)",
                    (self.bank, clean, source, client, item["happened_on"]),
                )
        self._ensure_bank()
        stored = self._call("POST", "/memories", self.retain_payload([item]))
        mode = CLOUD if stored is not None else self.mode
        ms = self._trace("retain", mode, "/memories", clean, f"Saved for {client or 'every client'}", started)
        return {"ok": True, "mode": mode, "content": clean, "latency_ms": ms}

    def recall(self, query: str, client: str = "", limit: int = 12) -> dict[str, Any]:
        """Memories about this client plus the owner's rules. Never another client's history."""
        started = time.perf_counter()
        tags = [OWNER_TAG] + ([client_tag(client)] if client else [])
        self._ensure_bank()
        payload = self._call("POST", "/memories/recall", self.recall_payload(query, tags))
        results = [
            {"text": r["text"], "type": r.get("type") or "memory", "client": client if OWNER_TAG not in (r.get("tags") or []) else ""}
            for r in (payload or {}).get("results", [])[:limit]
            if r.get("text")
        ]
        mode = CLOUD if payload is not None else self.mode
        # Hindsight extracts facts in the background, so add anything learned in the last few minutes.
        local = self._local_recall(query, client, limit, recent_only=bool(results))
        for row in local:
            words = _tokens(row["text"])
            if not any(len(words & _tokens(r["text"])) >= 0.6 * len(words) for r in results):
                results.append(row)
        ms = self._trace("recall", mode, "/memories/recall", query, f"{len(results)} memories, filter {' + '.join(tags)}", started)
        return {"mode": mode, "query": query, "results": results, "latency_ms": ms}

    def reflect(self, query: str, context: str = "", client: str = "", fallback: str = "") -> dict[str, Any]:
        """Ask Hindsight to reason over memory. ``fallback`` is the locally derived answer."""
        started = time.perf_counter()
        tags = [OWNER_TAG, client_tag(client)] if client else None
        payload = self._call("POST", "/reflect", self.reflect_payload(query, context, tags))
        text = ((payload or {}).get("text") or "").strip()
        mode = CLOUD if text else (LOCAL if payload is not None else self.mode)
        text = text or fallback or "Nothing learned yet, so the standard reminder steps apply."
        ms = self._trace("reflect", mode, "/reflect", query, text[:180], started)
        return {"mode": mode, "query": query, "text": text, "latency_ms": ms}

    def _local_recall(self, query: str, client: str, limit: int, recent_only: bool) -> list[dict[str, Any]]:
        sql, args = "SELECT id, content, source, client FROM local_memories WHERE bank_id = ? AND client IN ('', ?)", [self.bank, client]
        if recent_only:
            sql += " AND created_at > ? AND source != 'history'"
            args.append((datetime.now(timezone.utc) - timedelta(minutes=10)).strftime("%Y-%m-%d %H:%M:%S"))
        with self.ledger._connect() as conn:
            rows = conn.execute(sql, args).fetchall()
        wanted = _tokens(query)
        rows.sort(key=lambda r: (bool(r["client"]), len(wanted & _tokens(r["content"])), r["id"]), reverse=True)
        return [
            {"text": r["content"], "type": "experience" if r["client"] else "owner rule", "client": r["client"]}
            for r in rows[:limit]
        ]

    # --- mirror, traces, demo state ---

    def _trace(self, op: str, mode: str, path: str, sent: str, result: str, started: float) -> int:
        ms = int((time.perf_counter() - started) * 1000)
        with self.ledger._connect() as conn:
            conn.execute(
                "INSERT INTO memory_traces (op, mode, endpoint, query_or_content, result_summary, latency_ms) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (op, mode, f"POST /v1/default/banks/{self.bank}{path}" if mode == CLOUD else "answered on this computer", sent, result, ms),
            )
        return ms

    def load_history(self, items: list[dict[str, str]]) -> None:
        """Insert dated history in one go, then mirror it to the cloud in the background."""
        with self.ledger._connect() as conn:
            conn.executemany(
                "INSERT INTO local_memories (bank_id, content, source, client, happened_on) VALUES (?, ?, 'history', ?, ?)",
                [(self.bank, i["content"], i["client"], i["happened_on"]) for i in items],
            )
        if settings.hindsight_api_key:
            threading.Thread(target=contextvars.copy_context().run, args=(self.sync_to_cloud,), daemon=True).start()

    def sync_to_cloud(self) -> None:
        """Safe to repeat: each memory has a stable document_id, so Hindsight replaces it."""
        items = [{k: m[k] for k in ("content", "source", "client", "happened_on")} for m in reversed(self.list_memories())]
        self._ensure_bank()
        if items:
            self._call("POST", "/memories", self.retain_payload(items))

    def list_memories(self) -> list[dict[str, Any]]:
        with self.ledger._connect() as conn:
            rows = conn.execute(
                "SELECT id, content, source, client, happened_on FROM local_memories WHERE bank_id = ? ORDER BY id DESC",
                (self.bank,),
            ).fetchall()
        return [dict(r) for r in rows]

    def list_traces(self, limit: int = 30) -> list[dict[str, Any]]:
        with self.ledger._connect() as conn:
            rows = conn.execute("SELECT * FROM memory_traces ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]

    def start_fresh_bank(self, suffix: str) -> None:
        """Day 1 gets its own new bank, so 'no memory' is true in Hindsight Cloud as well."""
        self.ledger.set_meta("bank_suffix", suffix)
        with self.ledger._connect() as conn:
            conn.execute("DELETE FROM local_memories WHERE bank_id = ?", (self.bank,))
            conn.execute("DELETE FROM memory_traces")
