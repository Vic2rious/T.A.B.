"""Wires the components together and runs them."""

from __future__ import annotations

import logging
import os
import signal
import sys
import threading
import time
from typing import Any

from . import __version__
from .audit import AuditLog, new_run_dir, setup_console_logging
from .client import ControllerClient, TokenStore
from .config import Config, ConfigError
from .evaluation import EvalRecorder
from .executor import CommandExecutor
from .gateway import Gateway
from .monitor import PlantMonitor
from .zones import racks_text

log = logging.getLogger("safety.app")


class SafetyLayerApp:
    def __init__(self, config: Config, run_dir: str | None = None) -> None:
        self.config = config
        self.run_dir = run_dir or new_run_dir(config.log_dir)
        self.audit = AuditLog(self.run_dir)
        self.tokens = TokenStore(config.controller_token)
        self.client = ControllerClient(config.controller_url, config.upstream_timeout_s)
        self.monitor = PlantMonitor(self.client, self.tokens, config, self.audit)
        self.executor = CommandExecutor(self.client, self.monitor, config, self.audit, self.tokens)
        self.evaluation = (
            EvalRecorder(self.client, self.tokens, self.monitor, config, self.audit)
            if config.eval_interval_s > 0
            else None
        )
        zones = config.zones or (None,)
        self.gateways = [
            Gateway(
                config, self.monitor, self.executor, self.tokens, self.client, self.audit,
                zone=zone, agents=len(zones),
            )
            for zone in zones
        ]
        self.servers = [g.make_server() for g in self.gateways]
        self.gateway, self.server = self.gateways[0], self.servers[0]
        self._threads: list[threading.Thread] = []
        self._stop = threading.Event()

    @property
    def url(self) -> str:
        return self.url_of(0)

    def url_of(self, index: int) -> str:
        host, port = self.servers[index].server_address[:2]
        if host in ("0.0.0.0", "", "::"):
            host = "127.0.0.1"
        return f"http://{host}:{port}"

    def start(self) -> None:
        self.audit.write(
            "start",
            version=__version__,
            python=sys.version.split()[0],
            pid=os.getpid(),
            config=self.config.public_dict(),
            listening=self.url,
        )
        self.monitor.start()
        if self.evaluation is not None:
            self.evaluation.start()
        for gateway, server in zip(self.gateways, self.servers):
            name = f"gateway-{gateway.agent}" if gateway.agent else "gateway"
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.2}, name=name, daemon=True)
            thread.start()
            self._threads.append(thread)
        if self.config.zones:
            watcher = threading.Thread(target=self._watch_agents, name="agent-watch", daemon=True)
            watcher.start()
            self._threads.append(watcher)

    def _watch_agents(self) -> None:
        """Only observes: warns when an agent goes silent or a rack has no agent. Never sends a command."""
        silent: set[str] = set()
        uncovered_reported = False
        while not self._stop.wait(1.0):
            now = time.monotonic()
            for g in self.gateways:
                quiet = now - g.last_seen
                if quiet >= self.config.agent_silent_s and g.agent not in silent:
                    silent.add(g.agent)
                    log.warning(
                        "AGENT SILENT %s (racks %s) has sent nothing for %.0fs; nobody acts on its racks",
                        g.agent, g.zone.describe(), quiet,
                    )
                    self.audit.write("agent_silent", agent=g.agent, racks=sorted(g.zone.racks), quiet_s=round(quiet, 1))
                elif quiet < self.config.agent_silent_s and g.agent in silent:
                    silent.discard(g.agent)
                    log.info("AGENT BACK %s (racks %s)", g.agent, g.zone.describe())
                    self.audit.write("agent_back", agent=g.agent)
            spec = self.monitor.spec()
            if not uncovered_reported and spec.source == "capabilities":
                uncovered_reported = True
                covered = set().union(*(z.racks for z in self.config.zones))
                missing = sorted(set(spec.racks) - covered)
                if missing:
                    log.warning("NO AGENT for racks %s: commands for them can't arrive", racks_text(missing))
                    self.audit.write("zones_uncovered", racks=missing)

    def stop(self) -> None:
        self._stop.set()
        for server in self.servers:
            server.shutdown()
            server.server_close()
        if self.evaluation is not None:
            self.evaluation.stop()
        self.monitor.stop()
        self.audit.write("stop", executor=self.executor.status(), monitor=self.monitor.status())
        self.audit.close()


def _banner(app: SafetyLayerApp) -> None:
    c = app.config
    host = c.listen_host if c.listen_host not in ("", "0.0.0.0") else "0.0.0.0 (all interfaces)"
    token = "CONTROLLER_TOKEN" if c.controller_token else "learned from the agent's first request"
    if c.agent_facing_token:
        token += "; the agents must use the agent key, the datacenter token is refused"
    lines = [
        f"Safety layer {__version__} - {c.mode.upper()} mode",
        f"  listening on  {host}:{app.server.server_address[1]}   <- point the agent's AGENT_BASE_URL here",
    ]
    if c.zones:
        lines = [
            lines[0],
            f"  listening on  {host}",
            f"  agents        {len(c.zones)}, each sees and commands only its own racks",
        ]
        for gateway, server in zip(app.gateways, app.servers):
            lines.append(
                f"  {gateway.agent:<13} port {server.server_address[1]} -> racks {gateway.zone.describe()}"
                f"   (AGENT_BASE_URL=http://<this PC's IP>:{server.server_address[1]})"
            )
    lines += [
        f"  controller    {c.controller_url}",
        f"  token         {token}",
        "  decisions     only on the agent's commands: forward, modify minimally, or block",
        f"  logs          {app.run_dir}",
    ]
    if c.mode == "shadow":
        lines.append("  SHADOW MODE: every command is forwarded unchanged; decisions are only logged. Not for safety runs.")
    for line in lines:
        log.info(line)


def run() -> int:
    try:
        config = Config.from_env()
    except ConfigError as exc:
        print(f"configuration error: {exc}", file=sys.stderr)
        return 2
    run_dir = new_run_dir(config.log_dir)
    setup_console_logging(run_dir)
    try:
        app = SafetyLayerApp(config, run_dir)
    except OSError as exc:
        log.error("cannot listen on %s:%s: %s", config.listen_host, config.listen_port, exc)
        return 1
    stop = threading.Event()

    def _on_signal(signum: int, frame: Any) -> None:  # noqa: ARG001 - signal handler signature
        stop.set()

    signal.signal(signal.SIGINT, _on_signal)
    signal.signal(signal.SIGTERM, _on_signal)
    _banner(app)
    app.start()
    try:
        while not stop.wait(1.0):
            pass
    finally:
        log.info("stopping")
        app.stop()
    return 0
