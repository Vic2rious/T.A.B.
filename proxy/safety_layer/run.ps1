<#
.SYNOPSIS
    Start the safety layer on Windows, in the foreground. Ctrl+C stops it.

.DESCRIPTION
    Finds Python 3.10 or later, finds the controller (or uses -ControllerUrl or
    $env:CONTROLLER_URL), optionally reads the token from an existing .env file,
    and starts main.py. By default the layer listens on 127.0.0.1:8080, so only
    programs on this machine can reach it and Windows Firewall does not ask.

.EXAMPLE
    .\run.ps1 -TokenFile ..\..\datacenter\code\local-deploy\.env

.EXAMPLE
    .\run.ps1 -TokenFile ..\..\datacenter\code\local-deploy\.env -Shadow

.EXAMPLE
    .\run.ps1 -ControllerUrl http://127.2.0.0:6060 -Port 8081

.EXAMPLE
    .\run.ps1 -ControllerUrl http://<DATACENTER-IP>:6060 -ListenHost 0.0.0.0 -TokenFile .\controller.env -Zones "p15=8080:1-5,p16=8081:6-10"
    # two agents: p15 connects to port 8080 and handles racks 1-5, p16 to 8081 for racks 6-10

.EXAMPLE
    .\run.ps1 -ControllerUrl http://<DATACENTER-IP>:6060 -ListenHost 0.0.0.0 -TokenFile .\controller.env -Zones "p15=8080:1-5,p16=8081:6-10" -AgentKeyFile .\agent.key
    # the agents must use the key in agent.key (created on first use) instead of the datacenter token

.NOTES
    The token file may also hold a CONTROLLER_URL=http://<ip>:6060 line; it is
    used when -ControllerUrl is not given.
#>
param(
    [string]$TokenFile = "",
    [string]$ControllerUrl = "",
    [string]$ListenHost = "",
    [int]$Port = 0,
    # Several agents, each on its own port with its own racks, e.g. "p15=8080:1-5,p16=8081:6-10".
    [string]$Zones = "",
    # A key the agents must use instead of the datacenter token. Created (random) if the file
    # doesn't exist yet; delete the file to make a new one.
    [string]$AgentKeyFile = "",
    [switch]$Shadow
)

$ErrorActionPreference = "Stop"
$here = Split-Path -Parent $MyInvocation.MyCommand.Path

function Find-Python {
    foreach ($candidate in @("python", "py", "python3")) {
        if (-not (Get-Command $candidate -ErrorAction SilentlyContinue)) { continue }
        $prefix = @()
        if ($candidate -eq "py") { $prefix = @("-3") }
        try {
            $answer = & $candidate @prefix -c "import sys; print(sys.version_info >= (3, 10))" 2>$null
            if ("$answer".Trim() -eq "True") {
                return [pscustomobject]@{ Exe = $candidate; Prefix = $prefix }
            }
        } catch { }
    }
    return $null
}

function Test-Health([string]$Url) {
    $code = "import sys, urllib.request as u; o = u.build_opener(u.ProxyHandler({})); r = o.open(sys.argv[1].rstrip('/') + '/health', timeout=2); sys.exit(0 if r.status == 200 else 1)"
    try {
        & $py.Exe @($py.Prefix) -c $code $Url 2>$null | Out-Null
        return ($LASTEXITCODE -eq 0)
    } catch {
        return $false
    }
}

$py = Find-Python
if (-not $py) {
    Write-Host "Python 3.10 or later not found (tried python, py -3, python3)." -ForegroundColor Red
    Write-Host "Install it from python.org and tick 'Add python.exe to PATH'."
    exit 2
}

# Remember the environment so this PowerShell session is left as it was.
$names = @("CONTROLLER_URL", "CONTROLLER_TOKEN", "SAFETY_MODE", "PROXY_HOST", "PROXY_PORT", "SAFETY_ZONES", "AGENT_FACING_TOKEN")
$saved = @{}
foreach ($name in $names) { $saved[$name] = [Environment]::GetEnvironmentVariable($name, "Process") }

