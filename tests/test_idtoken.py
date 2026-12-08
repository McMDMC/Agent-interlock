"""Cloud Run ID tokens for gateway -> upstream, against a fake metadata server."""

import base64
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import pytest
from test_mcp_http import OK_CONV, POLICY, Upstream, meta, post, tool_call

from agent_interlock import Interlock, Policy
from agent_interlock.idtoken import (
    HEADER,
    IDENTITY_PATH,
    IdTokenError,
    IdTokenSource,
    audience_for,
    token_expiry,
)
from agent_interlock.mcp_gateway import McpGateway
from agent_interlock.mcp_http import HttpGateway


def jwt(exp=None, aud="x"):
    def part(d):
        return base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()

    claims = {"aud": aud} if exp is None else {"aud": aud, "exp": exp}
    return f"{part({'alg': 'RS256'})}.{part(claims)}.sig"


class Metadata:
    """Answers the identity endpoint like the Cloud Run metadata server."""

    def __init__(self):
        self.requests: list[tuple[dict[str, str], dict[str, list[str]]]] = []
        self.status = 200
        self.exp = 10_000.0
        md = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                u = urlsplit(self.path)
                q = parse_qs(u.query)
                md.requests.append(({k.lower(): v for k, v in self.headers.items()}, q))
                ok = u.path == IDENTITY_PATH and self.headers.get("Metadata-Flavor") == "Google"
                status = md.status if ok else 403
                body = jwt(md.exp, q.get("audience", [""])[0]).encode() if status == 200 else b""
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, args=(0.05,), daemon=True).start()
        self.host = f"127.0.0.1:{self.srv.server_port}"


@pytest.fixture
def md():
    m = Metadata()
    yield m
    m.srv.shutdown()


# ------------------------------------------------------------ token source


def test_audience_is_the_service_origin():
    assert audience_for("https://svc-abc-ew.a.run.app/mcp?x=1") == "https://svc-abc-ew.a.run.app"
    assert audience_for("https://h:443/mcp") == "https://h"
    assert audience_for("https://h:8443/mcp") == "https://h:8443"
    with pytest.raises(ValueError):
        audience_for("/mcp")


def test_expiry_is_read_from_the_payload():
    assert token_expiry(jwt(1234)) == 1234
    assert token_expiry(jwt()) is None
    assert token_expiry("not-a-jwt") is None


def test_token_is_fetched_with_audience_and_flavor_and_cached(md):
    now = [0.0]
    src = IdTokenSource("https://svc.a.run.app", metadata_host=md.host, clock=lambda: now[0])
    first = src.token()
    assert token_expiry(first) == 10_000
    headers, query = md.requests[0]
    assert headers["metadata-flavor"] == "Google"
    assert query["audience"] == ["https://svc.a.run.app"]
    now[0] = 9_000
    assert src.token() == first and len(md.requests) == 1  # still > 5 min left
    now[0] = 9_800
    src.token()
    assert len(md.requests) == 2  # inside the refresh margin


def test_metadata_host_from_env(md, monkeypatch):
    monkeypatch.setenv("GCE_METADATA_HOST", md.host)
    assert IdTokenSource("https://a").headers()[HEADER].startswith("Bearer ")


@pytest.mark.parametrize("status", [404, 500])
def test_metadata_error_raises(md, status):
    md.status = status
    with pytest.raises(IdTokenError):
        IdTokenSource("https://a", metadata_host=md.host).token()


def test_unreachable_metadata_raises():
    with pytest.raises(IdTokenError):
        IdTokenSource("https://a", metadata_host="127.0.0.1:1", timeout=0.5).token()


# ------------------------------------------------------------ in the gateway


@pytest.fixture
def cell(md):
    up = Upstream()
    il = Interlock(Policy.from_toml(POLICY))
    src = IdTokenSource("https://svc.a.run.app", metadata_host=md.host)
    gw = HttpGateway(McpGateway(il, agent="planner-01"), upstream=up.url, upstream_auth=src.headers)
    srv = gw.serve("127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, args=(0.05,), daemon=True).start()
    yield up, il, md, srv.server_port
    srv.shutdown()
    up.srv.shutdown()


def test_calls_carry_the_token_and_keep_client_authorization(cell):
    up, _, md, port = cell
    r, out = tool_call(
        port, 1, "read_sensor", {"sensor": "temp"},
        {"Authorization": "Bearer client", "X-Serverless-Authorization": "Bearer forged"},
    )  # fmt: skip
    assert r.status == 200 and "result" in out
    headers, _ = up.received[-1]
    assert headers["authorization"] == "Bearer client"
    assert headers["x-serverless-authorization"] == f"Bearer {jwt(md.exp, 'https://svc.a.run.app')}"


def test_schema_fetch_carries_the_token(cell):
    up, *_, port = cell
    r, _ = tool_call(port, 2, "set_conveyor", OK_CONV, {"Mcp-Param-Zone": "A"})
    assert r.status == 200
    lists = [h for h, m in up.received if m.get("method") == "tools/list"]
    assert lists and all(h["x-serverless-authorization"].startswith("Bearer ") for h in lists)


def test_no_token_means_502_and_nothing_sent(cell):
    up, il, md, port = cell
    md.status = 500
    r, out = tool_call(port, 3, "set_conveyor", OK_CONV)  # actuator, schema not needed
    assert r.status == 502 and out["error"]["code"] == -32603
    assert up.calls() == [] and not il.estop_latched  # never left: not a fault
    assert any(e["kind"] == "mcp_upstream_error" and "metadata" in e["error"]
               for e in il.audit.records)  # fmt: skip
    msg = {"jsonrpc": "2.0", "id": "L", "method": "tools/list", "params": {"_meta": meta()}}
    r, _ = post(port, msg)
    assert r.status == 502 and up.received == []
