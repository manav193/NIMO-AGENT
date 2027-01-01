from __future__ import annotations

import importlib
import json
import threading
import tomllib
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_pyproject_declares_valid_vercel_python_entrypoint() -> None:
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    entrypoint = pyproject["tool"]["vercel"]["entrypoint"]
    assert entrypoint == "ui.app:Handler"

    module_name, attr_name = entrypoint.split(":", 1)
    module = importlib.import_module(module_name)
    target = getattr(module, attr_name)
    assert issubclass(target, BaseHTTPRequestHandler)


def test_vercel_json_excludes_non_runtime_directories() -> None:
    config = json.loads((REPO_ROOT / "vercel.json").read_text(encoding="utf-8"))
    exclude_files = config["functions"]["ui/app.py"]["excludeFiles"]
    assert "tests/**" in exclude_files


def test_ui_handler_serves_root_query_health_head_and_404() -> None:
    module = importlib.import_module("ui.app")
    server = HTTPServer(("127.0.0.1", 0), module.Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        conn = HTTPConnection("127.0.0.1", port, timeout=5)

        conn.request("GET", "/")
        resp = conn.getresponse()
        body = resp.read().decode("utf-8")
        assert resp.status == 200
        assert "text/html" in resp.getheader("Content-Type", "")
        assert "NIMO Settings" in body

        conn.request("GET", "/?utm_source=vercel")
        resp = conn.getresponse()
        body = resp.read().decode("utf-8")
        assert resp.status == 200
        assert "NIMO Settings" in body

        conn.request("GET", "/health")
        resp = conn.getresponse()
        payload = json.loads(resp.read().decode("utf-8"))
        assert resp.status == 200
        assert "application/json" in resp.getheader("Content-Type", "")
        assert payload == {"status": "ok", "service": "nimo-agent"}

        conn.request("HEAD", "/health")
        resp = conn.getresponse()
        head_body = resp.read()
        assert resp.status == 200
        assert head_body == b""

        conn.request("GET", "/missing")
        resp = conn.getresponse()
        resp.read()
        assert resp.status == 404
        conn.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
