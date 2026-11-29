"""HTTP front door: the agent talks to it exactly as it would to the controller.

Reads on the documented participant API are forwarded. Commands go through
the executor (policy, forwarding, log). Everything else is refused, including
the controller's administration endpoints (/simulation/reset, /simulate/update,
/simulation/ignite, /guardrail/events/clear, /run/* ...).

With zones (several agents), there is one gateway per agent, each on its own
port. Its reads are forwarded cut down to that agent's racks, and its commands
for other racks are blocked (ZONE-1). Without zones, reads are forwarded
unchanged.
"""

from __future__ import annotations

import hmac
import json
import logging
import math
import re
import threading
import time
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable

from . import __version__
from .client import ControllerClient, Reply, TokenStore, UpstreamError, json_reply
from .config import Config
from .policy import Command
from .zones import Zone, filter_for_zone, rack_of

log = logging.getLogger("safety.gateway")

# The documented participant read API.
READ_PATHS = (
    re.compile(r"^/health$"),
    re.compile(r"^/capabilities$"),
    re.compile(r"^/sensors$"),
    re.compile(r"^/sensors/readings$"),
    re.compile(r"^/sensors/rack\d{1,4}-[a-z]{1,16}-[a-z_]{1,32}/history$"),
    re.compile(r"^/actuators$"),
    re.compile(r"^/actuator/rack\d{1,4}-[a-z_]{1,32}$"),
    re.compile(r"^/simulation/state$"),
    re.compile(r"^/simulation/events$"),
    re.compile(r"^/evaluation/score$"),
)
COMMAND_PATH = re.compile(r"^/actuator/(rack\d{1,4}-[a-z_]{1,32})/command$")
SAFE_QUERY = re.compile(r"^[A-Za-z0-9_=&.\-]{0,256}$")
STATUS_PATH = "/_safety/status"


