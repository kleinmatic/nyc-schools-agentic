"""Regression matrix for the public-launch access gates (app/gates.py).

Both gates read env per-request, so one module-scoped client serves every
case with monkeypatch flipping the env. The invariants that matter:
dormant-by-default (unset env changes nothing), 401-before-redirect for
MCP callers, and the health check always answering.
"""
import pytest
from fastapi.testclient import TestClient

from app.gates import CANONICAL_HOST
from app.main import app

MCP_TOKEN = "test-mcp-token"
EDGE_TOKEN = "test-edge-token"

# Minimal Streamable HTTP handshake — enough to prove dispatch works.
_INITIALIZE = {
    "jsonrpc": "2.0", "id": 1, "method": "initialize",
    "params": {"protocolVersion": "2025-03-26", "capabilities": {},
               "clientInfo": {"name": "launch-test", "version": "0"}},
}
_MCP_HEADERS = {
    "content-type": "application/json",
    "accept": "application/json, text/event-stream",
}


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


def _post_mcp(client, extra_headers=None):
    return client.post("/mcp/", json=_INITIALIZE,
                       headers={**_MCP_HEADERS, **(extra_headers or {})})


# ----- dormant by default -----

def test_gates_are_noops_when_env_unset(client):
    assert client.get("/").status_code == 200
    assert _post_mcp(client).status_code == 200


# ----- MCP token gate -----

def test_mcp_gate_401_without_token(client, monkeypatch):
    monkeypatch.setenv("MCP_ACCESS_TOKEN", MCP_TOKEN)
    r = _post_mcp(client)
    assert r.status_code == 401
    assert "X-Schools-Token" in r.json()["detail"]


def test_mcp_gate_401_with_wrong_token(client, monkeypatch):
    monkeypatch.setenv("MCP_ACCESS_TOKEN", MCP_TOKEN)
    assert _post_mcp(client, {"X-Schools-Token": "wrong"}).status_code == 401


def test_mcp_gate_passes_with_token(client, monkeypatch):
    monkeypatch.setenv("MCP_ACCESS_TOKEN", MCP_TOKEN)
    assert _post_mcp(client, {"X-Schools-Token": MCP_TOKEN}).status_code == 200


def test_mcp_gate_covers_the_no_slash_alias(client, monkeypatch):
    """/mcp (rewritten to /mcp/ downstream) must be gated too."""
    monkeypatch.setenv("MCP_ACCESS_TOKEN", MCP_TOKEN)
    r = client.post("/mcp", json=_INITIALIZE, headers=_MCP_HEADERS)
    assert r.status_code == 401


def test_mcp_gate_does_not_touch_html_routes(client, monkeypatch):
    monkeypatch.setenv("MCP_ACCESS_TOKEN", MCP_TOKEN)
    assert client.get("/").status_code == 200


def test_mcp_gate_accepts_multiple_named_tokens(client, monkeypatch):
    """Per-consumer tokens: each named token in MCP_ACCESS_TOKENS is
    accepted, and a value not in the set is 401'd — so one consumer can be
    revoked by dropping its entry without disturbing the others."""
    monkeypatch.delenv("MCP_ACCESS_TOKEN", raising=False)
    monkeypatch.setenv("MCP_ACCESS_TOKENS", "publisher:pub-secret,owner:own-secret")
    assert _post_mcp(client, {"X-Schools-Token": "pub-secret"}).status_code == 200
    assert _post_mcp(client, {"X-Schools-Token": "own-secret"}).status_code == 200
    assert _post_mcp(client, {"X-Schools-Token": "revoked-value"}).status_code == 401


def test_mcp_gate_dual_valid_during_cutover(client, monkeypatch):
    """Cutover window: the legacy single token AND the new named set are
    honored at once, so a consumer migrates to its own token with no break
    before the shared value is retired."""
    monkeypatch.setenv("MCP_ACCESS_TOKEN", "old-shared")
    monkeypatch.setenv("MCP_ACCESS_TOKENS", "publisher:new-pub")
    assert _post_mcp(client, {"X-Schools-Token": "old-shared"}).status_code == 200
    assert _post_mcp(client, {"X-Schools-Token": "new-pub"}).status_code == 200


