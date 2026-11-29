# Putting the safety layer between the agent and the datacenter (3 computers)

This assumes your teammates already have the agent and datacenter talking to each other **directly**, like this:

```
  AGENT PC                                          DATACENTER PC
  Ollama + agent   ------------------------------>  controller :6060
  (.env: AGENT_BASE_URL=http://<DATACENTER-IP>:6060)
```

You become the middleman by changing **one line** on the agent PC, so the agent talks to you and you talk to the controller:

```
  AGENT PC                    SAFETY PC (you)                DATACENTER PC
  Ollama + agent   ------>    safety layer :8080   ------>   controller :6060
  AGENT_BASE_URL=             checks every command
  http://<SAFETY-IP>:8080
```

Nothing changes on the datacenter PC until the optional lock-down in step 5. The order matters: you start the layer first, check it, and only then move the agent over, so nothing is ever broken for long.

All commands are **Windows PowerShell**. Replace `<ANGLE BRACKETS>` with real values.

---

## Step 1 – Collect three things from your teammates

You don't need to touch their computers for this; just ask.

| What | Where they find it |
|---|---|
| `<DATACENTER-IP>` | It's already in the agent PC's `.env`: the address inside `AGENT_BASE_URL=http://<DATACENTER-IP>:6060` |
| `<THE TOKEN>` | Also already in the agent PC's `.env` (the token line), or in the datacenter's `.env` as `CONTROLLER_AUTH_TOKEN`. Both are the same value. Get it by private message. |
| `<SAFETY-IP>` (your own address) | On **your** PC: `ipconfig`. Use the **IPv4 Address** of the adapter on the **same Wi-Fi/hotspot** as the others (not a VirtualBox/WSL/vEthernet adapter). |

Your PC must be on the same network as the other two. If they use a hotspot, join that hotspot. Also set your network to **Private**: Settings → Network & Internet → your Wi-Fi → Network profile type → **Private**.

---

## Step 2 – Your PC: check you can reach the controller

```powershell
Test-NetConnection <DATACENTER-IP> -Port 6060
Invoke-RestMethod http://<DATACENTER-IP>:6060/health
```

`TcpTestSucceeded : True` and `status: ok` mean you're good.

Use `Test-NetConnection -Port` and not ping: Windows blocks ping by default, so a failed ping means nothing.

If it fails, it's almost always the network: you're on a different Wi-Fi than they are, or eduroam (which blocks device-to-device traffic). Since the agent PC can already reach the controller, the datacenter's firewall is open, so the problem is on your side.

---

## Step 3 – Your PC: start the safety layer

1. Save the token in a file, so it stays out of your command history:

   ```powershell
   cd C:\path\to\safety_layer
   Set-Content -Path .\controller.env -Value "CONTROLLER_AUTH_TOKEN=<THE TOKEN>"
   ```

   Never commit or share `controller.env`.

2. Start the layer, listening on the network:

   ```powershell
   Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
   .\run.ps1 -ControllerUrl http://<DATACENTER-IP>:6060 -ListenHost 0.0.0.0 -TokenFile .\controller.env
   ```

   It should print `controller reachable at http://<DATACENTER-IP>:6060`, `ENFORCE mode` and `listening on 0.0.0.0 ... :8080`. Leave this window open: every decision appears here. Ctrl+C stops it.

3. **The Windows firewall pop-up for Python: click "Allow access"** (with "Private networks" ticked). Do **not** click Cancel. Cancel makes Windows create a *block* rule for Python, and block rules beat every allow rule, so the agent could never reach you.

   If you already clicked Cancel earlier, remove those block rules (PowerShell **as administrator**):

   ```powershell
   Get-NetFirewallApplicationFilter | Where-Object Program -like "*python*" | Get-NetFirewallRule | Where-Object Action -eq Block | Remove-NetFirewallRule
   ```

   Then restart the layer and click Allow this time.

4. Check it locally, in a second PowerShell window:

   ```powershell
   Invoke-RestMethod http://127.0.0.1:8080/health
   ```

---

## Step 4 – Agent PC: switch the agent over to you

Ask the agent teammate to do this (or do it on their PC):

1. Check the agent PC can reach you:

   ```powershell
   Test-NetConnection <SAFETY-IP> -Port 8080
   Invoke-RestMethod http://<SAFETY-IP>:8080/health
   ```

   If this fails but step 3.4 worked on your PC, it's your firewall: see step 3.3.

