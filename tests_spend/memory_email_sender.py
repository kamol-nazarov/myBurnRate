"""In-memory email sink the cloud tests use in place of a real sender."""
from __future__ import annotations

import threading

from spend_app.cloud.email_sender import OutboundEmail


class MemoryEmailSender:
    """Thread-safe in-memory email sink for deterministic tests and local dev."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.sent: list[OutboundEmail] = []

    def send(self, message: OutboundEmail) -> None:
        with self._lock:
            self.sent.append(message)

    def clear(self) -> None:
        with self._lock:
            self.sent.clear()

    def last(self, *, to: str | None = None, tag: str | None = None) -> OutboundEmail | None:
        with self._lock:
            for item in reversed(self.sent):
                if to is not None and item.to.lower() != to.lower():
                    continue
                if tag is not None and item.tag != tag:
                    continue
                return item
        return None