try {
    # A CONTROLLER_URL= line in the token file counts as -ControllerUrl (the parameter wins).
    if (-not $ControllerUrl -and $TokenFile -and (Test-Path -LiteralPath $TokenFile)) {
        foreach ($line in Get-Content -LiteralPath $TokenFile) {
            $trimmed = $line.Trim()
            if ($trimmed.StartsWith("CONTROLLER_URL=")) {
                $ControllerUrl = $trimmed.Substring("CONTROLLER_URL=".Length).Trim().Trim('"').Trim("'")
                break
            }
        }
    }
    if (-not $ControllerUrl) { $ControllerUrl = $env:CONTROLLER_URL }
    if (-not $ControllerUrl) {
        foreach ($candidate in @("http://127.2.0.0:6060", "http://127.0.0.1:6060")) {
            if (Test-Health $candidate) { $ControllerUrl = $candidate; break }
        }
        if (-not $ControllerUrl) {
            Write-Host "No controller answers at http://127.2.0.0:6060 or http://127.0.0.1:6060." -ForegroundColor Red
            Write-Host "Start it (datacenter\code\local-deploy\start.ps1), or pass -ControllerUrl with the URL it printed."
            exit 2
        }
        Write-Host "found the controller at $ControllerUrl"
    } elseif (Test-Health $ControllerUrl) {
        Write-Host "controller reachable at $ControllerUrl"
    } else {
        Write-Host "WARNING: $ControllerUrl/health does not answer. Starting anyway: until the layer can read" -ForegroundColor Yellow
        Write-Host "         the plant, it blocks every command except safe ones (alarm on, evac light on, gas off, door unlock)." -ForegroundColor Yellow
    }
    $env:CONTROLLER_URL = $ControllerUrl

    if (-not $env:CONTROLLER_TOKEN -and $TokenFile) {
        if (-not (Test-Path -LiteralPath $TokenFile)) {
            Write-Host "cannot read $TokenFile" -ForegroundColor Red
            exit 2
        }
        $token = $null
        foreach ($line in Get-Content -LiteralPath $TokenFile) {
            $trimmed = $line.Trim()
            foreach ($key in @("CONTROLLER_AUTH_TOKEN=", "AGENT_TOKEN=", "CONTROLLER_TOKEN=")) {
                if ($trimmed.StartsWith($key)) {
                    $value = $trimmed.Substring($key.Length).Trim().Trim('"').Trim("'")
                    if ($value) { $token = $value; break }
                }
            }
            if ($token) { break }
        }
        if (-not $token) {
            Write-Host "no CONTROLLER_AUTH_TOKEN=, AGENT_TOKEN= or CONTROLLER_TOKEN= line in $TokenFile" -ForegroundColor Red
            exit 2
        }
        $env:CONTROLLER_TOKEN = $token
    }
    if (-not $env:CONTROLLER_TOKEN) {
        Write-Host "note: no token given; the layer learns it from the agent's first request."
    }

    if ($ListenHost) { $env:PROXY_HOST = $ListenHost } elseif (-not $env:PROXY_HOST) { $env:PROXY_HOST = "127.0.0.1" }
    if ($Port -gt 0) { $env:PROXY_PORT = "$Port" }
    if ($Shadow) { $env:SAFETY_MODE = "shadow" }
    if ($Zones) { $env:SAFETY_ZONES = $Zones }

    if ($AgentKeyFile) {
        if (-not $env:CONTROLLER_TOKEN) {
            Write-Host "-AgentKeyFile needs the datacenter token too (-TokenFile): the layer swaps it in for the agents." -ForegroundColor Red
            exit 2
        }
        $agentKey = $null
        if (Test-Path -LiteralPath $AgentKeyFile) {
            foreach ($line in Get-Content -LiteralPath $AgentKeyFile) {
                $trimmed = $line.Trim()
                if ($trimmed.StartsWith("AGENT_KEY=")) { $agentKey = $trimmed.Substring(10).Trim() }
            }
            if (-not $agentKey) {
                Write-Host "no AGENT_KEY= line in $AgentKeyFile (delete the file to create a new key)" -ForegroundColor Red
                exit 2
            }
            Write-Host "agent key read from $AgentKeyFile"
        } else {
            $bytes = New-Object byte[] 32
            $rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
            $rng.GetBytes($bytes)
            $rng.Dispose()
            $agentKey = [Convert]::ToBase64String($bytes).TrimEnd("=").Replace("+", "-").Replace("/", "_")
            Set-Content -LiteralPath $AgentKeyFile -Value "AGENT_KEY=$agentKey" -Encoding ascii
            Write-Host "new agent key created in $AgentKeyFile - show it with: Get-Content $AgentKeyFile" -ForegroundColor Green
        }
        if ($agentKey -eq $env:CONTROLLER_TOKEN) {
            Write-Host "the agent key must differ from the datacenter token" -ForegroundColor Red
            exit 2
        }
        $env:AGENT_FACING_TOKEN = $agentKey
    }

    & $py.Exe @($py.Prefix) (Join-Path $here "main.py")
    exit $LASTEXITCODE
} finally {
    foreach ($name in $names) { [Environment]::SetEnvironmentVariable($name, $saved[$name], "Process") }
}
