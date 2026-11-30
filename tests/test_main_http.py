"""serve --http must run fastmcp statelessly (MCP 2026-07-28, no Mcp-Session-Id)."""

from __future__ import annotations

import json

import pytest
from conftest import make_config
from fastmcp import settings
from starlette.testclient import TestClient

from mcp_signal import main as main_mod


class _FakeServer:
    def __init__(self) -> None:
        self.run_kwargs: dict | None = None
        self.auth = None

    def custom_route(self, *_args, **_kwargs):
        return lambda fn: fn

    def run(self, **kwargs) -> None:
        self.run_kwargs = kwargs


@pytest.mark.parametrize("args", [[], ["serve"]])
def test_stdio_ignores_fastmcp_transport_default(monkeypatch, args) -> None:
    fake = _FakeServer()
    monkeypatch.setattr(main_mod, "build_server", lambda: fake)
    monkeypatch.setattr(settings, "transport", "http")
    monkeypatch.delenv("MCP_LISTEN_ADDR", raising=False)

    assert main_mod.main(args) == 0
    assert fake.run_kwargs == {"transport": "stdio"}


def test_http_serve_is_stateless(monkeypatch) -> None:
    fake = _FakeServer()
    monkeypatch.setattr(main_mod, "build_server", lambda: fake)
    monkeypatch.delenv("MCP_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("MCP_LISTEN_ADDR", raising=False)
    assert main_mod.main(["serve", "--http"]) == 0
    assert fake.run_kwargs == {
        "transport": "http",
        "host": "127.0.0.1",
        "port": 8765,
        "path": "/mcp",
        "stateless_http": True,
        "host_origin_protection": True,
    }


def test_non_loopback_without_token_fails_before_startup(monkeypatch, capsys) -> None:
    monkeypatch.setenv("MCP_AUTH_TOKEN", "  ")
    monkeypatch.setenv("MCP_LISTEN_ADDR", "0.0.0.0:8765")
    monkeypatch.setattr(main_mod, "build_server", lambda: pytest.fail("started server"))

    with pytest.raises(SystemExit) as error:
        main_mod.main(["serve"])

    assert error.value.code == 2
    assert "set MCP_AUTH_TOKEN" in capsys.readouterr().err


@pytest.mark.parametrize("remote", [False, True])
def test_http_mcp_and_health(monkeypatch, remote, tmp_path) -> None:
    server = main_mod.build_server(make_config(source_dir=tmp_path))
    monkeypatch.setattr(main_mod, "build_server", lambda: server)
    monkeypatch.delenv("MCP_LISTEN_ADDR", raising=False)
    monkeypatch.delenv("MCP_AUTH_TOKEN", raising=False)
    origin = "http://127.0.0.1:8765"
    if remote:
        origin = "https://signal.example.test"
        monkeypatch.setenv("MCP_AUTH_TOKEN", "fixture-token")
        monkeypatch.setenv("MCP_LISTEN_ADDR", "0.0.0.0:8765")
        monkeypatch.setattr(settings, "http_allowed_hosts", ["signal.example.test"])

    def run(**kwargs):
        app = server.http_app(
            path=kwargs["path"],
            stateless_http=kwargs["stateless_http"],
            host_origin_protection=kwargs["host_origin_protection"],
        )
        headers = {"accept": "application/json, text/event-stream"}
        request = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "test", "version": "0"},
            },
        }
        with TestClient(app, base_url=origin) as client:
            assert client.get("/health").text == "ok"
            unknown_host = client.get("/health", headers={"host": "unapproved.example.test"})
            assert unknown_host.status_code == 421
            if remote:
                assert client.post("/mcp", headers=headers, json=request).status_code == 401
                headers["authorization"] = "Bearer wrong-token"
                assert client.post("/mcp", headers=headers, json=request).status_code == 401
                headers["authorization"] = "Bearer fixture-token"
            foreign_origin = {**headers, "origin": "https://unapproved.example.test"}
            assert client.post("/mcp", headers=foreign_origin, json=request).status_code == 403

            response = client.post("/mcp", headers=headers, json=request)
            assert response.status_code == 200
            assert "mcp-session-id" not in response.headers
            assert client.get("/mcp", headers=headers).status_code == 405

            version = "2026-07-28"
            meta = {
                "io.modelcontextprotocol/protocolVersion": version,
                "io.modelcontextprotocol/clientCapabilities": {},
            }
            modern = {**headers, "mcp-protocol-version": version}
            for method, tool in (("server/discover", None), ("tools/call", "get_status")):
                request_headers = {**modern, "mcp-method": method}
                params = {"_meta": meta}
                if tool:
                    request_headers["mcp-name"] = tool
                    params["name"] = tool
                response = client.post(
                    "/mcp",
                    headers=request_headers,
                    json={"jsonrpc": "2.0", "id": 2, "method": method, "params": params},
                )
                assert response.status_code == 200
                assert "mcp-session-id" not in response.headers
                if response.headers["content-type"].startswith("text/event-stream"):
                    event = next(line for line in response.text.splitlines()
                                 if line.startswith("data: "))
                    payload = json.loads(event.removeprefix("data: "))
                else:
                    payload = response.json()
                assert "result" in payload
                if tool:
                    assert payload["result"]["structuredContent"]["source_dir_exists"] is True


    monkeypatch.setattr(server, "run", run)
    assert main_mod.main(["serve", "--http"]) == 0
