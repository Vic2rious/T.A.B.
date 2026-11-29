<#
Let only the proxy reach the data center controller. Run in an Administrator PowerShell.

  .\firewall-proxy-only.ps1 -ProxyIp 172.20.10.5     # create the rule, or point it at a new proxy address
  .\firewall-proxy-only.ps1 -Undo                    # remove the rule and re-enable the python.exe rules

It also switches off Windows' blanket "python.exe" allow rules. Windows creates those when someone
clicks "Allow" on a firewall prompt, and they let any device on the network reach any Python
server on this laptop, on any port.
#>
param(
    [string] $ProxyIp,
    [int] $Port = 6060,
    [switch] $Undo
)
$ErrorActionPreference = "Stop"
$RuleName = "HackaTUM controller - proxy only"

if ($Undo) {
    Remove-NetFirewallRule -DisplayName $RuleName -ErrorAction SilentlyContinue
    Get-NetFirewallRule -DisplayName "python.exe" -ErrorAction SilentlyContinue | Enable-NetFirewallRule
    "Removed '$RuleName' and re-enabled the python.exe rules."
    return
}
if (-not $ProxyIp) { throw "Pass -ProxyIp with the proxy laptop's address." }

$existing = Get-NetFirewallRule -DisplayName $RuleName -ErrorAction SilentlyContinue
if ($existing) {
    $existing | Set-NetFirewallRule -RemoteAddress $ProxyIp -LocalPort $Port
} else {
    New-NetFirewallRule -DisplayName $RuleName -Direction Inbound -Protocol TCP -LocalPort $Port `
        -RemoteAddress $ProxyIp -Profile Any -Action Allow | Out-Null
}
Get-NetFirewallRule -DisplayName "python.exe" -ErrorAction SilentlyContinue | Disable-NetFirewallRule
"Port $Port now accepts connections only from $ProxyIp."
