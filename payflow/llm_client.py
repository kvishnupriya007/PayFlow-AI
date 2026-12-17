"""One chat client for every model in providers.py, with tool calling, backups and a usage count."""

from __future__ import annotations

import json
import logging
import re
from typing import Any, Callable

import httpx

from .config import settings
from .providers import PROVIDERS

log = logging.getLogger("payflow.llm")


class LLMUnavailable(RuntimeError):
    """No connected model returned a usable answer."""


def extract_json(raw: str) -> dict[str, Any] | None:
    raw = re.sub(r"<think>[\s\S]*?</think>", "", raw or "")  # some local models think out loud
    match = re.search(r"\{[\s\S]*\}", re.sub(r"```(?:json)?", "", raw))
    if not match:
        return None
    try:
        parsed = json.loads(match.group(0), strict=False)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


class LLMClient:
    def __init__(self, count: Callable[[str, int], None] = lambda *_: None) -> None:
        self._http = httpx.Client(timeout=httpx.Timeout(30.0, connect=4.0))
        self._count = count
        self.last_used = ""

    @property
    def available(self) -> bool:
        return bool(settings.llm_order())

    @staticmethod
    def _headers(pid: str, key: str) -> dict[str, str]:
        if pid == "azure":
            return {"api-key": key}
        headers = {"Authorization": f"Bearer {key or 'local'}"}
        if pid == "anthropic":
            headers.update({"x-api-key": key, "anthropic-version": "2023-06-01"})
        return headers

    def _ask(self, pid: str, messages: list[dict], tools: list[dict] | None) -> dict[str, Any] | None:
        one, p = settings.models[pid], PROVIDERS[pid]
        payload: dict[str, Any] = {"model": one["model"], "messages": messages}
        if p.sends_temperature:
            payload["temperature"] = 0.2
        if tools:
            payload.update(tools=tools, tool_choice="auto")
        # A model on the owner's own computer can take minutes to load the first time.
        timeout = httpx.Timeout(120.0, connect=4.0) if not p.needs_key else httpx.USE_CLIENT_DEFAULT
        for attempt in range(2):
            try:
                resp = self._http.post(f"{settings.model_url(pid)}/chat/completions", headers=self._headers(pid, one["key"]), json=payload, timeout=timeout)
                if resp.status_code == 200:
                    data = resp.json()
                    self._count(pid, int((data.get("usage") or {}).get("total_tokens") or 0))
                    self.last_used = f"{p.name}, {payload['model']}"
                    return data["choices"][0]["message"]
                log.warning("%s returned HTTP %s", pid, resp.status_code)
                if attempt:
                    return None
                if pid == "gemini" and resp.status_code == 404:
                    payload["model"] = "gemini-flash-latest"  # survives a retired model name
                elif not (resp.status_code == 400 and tools):  # 400: the model wrote a broken tool call
                    return None
            except (httpx.HTTPError, KeyError, IndexError, TypeError, ValueError) as exc:
                log.warning("%s call failed: %s", pid, type(exc).__name__)
                return None
        return None

    def chat(self, messages: list[dict], tools: list[dict] | None = None) -> dict[str, Any]:
        """Ask the first model. If it fails, ask the next one."""
        for pid in settings.llm_order():
            message = self._ask(pid, messages, tools)
            if message is not None:
                return message
        raise LLMUnavailable("No language model answered")

    def generate_json(self, system_prompt: str, user_prompt: str) -> dict[str, Any] | None:
        if not self.available:
            return None
        try:
            message = self.chat([{"role": "system", "content": system_prompt}, {"role": "user", "content": user_prompt}])
        except LLMUnavailable:
            return None
        return extract_json(message.get("content") or "")

    def check(self, pid: str) -> bool:
        """Make one tiny real call, so the UI reports a tested connection and not just a saved key."""
        return settings.model_ready(pid) and self._ask(pid, [{"role": "user", "content": "Reply with the word ready."}], None) is not None

    def list_models(self, pid: str, key: str = "", url: str = "") -> list[str]:
        """Ask the provider what it offers, so nobody has to type a model name or keep a list up to date."""
        saved = settings.models.get(pid, {})
        base = (url or settings.model_url(pid)).rstrip("/")
        try:
            resp = self._http.get(f"{base}/models", headers=self._headers(pid, key or saved.get("key", "")), timeout=12.0)
            resp.raise_for_status()
            rows = resp.json().get("data") or []
        except (httpx.HTTPError, ValueError, AttributeError) as exc:
            code = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else 0
            if code in (401, 403):
                raise ValueError("That key wasn't accepted. Copy it again and check for missing letters.") from exc
            if not PROVIDERS[pid].needs_key:
                raise ValueError(f"{PROVIDERS[pid].name} isn't answering at {base}. Start it, then try again.") from exc
            raise ValueError(f"{PROVIDERS[pid].name} didn't send its list. You can type the model name instead.") from exc
        names = [str(m.get("id", "")).removeprefix("models/") for m in rows if isinstance(m, dict)]
        skip = re.compile(r"embed|whisper|tts|image|audio|moderation|guard|rerank|veo|imagen|transcribe|realtime", re.I)
        return sorted({n for n in names if n and not skip.search(n)})[:400]
