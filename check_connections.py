"""Tests the keys in .env against the real services. Run: python check_connections.py"""

import tempfile
import time
from pathlib import Path

from payflow.config import settings
from payflow.hindsight_memory import HindsightMemory
from payflow.ledger import InvoiceLedger
from payflow.llm_client import LLMClient
from payflow.providers import PROVIDERS


def main() -> None:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        result = HindsightMemory(InvoiceLedger(Path(folder) / "check.db")).check()
        state = "works" if result["ok"] else "FAILED, check the key and your credits" if result["configured"] else "no key set"
        print(f"{'Hindsight':<18} {state}")
        time.sleep(1)  # let the background thread finish with the temporary file
    if not settings.llm_order():
        print(f"{'AI model':<18} none set, the built-in writer is used")
    for pid in settings.llm_order():
        ok = LLMClient().check(pid)
        print(f"{PROVIDERS[pid].name:<18} {'works' if ok else 'FAILED, check the key and the model name'} ({settings.models[pid]['model']})")


if __name__ == "__main__":
    main()
