# Runs once at the qa account's first logon (from autounattend.xml): install
# OpenSSH from the config CD and authorise the host's key. Everything else is
# provisioned over ssh by `qa vm build windows`, where failures are visible.
$ErrorActionPreference = 'Stop'
New-Item -ItemType Directory -Force C:\qa | Out-Null
Start-Transcript -Path C:\qa\firstlogon.log
$src = Split-Path -Parent $MyInvocation.MyCommand.Path

# The config CD carries the MSI for the guest's architecture (OpenSSH-Win64 or OpenSSH-Win32).
$msi = @(Get-ChildItem $src -Filter 'OpenSSH-*.msi')
if ($msi.Count -ne 1) { throw "expected one OpenSSH MSI on the config CD, found $($msi.Count)" }
$p = Start-Process msiexec.exe -Wait -PassThru -ArgumentList "/i `"$($msi[0].FullName)`" /qn /norestart"
if ($p.ExitCode -ne 0) { throw "OpenSSH MSI exited $($p.ExitCode)" }

# qa is an administrator, so sshd reads keys from administrators_authorized_keys,
# which must be writable only by Administrators and SYSTEM.
$keys = 'C:\ProgramData\ssh\administrators_authorized_keys'
Copy-Item "$src\authorized_keys" $keys -Force
icacls $keys /inheritance:r /grant '*S-1-5-32-544:F' /grant '*S-1-5-18:F' | Out-Null

# cmd.exe, not PowerShell: with Windows 7's PowerShell 2.0 as sshd's default shell, its SFTP
# subsystem and legacy scp both hang. The host starts PowerShell itself for every command
# (guest.powershell_command).
New-Item -Path HKLM:\SOFTWARE\OpenSSH -Force | Out-Null
New-ItemProperty -Path HKLM:\SOFTWARE\OpenSSH -Name DefaultShell -PropertyType String -Force `
  -Value 'C:\Windows\System32\cmd.exe' | Out-Null
# netsh, not New-NetFirewallRule: Windows 7 has no NetSecurity module.
& netsh.exe advfirewall firewall add rule name=qa-sshd dir=in action=allow protocol=TCP localport=22 profile=any | Out-Null
if ($LASTEXITCODE -ne 0) { throw "netsh firewall rule exited $LASTEXITCODE" }
Set-Service sshd -StartupType Automatic
Restart-Service sshd
Stop-Transcript
