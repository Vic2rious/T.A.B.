"""HTTP access to the controller, and the controller token.

Standard library only (urllib), so nothing has to be installed on the VMs.
Proxy environment variables are ignored on purpose: controller traffic must
never be routed anywhere else.
"""

from __future__ import annotations

import http.client
import json
import threading
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any


class UpstreamError(Exception):
    """The controller could not be reached, timed out, or sent something unusable."""


@dataclass(frozen=True)
class Reply:
    """An HTTP response: from the controller, or produced by the layer itself."""

    status: int
    body: bytes
    content_type: str = "application/json"

    def json(self) -> Any:
        try:
            return json.loads(self.body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return None


def json_reply(status: int, payload: Any) -> Reply:
    return Reply(status, json.dumps(payload).encode("utf-8"), "application/json")


class ControllerClient:
    def __init__(self, base_url: str, default_timeout: float = 3.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.default_timeout = default_timeout
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def request(
        self,
        method: str,
        path: str,
        auth: str | None = None,
        body: bytes | None = None,
        timeout: float | None = None,
    ) -> Reply:
        """Send one request. HTTP error statuses are returned, not raised."""
        headers = {"Accept": "application/json"}
        if auth:
            headers["Authorization"] = auth
        if body is not None:
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(self.base_url + path, data=body, headers=headers, method=method)
        try:
            with self._opener.open(request, timeout=timeout or self.default_timeout) as response:
                content_type = response.headers.get("Content-Type") or "application/json"
                return Reply(response.status, response.read(), content_type)
        except urllib.error.HTTPError as exc:
            try:
                data = exc.read()
            except Exception:  # noqa: BLE001 - the status is what matters
                data = b""
            finally:
                exc.close()  # release the connection
            content_type = (exc.headers.get("Content-Type") if exc.headers else None) or "application/json"
            return Reply(exc.code, data, content_type)
        except (urllib.error.URLError, OSError, http.client.HTTPException, ValueError) as exc:
            reason = getattr(exc, "reason", None) or exc
            raise UpstreamError(f"{type(exc).__name__}: {reason}") from exc

    def get_json(self, path: str, auth: str | None, timeout: float | None = None) -> Any:
        """GET a JSON document; anything but 200 with valid JSON raises UpstreamError."""
        reply = self.request("GET", path, auth=auth, timeout=timeout)
        if reply.status != 200:
            raise UpstreamError(f"GET {path} returned HTTP {reply.status}")
        data = reply.json()
        if data is None:
            raise UpstreamError(f"GET {path} returned invalid JSON")
        return data


class TokenStore:
    """Holds the controller token in memory: from CONTROLLER_TOKEN, or learned once from the agent."""

    def __init__(self, token: str | None = None) -> None:
        self._lock = threading.Lock()
        self._token = token or None
        self.source = "CONTROLLER_TOKEN" if self._token else None

    def get(self) -> str | None:
        with self._lock:
            return self._token

    @property
    def known(self) -> bool:
        return self.get() is not None

    def learn(self, token: str) -> bool:
        """Remember a token that the controller just accepted. Returns True if it was new."""
        with self._lock:
            if self._token is not None or not token:
                return False
            self._token = token
            self.source = "agent request"
            return True

    @staticmethod
    def bearer(header: str | None) -> str | None:
        """Extract the token from an ``Authorization: Bearer <token>`` header."""
        if not header or not header.startswith("Bearer "):
            return None
        token = header[7:].strip()
        return token or None
