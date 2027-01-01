from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from security.secrets import redact

GENESIS_HASH = "0" * 64
_HASHED_FIELDS = ("timestamp", "action", "actor", "resource", "details", "prev_hash")


def _safe(value: Any) -> Any:
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, dict):
        return {str(k): _safe(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_safe(v) for v in value]
    if isinstance(value, tuple):
        return [_safe(v) for v in value]
    return value


def _compute_event_hash(event: dict[str, Any]) -> str:
    payload = {key: event.get(key) for key in _HASHED_FIELDS}
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _parse_utc(value: str | datetime) -> datetime:
    dt = datetime.fromisoformat(value) if isinstance(value, str) else value
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


@dataclass
class AuditLogger:
    events: list[dict[str, Any]] = field(default_factory=list)
    sink_path: Path | str | None = None

    def __post_init__(self) -> None:
        if isinstance(self.sink_path, str):
            self.sink_path = Path(self.sink_path)

    def record(
        self,
        action: str,
        actor: str,
        resource: str,
        details: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        prev_hash = self.events[-1].get("hash", GENESIS_HASH) if self.events else GENESIS_HASH
        event: dict[str, Any] = {
            "timestamp": datetime.now(UTC).isoformat(),
            "action": redact(action),
            "actor": redact(actor),
            "resource": redact(resource),
            "details": _safe(details or {}),
            "prev_hash": prev_hash,
        }
        event["hash"] = _compute_event_hash(event)
        self.events.append(event)
        if self.sink_path is not None:
            path = Path(self.sink_path)
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(event, sort_keys=True, default=str) + "\n")
        return event

    def verify_integrity(self) -> bool:
        expected_prev = GENESIS_HASH
        for event in self.events:
            if not isinstance(event, dict):
                return False
            if event.get("prev_hash") != expected_prev:
                return False
            digest = event.get("hash")
            if not isinstance(digest, str) or digest != _compute_event_hash(event):
                return False
            expected_prev = digest
        return True

    def query(
        self,
        *,
        action: str | None = None,
        action_prefix: str | None = None,
        actor: str | None = None,
        resource: str | None = None,
        since: str | datetime | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        if limit is not None and limit < 0:
            raise ValueError("limit must be non-negative")
        since_dt = _parse_utc(since) if since is not None else None
        matched: list[dict[str, Any]] = []
        for event in self.events:
            if action is not None and event.get("action") != action:
                continue
            if action_prefix is not None and not str(event.get("action", "")).startswith(
                action_prefix
            ):
                continue
            if actor is not None and event.get("actor") != actor:
                continue
            if resource is not None and event.get("resource") != resource:
                continue
            if since_dt is not None:
                ts = event.get("timestamp")
                if not isinstance(ts, str) or _parse_utc(ts) < since_dt:
                    continue
            matched.append(event)
        if limit is None:
            return matched
        if limit == 0:
            return []
        return matched[-limit:]

    def export_jsonl(self, path: str | Path) -> int:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("w", encoding="utf-8") as handle:
            for event in self.events:
                handle.write(json.dumps(event, sort_keys=True, default=str) + "\n")
        return len(self.events)

    @classmethod
    def load_jsonl(
        cls,
        path: str | Path,
        *,
        verify: bool = True,
        sink_path: str | Path | None = None,
    ) -> AuditLogger:
        source = Path(path)
        events: list[dict[str, Any]] = []
        with source.open("r", encoding="utf-8") as handle:
            for line in handle:
                stripped = line.strip()
                if not stripped:
                    continue
                item = json.loads(stripped)
                if not isinstance(item, dict):
                    raise TypeError("Each JSONL audit record must be a JSON object.")
                events.append(item)
        logger = cls(
            events=events,
            sink_path=Path(sink_path) if sink_path is not None else None,
        )
        if verify and not logger.verify_integrity():
            raise ValueError("Audit log integrity verification failed.")
        return logger
