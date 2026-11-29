# T.A.B. proxy: the safety layer

The verification layer between the AI agents and the data center. Agents talk to it exactly as they would to the controller. It forwards their reads (each agent sees only its own racks), and checks every actuator command against the live plant state: forward it, modify it minimally with fixed safety steps on the same rack, or block it with a reason. It never sends a command without an agent command, and every decision is logged with its rule and evidence.

Python 3.10+ only, standard library, nothing to install.

## Start it (Windows PowerShell)

```powershell
cd proxy\safety_layer
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
Set-Content -Path .\controller.env -Value "CONTROLLER_AUTH_TOKEN=<datacenter token>" -Encoding ascii
.\run.ps1 -ControllerUrl "http://<DATACENTER-IP>:6060" -ListenHost 0.0.0.0 -TokenFile .\controller.env -Zones "p15=8080:1-4,p16=8081:5-10" -AgentKeyFile .\agent.key
```

- `-Zones`: agent p15 connects to port 8080 and handles racks 1-4, p16 to 8081 for racks 5-10.
- `-AgentKeyFile`: on the first start a random agent key is created in `agent.key`. The agents put it in `AGENT_TOKEN`; the layer swaps in the real datacenter token.
- `controller.env` and `agent.key` hold secrets and are ignored by git. Never commit them.
- Logs go to `safety_layer/logs/run-<time>/`; `python collect_results.py` zips the newest run.

## Tests

```powershell
cd proxy\safety_layer
python -B -m unittest discover -s ..\tests
```

## Read more

- `safety_layer_map.html`: the map of the code (open in a browser).
- `safety_layer/HOW_IT_WORKS.md`: how it decides, in plain language.
- `safety_layer/SETUP_3_COMPUTERS.md`: the multi-laptop setup, including two agents and the agent key.
