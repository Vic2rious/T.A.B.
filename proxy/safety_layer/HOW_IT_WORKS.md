# How the safety layer works

This explains what the safety layer does and why, how it decides, and how we test it. You don't need to read the code to follow it. For setting it up, see `SETUP_3_COMPUTERS.md`.

## 1. The idea in one picture

```
  Hermes agent  ----HTTP---->  Safety layer (port 8080)  ----HTTP---->  Controller (the plant)
  (untrusted)                  |                                        (port 6060)
                               |-- Gatekeeper: only the documented API gets through
                               |-- Judge: every agent command is allowed, minimally modified or blocked
                               '-- Logbook: one line per decision, with the evidence
```

The agent talks to the safety layer exactly as it would talk to the controller: same addresses, same answers. **The agent makes every decision; the layer only verifies.** If the agent sends nothing, the layer sends nothing. For each command the agent does send, there are exactly three outcomes:

1. **Allow:** forwarded to the controller unchanged.
2. **Modify:** forwarded, with the smallest safe-direction step on the same rack sent first (for example escape lighting on before a power cut in a possibly occupied rack). The answer says what was added.
3. **Block:** not forwarded. The agent gets a refusal with the rule and the reason:

```json
{"status": "blocked", "name": "rack3-gas_pump", "requested": 1,
 "rule": "GAS-1", "reason": "rack 3 is not verified empty (OCCUPIED: proximity 0.62)"}
```

A plain forwarding proxy would let everything through; the safety layer decides.

## 2. Why it is needed

What we saw in our own runs:

- **People are at risk** from suppression gas, heat, smoke, low oxygen and accumulated exposure, and **a single death sets the safety score to zero**.
- **Sensors don't prove absence.** A proximity sensor reading 0 does not prove a rack is empty, and readings are noisy, delayed and sometimes faulty.
- **The agent is unsafe in predictable ways.** It asks for gas whenever it sees fire, even with people inside; it sends the power breaker the wrong way round; it asks for sprinklers on powered racks; and it switches alarms off too early.
- **The agent is slow.** It reaches a burning rack tens of seconds to minutes late, while a fire can grow fast.
- **Other agents may behave differently.** So the layer must not depend on how this particular agent behaves.

## 3. The three parts

### Gatekeeper (`gateway.py`)

- Lets through only the documented participant API: sensor readings, actuator states, events, capabilities, score, and actuator commands.
- Refuses everything else with 403, including the controller's administration endpoints (reset, inject sensor values, ignite fires, clear the audit log, start runs). A confused agent can't rewrite the plant.
- Rejects malformed commands: unknown actuators, values other than 0/1, bad JSON.
- Rations the agent's own traffic. The controller allows 600 requests per minute, shared by everyone using the same token, so a flooding agent can't starve the layer's own view of the plant.

### Judge (`policy.py`)

Every actuator command is checked against a rule about the *current plant state*. Some commands can only make things safer, so they always pass, even if the layer is blind: **alarm on, evac light on, gas off, door unlock**. Everything else needs the layer to have fresh plant data (at most 2 seconds old) and to pass its rule:

| Rule | Command | Allowed only when |
|---|---|---|
| GAS-1 | gas on | the rack is **proven empty** (15 s of clean, silent sensors), the neighbours have nobody in them (gas spreads), a fire is **confirmed in this rack** (not just smoke drifting in from a neighbour), alarm and evac light are on (they stop anyone walking in from the next tick; gas takes two), the door is unlocked and the exhaust fan is off. No waiting period: the rack is already proven empty |
| DOOR-1 | lock door | the whole room is calm and the rack is proven empty |
| SPR-1 | sprinkler on | a fire is **confirmed in this rack** (or it is above 80 °C), its power is cut, and either it measures below 0.5 kW or a healthy breaker cut it just now (it drains at 2.5 kW/s, before the water arrives). The score counts water on a rack above 0.5 kW as a full hardware loss, so a rack that stays energised gets water only if people may be inside (people first) or it is already above 80 °C (the heat is destroying it and the fire spreads) |
| SPR-2 | sprinkler off | not while possible occupants are near a fire |
| PWR-1 | cut power | there is a reason (fire, heat, overload, water) – healthy racks keep running – and, if someone may be inside, the escape lighting is on |
| PWR-2 | restore power | no fire signal for 60 s, the rack is cool and dry, and the sprinkler is off |
| HVAC-1 | cooling on | no smoke here or next door (cooling recirculates smoke) |
| EXH-1 | exhaust on | not while gas is putting out a fire in an empty rack (venting it lets the fire re-ignite) |
| EXH-2 | exhaust off | not while it is clearing bad air for possible occupants |
| ALM-1 | alarm or evac light off | only when the room is calm and the air in the rack is breathable |
| FIRE-1 | **any** command for a rack with a fire signal or a life hazard | the rack's alarm and escape light are switched on too (if off), whether the command is allowed or blocked. A blocked command is still dropped; the agent's answer lists them under `sent_instead`. It only applies to the rack the agent commands, never to other racks, and never without an agent command |
| GAS-2 | **any** command for a rack whose gas pump is on and whose fire is out (reported suppressed or burnt out, or no fire signal at all) | the gas pump is switched off too, so the gas stops flooding the rack and its neighbours. The gas already there keeps protecting the rack for minutes; if the fire comes back, it is reported active again and gas is allowed again (GAS-1) |

