"""Host validation for proxied MCP HTTP requests."""

from mcp.server.fastmcp import FastMCP
from starlette.testclient import TestClient

from gnosis_mcp.server import _transport_security


def test_streamable_http_allows_only_configured_and_loopback_hosts(monkeypatch):
    monkeypatch.setenv("GNOSIS_MCP_ALLOWED_HOSTS", " docs.example.com, ,docs.example.com:8443 ")
    server = FastMCP(
        "host-test", host="0.0.0.0", json_response=True, transport_security=_transport_security()
    )
    with TestClient(server.streamable_http_app()) as client:
        for host, expected in (
            ("docs.example.com", 200),
            ("docs.example.com:8443", 200),
            ("127.0.0.1:8000", 200),
            ("unconfigured.example.com", 421),
        ):
            response = client.post(
                "/mcp",
                headers={"Host": host, "Accept": "application/json, text/event-stream"},
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {},
                        "clientInfo": {"name": "host-test", "version": "1"},
                    },
                },
            )
            assert response.status_code == expected
