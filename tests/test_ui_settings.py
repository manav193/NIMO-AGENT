from __future__ import annotations

import json
import threading
from http.client import HTTPConnection
from http.server import HTTPServer
from pathlib import Path

import pytest

from security.consent import Purpose
from ui.app import MAX_BODY_BYTES, PREFERENCE_SPECS, SettingsStore, make_handler


def test_settings_store_defaults_all_disabled_and_denied() -> None:
    store = SettingsStore()
    snapshot = store.get_preferences()

    assert snapshot["updated_at"] is None
    assert snapshot["integrity_verified"] is True
    assert all(value is False for value in snapshot["preferences"].values())
    assert set(snapshot["preferences"].keys()) == {spec.key for spec in PREFERENCE_SPECS}

    for spec in PREFERENCE_SPECS:
        assert (
            store.consent_manager.allowed(f"ui:{spec.key}", spec.purpose, spec.category) is False
        )


def test_settings_store_update_syncs_consent_and_audit() -> None:
    store = SettingsStore()

    updated = store.update_preferences(
        {"personal_memory": True, "learning_contribution": True}
    )
    assert updated["preferences"]["personal_memory"] is True
    assert updated["preferences"]["learning_contribution"] is True
    assert updated["preferences"]["model_improvement"] is False
    assert updated["changes"] == {
        "personal_memory": {"from": False, "to": True},
        "learning_contribution": {"from": False, "to": True},
    }
    assert updated["updated_at"] is not None
    assert updated["integrity_verified"] is True

    assert (
        store.consent_manager.allowed(
            "ui:personal_memory", Purpose.PERSONAL_MEMORY, "personal_memory"
        )
        is True
    )
    assert (
        store.consent_manager.allowed(
            "ui:learning_contribution", Purpose.LEARNING_CONTRIBUTION, "task_history"
        )
        is True
    )
    assert (
        store.consent_manager.allowed(
            "ui:model_improvement", Purpose.MODEL_IMPROVEMENT, "model_training"
        )
        is False
    )
    assert len(store.audit.events) == 1
    assert store.audit.events[0]["action"] == "settings.preferences.updated"

    # No-op save should not append a redundant audit event.
    noop = store.update_preferences({"personal_memory": True})
    assert noop["changes"] == {}
    assert len(store.audit.events) == 1

    # Revoking a single permission updates ConsentManager and logs the change.
    revoked = store.update_preferences({"personal_memory": False})
    assert revoked["changes"] == {"personal_memory": {"from": True, "to": False}}
    assert (
        store.consent_manager.allowed(
            "ui:personal_memory", Purpose.PERSONAL_MEMORY, "personal_memory"
        )
        is False
    )
    assert len(store.audit.events) == 2
    assert store.audit.verify_integrity() is True


def test_settings_store_rejects_invalid_inputs() -> None:
    store = SettingsStore()

    with pytest.raises(ValueError, match="Unknown preference"):
        store.update_preferences({"nonexistent": True})

    with pytest.raises(TypeError, match="must be a boolean"):
        store.update_preferences({"personal_memory": "yes"})

    with pytest.raises(TypeError, match="must be a boolean"):
        store.update_preferences({"personal_memory": 1})


def test_settings_store_persists_state_and_audit_chain(tmp_path: Path) -> None:
    state_file = tmp_path / "settings.json"
    audit_file = tmp_path / "audit.jsonl"

    first = SettingsStore(state_path=state_file, audit_path=audit_file)
    first.update_preferences({"file_access": True, "model_improvement": True})
    assert state_file.exists()
    assert audit_file.exists()

    reloaded = SettingsStore(state_path=state_file, audit_path=audit_file)
    assert reloaded.get_preferences()["preferences"]["file_access"] is True
    assert reloaded.get_preferences()["preferences"]["model_improvement"] is True
    assert reloaded.get_preferences()["preferences"]["screen_access"] is False
    assert (
        reloaded.consent_manager.allowed("ui:file_access", Purpose.PERSONAL_MEMORY, "files")
        is True
    )
    assert len(reloaded.audit.events) == 1
    assert reloaded.audit.verify_integrity() is True

    revoked = reloaded.revoke_all()
    assert sorted(revoked["revoked"]) == ["file_access", "model_improvement"]
    assert all(v is False for v in reloaded.get_preferences()["preferences"].values())

    third = SettingsStore(state_path=state_file, audit_path=audit_file)
    assert all(v is False for v in third.get_preferences()["preferences"].values())
    assert len(third.audit.events) == 2
    assert third.audit.events[-1]["action"] == "settings.preferences.revoked_all"
    assert third.audit.verify_integrity() is True