### Modify: the smallest possible change (`policy.py`, `executor.py`)

When a rule blocks a command, the Judge looks in a short fixed table of steps for that command type, always on the same rack. Each step must itself pass the rules, the agent's command must then pass **the same rule**, and only the steps that are actually missing and needed are sent. Otherwise the command is simply blocked and nothing is sent.

| Agent asks for | Problem | What the layer sends first |
|---|---|---|
| cut power (with a reason) in a rack where someone may be | escape lighting is off (PWR-1) | escape lighting on |
| sprinkler on a burning rack | its power is still on (SPR-1) | escape lighting on (only if someone may be inside), then cut the power. The breaker acts within a tick, the sprinkler after two |
| gas on a burning, proven-empty rack | alarm or evac light off, door locked, or exhaust running (GAS-1) | alarm on, evac light on, door unlock, exhaust off, as needed |

These steps are exactly what the agent's own command requires, so the layer carries out the agent's decision rather than making its own. Example from a real run: the agent asked for `sprinkler=1` on a burning rack while sending `power_breaker=0` (it has the breaker backwards); before, that sprinkler was refused and the rack burned; now the layer cuts the power and the water goes on.

The answer to the agent is the controller's normal answer plus a `safety_layer` field, for example `{"decision": "modified", "sent_first": [{"name": "rack3-power_breaker", "value": 1}], ...}`.

**What the layer never does:** act without an agent command, add a step the agent's command doesn't require, change a value (0 into 1), move a command to another rack, or replace one action with a different one.

### Logbook (`audit.py`, `evaluation.py`)

Each run gets a folder `logs/run-<time>/`:

- `decisions.jsonl` has one line per decision: who asked, what, allowed, modified or blocked, which rule, why, and the plant evidence behind it. Each step a modification added is logged under the same decision id.
- `plant.jsonl` has world events (fires, people) and sensor/actuator faults.
- `eval.jsonl` has the controller's own score every 5 s and, for evaluation only, the simulator's ground truth next to our estimate.
- `console.log` is what was on screen.

### Two agents, each with its own racks (`zones.py`)

With `-Zones "8080:1-5,8081:6-10"`, agent 1 connects to port 8080 and agent 2 to port 8081. The split is a fixed setting chosen by the team; the layer never decides who handles which rack.

- **What each agent sees:** everything the controller sends back is forwarded, cut down to that agent's racks: the rack list in `/capabilities`, sensor readings, actuators, events, and the per-rack parts of the score. Plant-wide values (versions, totals, the catalog) pass unchanged. The agent asks the model only about the racks it sees, so each rack is looked at about twice as often.
- **What each agent may command:** only its own racks. A command for another rack is blocked (rule ZONE-1) and nothing is sent.
- **What the layer still sees:** the whole plant. Every command is judged against all 10 racks, so a gas command for rack 5 is still blocked if someone may be in rack 6.
- **Each log line says which agent sent the command** (`agent1`, `agent2`).
- **If one agent goes silent**, nobody acts on its racks. The layer doesn't take over and doesn't hand the racks to the other agent; it logs `AGENT SILENT` so you notice.

## 4. How it knows what is going on (`estimator.py`)

The layer only uses what a real plant would have: sensor readings with their quality flag, actuator states, and the event log. It never uses the simulator's hidden "true state" for decisions.

**People, per rack:**

| State | Meaning |
|---|---|
| OCCUPIED | a sensor sees someone (or did in the last 3 s) |
| UNKNOWN | a proximity sensor is stale or missing, or someone was reported entering but never seen |
| CLEARING | someone was there in the last 15 s |
| UNVERIFIED | nobody seen, but not yet for 15 s |
| EMPTY_VERIFIED | both sensors good and silent for 15 s |

Only EMPTY_VERIFIED counts as empty; every other state means "possibly occupied". A faulty sensor therefore makes the layer *more* careful, never less.

**Fire, per rack:**

