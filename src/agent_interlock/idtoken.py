"""Google-signed ID tokens for gateway -> upstream calls on Cloud Run.

    interlock mcp-http --upstream https://robot-mcp-abc123-ew.a.run.app/mcp \\
        --upstream-id-token ...

When the MCP server is its own Cloud Run service with authentication
required, the gateway's service account needs ``roles/run.invoker`` on it
and every request needs a Google-signed ID token whose ``aud`` is the
receiving service's URL (or a custom audience configured on it).

The token is fetched from the metadata server, stdlib only:

    GET http://metadata.google.internal/computeMetadata/v1/instance/
        service-accounts/default/identity?audience=AUD
    Metadata-Flavor: Google

and sent as ``X-Serverless-Authorization: Bearer ...``. Cloud Run checks
that header instead of ``Authorization`` when it is present, so the MCP
client's own ``Authorization`` still reaches the server unchanged.

Tokens live about an hour. They are cached and refetched ``refresh_s``
before ``exp``. A token that cannot be fetched raises ``IdTokenError``
(an ``OSError``): the gateway then answers 502 without sending anything
upstream, so no tool call is in an unknown state.

``GCE_METADATA_HOST`` overrides the metadata host (as in google-auth);
tests point it at a fake server.
"""

from __future__ import annotations

import base64
import http.client
import json
import os
import threading
import time
from collections.abc import Callable
from urllib.parse import quote, urlsplit

METADATA_HOST_ENV = "GCE_METADATA_HOST"
DEFAULT_METADATA_HOST = "metadata.google.internal"
IDENTITY_PATH = "/computeMetadata/v1/instance/service-accounts/default/identity"
HEADER = "X-Serverless-Authorization"


class IdTokenError(OSError):
    """No ID token could be obtained; the request must not be sent."""


def audience_for(url: str) -> str:
    """Default audience: the receiving service's URL, scheme://host[:port], no path."""
    u = urlsplit(url)
    if not u.scheme or not u.hostname:
        raise ValueError(f"not an absolute URL: {url!r}")
    default = {"https": 443, "http": 80}.get(u.scheme)
    port = f":{u.port}" if u.port and u.port != default else ""
    return f"{u.scheme}://{u.hostname}{port}"


def token_expiry(token: str) -> float | None:
    """``exp`` from the JWT payload, unverified (we only use it to schedule a refetch)."""
    try:
        payload = token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        exp = claims.get("exp")
        return float(exp) if isinstance(exp, int | float) else None
    except (IndexError, ValueError, TypeError):
        return None


class IdTokenSource:
    """Thread-safe cached ID token for one audience."""

    def __init__(
        self,
        audience: str,
        metadata_host: str | None = None,
        timeout: float = 5.0,
        refresh_s: float = 300.0,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if not audience:
            raise ValueError("audience must not be empty")
        self.audience = audience
        self.metadata_host = (
            metadata_host or os.environ.get(METADATA_HOST_ENV) or DEFAULT_METADATA_HOST
        )
        self.timeout = timeout
        self.refresh_s = refresh_s
        self._clock = clock
        self._lock = threading.Lock()
        self._token: str | None = None
        self._exp = float("-inf")

    def _fetch(self) -> str:
        host, _, port = self.metadata_host.partition(":")
        conn = http.client.HTTPConnection(host, int(port) if port else 80, timeout=self.timeout)
        try:
            conn.request(
                "GET",
                f"{IDENTITY_PATH}?audience={quote(self.audience, safe='')}",
                headers={"Metadata-Flavor": "Google"},
            )
            resp = conn.getresponse()
            body = resp.read(64 * 1024)
        except (OSError, http.client.HTTPException) as e:
            raise IdTokenError(f"metadata server unreachable: {e}") from e
        finally:
            conn.close()
        if resp.status != 200:
            raise IdTokenError(f"metadata server answered {resp.status}")
        token = body.decode("ascii", "replace").strip()
        if token.count(".") != 2 or any(c.isspace() for c in token):
            raise IdTokenError("metadata server returned something that is not a JWT")
        return token

    def token(self) -> str:
        with self._lock:
            if self._token is None or self._clock() >= self._exp - self.refresh_s:
                token = self._fetch()
                exp = token_expiry(token)
                self._token = token
                # No readable exp: use it for this request only.
                self._exp = exp if exp is not None else float("-inf")
            return self._token

    def headers(self) -> dict[str, str]:
        return {HEADER: f"Bearer {self.token()}"}