def test_http_settings_api_and_review_flow(tmp_path: Path) -> None:
    store = SettingsStore(
        state_path=tmp_path / "prefs.json",
        audit_path=tmp_path / "audit.jsonl",
    )
    server = HTTPServer(("127.0.0.1", 0), make_handler(store))
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        conn = HTTPConnection("127.0.0.1", port, timeout=5)

        # Root HTML includes interactive preference controls and review panel.
        conn.request("GET", "/")
        resp = conn.getresponse()
        html = resp.read().decode("utf-8")
        assert resp.status == 200
        assert 'data-pref="personal_memory"' in html
        assert 'id="save-prefs"' in html
        assert 'id="review-data"' in html
        assert 'id="revoke-all"' in html

        # Initial GET /api/preferences returns all false with no-store cache header.
        conn.request("GET", "/api/preferences")
        resp = conn.getresponse()
        body = json.loads(resp.read().decode("utf-8"))
        assert resp.status == 200
        assert resp.getheader("Cache-Control") == "no-store"
        assert body["preferences"]["personal_memory"] is False
        assert body["integrity_verified"] is True

        # HEAD /api/preferences returns empty body.
        conn.request("HEAD", "/api/preferences")
        resp = conn.getresponse()
        assert resp.status == 200
        assert resp.read() == b""

        # POST /api/preferences updates wrapped preferences and logs audit event.
        payload = json.dumps(
            {"preferences": {"personal_memory": True, "conversation_history": True}}
        )
        conn.request(
            "POST",
            "/api/preferences",
            body=payload,
            headers={"Content-Type": "application/json"},
        )
        resp = conn.getresponse()
        updated = json.loads(resp.read().decode("utf-8"))
        assert resp.status == 200
        assert updated["preferences"]["personal_memory"] is True
        assert updated["preferences"]["conversation_history"] is True
        assert set(updated["changes"].keys()) == {"personal_memory", "conversation_history"}

        # GET /api/audit returns active consents, verified chain, and recent events.
        conn.request("GET", "/api/audit?limit=10&action_prefix=settings.")
        resp = conn.getresponse()
        review = json.loads(resp.read().decode("utf-8"))
        assert resp.status == 200
        assert review["integrity_verified"] is True
        assert review["audit_count"] == 1
        assert {item["key"] for item in review["active_consents"]} == {
            "personal_memory",
            "conversation_history",
        }
        assert review["events"][0]["action"] == "settings.preferences.updated"

        # Invalid limit returns 400.
        conn.request("GET", "/api/audit?limit=notanint")
        resp = conn.getresponse()
        err = json.loads(resp.read().decode("utf-8"))
        assert resp.status == 400
        assert "limit" in err["error"]

        # Unknown key returns 400.
        conn.request(
            "POST",
            "/api/preferences",
            body=json.dumps({"bad_key": True}),
            headers={"Content-Type": "application/json"},
        )
        resp = conn.getresponse()
        err = json.loads(resp.read().decode("utf-8"))
        assert resp.status == 400
        assert "Unknown preference" in err["error"]

        # Malformed JSON returns 400.
        conn.request(
            "POST",
            "/api/preferences",
            body="{not-json",
            headers={"Content-Type": "application/json"},
        )
        resp = conn.getresponse()
        resp.read()
        assert resp.status == 400

        # Oversized body returns 413.
        conn.request(
            "POST",
            "/api/preferences",
            body="x" * (MAX_BODY_BYTES + 1),
            headers={"Content-Type": "application/json"},
        )
        resp = conn.getresponse()
        resp.read()
        assert resp.status == 413

        # POST /api/preferences/revoke-all disables all active permissions.
        conn.request("POST", "/api/preferences/revoke-all")
        resp = conn.getresponse()
        revoked = json.loads(resp.read().decode("utf-8"))
        assert resp.status == 200
        assert set(revoked["revoked"]) == {"personal_memory", "conversation_history"}
        assert all(v is False for v in revoked["preferences"].values())

        # Unknown POST endpoint returns 404.
        conn.request("POST", "/api/unknown", body="{}")
        resp = conn.getresponse()
        resp.read()
        assert resp.status == 404

        conn.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
