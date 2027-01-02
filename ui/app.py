"""Minimal local consent UI and settings API. Intentionally product-like, not 'AI themed'."""
from __future__ import annotations

import json
import os
import threading
from dataclasses import dataclass
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from security.audit import AuditLogger
from security.consent import Consent, ConsentManager, Purpose

MAX_BODY_BYTES = 16 * 1024
MAX_AUDIT_LIMIT = 200
DEFAULT_AUDIT_LIMIT = 25


@dataclass(frozen=True)
class PreferenceSpec:
    key: str
    label: str
    description: str
    purpose: Purpose
    category: str


PREFERENCE_SPECS: tuple[PreferenceSpec, ...] = (
    PreferenceSpec(
        key="personal_memory",
        label="Personal memory",
        description="Store selected information in the encrypted local vault.",
        purpose=Purpose.PERSONAL_MEMORY,
        category="personal_memory",
    ),
    PreferenceSpec(
        key="conversation_history",
        label="Conversation history",
        description="Keep conversation history for this device.",
        purpose=Purpose.PERSONAL_MEMORY,
        category="conversation",
    ),
    PreferenceSpec(
        key="file_access",
        label="File access",
        description="Allow NIMO to inspect approved local folders.",
        purpose=Purpose.PERSONAL_MEMORY,
        category="files",
    ),
    PreferenceSpec(
        key="screen_access",
        label="Screen access",
        description="Allow screen context when you explicitly enable it.",
        purpose=Purpose.PERSONAL_MEMORY,
        category="screen",
    ),
    PreferenceSpec(
        key="learning_contribution",
        label="Learning contribution",
        description="Allow sanitized, minimized examples to enter the learning pipeline.",
        purpose=Purpose.LEARNING_CONTRIBUTION,
        category="task_history",
    ),
    PreferenceSpec(
        key="model_improvement",
        label="Model improvement",
        description="Separate permission from personal memory.",
        purpose=Purpose.MODEL_IMPROVEMENT,
        category="model_training",
    ),
)

PREFERENCE_BY_KEY: dict[str, PreferenceSpec] = {spec.key: spec for spec in PREFERENCE_SPECS}


