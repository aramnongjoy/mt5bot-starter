# mt5bot/bridge.py
"""Passing messages to and from the EA through the MT5 common folder."""
from __future__ import annotations

import json
import logging
import os
import time
import uuid
from dataclasses import dataclass, asdict, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

PROTOCOL_VERSION = 1


def utc_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


@dataclass
class Envelope:
    """The wrapper every message travels in."""

    type: str
    payload: dict[str, Any] = field(default_factory=dict)
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    ts: str = field(default_factory=utc_stamp)
    version: int = PROTOCOL_VERSION

    def to_json(self) -> str:
        return json.dumps(asdict(self), separators=(",", ":"),
                          ensure_ascii=False)

    @classmethod
    def from_json(cls, raw: str) -> "Envelope":
        data = json.loads(raw)
        if data.get("version", 0) > PROTOCOL_VERSION:
            raise ValueError(
                f"message uses protocol {data['version']}, "
                f"this build understands {PROTOCOL_VERSION}"
            )
        return cls(
            type=data["type"],
            payload=data.get("payload", {}),
            id=data.get("id", ""),
            ts=data.get("ts", ""),
            version=data.get("version", PROTOCOL_VERSION),
        )

    def age_seconds(self) -> float:
        try:
            created = datetime.strptime(self.ts, "%Y-%m-%dT%H:%M:%S.%fZ")
        except ValueError:
            return float("inf")
        created = created.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - created).total_seconds()


class FileBridge:
    """Two folders of JSON files: one each way, written atomically."""

    def __init__(self, common_files: Path, namespace: str = "mt5bot"):
        self.root = common_files / namespace
        self.outbox = self.root / "to_ea"
        self.inbox = self.root / "to_py"
        self.archive = self.root / "archive"
        self._last_ts = ""
        self.recent: dict[str, Envelope] = {}    # id -> envelope, newest last
        for folder in (self.outbox, self.inbox, self.archive):
            folder.mkdir(parents=True, exist_ok=True)
        log.info("bridge folder: %s", self.root)

    def send(self, envelope: Envelope) -> Path:
        """Write to a temporary name first so no partial file is ever read.

        The EA handles files in name order and names start with the
        timestamp, so each message gets a strictly later stamp than the
        previous one (close_all must always be handled before a signal).
        """
        while envelope.ts <= self._last_ts:
            time.sleep(0.001)
            envelope.ts = utc_stamp()
        self._last_ts = envelope.ts

        safe_stamp = envelope.ts.replace(":", "").replace(".", "")
        final = self.outbox / f"{safe_stamp}_{envelope.id[:8]}.json"
        temporary = final.with_suffix(".tmp")

        temporary.write_text(envelope.to_json(), encoding="utf-8")
        os.replace(temporary, final)

        # Remember recent messages so replies can be matched to them
        self.recent[envelope.id] = envelope
        while len(self.recent) > 200:
            self.recent.pop(next(iter(self.recent)))

        log.debug("sent %s as %s", envelope.type, final.name)
        return final

    def receive(self, limit: int = 50) -> list[dict]:
        """Read and consume whatever the EA has written back."""
        messages: list[dict] = []

        for path in sorted(self.inbox.glob("*.json"))[:limit]:
            try:
                messages.append(json.loads(path.read_text(encoding="utf-8")))
            except (OSError, json.JSONDecodeError) as exc:
                log.warning("skipping unreadable %s: %s", path.name, exc)
                continue

            try:
                path.replace(self.archive / path.name)
            except OSError:
                path.unlink(missing_ok=True)

        return messages

    def clear_outbox(self) -> int:
        """Drop commands the EA never collected, usually after a restart."""
        removed = 0
        for path in self.outbox.glob("*.json"):
            path.unlink(missing_ok=True)
            removed += 1
        if removed:
            log.info("cleared %d stale commands from the outbox", removed)
        return removed
