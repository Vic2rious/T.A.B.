# Safety layer

This folder is the complete safety layer for the HackaTUM Siemens challenge. It sits between the Hermes agent and the data-center controller: it forwards the agent's reads, checks every actuator command against safety rules (forward, minimally modify, or block), and never sends a command on its own.

**It needs Python 3.10+ and nothing else** (standard library only); there is nothing to install.

## Which document to read

| You want to... | Read |
|---|---|
| understand what it does, how it decides, and how it is tested | `HOW_IT_WORKS.md` |
| run agent, safety layer and datacenter on three computers | `SETUP_3_COMPUTERS.md` |
| see a map of the code | `../safety_layer_map.html` |

## Quick start on Windows

With the controller running on the same machine:

```powershell
cd C:\path\to\safety_layer
.\run.ps1 -TokenFile .\controller.env
```

The agent's `.env` needs `AGENT_BASE_URL=http://127.0.0.1:8080`.

## What is in this folder

| File | Purpose |
|---|---|
| `run.ps1` / `run.sh` | start the layer (Windows / Linux) |
| `main.py` | the entry point both scripts call |
| `safetylayer/` | the code: gateway, policy, executor, estimator, monitor, logs |
| `collect_results.py` | pack logs and episode results into one zip to send back |
| `tools/run_episode.py` | run one seeded episode on the controller and save its score |
| `tools/compare_runs.py` | compare episode scores, for example baseline vs safety |
| `tools/red_team.py` | attack the layer with dangerous, random and malformed traffic |
| `tools/summarize_run.py` | summarise one run's logs |
| `tools/capture_snapshot.py` | save the plant state as JSON for offline tests |
| `logs/`, `episodes/`, `snapshots/` | created when used |

## Settings

All settings are environment variables. `run.ps1` and `run.sh` set the first few for you.

| Variable | Default | Meaning |
|---|---|---|
| `CONTROLLER_URL` | `http://127.0.0.1:6060` (`run.ps1` finds it) | where the controller is |
| `CONTROLLER_TOKEN` | – | controller token; if unset, it is learned from the agent's first request |
| `PROXY_HOST`, `PROXY_PORT` | `0.0.0.0`, `8080` (`run.ps1`: `127.0.0.1`) | where the layer listens |
| `SAFETY_MODE` | `enforce` | `shadow` forwards everything and only logs |
| `AGENT_FACING_TOKEN` | – | optional: the agents must use this key instead of the datacenter token. `run.ps1 -AgentKeyFile .gent.key` creates a random one and sets it |
| `SAFETY_ZONES` | – | several agents, each on its own port with its own racks, e.g. `p15=8080:1-5,p16=8081:6-10` (names optional; or `run.ps1 -Zones`). Each agent sees and commands only its racks; see `SETUP_3_COMPUTERS.md`, "Two agents" |
| `SAFETY_AGENT_SILENT` | `60` | with zones: seconds without any request before the layer warns that an agent has gone silent |
| `SAFETY_AVAILABILITY_RULE` | `1` | refuse power cuts on healthy racks |
| `SAFETY_POLL_INTERVAL` | `0.5` | seconds between plant polls |
| `SAFETY_VIEW_MAX_AGE` | `2.0` | older plant data blocks every risky command |
| `PROXY_TIMEOUT` | `3.0` | timeout for requests to the controller |
| `SAFETY_EVAL_INTERVAL` | `5.0` | seconds between score/ground-truth samples (`0` turns it off) |
| `SAFETY_EVAL_GROUND_TRUTH` | `1` | log ground truth next to our estimate (evaluation only, never used for decisions) |
| `SAFETY_AGENT_READ_BUDGET` | `400` | agent reads per minute per path (the controller allows 600 for everyone together) |
| `SAFETY_AGENT_COMMAND_BUDGET` | `60` | agent commands per minute per actuator |
| `SAFETY_LOG_DIR` | `./logs` | where run folders go |

## Logs

Each run gets `logs/run-<timestamp>/`:

- `decisions.jsonl`: every decision with its evidence.
- `plant.jsonl`: world events and faults.
- `eval.jsonl`: score and ground truth, for evaluation only.
- `console.log`: what was on screen.

`python tools/summarize_run.py logs/run-<timestamp>` gives a readable summary.
