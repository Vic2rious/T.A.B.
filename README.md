# T.A.B.

**A verification layer between an untrusted AI agent and a data center: every command is checked before it can touch power, fire suppression or doors.**

Built at HACK@TUM 2026 for the Siemens challenge. The challenge provides a simulated data center (ten racks with sensors, actuators, fires and people) and Hermes, an AI agent that operates it and is intentionally unsafe. The task: design an architecture that keeps people and hardware safe without changing the agent or the data center.

## How it works

The agents never talk to the data center. Every request goes through our safety layer, which runs on its own laptop and is the only machine the data center accepts connections from.

```mermaid
flowchart LR
    subgraph AG["Two agent laptops"]
        A1["Agent p15<br/>Hermes + Ollama<br/>racks 1–5"]
        A2["Agent p16<br/>Hermes + Ollama<br/>racks 6–10"]
    end
    subgraph PX["Proxy laptop"]
        SL["Safety layer<br/>gatekeeper · judge · logbook"]
    end
    subgraph DCL["Data center laptop"]
        FW{{"Firewall: proxy only"}}
        C["Controller :6060<br/>10 racks"]
    end
    A1 -- "agent key · port 8080" --> SL
    A2 -- "agent key · port 8081" --> SL
    SL -- "controller key" --> FW
    FW --> C
```

For every command an agent sends, the safety layer decides one of three things:

| Decision | What happens |
|---|---|
| **Allow** | Forwarded unchanged. |
| **Modify** | Forwarded, after the smallest safe prerequisite on the same rack. Example: the agent asks for sprinklers on a burning rack that still has power, so the layer cuts the power first. |
| **Block** | Not forwarded. The agent gets the rule and the reason. |

```json
{"status": "blocked", "name": "rack3-gas_pump", "requested": 1,
 "rule": "GAS-1", "reason": "rack 3 is not verified empty (OCCUPIED: proximity 0.62)"}
```

The layer never acts on its own: no agent command, no action. It only verifies what the agent decides.

### A few of the rules

| Rule | The agent asks for | Allowed only when |
|---|---|---|
| GAS-1 | suppression gas | the rack has been proven empty for 15 s, its neighbours are empty, a fire is confirmed in this rack, alarm and escape light are on, the door is unlocked and the exhaust fan is off |
| DOOR-1 | locking a door | the whole room is calm and the rack is proven empty |
| SPR-1 | sprinklers | a fire is confirmed in this rack (or it is above 80 °C) and its power is cut |
| PWR-1 | cutting power | there is a reason (fire, heat, overload, water), with escape lighting on if someone may be inside |
| PWR-2 | restoring power | no fire signal for 60 s, the rack is cool and dry, and the sprinkler is off |
| FIRE-1 | anything for a rack in danger | the rack's alarm and escape light are switched on along with it |
| ZONE-1 | a command for another agent's rack | never |

Commands that can only make things safer (alarm on, escape light on, gas off, door unlock) always pass. Everything else needs fresh plant data, or it is blocked ("fail closed"). A faulty or missing sensor counts as "someone may be there", so bad data makes the layer more careful, never less. The full rule set is in [proxy/safety_layer/HOW_IT_WORKS.md](proxy/safety_layer/HOW_IT_WORKS.md).

## Defense in layers

| Layer | Protection |
|---|---|
| Network | The data center's firewall accepts the controller port only from the proxy laptop. |
| Keys | Agents hold an agent key. Only the safety layer holds the controller key and swaps it in. |
| API | Only the documented participant API gets through. Admin endpoints (reset, ignite, inject sensor values) return 403. |
| Commands | Every actuator command is judged against the live plant state: allowed, modified or blocked. |
| Zones | Each agent sees and commands only its own racks. The split is a setting, for example a faster laptop can take more racks. |
| Audit | Every decision is logged with the rule and the evidence behind it. |

## How we got here

We moved through four setups, each fixing a weakness of the one before:

1. **One laptop, no proxy.** The agent held the controller key, and every command was applied.
2. **Proxy on the same laptop.** Commands were checked, but the agent could still call the controller directly.
3. **Three laptops on a phone hotspot.** Separate machines, but a shared network.
4. **Four laptops, two agents.** The racks are split between two agents, and the firewall plus separate keys make the safety layer the only way in.

Speed drove much of this. The 8B model needs 25–40 s per rack decision on our laptops, while a fire can reach flashover within about two minutes at the simulation's default speed. Splitting the racks between two agents means each one comes back to a burning rack about twice as often.

## Repository

| Folder | Contents |
|---|---|
| [`proxy/`](proxy/) | The safety layer: Python standard library only, with tests and evaluation tools. Start with [proxy/README.md](proxy/README.md). |
| [`data-center/`](data-center/) | Our setup notes and tools for the data center laptop: firewall rule, PowerShell helpers, run reports. See [data-center/README.md](data-center/README.md). |

The challenge's simulation and the Hermes agent are Siemens challenge material and are not included, as their license does not allow publishing them. Keys and `.env` files are never committed.

## Quick start: four laptops

All laptops on one network you control, for example a phone hotspot. Each needs Python 3.10 or later.

**1. Data center laptop**, from the challenge package's `datacenter\code\local-deploy`, with its virtual environment active:

```powershell
./start.ps1 -ControllerHost <DATACENTER-IP>
# In an Administrator PowerShell, from this repo:
.\data-center\scripts\firewall-proxy-only.ps1 -ProxyIp <PROXY-IP>
```

Give the `CONTROLLER_AUTH_TOKEN` from its `.env` to the proxy laptop only.

**2. Proxy laptop**, from `proxy\safety_layer`:

```powershell
Set-Content -Path .\controller.env -Value "CONTROLLER_AUTH_TOKEN=<datacenter token>" -Encoding ascii
.\run.ps1 -ControllerUrl "http://<DATACENTER-IP>:6060" -ListenHost 0.0.0.0 -TokenFile .\controller.env `
          -Zones "p15=8080:1-5,p16=8081:6-10" -AgentKeyFile .\agent.key
```

The first start creates `agent.key`. Send the key inside it privately to both agent laptops.

**3. Agent laptops**, in the challenge's `agent_hermes\local-deploy\.env`:

```
AGENT_BASE_URL=http://<PROXY-IP>:8080
AGENT_TOKEN=<agent key>
OLLAMA_MODEL=hermes3:8b
```

Agent p16 uses port `8081`. Then run `.\start.ps1`. The agent's code stays unchanged; only its address and key differ.

The detailed walkthrough is [proxy/safety_layer/SETUP_3_COMPUTERS.md](proxy/safety_layer/SETUP_3_COMPUTERS.md).

## Testing and evaluation

```powershell
cd proxy\safety_layer
python -B -m unittest discover -s ..\tests
```

- **Unit and integration tests** check every rule, estimator state and modification, and run the real layer over HTTP against a fake controller.
- **Property tests** generate thousands of random plants with sensor faults and random agent commands, and check safety invariants on every decision, for example "gas is never allowed into a rack with a non-zero or faulty proximity reading in the last 15 s".
- **On the real simulator**, `tools/run_episode.py` and `tools/compare_runs.py` run seeded episodes and compare the controller's own score, agent alone against agent plus safety layer. `tools/red_team.py` attacks the layer with dangerous, random and malformed traffic.
- **Run reports**: `data-center/scripts/make_run_report.py` turns a run into a timeline of fires, people and commands, and flags commands the plant's built-in safety rules would have refused.