class SettingsStore:
    """Thread-safe consent preference store backed by ConsentManager and AuditLogger."""

    def __init__(
        self,
        *,
        consent_manager: ConsentManager | None = None,
        audit_logger: AuditLogger | None = None,
        state_path: Path | str | None = None,
        audit_path: Path | str | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self.consent_manager = consent_manager or ConsentManager()
        self.state_path = Path(state_path) if state_path is not None else None
        if audit_logger is not None:
            self.audit = audit_logger
        elif audit_path is not None:
            audit_file = Path(audit_path)
            if audit_file.exists() and audit_file.stat().st_size > 0:
                self.audit = AuditLogger.load_jsonl(audit_file, sink_path=audit_file)
            else:
                self.audit = AuditLogger(sink_path=audit_file)
        else:
            self.audit = AuditLogger()

        self._preferences: dict[str, bool] = {spec.key: False for spec in PREFERENCE_SPECS}
        self._updated_at: str | None = None

        if self.state_path is not None and self.state_path.exists():
            self._load_state_file()
        self._sync_consents()

    def _consent_id(self, key: str) -> str:
        return f"ui:{key}"

    def _sync_consents(self) -> None:
        for spec in PREFERENCE_SPECS:
            granted = self._preferences[spec.key]
            cid = self._consent_id(spec.key)
            self.consent_manager.record(
                Consent(
                    consent_id=cid,
                    purpose=spec.purpose,
                    granted=granted,
                    data_categories=frozenset({spec.category}),
                )
            )

    def _load_state_file(self) -> None:
        assert self.state_path is not None
        raw = json.loads(self.state_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise TypeError("Settings state file must contain a JSON object.")
        prefs = raw.get("preferences", {})
        if not isinstance(prefs, dict):
            raise TypeError("Settings state 'preferences' must be a JSON object.")
        for key, value in prefs.items():
            if key in PREFERENCE_BY_KEY and isinstance(value, bool):
                self._preferences[key] = value
        updated_at = raw.get("updated_at")
        if isinstance(updated_at, str):
            self._updated_at = updated_at

    def _save_state_file(self) -> None:
        if self.state_path is None:
            return
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "preferences": dict(self._preferences),
            "updated_at": self._updated_at,
        }
        tmp_path = self.state_path.with_suffix(f"{self.state_path.suffix}.tmp")
        tmp_path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(tmp_path, self.state_path)

    def get_preferences(self) -> dict[str, Any]:
        with self._lock:
            return {
                "preferences": dict(self._preferences),
                "updated_at": self._updated_at,
                "integrity_verified": self.audit.verify_integrity(),
            }

    def update_preferences(self, updates: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(updates, dict):
            raise TypeError("Preferences payload must be a JSON object.")
        unknown = [key for key in updates if key not in PREFERENCE_BY_KEY]
        if unknown:
            raise ValueError(f"Unknown preference key(s): {', '.join(sorted(unknown))}")
        for key, value in updates.items():
            if not isinstance(value, bool):
                raise TypeError(f"Preference '{key}' must be a boolean.")

        with self._lock:
            changes: dict[str, dict[str, bool]] = {}
            for key, new_val in updates.items():
                old_val = self._preferences[key]
                if old_val != new_val:
                    self._preferences[key] = new_val
                    changes[key] = {"from": old_val, "to": new_val}
                    spec = PREFERENCE_BY_KEY[key]
                    cid = self._consent_id(key)
                    if new_val:
                        self.consent_manager.record(
                            Consent(
                                consent_id=cid,
                                purpose=spec.purpose,
                                granted=True,
                                data_categories=frozenset({spec.category}),
                            )
                        )
                    else:
                        self.consent_manager.revoke(cid)

            if changes:
                self._updated_at = datetime.now(UTC).isoformat()
                self._save_state_file()
                self.audit.record(
                    action="settings.preferences.updated",
                    actor="user",
                    resource="ui.settings",
                    details={
                        "changes": changes,
                        "enabled": sorted(k for k, v in self._preferences.items() if v),
                    },
                )

            return {
                "preferences": dict(self._preferences),
                "changes": changes,
                "updated_at": self._updated_at,
                "integrity_verified": self.audit.verify_integrity(),
            }

    def revoke_all(self) -> dict[str, Any]:
        with self._lock:
            revoked: list[str] = []
            for spec in PREFERENCE_SPECS:
                if self._preferences[spec.key]:
                    self._preferences[spec.key] = False
                    revoked.append(spec.key)
                self.consent_manager.revoke(self._consent_id(spec.key))

            if revoked:
                self._updated_at = datetime.now(UTC).isoformat()
                self._save_state_file()
                self.audit.record(
                    action="settings.preferences.revoked_all",
                    actor="user",
                    resource="ui.settings",
                    details={"revoked": revoked},
                )

            return {
                "preferences": dict(self._preferences),
                "revoked": revoked,
                "updated_at": self._updated_at,
                "integrity_verified": self.audit.verify_integrity(),
            }

    def review_data(
        self,
        *,
        limit: int = DEFAULT_AUDIT_LIMIT,
        action_prefix: str | None = None,
    ) -> dict[str, Any]:
        if limit < 0 or limit > MAX_AUDIT_LIMIT:
            raise ValueError(f"limit must be between 0 and {MAX_AUDIT_LIMIT}")
        with self._lock:
            active_consents = [
                {
                    "key": spec.key,
                    "label": spec.label,
                    "consent_id": self._consent_id(spec.key),
                    "purpose": spec.purpose.value,
                    "category": spec.category,
                }
                for spec in PREFERENCE_SPECS
                if self.consent_manager.allowed(
                    self._consent_id(spec.key), spec.purpose, spec.category
                )
            ]
            events = self.audit.query(action_prefix=action_prefix, limit=limit)
            return {
                "preferences": dict(self._preferences),
                "active_consents": active_consents,
                "updated_at": self._updated_at,
                "audit_count": len(self.audit.events),
                "integrity_verified": self.audit.verify_integrity(),
                "events": events,
            }


CSS = """body{margin:0;background:#f4f1ea;color:#252525;font-family:Inter,system-ui,sans-serif}
main{max-width:760px;margin:64px auto;padding:0 24px}.card{background:#fff;border:1px solid #ddd7cc;border-radius:14px;padding:28px;margin:16px 0}
h1{font-size:30px;font-weight:600;margin-bottom:8px}h2{font-size:18px;font-weight:600}p,li{line-height:1.6;color:#5d5a54}
.row{display:flex;justify-content:space-between;align-items:center;gap:18px;padding:14px 0;border-bottom:1px solid #eee8de}
.row label{cursor:pointer;flex:1}
.icon{width:18px;height:18px;display:inline-block;vertical-align:-4px;margin-right:8px;stroke:currentColor;fill:none;stroke-width:1.8;stroke-linecap:round;stroke-linejoin:round}.titleline{display:flex;align-items:center;gap:8px}.webnav{display:flex;gap:10px;flex-wrap:wrap;margin:14px 0}.webnav a{display:inline-flex;align-items:center;padding:8px 10px;border:1px solid #ddd7cc;border-radius:8px;color:#292722;text-decoration:none;background:#fff}
.actions{display:flex;gap:10px;flex-wrap:wrap;align-items:center;margin-top:16px}
button{border:1px solid #aaa398;background:#292722;color:#fff;border-radius:8px;padding:9px 14px;cursor:pointer;font-size:14px}
button.secondary{background:#fff;color:#292722}
button:disabled{opacity:.6;cursor:not-allowed}
.status{font-size:13px;color:#5d5a54;margin-top:12px;min-height:20px}
.review{margin-top:18px;padding-top:16px;border-top:1px solid #eee8de}
.review[hidden]{display:none}
.badge{display:inline-block;font-size:12px;padding:3px 8px;border-radius:6px;border:1px solid #ddd7cc;background:#f4f1ea;color:#292722;margin-left:8px}
.audit-list{list-style:none;padding:0;margin:10px 0 0;font-size:13px}
.audit-list li{padding:8px 0;border-bottom:1px solid #eee8de;color:#252525}
.audit-meta{font-size:12px;color:#777269;font-family:ui-monospace,SFMono-Regular,Menlo,monospace}
.muted{font-size:13px;color:#777269}input{accent-color:#292722}"""

_PREF_ROWS = "\n".join(
    f'<div class="row"><label for="pref-{spec.key}">{spec.label}<br>'
    f"<small>{spec.description}</small></label>"
    f'<input id="pref-{spec.key}" type="checkbox" data-pref="{spec.key}" '
    f'aria-label="{spec.label}"></div>'
    for spec in PREFERENCE_SPECS
)

_SCRIPT = """<script>
(function(){
  const checkboxes = () => Array.from(document.querySelectorAll('input[data-pref]'));
  const statusEl = document.getElementById('pref-status');
  const reviewEl = document.getElementById('review-panel');
  const reviewSummaryEl = document.getElementById('review-summary');
  const activeListEl = document.getElementById('active-consents');
  const auditListEl = document.getElementById('audit-events');
  const saveBtn = document.getElementById('save-prefs');
  const reviewBtn = document.getElementById('review-data');
  const revokeBtn = document.getElementById('revoke-all');

  function setStatus(text){ if(statusEl) statusEl.textContent = text; }

  function applyPrefs(prefs){
    for(const cb of checkboxes()){
      const key = cb.getAttribute('data-pref');
      if(key && Object.prototype.hasOwnProperty.call(prefs, key)){
        cb.checked = Boolean(prefs[key]);
      }
    }
  }

  async function loadPreferences(){
    try{
      const res = await fetch('/api/preferences');
      if(!res.ok) return;
      const data = await res.json();
      if(data && data.preferences) applyPrefs(data.preferences);
    }catch(_err){
      setStatus('Unable to load saved preferences.');
    }
  }

  async function savePreferences(){
    const payload = {};
    for(const cb of checkboxes()){
      payload[cb.getAttribute('data-pref')] = cb.checked;
    }
    saveBtn.disabled = true;
    try{
      const res = await fetch('/api/preferences', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({preferences: payload})
      });
      const data = await res.json();
      if(!res.ok){
        setStatus(data.error || 'Failed to save preferences.');
        return;
      }
      applyPrefs(data.preferences);
      const changed = Object.keys(data.changes || {}).length;
      setStatus(changed ? 'Preferences saved (' + changed + ' updated).' : 'No changes to save.');
      if(reviewEl && !reviewEl.hidden) await loadReview();
    }catch(_err){
      setStatus('Failed to save preferences.');
    }finally{
      saveBtn.disabled = false;
    }
  }

  async function revokeAll(){
    revokeBtn.disabled = true;
    try{
      const res = await fetch('/api/preferences/revoke-all', {method: 'POST'});
      const data = await res.json();
      if(!res.ok){
        setStatus(data.error || 'Failed to revoke permissions.');
        return;
      }
      applyPrefs(data.preferences);
      const count = (data.revoked || []).length;
      setStatus(count ? 'Revoked ' + count + ' permission(s).' : 'All permissions were already off.');
      if(reviewEl && !reviewEl.hidden) await loadReview();
    }catch(_err){
      setStatus('Failed to revoke permissions.');
    }finally{
      revokeBtn.disabled = false;
    }
  }

  function renderReview(data){
    reviewSummaryEl.textContent = '';
    const summaryText = document.createTextNode(
      'Active permissions: ' + data.active_consents.length +
      ' · Audit events: ' + data.audit_count
    );
    const badge = document.createElement('span');
    badge.className = 'badge';
    badge.textContent = data.integrity_verified ? 'Audit chain verified' : 'Integrity warning';
    reviewSummaryEl.appendChild(summaryText);
    reviewSummaryEl.appendChild(badge);

    activeListEl.textContent = '';
    if(!data.active_consents.length){
      const li = document.createElement('li');
      li.className = 'muted';
      li.textContent = 'No permissions currently enabled.';
      activeListEl.appendChild(li);
    }else{
      for(const item of data.active_consents){
        const li = document.createElement('li');
        li.textContent = item.label + ' (' + item.purpose + ':' + item.category + ')';
        activeListEl.appendChild(li);
      }
    }

    auditListEl.textContent = '';
    if(!data.events.length){
      const li = document.createElement('li');
      li.className = 'muted';
      li.textContent = 'No audit events recorded yet.';
      auditListEl.appendChild(li);
    }else{
      for(const ev of data.events.slice().reverse()){
        const li = document.createElement('li');
        const title = document.createElement('div');
        title.textContent = ev.action + ' · ' + ev.actor;
        const meta = document.createElement('div');
        meta.className = 'audit-meta';
        meta.textContent = ev.timestamp + ' · hash ' + String(ev.hash || '').slice(0, 12);
        li.appendChild(title);
        li.appendChild(meta);
        auditListEl.appendChild(li);
      }
    }
  }

  async function loadReview(){
    try{
      const res = await fetch('/api/audit?limit=25');
      if(!res.ok){
        setStatus('Unable to load stored data review.');
        return;
      }
      const data = await res.json();
      renderReview(data);
      reviewEl.hidden = false;
    }catch(_err){
      setStatus('Unable to load stored data review.');
    }
  }

  if(saveBtn) saveBtn.addEventListener('click', savePreferences);
  if(revokeBtn) revokeBtn.addEventListener('click', revokeAll);
  if(reviewBtn) reviewBtn.addEventListener('click', async function(){
    if(reviewEl && !reviewEl.hidden){
      reviewEl.hidden = true;
      return;
    }
    await loadReview();
  });
  document.addEventListener('DOMContentLoaded', loadPreferences);
})();
</script>"""

HTML = (
    f'<!doctype html><html><head><meta charset="utf-8">'
    f'<meta name="viewport" content="width=device-width">'
    f"<title>NIMO Settings</title><style>{CSS}</style></head>\n"
    f'<body><main><div class="muted">NIMO / SETTINGS</div>'
    f'<div class="titleline"><svg class="icon" viewBox="0 0 24 24" aria-hidden="true">'
    f'<path d="M12 3 4 6v5c0 5 3.5 8.5 8 10 4.5-1.5 8-5 8-10V6l-8-3Z"/></svg>'
    f"<h1>Privacy & data</h1></div>"
    f'<nav class="webnav" aria-label="NIMO areas">'
    f'<a href="#permissions">Permissions</a><a href="#storage">Storage</a>'
    f'<a href="#web">Web</a></nav>\n'
    f"<p>Choose exactly what NIMO may remember or use. "
    f"These settings are explicit and separate.</p>\n"
    f'<div class="card" id="permissions"><h2 class="titleline">'
    f'<svg class="icon" viewBox="0 0 24 24"><path d="M6 4h12v16H6z"/>'
    f'<path d="M9 8h6M9 12h6M9 16h4"/></svg>Permissions</h2>\n'
    f"{_PREF_ROWS}</div>\n"
    f'<div class="card" id="storage"><h2 class="titleline">'
    f'<svg class="icon" viewBox="0 0 24 24"><path d="M4 7h16v13H4z"/>'
    f'<path d="M7 7V4h10v3"/></svg>Storage</h2>'
    f"<p>Personal memory is encrypted locally. Encryption keys are kept outside "
    f"the repository. Raw personal conversations and secrets are not written into "
    f"NIMO-KNOWLEDGE.</p>"
    f'<div class="actions">'
    f'<button id="save-prefs" type="button">Save preferences</button>'
    f'<button id="review-data" type="button" class="secondary">Review stored data</button>'
    f'<button id="revoke-all" type="button" class="secondary">Revoke all</button>'
    f"</div>"
    f'<div id="pref-status" class="status" role="status" aria-live="polite"></div>'
    f'<div id="review-panel" class="review" hidden>'
    f'<div id="review-summary" class="muted"></div>'
    f"<h3>Active consents</h3>"
    f'<ul id="active-consents" class="audit-list"></ul>'
    f"<h3>Recent audit trail</h3>"
    f'<ul id="audit-events" class="audit-list"></ul>'
    f"</div></div>\n"
    f'<div class="card" id="web"><h2 class="titleline">'
    f'<svg class="icon" viewBox="0 0 24 24"><circle cx="12" cy="12" r="9"/>'
    f'<path d="M3 12h18M12 3c3 3 3 15 0 18"/></svg>Web controls</h2>'
    f"<p>Browser automation remains disabled until explicitly enabled and uses "
    f"host and download policy boundaries.</p></div>"
    f'<div class="muted">Nothing is enabled by this page until the user explicitly '
    f"chooses it.</div></main>{_SCRIPT}</body></html>"
)

HEALTH_BODY = json.dumps({"status": "ok", "service": "nimo-agent"}).encode("utf-8")
DEFAULT_STORE = SettingsStore()


class Handler(BaseHTTPRequestHandler):
    store: SettingsStore = DEFAULT_STORE

    def _write_response(
        self,
        status: int,
        content_type: str,
        body: bytes,
        *,
        include_body: bool = True,
        no_store: bool = False,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        if no_store:
            self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if include_body:
            self.wfile.write(body)

    def _write_json(
        self,
        status: int,
        payload: dict[str, Any],
        *,
        include_body: bool = True,
    ) -> None:
        body = json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
        self._write_response(
            status,
            "application/json; charset=utf-8",
            body,
            include_body=include_body,
            no_store=True,
        )

    def _read_json_body(self) -> tuple[dict[str, Any] | None, tuple[int, str] | None]:
        raw_length = self.headers.get("Content-Length")
        if raw_length is None:
            return {}, None
        try:
            length = int(raw_length)
        except ValueError:
            return None, (400, "Invalid Content-Length header.")
        if length < 0:
            return None, (400, "Content-Length must be non-negative.")
        if length > MAX_BODY_BYTES:
            return None, (413, f"Request body exceeds {MAX_BODY_BYTES} bytes.")
        if length == 0:
            return {}, None
        raw = self.rfile.read(length)
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return None, (400, "Request body must be valid UTF-8 JSON.")
        if not isinstance(parsed, dict):
            return None, (400, "Request body must be a JSON object.")
        return parsed, None

    def _dispatch_get(self, *, include_body: bool) -> None:
        parsed = urlsplit(self.path)
        route = parsed.path
        if route == "/":
            self._write_response(
                200,
                "text/html; charset=utf-8",
                HTML.encode("utf-8"),
                include_body=include_body,
            )
            return
        if route == "/health":
            self._write_response(
                200,
                "application/json; charset=utf-8",
                HEALTH_BODY,
                include_body=include_body,
            )
            return
        if route == "/api/preferences":
            self._write_json(200, self.store.get_preferences(), include_body=include_body)
            return
        if route == "/api/audit":
            params = parse_qs(parsed.query)
            limit = DEFAULT_AUDIT_LIMIT
            if params.get("limit"):
                try:
                    limit = int(params["limit"][0])
                except ValueError:
                    self._write_json(
                        400,
                        {"error": "Query parameter 'limit' must be an integer."},
                        include_body=include_body,
                    )
                    return
            action_prefix = params["action_prefix"][0] if params.get("action_prefix") else None
            try:
                payload = self.store.review_data(limit=limit, action_prefix=action_prefix)
            except ValueError as exc:
                self._write_json(400, {"error": str(exc)}, include_body=include_body)
                return
            self._write_json(200, payload, include_body=include_body)
            return
        self.send_error(404)

    def do_GET(self) -> None:
        self._dispatch_get(include_body=True)

    def do_HEAD(self) -> None:
        self._dispatch_get(include_body=False)

    def do_POST(self) -> None:
        route = urlsplit(self.path).path
        if route == "/api/preferences":
            body, err = self._read_json_body()
            if err is not None:
                self._write_json(err[0], {"error": err[1]})
                return
            assert body is not None
            updates = body.get("preferences", body)
            try:
                result = self.store.update_preferences(updates)
            except (ValueError, TypeError) as exc:
                self._write_json(400, {"error": str(exc)})
                return
            self._write_json(200, result)
            return
        if route == "/api/preferences/revoke-all":
            _, err = self._read_json_body()
            if err is not None:
                self._write_json(err[0], {"error": err[1]})
                return
            self._write_json(200, self.store.revoke_all())
            return
        self.send_error(404)

    def log_message(self, *args: Any) -> None:
        pass


def make_handler(store: SettingsStore) -> type[Handler]:
    """Create a Handler subclass bound to a dedicated SettingsStore instance."""

    class BoundHandler(Handler):
        pass

    BoundHandler.store = store
    return BoundHandler


def serve(
    host: str = "127.0.0.1",
    port: int = 8765,
    *,
    state_path: Path | str | None = None,
    audit_path: Path | str | None = None,
) -> None:
    if state_path is not None or audit_path is not None:
        store = SettingsStore(state_path=state_path, audit_path=audit_path)
        handler_cls: type[Handler] = make_handler(store)
    else:
        handler_cls = Handler
    HTTPServer((host, port), handler_cls).serve_forever()
