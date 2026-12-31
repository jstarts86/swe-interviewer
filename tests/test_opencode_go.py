"""Tests for the OpenCode Go subscription integration (offline, using a local mock HTTP server)."""

from __future__ import annotations

import http.client
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from swei import agents, server, store


class _MockGoServer:
    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.models: list[str] = ["kimi-k3", "glm-5.3"]
        self.reply_content: Any = "Ready."
        self.status_code: int = 200
        self.delay: float = 0.0
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a: Any) -> None:
                pass

            def _send(self, code: int, data: Any) -> None:
                body = json.dumps(data).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:
                outer.requests.append({"method": "GET", "path": self.path, "headers": {k.lower(): v for k, v in self.headers.items()}})
                if outer.status_code != 200:
                    self._send(outer.status_code, {"error": {"message": "denied"}})
                    return
                if self.path == "/v1/models":
                    self._send(200, {"object": "list", "data": [{"id": m} for m in outer.models]})
                    return
                self._send(404, {"error": {"message": "not found"}})

            def do_POST(self) -> None:
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n).decode("utf-8"))
                outer.requests.append({"method": "POST", "path": self.path, "headers": {k.lower(): v for k, v in self.headers.items()}, "body": body})
                if outer.delay:
                    time.sleep(outer.delay)
                if outer.status_code != 200:
                    self._send(outer.status_code, {"error": {"message": "bad key or quota"}})
                    return
                if not self.headers.get("x-opencode-session"):
                    self._send(403, {"error": {"message": "missing x-opencode-session"}})
                    return
                self._send(200, {"choices": [{"message": {"role": "assistant", "content": outer.reply_content}}]})

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/openai/v1"

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def mock_go(monkeypatch):
    agents.OpenCodeGo._model_cache.clear()
    srv = _MockGoServer()
    monkeypatch.setenv("OPENCODE_GO_BASE_URL", srv.base_url)
    yield srv
    srv.close()
    agents.OpenCodeGo._model_cache.clear()


def test_key_resolution_priority_and_auth_json(tmp_path, monkeypatch):
    assert not agents.OpenCodeGo().available()
    assert agents.OpenCodeGo.key_info() == ("", "")

    # 1. Local OpenCode auth.json fallback
    auth_file = tmp_path / "xdg" / "opencode" / "auth.json"
    auth_file.parent.mkdir(parents=True)
    auth_file.write_text(json.dumps({"opencode-go": {"key": "oc_local"}}), encoding="utf-8")
    assert agents.OpenCodeGo.key_info() == ("oc_local", "opencode")

    # 2. Saved swe-interviewer config overrides auth.json
    store.save_opencode_go_config({"api_key": "oc_saved", "model": "glm-5.3"})
    assert agents.OpenCodeGo.key_info() == ("oc_saved", "saved")
    assert agents.OpenCodeGo().configured_model() == "glm-5.3"

    # 3. OPENCODE_API_KEY overrides saved config
    monkeypatch.setenv("OPENCODE_API_KEY", "oc_env")
    assert agents.OpenCodeGo.key_info() == ("oc_env", "env")

    # 4. OPENCODE_GO_API_KEY overrides OPENCODE_API_KEY
    monkeypatch.setenv("OPENCODE_GO_API_KEY", "oc_go_env")
    assert agents.OpenCodeGo.key_info() == ("oc_go_env", "env")


def test_ask_auto_discovers_model_and_sends_session_header(mock_go, monkeypatch):
    monkeypatch.setenv("OPENCODE_API_KEY", "oc_secret_123")
    a = agents.OpenCodeGo()
    a.set_session("20261231-101010-abc123")
    reply = a.ask("Be brief.", "Hello")
    assert reply.text == "Ready."
    assert len(mock_go.requests) == 2
    assert mock_go.requests[0]["path"] == "/v1/models"
    post = mock_go.requests[1]
    assert post["path"] == "/openai/v1/chat/completions"
    assert post["headers"]["authorization"] == "Bearer oc_secret_123"
    assert post["headers"]["x-opencode-session"] == "ses_20261231-101010-abc123"
    assert post["body"]["model"] == "kimi-k3"
    assert post["body"]["messages"] == [
        {"role": "system", "content": "Be brief."},
        {"role": "user", "content": "Hello"},
    ]


def test_model_prefix_normalization_and_multipart_content(mock_go, monkeypatch):
    monkeypatch.setenv("OPENCODE_API_KEY", "oc_secret")
    mock_go.reply_content = [{"type": "text", "text": "Part 1 "}, {"type": "text", "text": "Part 2"}]
    a = agents.OpenCodeGo(model="opencode-go/glm-5.3")
    reply = a.ask("Sys", "Prompt")
    assert reply.text == "Part 1 Part 2"
    assert len(mock_go.requests) == 1  # did not need to fetch /v1/models
    assert mock_go.requests[0]["body"]["model"] == "glm-5.3"


def test_search_refused_and_errors_redact_key(mock_go, monkeypatch):
    monkeypatch.setenv("OPENCODE_API_KEY", "oc_super_secret")
    a = agents.OpenCodeGo(model="kimi-k3")
    with pytest.raises(agents.AgentError, match="web search"):
        a.ask("Sys", "Prompt", search=True)

    mock_go.status_code = 401
    with pytest.raises(agents.AgentError, match="HTTP 401") as exc:
        a.ask("Sys", "Prompt")
    assert "oc_super_secret" not in str(exc.value)


def test_cancel_aborts_slow_opencode_go_request(mock_go, monkeypatch):
    monkeypatch.setenv("OPENCODE_API_KEY", "oc_secret")
    mock_go.delay = 5.0
    a = agents.OpenCodeGo(model="kimi-k3")
    stop = threading.Event()
    threading.Timer(0.2, stop.set).start()
    t = time.monotonic()
    with pytest.raises(agents.AgentError, match="Cancelled"):
        a.ask("Sys", "Prompt", timeout=10, cancel=stop)
    assert time.monotonic() - t < 2.0


def test_server_endpoints_save_config_fetch_models_and_hide_key(mock_go):
    app = server.App(None)
    s = server.serve(app)
    port = s.server_address[1]

    def call(path: str, body: dict[str, Any] | None = None):
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
        head = {"Host": f"127.0.0.1:{port}", "Content-Type": "application/json", "X-Swei-Key": app.key}
        c.request("GET" if body is None else "POST", path, None if body is None else json.dumps(body), head)
        r = c.getresponse()
        data = json.loads(r.read())
        c.close()
        return r.status, data

    try:
        code, models = call("/api/opencode-go/models", {"api_key": "oc_test_key"})
        assert code == 200 and models == {"models": ["kimi-k3", "glm-5.3"]}

        code, home = call("/api/opencode-go", {"api_key": "oc_test_key", "model": "glm-5.3", "use": True})
        assert code == 200
        assert home["agent"]["key"] == "opencode-go"
        assert home["opencode_go"] == {"configured": True, "source": "saved", "model": "glm-5.3", "has_saved_key": True}
        assert "oc_test_key" not in json.dumps(home)

        code, home2 = call("/api/opencode-go", {"clear_key": True, "use": False})
        assert code == 200
        assert home2["opencode_go"]["configured"] is False
        assert home2["opencode_go"]["has_saved_key"] is False
    finally:
        s.shutdown()
        s.server_close()