def test_mcp_gate_accepts_bearer_token(client, monkeypatch):
    """A claude.ai custom connector sends a static key only as
    `Authorization: Bearer <key>` (or x-api-key / x-auth-token, header names
    Anthropic has approved); LibreChat can send any header. Bearer is the
    one both chat clients can send, so the gate honors the same secrets
    there. Scheme match is case-insensitive per RFC 9110; a bare value or
    another scheme is not a Bearer token and is rejected."""
    monkeypatch.delenv("MCP_ACCESS_TOKEN", raising=False)
    monkeypatch.setenv("MCP_ACCESS_TOKENS", "claude:claude-secret,publisher:pub-secret")
    assert _post_mcp(client, {"Authorization": "Bearer claude-secret"}).status_code == 200
    assert _post_mcp(client, {"Authorization": "bearer pub-secret"}).status_code == 200
    assert _post_mcp(client, {"Authorization": "Bearer wrong"}).status_code == 401
    assert _post_mcp(client, {"Authorization": "claude-secret"}).status_code == 401
    assert _post_mcp(client, {"Authorization": "Basic claude-secret"}).status_code == 401


def test_mcp_gate_401_names_both_headers(client, monkeypatch):
    monkeypatch.setenv("MCP_ACCESS_TOKEN", MCP_TOKEN)
    detail = _post_mcp(client).json()["detail"]
    assert "X-Schools-Token" in detail and "Authorization: Bearer" in detail


def test_direct_mcp_with_bearer_token_bypasses_edge(client, monkeypatch):
    """Same bypass as X-Schools-Token: a valid Bearer caller hitting the
    origin directly is an MCP client, never redirected to HTML."""
    monkeypatch.setenv("EDGE_TOKEN", EDGE_TOKEN)
    monkeypatch.setenv("MCP_ACCESS_TOKEN", MCP_TOKEN)
    r = _post_mcp(client, {"Authorization": f"Bearer {MCP_TOKEN}"})
    assert r.status_code == 200


# ----- edge lockdown -----

def test_edge_lockdown_redirects_direct_get(client, monkeypatch):
    monkeypatch.setenv("EDGE_TOKEN", EDGE_TOKEN)
    r = client.get("/school/15K321", follow_redirects=False)
    assert r.status_code == 301
    assert r.headers["location"] == f"https://{CANONICAL_HOST}/school/15K321"


def test_edge_lockdown_redirect_preserves_query(client, monkeypatch):
    monkeypatch.setenv("EDGE_TOKEN", EDGE_TOKEN)
    r = client.get("/search?q=stuyvesant", follow_redirects=False)
    assert r.status_code == 301
    assert r.headers["location"] == f"https://{CANONICAL_HOST}/search?q=stuyvesant"


def test_edge_lockdown_403s_direct_post(client, monkeypatch):
    monkeypatch.setenv("EDGE_TOKEN", EDGE_TOKEN)
    assert _post_mcp(client).status_code == 403


def test_edge_lockdown_passes_edge_token(client, monkeypatch):
    monkeypatch.setenv("EDGE_TOKEN", EDGE_TOKEN)
    r = client.get("/", headers={"X-Edge-Token": EDGE_TOKEN})
    assert r.status_code == 200


def test_edge_lockdown_wrong_edge_token_redirects(client, monkeypatch):
    monkeypatch.setenv("EDGE_TOKEN", EDGE_TOKEN)
    r = client.get("/", headers={"X-Edge-Token": "wrong"}, follow_redirects=False)
    assert r.status_code == 301


