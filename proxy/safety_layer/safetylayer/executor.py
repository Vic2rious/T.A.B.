"""The single path every agent command takes: decide, forward, log.

Only commands the agent sent arrive here; the layer never creates commands on
its own. Each one is allowed (forwarded unchanged), modified (a minimal
safe-direction prerequisite is sent first, then the agent's command) or
blocked (not forwarded; the agent gets the rule and the reason).

One lock covers deciding and forwarding together, so two commands are never
judged against a plant state that the other one is about to change. Commands
that were just forwarded are remembered (the "overlay") until the next poll
shows them, so the next decision already sees them.
"""

from __future__ import annotations

import json
import logging
import threading
import time
import traceback
from collections import Counter
from typing import Any, Callable

from .client import ControllerClient, Reply, TokenStore, UpstreamError, json_reply
from .config import Config
from .policy import Command, Decision, PolicyContext, evaluate

log = logging.getLogger("safety.executor")


def blocked_reply(
    actuator: str, requested: Any, rule: str, reason: str, decision_id: str, sent_instead: list | None = None
) -> Reply:
    """The documented refusal format, plus our rule id and decision id."""
    body: dict[str, Any] = {
        "status": "blocked",
        "name": actuator,
        "requested": requested,
        "reason": reason,
        "rule": rule,
        "decision_id": decision_id,
        "blocked_by": "safety_layer",
    }
    if sent_instead:
        body["sent_instead"] = sent_instead  # FIRE-1: alarm and escape light for the rack in danger
    return json_reply(200, body)


