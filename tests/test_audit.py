from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from security.audit import GENESIS_HASH, AuditLogger


def test_hash_chain_and_integrity_verification() -> None:
    audit = AuditLogger()
    assert audit.verify_integrity() is True

    first = audit.record("agent.input", "user", "session", {"session_id": "s1"})
    second = audit.record("tool.execute", "agent", "filesystem.read", {"success": True})

    assert first["prev_hash"] == GENESIS_HASH
    assert second["prev_hash"] == first["hash"]
    assert len(first["hash"]) == 64
    assert audit.verify_integrity() is True


def test_verify_integrity_detects_tampering_and_deletion() -> None:
    audit = AuditLogger()
    audit.record("agent.input", "user", "session", {"session_id": "s1"})
    audit.record("tool.permission", "agent", "git.status", {"allowed": True})
    audit.record("tool.execute", "agent", "git.status", {"success": True})

    # Mutating a recorded detail breaks the chain.
    audit.events[1]["details"]["allowed"] = False
    assert audit.verify_integrity() is False

    # Restoring makes it valid again.
    audit.events[1]["details"]["allowed"] = True
    assert audit.verify_integrity() is True

    # Deleting an event from the middle breaks prev_hash linkage.
    del audit.events[1]
    assert audit.verify_integrity() is False


def test_redaction_runs_before_hashing_and_persistence(tmp_path: Path) -> None:
    log_file = tmp_path / "audit.jsonl"
    audit = AuditLogger(sink_path=log_file)
    event = audit.record(
        "tool.execute",
        "agent",
        "http.fetch",
        {"header": "token=sk-supersecretvalue1234"},
    )

    assert "sk-supersecretvalue1234" not in event["details"]["header"]
    raw_disk = log_file.read_text(encoding="utf-8")
    assert "sk-supersecretvalue1234" not in raw_disk
    assert AuditLogger.load_jsonl(log_file).verify_integrity() is True


def test_query_filters_and_limit() -> None:
    audit = AuditLogger()
    t0 = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
    audit.record("agent.input", "user", "session")
    audit.record("tool.permission", "agent", "fs.read", {"allowed": True})
    audit.record("tool.execute", "agent", "fs.read", {"success": True})
    audit.record("security.block", "agent", "terminal.run", {"findings": ["rm_rf"]})

    # Stamp deterministic timestamps and re-record cleanly for since-filter testing.
    timed = AuditLogger()
    for offset, (action, actor, resource) in enumerate(
        [
            ("agent.input", "user", "session"),
            ("tool.permission", "agent", "fs.read"),
            ("tool.execute", "agent", "fs.read"),
            ("security.block", "agent", "terminal.run"),
        ]
    ):
        ev = timed.record(action, actor, resource)
        ev["timestamp"] = (t0 + timedelta(minutes=offset)).isoformat()

    assert [e["action"] for e in audit.query(action_prefix="tool.")] == [
        "tool.permission",
        "tool.execute",
    ]
    assert [e["action"] for e in audit.query(actor="user")] == ["agent.input"]
    assert [e["action"] for e in audit.query(resource="fs.read")] == [
        "tool.permission",
        "tool.execute",
    ]
    assert [e["action"] for e in audit.query(action="security.block")] == ["security.block"]
    assert [e["action"] for e in audit.query(limit=2)] == ["tool.execute", "security.block"]
    assert audit.query(limit=0) == []

    since_results = timed.query(since=t0 + timedelta(minutes=2))
    assert [e["action"] for e in since_results] == ["tool.execute", "security.block"]

    since_iso = timed.query(since=(t0 + timedelta(minutes=3)).isoformat())
    assert [e["action"] for e in since_iso] == ["security.block"]

    with pytest.raises(ValueError, match="non-negative"):
        audit.query(limit=-1)


def test_export_and_load_jsonl_round_trip_and_tamper_rejection(tmp_path: Path) -> None:
    audit = AuditLogger()
    audit.record("agent.input", "user", "session", {"n": 1})
    audit.record("agent.plan", "agent", "session", {"steps": 2})

    export_path = tmp_path / "nested" / "trail.jsonl"
    count = audit.export_jsonl(export_path)
    assert count == 2

    reloaded = AuditLogger.load_jsonl(export_path)
    assert len(reloaded.events) == 2
    assert reloaded.verify_integrity() is True

    # Tamper with the second line on disk.
    lines = export_path.read_text(encoding="utf-8").splitlines()
    tampered = json.loads(lines[1])
    tampered["details"]["steps"] = 99
    lines[1] = json.dumps(tampered)
    export_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    with pytest.raises(ValueError, match="integrity verification failed"):
        AuditLogger.load_jsonl(export_path)

    unverified = AuditLogger.load_jsonl(export_path, verify=False)
    assert unverified.verify_integrity() is False


def test_sink_path_appends_and_resumes_chain(tmp_path: Path) -> None:
    sink = tmp_path / "events.jsonl"
    writer = AuditLogger(sink_path=sink)
    writer.record("agent.input", "user", "session")
    writer.record("tool.execute", "agent", "fs.read")

    resumed = AuditLogger.load_jsonl(sink, sink_path=sink)
    resumed.record("agent.verify", "agent", "fs.read", {"success": True})

    final = AuditLogger.load_jsonl(sink)
    assert [e["action"] for e in final.events] == [
        "agent.input",
        "tool.execute",
        "agent.verify",
    ]
    assert final.verify_integrity() is True