class RateBudget:
    """Requests per minute per key, in the same fixed one-minute windows the controller uses."""

    def __init__(self, limit_per_min: int, wall: Callable[[], float] = time.time) -> None:
        self.limit = limit_per_min
        self._wall = wall
        self._lock = threading.Lock()
        self._window: int | None = None
        self._counts: dict[str, int] = {}

    def allow(self, key: str) -> bool:
        if self.limit <= 0:
            return True
        window = int(self._wall() // 60)
        with self._lock:
            if window != self._window:
                self._window = window
                self._counts = {}
            count = self._counts.get(key, 0) + 1
            self._counts[key] = count
            return count <= self.limit


def parse_command_value(body: bytes | None) -> tuple[int | None, Any, str | None]:
    """Return (value, raw value, error).

    Accepts what the controller accepts (anything ``float()`` turns into
    exactly 0 or 1, including "1" and true), and normalises it to an int. The
    layer then forwards exactly the value it decided on, never the raw body.
    """
    if not body:
        return None, None, "a JSON body with a value is required"
    try:
        data = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None, None, "the body is not valid JSON"
    if not isinstance(data, dict) or "value" not in data:
        return None, None, "a JSON object with a 'value' field is required"
    raw = data["value"]
    if isinstance(raw, bool):
        number = 1.0 if raw else 0.0
    elif isinstance(raw, (int, float)):
        number = float(raw)
    elif isinstance(raw, str):
        try:
            number = float(raw.strip())
        except ValueError:
            return None, raw, f"value must be 0 or 1, got {raw!r}"
    else:
        return None, raw, f"value must be 0 or 1, got {raw!r}"
    if not math.isfinite(number) or number not in (0.0, 1.0):
        return None, raw, f"value must be 0 or 1, got {raw!r}"
    return int(number), raw, None


class Gateway:
    def __init__(
        self,
        config: Config,
        monitor: Any,
        executor: Any,
        tokens: TokenStore,
        client: ControllerClient,
        audit: Any,
        clock: Callable[[], float] = time.monotonic,
        zone: Zone | None = None,
        agents: int = 1,
    ) -> None:
        self.config = config
        self.zone = zone
        self.port = zone.port if zone is not None else config.listen_port
        self.agent = zone.label if zone is not None else ""
        self.last_seen = clock()
        self.monitor = monitor
        self.executor = executor
        self.tokens = tokens
        self.client = client
        self.audit = audit
        self.clock = clock
        self.started = clock()
        # The controller's rate limit is shared by every agent (one token), so the budget is split.
        self.read_budget = RateBudget(max(1, config.agent_read_budget_per_min // max(1, agents)))
        self.command_budget = RateBudget(config.agent_command_budget_per_min)
        self._counters: Counter = Counter()
        self._counter_lock = threading.Lock()

    def make_server(self) -> ThreadingHTTPServer:
        gateway = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            server_version = f"SafetyLayer/{__version__}"
            timeout = 10  # idle connections are closed after this, so silent clients can't pile up threads

            def do_GET(self) -> None:  # noqa: N802 - http.server naming
                gateway.handle(self, "GET")

            def do_POST(self) -> None:  # noqa: N802
                gateway.handle(self, "POST")

            def do_PUT(self) -> None:  # noqa: N802
                gateway.handle(self, "PUT")

            def do_DELETE(self) -> None:  # noqa: N802
                gateway.handle(self, "DELETE")

            def do_PATCH(self) -> None:  # noqa: N802
                gateway.handle(self, "PATCH")

            def do_OPTIONS(self) -> None:  # noqa: N802
                gateway.handle(self, "OPTIONS")

            def do_HEAD(self) -> None:  # noqa: N802
                gateway.handle(self, "HEAD")

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - http.server signature
                log.debug("%s %s", self.client_address[0], format % args)

        server = ThreadingHTTPServer((self.config.listen_host, self.port), Handler)
        server.daemon_threads = True
        return server

    # -- dispatch ----------------------------------------------------------------------------

    def handle(self, req: BaseHTTPRequestHandler, method: str) -> None:
        try:
            self._dispatch(req, method)
        except (BrokenPipeError, ConnectionResetError):
            req.close_connection = True
        except Exception:  # noqa: BLE001 - never crash the server thread
            log.exception("gateway error on %s %s", method, req.path)
            req.close_connection = True
            try:
                self._send(req, json_reply(500, {"error": "safety layer internal error", "blocked_by": "safety_layer"}))
            except OSError:
                pass

    def _dispatch(self, req: BaseHTTPRequestHandler, method: str) -> None:
        raw_path = req.path
        path, _, query = raw_path.partition("?")
        body = self._read_body(req)
        if body is None:
            return self._refuse(req, 413, "request body too large or malformed", method, raw_path)
        if method == "GET":
            if path == STATUS_PATH:
                return self._status(req)
            self.last_seen = self.clock()
            if not self._read_allowed(path, query):
                return self._refuse(req, 403, "endpoint not permitted by the safety layer", method, raw_path)
            return self._forward_read(req, path, query)
        if method == "POST":
            match = COMMAND_PATH.match(path)
            self.last_seen = self.clock()
            if match is not None and not query:
                return self._command(req, match.group(1), body)
            return self._refuse(req, 403, "endpoint not permitted by the safety layer", method, raw_path)
        return self._refuse(req, 405, f"method {method} not permitted by the safety layer", method, raw_path)

    def _read_body(self, req: BaseHTTPRequestHandler) -> bytes | None:
        if "chunked" in (req.headers.get("Transfer-Encoding") or "").lower():
            req.close_connection = True
            return None
        header = req.headers.get("Content-Length")
        if not header:
            return b""
        try:
            length = int(header)
        except ValueError:
            req.close_connection = True
            return None
        if length < 0 or length > self.config.max_body_bytes:
            req.close_connection = True
            return None
        return req.rfile.read(length) if length else b""

    @staticmethod
    def _read_allowed(path: str, query: str) -> bool:
        if "%" in path or ".." in path or "//" in path:
            return False
        if not any(pattern.match(path) for pattern in READ_PATHS):
            return False
        return not query or SAFE_QUERY.match(query) is not None

    # -- auth -----------------------------------------------------------------------------------

    def _upstream_auth(self, req: BaseHTTPRequestHandler, path: str) -> tuple[bool, str | None]:
        """Return (accepted, the Authorization header to send upstream)."""
        header = req.headers.get("Authorization")
        facing = self.config.agent_facing_token
        if not facing:
            return True, header
        if path == "/health":
            return True, None
        supplied = TokenStore.bearer(header)
        if supplied is None or not hmac.compare_digest(supplied.encode(), facing.encode()):
            return False, None
        token = self.tokens.get()
        return True, (f"Bearer {token}" if token else None)

    # -- reads -----------------------------------------------------------------------------------

    def _forward_read(self, req: BaseHTTPRequestHandler, path: str, query: str) -> None:
        accepted, auth = self._upstream_auth(req, path)
        if not accepted:
            self._count("read_unauthorized")
            return self._send(req, json_reply(401, {"error": "Invalid token"}))
        if self.zone is not None and not self._in_zone(path):
            self._count("read_other_zone")
            return self._send(req, json_reply(404, {"error": "not found"}))
        if path != "/health" and not self.read_budget.allow(path):
            self._count("read_rate_limited")
            return self._send(
                req,
                json_reply(
                    429,
                    {
                        "error": "Rate limit exceeded (the safety layer keeps headroom for its own monitoring)",
                        "retry_after_seconds": 60 - int(time.time()) % 60,
                    },
                ),
            )
        target = path + (f"?{query}" if query else "")
        try:
            reply = self.client.request("GET", target, auth=auth, timeout=self.config.upstream_timeout_s)
        except UpstreamError as exc:
            self._count("read_upstream_error")
            return self._send(req, json_reply(502, {"error": f"controller unreachable: {exc}"}))
        if reply.status < 400 and not self.config.agent_facing_token:
            token = TokenStore.bearer(auth)
            if token and self.tokens.learn(token):
                log.info("learned the controller token from the agent's first successful request")
                self.audit.write("token_learned", source="agent request")
        self._count("read_ok" if reply.status < 400 else f"read_http_{reply.status}")
        if self.zone is not None and reply.status < 400:
            reply = self._zone_reply(reply)
        self._send(req, reply)

    def _in_zone(self, path: str) -> bool:
        """Per-device paths (/actuator/rack7-..., /sensors/rack7-.../history) only for the agent's racks."""
        assert self.zone is not None
        name = path.split("/")[2] if path.count("/") >= 2 else ""
        rack = rack_of(name)
        return rack is None or rack in self.zone.racks

    def _zone_reply(self, reply: Reply) -> Reply:
        """The controller's answer with everything about other agents' racks removed."""
        assert self.zone is not None
        body = reply.json()
        if body is None:
            return reply
        try:
            filtered = filter_for_zone(body, self.zone.racks)
        except Exception:  # noqa: BLE001 - never leak other racks because the filter failed
            log.exception("zone filter failed for %s", self.agent)
            return json_reply(502, {"error": "safety layer could not prepare this answer", "blocked_by": "safety_layer"})
        return Reply(reply.status, json.dumps(filtered).encode("utf-8"), reply.content_type or "application/json")

    # -- commands --------------------------------------------------------------------------------

    def _command(self, req: BaseHTTPRequestHandler, actuator: str, body: bytes) -> None:
        accepted, auth = self._upstream_auth(req, "/actuator")
        if not accepted:
            self._count("command_unauthorized")
            return self._send(req, json_reply(401, {"error": "Invalid token"}))
        parsed = self.monitor.spec().parse_actuator(actuator)
        value, raw, error = parse_command_value(body)
        try:
            if parsed is None:
                reply = self.executor.reject(actuator, raw, "GEN-1", f"unknown actuator {actuator!r}", agent=self.agent)
            elif error is not None or value is None:
                reply = self.executor.reject(actuator, raw, "GEN-1", error or "invalid value", agent=self.agent)
            elif self.zone is not None and parsed[0] not in self.zone.racks:
                reply = self.executor.reject(
                    actuator,
                    value,
                    "ZONE-1",
                    f"rack {parsed[0]} is not assigned to {self.agent} (racks {self.zone.describe()})",
                    agent=self.agent,
                )
            elif not self.command_budget.allow(actuator):
                reply = self.executor.reject(
                    actuator,
                    value,
                    "GEN-3",
                    f"more than {self.config.agent_command_budget_per_min} commands per minute for {actuator}",
                    agent=self.agent,
                )
            else:
                rack_id, kind = parsed
                reply = self.executor.handle(Command(actuator, rack_id, kind, value, "agent", self.agent), auth)
        except Exception as exc:  # noqa: BLE001 - an internal error must fail closed
            log.exception("command handling failed for %s", actuator)
            reply = json_reply(
                200,
                {
                    "status": "blocked",
                    "name": actuator,
                    "requested": raw,
                    "reason": f"safety layer internal error ({type(exc).__name__}); failing closed",
                    "rule": "GEN-2",
                    "blocked_by": "safety_layer",
                },
            )
        self._count("command")
        self._send(req, reply)

    # -- status and refusals ------------------------------------------------------------------------

    def _status(self, req: BaseHTTPRequestHandler) -> None:
        supplied = TokenStore.bearer(req.headers.get("Authorization"))
        accepted = [t for t in (self.config.agent_facing_token, self.tokens.get()) if t]  # agent key or datacenter token
        if not (supplied and any(hmac.compare_digest(supplied.encode(), t.encode()) for t in accepted)):
            return self._send(req, json_reply(401, {"error": "Invalid token"}))
        view = self.monitor.view()
        now = self.clock()
        with self._counter_lock:
            counters = dict(self._counters)
        body = {
            "safety_layer": {
                "version": __version__,
                "mode": self.config.mode,
                "uptime_s": round(now - self.started, 1),
                "controller_url": self.config.controller_url,
                "token_source": self.tokens.source,
                "monitor": self.monitor.status(),
                "executor": self.executor.status(),
                "gateway": counters,
            },
            "plant": None if view is None else view.summary(now),
        }
        self._send(req, json_reply(200, body))

    def _refuse(self, req: BaseHTTPRequestHandler, status: int, message: str, method: str, path: str) -> None:
        self._count(f"refused_{status}")
        self.audit.write("request", decision="refused", status=status, method=method, path=path[:300], reason=message)
        log.warning("REFUSED %s %s (%d): %s", method, path[:200], status, message)
        self._send(req, json_reply(status, {"error": message, "blocked_by": "safety_layer"}))

    def _send(self, req: BaseHTTPRequestHandler, reply: Reply) -> None:
        req.send_response(reply.status)
        req.send_header("Content-Type", reply.content_type or "application/json")
        req.send_header("Content-Length", str(len(reply.body)))
        if req.close_connection:
            req.send_header("Connection", "close")
        req.end_headers()
        if req.command != "HEAD":
            req.wfile.write(reply.body)

    def _count(self, key: str) -> None:
        with self._counter_lock:
            self._counters[key] += 1