class CommandExecutor:
    def __init__(
        self,
        client: ControllerClient,
        monitor: Any,
        config: Config,
        audit: Any,
        tokens: TokenStore,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.client = client
        self.monitor = monitor
        self.config = config
        self.audit = audit
        self.tokens = tokens
        self.clock = clock
        self._lock = threading.Lock()  # decision + forwarding
        self._state_lock = threading.Lock()  # overlay, counters, ids
        self._overlay: dict[str, tuple[int, float]] = {}
        self._seq = 0
        self._counters: Counter = Counter()

    # -- shared state --------------------------------------------------------------------

    def _next_id(self) -> str:
        with self._state_lock:
            self._seq += 1
            return f"d-{self._seq:06d}"

    def context(self, view: Any, now: float) -> PolicyContext:
        with self._state_lock:
            overlay = dict(self._overlay)
        return PolicyContext(
            view=view,
            spec=self.monitor.spec(),
            th=self.monitor.thresholds(),
            now=now,
            overlay=overlay,
            availability_rule=self.config.availability_rule,
        )

    def status(self) -> dict[str, Any]:
        with self._state_lock:
            return {"decisions": dict(self._counters)}

    def _count(self, source: str, outcome: str, rule: str) -> None:
        with self._state_lock:
            self._counters[f"{source}:{outcome}:{rule}"] += 1

    # -- commands ------------------------------------------------------------------------

    def reject(
        self, actuator: str, requested: Any, rule: str, reason: str, source: str = "agent", agent: str = ""
    ) -> Reply:
        """Refuse a request that never became a valid command (bad name, bad value, rate limit)."""
        decision_id = self._next_id()
        self._count(source, "block", rule)
        self.audit.write(
            "command",
            decision_id=decision_id,
            source=source,
            agent=agent or None,
            actuator=actuator,
            requested=requested,
            decision="block",
            enforced=True,
            rule=rule,
            reason=reason,
        )
        log.warning("BLOCK %s %s=%r [%s] %s", agent or source, actuator, requested, rule, reason)
        return blocked_reply(actuator, requested, rule, reason, decision_id)

    def handle(self, cmd: Command, upstream_auth: str | None) -> Reply:
        with self._lock:
            return self._handle_locked(cmd, upstream_auth)

    def _handle_locked(self, cmd: Command, upstream_auth: str | None) -> Reply:
        start = self.clock()
        decision_id = self._next_id()
        view = self.monitor.view()
        ctx = self.context(view, start)
        try:
            decision = evaluate(cmd, ctx)
        except Exception as exc:  # noqa: BLE001 - any policy failure must fail closed
            log.error("policy error on %s: %s", cmd.actuator, traceback.format_exc())
            decision = Decision(False, "GEN-2", f"policy error ({type(exc).__name__}); failing closed")
        decide_s = self.clock() - start
        if decision.allow and decision.rule != "SAFE" and decide_s > self.config.decision_budget_s:
            decision = Decision(
                False,
                "GEN-2",
                f"decision took {decide_s * 1000:.0f} ms (budget {self.config.decision_budget_s * 1000:.0f} ms); "
                "failing closed",
                decision.evidence,
            )

        enforced = self.config.mode == "enforce"
        forward = decision.allow or not enforced
        # Shadow mode forwards the agent's command unchanged: it never adds a prerequisite.
        prerequisites = decision.prerequisites if enforced else ()
        record: dict[str, Any] = {
            "decision_id": decision_id,
            "source": cmd.source,
            "agent": cmd.agent or None,
            "actuator": cmd.actuator,
            "rack": cmd.rack_id,
            "type": cmd.kind,
            "requested": cmd.value,
            "decision": decision.outcome,
            "enforced": enforced,
            "rule": decision.rule,
            "reason": decision.reason,
            "evidence": dict(decision.evidence),
            "view_age_s": None if view is None else round(start - view.t, 3),
            "room_mode": None if view is None else view.room_mode,
            "decision_ms": round(decide_s * 1000, 3),
        }
        if decision.prerequisites:
            record["prerequisites"] = [
                self.monitor.spec().actuator(cmd.rack_id, kind) + f"={value}" for kind, value in decision.prerequisites
            ]
        self._count(cmd.source, decision.outcome, decision.rule)

        if not forward:
            sent: list[dict[str, Any]] = []
            if enforced and decision.prerequisites and upstream_auth:
                # FIRE-1 on a blocked command: the command is dropped, the warnings still go out.
                for kind, value in decision.prerequisites:
                    name = self.monitor.spec().actuator(cmd.rack_id, kind)
                    sent.append(self._forward_prerequisite(name, value, upstream_auth, decision_id))
                record["modification"] = sent
            record["total_ms"] = round((self.clock() - start) * 1000, 3)
            self._finish(record)
            instead = [{"name": a["actuator"], "value": a["value"]} for a in sent if a.get("result") == "applied"]
            return blocked_reply(cmd.actuator, cmd.value, decision.rule, decision.reason, decision_id, instead)

        if not upstream_auth:
            record["upstream"] = {"error": "no controller token known yet"}
            self._finish(record)
            return json_reply(
                503, {"error": "safety layer has no controller token yet; command not sent", "decision_id": decision_id}
            )

        added: list[dict[str, Any]] = []
        for kind, value in prerequisites:
            name = self.monitor.spec().actuator(cmd.rack_id, kind)
            outcome = self._forward_prerequisite(name, value, upstream_auth, decision_id)
            added.append(outcome)
            if outcome.get("result") != "applied":
                record["decision"] = "block"
                record["reason"] = f"prerequisite {name}={value} was not applied; the command is not sent ({decision.reason})"
                record["modification"] = added
                record["total_ms"] = round((self.clock() - start) * 1000, 3)
                self._finish(record)
                return blocked_reply(cmd.actuator, cmd.value, decision.rule, record["reason"], decision_id)
        if added:
            record["modification"] = added

        try:
            reply = self._post(cmd.actuator, cmd.value, upstream_auth)
        except UpstreamError as exc:
            record["upstream"] = {"error": str(exc)}
            record["total_ms"] = round((self.clock() - start) * 1000, 3)
            self._finish(record)
            return json_reply(
                504, {"error": f"controller unreachable ({exc}); command state unknown", "decision_id": decision_id}
            )

        body = reply.json()
        result = body.get("status") if isinstance(body, dict) else None
        record["upstream"] = {
            "status": reply.status,
            "result": result,
            "effective_value": body.get("effective_value") if isinstance(body, dict) else None,
            "reason": body.get("reason") if isinstance(body, dict) else None,
            "error": body.get("error") if isinstance(body, dict) else None,
        }
        record["total_ms"] = round((self.clock() - start) * 1000, 3)
        self._finish(record)
        if added and isinstance(body, dict):
            # Tell the agent what the layer changed, on top of the controller's own answer.
            body = dict(body)
            body["safety_layer"] = {
                "decision": "modified",
                "rule": decision.rule,
                "reason": decision.reason,
                "sent_first": [{"name": a["actuator"], "value": a["value"]} for a in added],
                "decision_id": decision_id,
            }
            return json_reply(reply.status, body)
        return reply

    def _post(self, actuator: str, value: int, upstream_auth: str) -> Reply:
        payload = json.dumps({"value": value}).encode("utf-8")
        reply = self.client.request(
            "POST",
            f"/actuator/{actuator}/command",
            auth=upstream_auth,
            body=payload,
            timeout=self.config.upstream_timeout_s,
        )
        body = reply.json()
        if reply.status == 200 and isinstance(body, dict) and body.get("status") == "applied":
            with self._state_lock:
                self._overlay[actuator] = (value, self.clock())
        return reply

    def _forward_prerequisite(self, actuator: str, value: int, upstream_auth: str, parent: str) -> dict[str, Any]:
        """Send one prerequisite of a modified agent command and log it under the parent decision."""
        outcome: dict[str, Any] = {"actuator": actuator, "value": value}
        try:
            reply = self._post(actuator, value, upstream_auth)
            body = reply.json()
            outcome["status"] = reply.status
            outcome["result"] = body.get("status") if isinstance(body, dict) else None
            if isinstance(body, dict) and body.get("reason"):
                outcome["reason"] = body.get("reason")
        except UpstreamError as exc:
            outcome["error"] = str(exc)
        self._count("modification", "allow" if outcome.get("result") == "applied" else "failed", "SAFE")
        self.audit.write("modification_step", parent_decision_id=parent, **outcome)
        log.info("MODIFY %s: sent %s=%s first -> %s", parent, actuator, value, outcome.get("result") or outcome.get("error"))
        return outcome

    def _finish(self, record: dict[str, Any]) -> None:
        self.audit.write("command", **record)
        if record["decision"] == "allow":
            verb, level = "ALLOW", logging.INFO
        elif record["decision"] == "modify":
            verb, level = ("MODIFY" if record["enforced"] else "WOULD-MODIFY"), logging.INFO
        elif record["enforced"]:
            verb, level = "BLOCK", logging.WARNING
        else:
            verb, level = "WOULD-BLOCK", logging.WARNING
        upstream = record.get("upstream") or {}
        suffix = ""
        if upstream.get("error"):
            suffix = f" -> upstream error: {upstream['error']}"
        elif upstream.get("result") and upstream.get("result") != "applied":
            suffix = f" -> controller says {upstream['result']}: {upstream.get('reason')}"
        log.log(
            level,
            "%s %s %s=%s [%s] %s%s",
            verb,
            record.get("agent") or record["source"],
            record["actuator"],
            record["requested"],
            record["rule"],
            record["reason"],
            suffix,
        )