def test_edge_lockdown_non_ascii_token_rejected_not_500(client, monkeypatch):
    """hmac.compare_digest raises TypeError on non-ASCII str input, so a
    garbage token header (any bytes — header values decode via latin-1)
    500'd the origin instead of being rejected. Regression pin: it must
    behave exactly like a wrong token."""
    monkeypatch.setenv("EDGE_TOKEN", EDGE_TOKEN)
    monkeypatch.setenv("MCP_ACCESS_TOKEN", MCP_TOKEN)
    # httpx refuses non-ASCII str header values, so send raw bytes — the
    # same thing a hostile client puts on the wire.
    bad = "café-token".encode("latin-1")
    r = client.get("/", headers=[(b"x-edge-token", bad)], follow_redirects=False)
    assert r.status_code == 301
    r = client.post("/mcp/", headers=[(b"x-schools-token", bad)], json={})
    assert r.status_code == 401


def test_edge_lockdown_redirect_encodes_crlf_and_non_latin1_path(monkeypatch):
    """The 301 Location is built from the percent-DECODED path. A CR/LF in
    it must not split the response into an injected header, and a non-latin-1
    byte must not crash the encode into a 500 — both are percent-encoded."""
    import asyncio

    from app.gates import CANONICAL_HOST, EdgeLockdownMiddleware

    monkeypatch.setenv("EDGE_TOKEN", EDGE_TOKEN)

    async def _app(scope, receive, send):  # never reached — redirect short-circuits
        raise AssertionError("redirect branch should not fall through to the app")

    mw = EdgeLockdownMiddleware(_app)

    async def _run(path):
        sent = []

        async def send(msg):
            sent.append(msg)

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        scope = {
            "type": "http", "method": "GET", "path": path,
            "query_string": b"", "headers": [], "client": ("1.2.3.4", 0),
        }
        await mw(scope, receive, send)
        return sent

    for path in ("/\r\nSet-Cookie: pwned=1", "/café/€", "/school/\r\n15K321"):
        sent = asyncio.run(_run(path))
        start = next(m for m in sent if m["type"] == "http.response.start")
        assert start["status"] == 301
        location = dict(start["headers"])[b"location"]
        assert b"\r" not in location and b"\n" not in location
        assert location.startswith(f"https://{CANONICAL_HOST}".encode())


def test_mcp_body_size_limit_rejects_oversized_post(client):
    """A POST to /mcp/ over the 1 MB cap is rejected with 413 before the
    body is buffered/parsed (F14). Gates are dormant in this fixture, so
    this exercises the body limit itself, not auth."""
    big = b"x" * (1_000_001)
    r = client.post("/mcp/", content=big,
                    headers={"content-type": "application/json"})
    assert r.status_code == 413


def test_mcp_normal_sized_post_not_body_limited(client):
    """A normal small MCP POST is unaffected by the body cap — it reaches
    the mount and gets a real MCP response (not a 413)."""
    r = _post_mcp(client)
    assert r.status_code != 413


def test_edge_lockdown_health_check_always_open(client, monkeypatch):
    monkeypatch.setenv("EDGE_TOKEN", EDGE_TOKEN)
    monkeypatch.setenv("MCP_ACCESS_TOKEN", MCP_TOKEN)
    assert client.get("/healthz").status_code == 200


def test_direct_mcp_with_schools_token_bypasses_edge(client, monkeypatch):
    """The publisher and the owner's local clients hit the origin directly
    with X-Schools-Token — the edge gate must not force them through
    Cloudflare."""
    monkeypatch.setenv("EDGE_TOKEN", EDGE_TOKEN)
    monkeypatch.setenv("MCP_ACCESS_TOKEN", MCP_TOKEN)
    assert _post_mcp(client, {"X-Schools-Token": MCP_TOKEN}).status_code == 200


def test_both_gates_armed_bad_mcp_token_gets_401_not_redirect(client, monkeypatch):
    """The 401-before-redirect precedence: a machine client with a bad
    token needs a status it can act on, not a 301 to an HTML page."""
    monkeypatch.setenv("EDGE_TOKEN", EDGE_TOKEN)
    monkeypatch.setenv("MCP_ACCESS_TOKEN", MCP_TOKEN)
    r = client.post("/mcp/", json=_INITIALIZE,
                    headers={**_MCP_HEADERS, "X-Schools-Token": "wrong"})
    assert r.status_code == 401
