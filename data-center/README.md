# Data center

The data center laptop in the T.A.B. architecture. It runs the challenge's simulated data center (controller and dashboard) and accepts connections from one machine only: the proxy.

```
Agent A (racks 1–5) ─┐
                     ├─► Proxy (verification layer) ─► Data center: controller :6060
Agent B (racks 6–10) ┘                                  dashboard (local only)
```

> **Not included:** the simulation itself is HACK@TUM 2026 challenge material by Siemens AG, and its license does not allow publishing it. The `.env` holding the controller key is never committed either. This folder contains only our own setup notes and tools.

## Running it

Needs the challenge's Datacenter package, extracted, with a Python virtual environment for its requirements.

```powershell
cd <Datacenter package>
.\.dc\Scripts\Activate.ps1                      # the package's virtual environment
cd datacenter\code\local-deploy
./start.ps1 -ControllerHost <this laptop's Wi-Fi address>
./status.ps1
./stop.ps1
```

- **First start** creates `local-deploy\.env` with a random `CONTROLLER_AUTH_TOKEN`. Only the proxy should get it.
- **`-ControllerHost`** makes the controller reachable from the proxy; without it the controller only listens on this laptop. `start.ps1` remembers the address in the PowerShell session (`$env:CONTROLLER_HOST`), so after the Wi-Fi address changes, use a fresh terminal or pass the new address.
- **Challenge mode is on by default:** the controller's own safety rules are switched off, so every command it receives is applied. Safety has to come from the proxy.
- **Start and stop from one terminal only.** Two starts at the same moment can leave two controllers on the same port.

### Settings we use (`local-deploy\.env`)

| Setting | Value | Why |
|---|---|---|
| `CONTROLLER_AUTH_TOKEN` | generated | The controller key. Give it to the proxy only. |
| `SIMULATION_TICK_HZ` | `0.2` | An agent needs about 35 s per rack. At 0.2 ticks per second it sees a fire 2–3 times before flashover; at the default 1.0 it usually arrives too late. |

Useful for controlled tests: `SIMULATION_EVENTS_ENABLED=0` (no random fires or occupants), `SIMULATION_SEED` (repeatable runs), `SIMULATION_OCCUPANCY_SCALE` and `SIMULATION_IGNITION_SCALE` (more people or fires), `SIMULATION_REALISM_PROFILE` (`conservative`, `realistic`, `harsh`).

## Network and access

We run all devices on a phone hotspot. Addresses can change when a device reconnects, so check them with `ipconfig` before each session.

**Firewall:** in an Administrator PowerShell, allow the controller port only from the proxy:

```powershell
.\scripts\firewall-proxy-only.ps1 -ProxyIp <proxy address>     # create or update the rule
.\scripts\firewall-proxy-only.ps1 -Undo                        # remove it again
```

The script also switches off Windows' blanket `python.exe` allow rules, which appear after clicking "Allow" on a firewall prompt and let any device on the network reach any Python server on this laptop.

**Rotating the controller key:** generate a new key with `python -c "import secrets; print(secrets.token_urlsafe(32))"`, put it in `.env` as `CONTROLLER_AUTH_TOKEN`, restart with `./stop.ps1` and `./start.ps1 -ControllerHost <address>`, and give it to the proxy only. A restart also resets the simulation.

## Tools

### `scripts/datacenter-tools.ps1`

PowerShell helpers for watching and steering the simulation. Run them from `local-deploy`, where they read the key from `.env`; the key stays in the session and is never printed.

```powershell
. <repo>\data-center\scripts\datacenter-tools.ps1
Connect-Datacenter -BaseUrl http://<controller address>:6060
Get-DcScore                      # safety, hardware and combined score
Watch-DcScore                    # the same, refreshed every 5 s (Ctrl+C to stop)
Get-DcDoorLocks                  # which doors are locked
Unlock-DcDoors                   # unlock every rack
Set-DcTickRate 0.2               # change simulation speed without a restart
Start-DcScoredRun -Scenario occupied_fire -Seed 42 -Ticks 300
Invoke-DcSim /simulation/ignite @{ rack_id = 5; electrical = $true }                    # start a fire
Invoke-DcSim /simulate/update @{ sensor_name = "rack3-bottom-proximity"; value = 1 }    # put a person in rack 3
```

### `scripts/make_run_report.py`

Turns a run into a report the whole team can read: score, fires per rack, how quickly the agents reacted, how often each agent revisits its racks, and commands the controller's built-in safety rules would have refused.

```powershell
python scripts\make_run_report.py <local-deploy folder> http://<controller address>:6060 <output folder> [run-name]
```

Run it **before** stopping the data center. Fires, occupants and the score live only in the controller's memory; afterwards the report covers commands only. The report never contains the key, but it includes raw run logs, so keep the output out of this repository (`.gitignore` covers it).