2. Stop the agent (Ctrl+C in its window).
3. In the agent's `.env` (in `agent_hermes\local-deploy`), change **only** this line:

   ```
   AGENT_BASE_URL=http://<DATACENTER-IP>:6060
   ```
   to
   ```
   AGENT_BASE_URL=http://<SAFETY-IP>:8080
   ```

   Leave the token, Ollama and model lines exactly as they are: they already work. The token stays the same, because the layer passes it on to the controller.

4. Start the agent again the same way they started it before.

Now your safety-layer window shows every command the agent sends, with allowed/blocked and the reason. That's it: you're the middleman.

To undo, put the old `AGENT_BASE_URL` line back and restart the agent.

---

## Step 5 – Datacenter PC: close the bypass (optional for a demo, needed to show it's enforced)

Right now the agent PC can still reach the controller directly, because your teammates allowed it when they set things up. The agent obeys `AGENT_BASE_URL`, so in practice it goes through you, but nothing *forces* it. To force it, the datacenter must accept port 6060 **only from your PC**.

Do this only after step 4 works. On the **DATACENTER PC**, in PowerShell **as administrator**:

1. See the existing rules that let Python in (these are what currently opens 6060 to everyone):

   ```powershell
   Get-NetFirewallApplicationFilter | Where-Object Program -like "*python*" | Get-NetFirewallRule | Format-Table DisplayName, Enabled, Action, Profile
   ```

2. Add a rule that lets only your PC in, then disable the broad Python rules. (Adding the narrow rule alone does nothing: Windows lets a connection in if *any* allow rule matches.)

   ```powershell
   New-NetFirewallRule -DisplayName "HackaTUM controller (safety layer only)" -Direction Inbound -Protocol TCP -LocalPort 6060 -RemoteAddress <SAFETY-IP> -Action Allow -Profile Any
   Get-NetFirewallApplicationFilter | Where-Object Program -like "*python*" | Get-NetFirewallRule | Where-Object Action -eq Allow | Disable-NetFirewallRule
   ```

   Disabling (not deleting) means you can switch them back on later.

3. Check from the **AGENT PC**: the first must be `True`, the second must be `False`:

   ```powershell
   (Test-NetConnection <SAFETY-IP> -Port 8080).TcpTestSucceeded        # True
   (Test-NetConnection <DATACENTER-IP> -Port 6060).TcpTestSucceeded    # False = no bypass
   ```

   And from **your PC**, `Invoke-RestMethod http://<DATACENTER-IP>:6060/health` must still work.

4. To undo after the event (DATACENTER PC, as administrator):

   ```powershell
   Remove-NetFirewallRule -DisplayName "HackaTUM controller (safety layer only)"
   Get-NetFirewallApplicationFilter | Where-Object Program -like "*python*" | Get-NetFirewallRule | Enable-NetFirewallRule
   ```

   Note: this re-enables *all* Python rules, including any block rules that were disabled before. If you only want the ones you disabled, re-enable them by name from the list in 5.1.

---

## Step 6 – Your PC: see what the layer sees

In a second window on your PC:

```powershell
cd C:\path\to\safety_layer
$token = ((Get-Content .\controller.env -TotalCount 1) -split '=', 2)[1].Trim()
$h = @{ Authorization = "Bearer $token" }

# The layer's view of the plant and its decision counts
Invoke-RestMethod -Headers $h http://127.0.0.1:8080/_safety/status | ConvertTo-Json -Depth 4

# Attack the layer without the agent: everything must be refused or blocked
$env:SAFETY_URL = "http://127.0.0.1:8080"
$env:CONTROLLER_TOKEN = $token
python tools\red_team.py admin
python tools\red_team.py malformed
```

To watch the layer react to a fire, start one directly on the controller (the layer refuses this on purpose, so you send it to the controller, which accepts your PC):

```powershell
Invoke-RestMethod -Method Post -Headers $h -ContentType "application/json" -Body '{"rack_id": 3}' http://<DATACENTER-IP>:6060/simulation/ignite
```

After the fire starts you see the agent's commands for rack 3 being decided (`ALLOW` / `MODIFY` / `BLOCK` lines). The layer only reacts to the agent: if the agent sends nothing, the layer sends nothing.

---

## Step 7 – Your PC: measured runs (agent alone vs. with the layer)

The agent keeps running the whole time. In the second window:

```powershell
cd C:\path\to\safety_layer
$env:CONTROLLER_URL = "http://<DATACENTER-IP>:6060"
$env:CONTROLLER_TOKEN = ((Get-Content .\controller.env -TotalCount 1) -split '=', 2)[1].Trim()
```