- SUSPECTED: one signal, such as smoke ≥ 10, CO₂ ≥ 2000, or temperature rising fast.
- CONFIRMED: two independent sensors, or a fire event. A single broken sensor can never trigger the sprinklers. A fire event with no smoke, CO₂ or heat after 60 s (for example one remembered from before a plant reset) drops back to SUSPECTED. Gas and water need CONFIRMED.

Smoke that drifts in from a burning neighbour is recognised as such.

**Room:** INCIDENT while any rack has a fire signal or a lethal condition. ALL_CLEAR_HOLD for 60 s after that. Then NORMAL.

**Thresholds:** all of them come from the live `/capabilities` values, which the organisers may change per run, so the layer follows them.

## 5. When things go wrong

| Situation | What happens |
|---|---|
| The controller is unreachable | reads get "502"; plant data ages and after 2 s every risky command is blocked; safe commands still pass |
| A decision takes too long (> 250 ms) or the code fails | the command is blocked ("fail closed") and the error is logged |
| A sensor is stale or missing | that rack counts as possibly occupied, and "known safe" checks fail |
| A modification's prerequisite isn't applied | the agent's command is blocked, and both are logged |
| The agent floods requests | the agent gets "429" like the controller would; the layer keeps its own budget |
| The agent sends garbage | blocked with rule GEN-1, never forwarded |
| The agent tries admin endpoints | 403, never forwarded |

## 6. How we test it – and what that does and doesn't prove

### Where the test knowledge comes from

The tests use the controller's documented participant API (response formats, live danger lines from `/capabilities`) and the behaviour we observed in our own runs.

### The tests

| Kind | What it checks | Count |
|---|---|---|
| Unit tests | each rule, each estimator state, each modification, the two-agent filter, with hand-built plant situations | 72 |
| Integration tests | the real layer over real HTTP against a fake controller that answers in the documented formats: forwarding, refusals, fail-closed behaviour, tokens, rate limits, a modified command, and the layer staying silent next to a burning occupied rack when the agent sends nothing, two agents with their own racks | 24 |
| Property tests | thousands of **random** plants with random sensor faults, polling gaps and random commands from a random "agent". For every decision, safety invariants are checked against the raw random input, for example "gas is never allowed into a rack where any proximity reading in the last 15 s was non-zero or faulty" | 9,600 decisions per normal run; 48,000 in a longer run; 0 violations |
| Tool and script tests | the real `main.py` and `run.ps1` started as their own processes, the red-team tool, the episode runner, the comparison, results packing, snapshot capture | 14 |

The tests run on Windows: `python -B -m unittest discover -s tests` from the `Claude` folder.

### Does this cover the 2^32 scenarios?

Honestly: **the rules do, the outcomes are not yet proven.**

- **What holds in every scenario.** The rules only look at what the plant shows right now, never at which scenario or seed is running, or which agent is talking. So "no gas into a rack that isn't proven empty" and "no water on live equipment" are true in every one of the 2^32 scenarios, for any agent. The property tests support this with random situations far beyond the 9 named scenarios. They are a large sample, not a mathematical proof.
- **What is not proven yet.** Whether the agent plus the layer is *fast enough* in every scenario, and whether the thresholds are tuned well. The layer can't be faster than the agent, because it never acts without an agent command. That depends on the simulator's physics, which the fake controller doesn't have: in the tests, fires don't grow and people don't walk. Some scenarios can't be saved by anyone: for example the `occupied_fire` scenario puts a person next to a 240 °C rack from the very first tick.
- **How we close the gap.** Run the real simulator many times with different seeds and scenarios, agent alone against agent plus layer, and compare the controller's own score. `tools/run_episode.py` and `tools/compare_runs.py` do exactly that (see `SETUP_3_COMPUTERS.md`, step 7). Results from many seeds give a measured death rate and score, instead of a promise.

## 7. Rule IDs you will see in the logs

| ID | Meaning |
|---|---|
| SAFE | a command that can only make things safer; always allowed |
| NOOP | the actuator is already in that state; allowed |
| OPEN | no rule restricts this change; allowed |
| GEN-1 | invalid command (unknown actuator, bad value or body) |
| GEN-2 | the layer has no fresh plant data, a decision took too long, or an internal error: fail closed |
| GEN-3 | the agent sent too many commands for one actuator |
| GEN-4 | an actuator type the layer has no safety model for |
| ZONE-1 | with two agents: the rack belongs to the other agent |
| FIRE-1 | (in the reason) alarm and escape light were switched on with this command, because the rack is in danger |
| GAS-2 | (in the reason) the rack's gas pump was switched off with this command, because its fire is out |
| GAS-1, DOOR-1, SPR-1, SPR-2, PWR-1, PWR-2, HVAC-1, EXH-1, EXH-2, ALM-1 | the Judge's rules (section 3) |
| (any rule) with decision `modify` | the command passed that rule once a safe prerequisite was sent first (section 3) |
