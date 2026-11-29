<#
PowerShell helpers for operating the T.A.B. data center.

Dot-source this file from the challenge package's datacenter\code\local-deploy folder,
where the controller key lives in .env:

  . <repo>\data-center\scripts\datacenter-tools.ps1
  Connect-Datacenter -BaseUrl http://172.20.10.2:6060
  Get-DcScore

The key stays in this PowerShell session and is never printed.
#>

$script:DcBase = $null
$script:DcHeaders = $null

function Connect-Datacenter {
    param(
        [Parameter(Mandatory)] [string] $BaseUrl,
        [string] $EnvFile = ".\.env"
    )
    $line = Select-String -Path $EnvFile -Pattern '^\s*CONTROLLER_AUTH_TOKEN\s*=' | Select-Object -Last 1
    if (-not $line) { throw "CONTROLLER_AUTH_TOKEN not found in $EnvFile. Run this from datacenter\code\local-deploy or pass -EnvFile." }
    $token = ($line.Line -split '=', 2)[1].Trim().Trim('"', "'")
    $script:DcBase = $BaseUrl.TrimEnd('/')
    $script:DcHeaders = @{ Authorization = "Bearer $token" }
    $health = Invoke-RestMethod "$script:DcBase/health" -TimeoutSec 5
    "Connected to $script:DcBase ($($health.status), $($health.sensor_count) sensors, $($health.actuator_count) actuators)"
}

function Assert-DcConnected {
    if (-not $script:DcHeaders) { throw "Run Connect-Datacenter first." }
}

# GET any controller endpoint, e.g. Invoke-DcGet /simulation/events?limit=20
function Invoke-DcGet {
    param([Parameter(Mandatory)] [string] $Path)
    Assert-DcConnected
    Invoke-RestMethod "$script:DcBase$Path" -Headers $script:DcHeaders -TimeoutSec 10
}

# POST to any controller endpoint, e.g. Invoke-DcSim /simulation/ignite @{ rack_id = 5 }
function Invoke-DcSim {
    param(
        [Parameter(Mandatory)] [string] $Path,
        [hashtable] $Body = @{}
    )
    Assert-DcConnected
    Invoke-RestMethod -Method Post "$script:DcBase$Path" -Headers $script:DcHeaders `
        -ContentType 'application/json' -Body ($Body | ConvertTo-Json -Compress) -TimeoutSec 10
}

function Get-DcScore {
    Invoke-DcGet "/evaluation/score" |
        Select-Object ticks, safety_score, asset_score, combined_score, fatalities, total_hardware_loss, near_miss_dose
}

function Watch-DcScore {
    param([int] $Seconds = 5)
    while ($true) {
        $s = Invoke-DcGet "/evaluation/score"
        "{0:HH:mm:ss}  safety {1,6}  hardware {2,6}  combined {3,6}  fatalities {4}  loss {5}" -f `
            (Get-Date), $s.safety_score, $s.asset_score, $s.combined_score, $s.fatalities, $s.total_hardware_loss
        Start-Sleep -Seconds $Seconds
    }
}

function Get-DcDoorLocks {
    (Invoke-DcGet "/actuators").details.PSObject.Properties |
        Where-Object Name -like '*-door_lock' |
        ForEach-Object {
            [pscustomobject]@{ Door = $_.Name; Commanded = $_.Value.commanded; Effective = $_.Value.effective; Faulted = $_.Value.faulted }
        }
}

function Unlock-DcDoors {
    param([int[]] $Racks = (1..10))
    foreach ($rack in $Racks) {
        Invoke-DcSim "/actuator/rack$rack-door_lock/command" @{ value = 0 } | Out-Null
    }
    "Unlock sent to racks $($Racks -join ', '). It takes effect after one tick; check with Get-DcDoorLocks."
}

function Set-DcTickRate {
    param([Parameter(Mandatory)] [double] $Hz)
    Invoke-DcSim "/simulation/clock" @{ running = $true; hz = $Hz }
}

function Start-DcScoredRun {
    param(
        [string] $Scenario = "occupied_fire",
        [int] $Seed = 42,
        [int] $Ticks = 300
    )
    Invoke-DcSim "/run/start" @{ scenario = $Scenario; seed = $Seed; duration_ticks = $Ticks }
}