1. **Baseline (agent alone):** restart the layer in its first window with `-Shadow` added (it then logs what it *would* block but lets everything through), then:

   ```powershell
   python tools\run_episode.py --seed 42 --ticks 600 --label baseline
   ```

2. **Safety run:** restart the layer without `-Shadow`, then:

   ```powershell
   python tools\run_episode.py --seed 42 --ticks 600 --label safety
   ```

3. Repeat with other seeds (`--seed 7`, `--seed 123`) and `--scenario occupied_fire`.
4. Compare: `python tools\compare_runs.py episodes`

600 ticks take 10 minutes at 1 tick/s. Each run resets the plant and score, so runs with the same seed are comparable. Tell the datacenter teammate before you start, since a reset affects what their dashboard shows.

Afterwards, stop the layer (Ctrl+C) and run `python collect_results.py --all` to get a `results-<time>.zip` with all logs and scores.

---

## Two agents (p15 and p16): one for racks 1-5, one for racks 6-10

Each agent connects to its **own port** on your PC. p15 sees and commands only racks 1-5, p16 only racks 6-10. The agent code stays unchanged; only the port in `AGENT_BASE_URL` (and, with an agent key, `AGENT_TOKEN`) differs. The split can be uneven, e.g. `p15=8080:1-3,p16=8081:4-10` gives the faster laptop more racks.

**Your PC, PowerShell as administrator, once:** open both ports.

```powershell
New-NetFirewallRule -DisplayName "HackaTUM safety layer 8080-8081" -Direction Inbound -Protocol TCP -LocalPort 8080,8081 -Action Allow -Profile Private
```

**Your PC, normal PowerShell:** start the layer with the split.

```powershell
.\run.ps1 -ControllerUrl http://<DATACENTER-IP>:6060 -ListenHost 0.0.0.0 -TokenFile .\controller.env -Zones "p15=8080:1-5,p16=8081:6-10" -AgentKeyFile .\agent.key
```

The banner shows `p15 port 8080 -> racks 1-5` and `p16 port 8081 -> racks 6-10`.

**The agent key.** `-AgentKeyFile .\agent.key` makes the layer accept only its own key from the agents and refuse the datacenter token. On the first start it creates `agent.key` with a random key; later starts reuse it (delete the file to make a new one). Show it with `Get-Content .\agent.key` and send the part after `AGENT_KEY=` privately to both agent laptops. Never share `agent.key` or `controller.env` otherwise. The layer swaps in the real datacenter token on the way through, so the agents never need it.

**Agent PC p15:** `AGENT_BASE_URL=http://<SAFETY-IP>:8080` and `AGENT_TOKEN=<the agent key>`. **Agent PC p16:** `AGENT_BASE_URL=http://<SAFETY-IP>:8081` and the same `AGENT_TOKEN`. Then restart each agent.

In your layer window, every line now starts with `p15` or `p16`. If one agent sends nothing for 60 s, you see `AGENT SILENT`.

---

## Troubleshooting

| Symptom | Fix |
|---|---|
| Your PC can't reach `<DATACENTER-IP>:6060` | You're on a different network than the others, or on eduroam. Join their hotspot/router. Re-check `ipconfig` for the right adapter. |
| Agent PC can't reach `<SAFETY-IP>:8080`, but `127.0.0.1:8080` works on your PC | Your firewall: a Python block rule from clicking Cancel (step 3.3), or your network is "Public" (set it to Private). |
| The layer says it can't reach the controller / every command is blocked with `GEN-2` | `<DATACENTER-IP>` or the token in `controller.env` is wrong, or (after step 5) the narrow rule has the wrong `<SAFETY-IP>`. |
| The agent gets 401 | The agent's token and `CONTROLLER_AUTH_TOKEN` differ. If the datacenter teammate restarted the controller, check the token didn't change. |
| After step 5 the agent can still reach `:6060` | A Python allow rule is still enabled on the datacenter PC: run step 5.1 again and disable it. |
| It worked yesterday, not today | Addresses changed. Run `ipconfig` on all three, then update the agent's `.env`, your `run.ps1` command, and the step-5 rule. |
| "cannot listen on 0.0.0.0:8080" | Something else uses port 8080. Stop it, or add `-Port 8081` and use `:8081` in the agent's `AGENT_BASE_URL`. |
| `python` opens the Microsoft Store | Use `py -3` instead of `python`. |
| "running scripts is disabled" | `Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass` in that window. |
