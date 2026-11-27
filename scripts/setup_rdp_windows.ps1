<#
.SYNOPSIS
  Configures secure Windows Remote Desktop (NLA enabled, private firewall scope)
  and verifies local NVMe/SSD pagefile safety for MEGA RAM GAMING CLUSTER.
#>

param(
    [string]$AllowedSubnet = "10.10.0.0/24"
)

$ErrorActionPreference = "Stop"
Write-Host "=== MEGA RAM GAMING CLUSTER: Windows Gaming Host RDP Setup ==="

# Require Administrator
$isAdmin = ([Security.Principal.WindowsPrincipal] [Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin) {
    Write-Error "Run this script from an elevated Administrator PowerShell prompt."
}

# Enable RDP with Network Level Authentication (NLA) required
Set-ItemProperty -Path 'HKLM:\System\CurrentControlSet\Control\Terminal Server' -Name "fDenyTSConnections" -Value 0
Set-ItemProperty -Path 'HKLM:\System\CurrentControlSet\Control\Terminal Server\WinStations\RDP-Tcp' -Name "UserAuthentication" -Value 1

# Restrict RDP firewall rule to private VPN/LAN subnet
New-NetFirewallRule -DisplayName "MEGA-RAM RDP Private Only" `
    -Direction Inbound -Protocol TCP -LocalPort 3389 `
    -RemoteAddress $AllowedSubnet -Action Allow -Profile Any -ErrorAction SilentlyContinue | Out-Null

# Report active pagefile & GPU status (keep pagefile on local fast SSD, never iSCSI for gaming)
Write-Host "`nCurrent Pagefile configuration:"
Get-CimInstance Win32_PageFileUsage | Format-Table Name, AllocatedBaseSize, CurrentUsage

Write-Host "`nGPU Adapters:"
Get-CimInstance Win32_VideoController | Format-Table Name, DriverVersion, AdapterRAM

Write-Host "`nNOTE: Standard Microsoft RDP uses Remote Display Adapter and disables hardware 3D DirectX/Vulkan in many titles."
Write-Host "For GPU-accelerated remote gaming on Windows, pair with Sunshine + Moonlight or Parsec over your VPN."
