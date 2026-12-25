# Golden-image provisioning, run over ssh (elevated) by `qa vm build windows`
# after qa-firstlogon.ps1 has brought sshd up. Files it needs are copied to
# C:\qa first: qa-job.ps1 and mesa\*.dll.
param([Parameter(Mandatory = $true)][string]$Password)
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'

Write-Output 'autologon: keep logging qa in on every boot'
$wl = 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon'
Set-ItemProperty $wl -Name AutoAdminLogon -Value '1'
Set-ItemProperty $wl -Name DefaultUserName -Value 'qa'
Set-ItemProperty $wl -Name DefaultDomainName -Value '.'
Set-ItemProperty $wl -Name DefaultPassword -Value $Password
if (Get-ItemProperty $wl -Name AutoLogonCount -ErrorAction SilentlyContinue) { Remove-ItemProperty $wl -Name AutoLogonCount }

Write-Output 'updates: none in the background (runs must be reproducible; update the golden image deliberately)'
$au = 'HKLM:\SOFTWARE\Policies\Microsoft\Windows\WindowsUpdate\AU'
New-Item -Path $au -Force | Out-Null
New-ItemProperty $au -Name NoAutoUpdate -PropertyType DWord -Value 1 -Force | Out-Null

Write-Output 'power: never sleep, blank or lock'
powercfg /change standby-timeout-ac 0
powercfg /change monitor-timeout-ac 0
powercfg /change hibernate-timeout-ac 0
powercfg /hibernate off
$pers = 'HKLM:\SOFTWARE\Policies\Microsoft\Windows\Personalization'
New-Item -Path $pers -Force | Out-Null
New-ItemProperty $pers -Name NoLockScreen -PropertyType DWord -Value 1 -Force | Out-Null
Set-ItemProperty 'HKCU:\Control Panel\Desktop' -Name ScreenSaveActive -Value '0'

# No lock screen and no "finish setting up" screen are Windows 10 settings; Windows 7 has neither.
Write-Output 'desktop: no "finish setting up your device" screen over the test windows'
$eng = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\UserProfileEngagement'
New-Item -Path $eng -Force | Out-Null
New-ItemProperty $eng -Name ScoobeSystemSettingEnabled -PropertyType DWord -Value 0 -Force | Out-Null

# Defender stays on, as on users' machines.

# Mesa's opengl32.dll otherwise picks its Direct3D 12 driver, on which labrador.exe exits with
# 0x80070057 in a VM without a GPU.
Write-Output "OpenGL: Mesa draws on the CPU (llvmpipe)"
[Environment]::SetEnvironmentVariable('GALLIUM_DRIVER', 'llvmpipe', 'Machine')
# One thread to draw with and every fourth screen refresh: left alone, drawing takes every CPU of the VM,
# which the app's USB threads then wait for.
[Environment]::SetEnvironmentVariable('LP_NUM_THREADS', '1', 'Machine')
[Environment]::SetEnvironmentVariable('WGL_SWAP_INTERVAL', '4', 'Machine')

# schtasks.exe with a task definition, not Register-ScheduledTask: Windows 7 has no
# ScheduledTasks module. Interactive token: the job runs in the logged-on desktop.
# Priority 4 is the Normal priority class, how a user's double-click starts a program. Without
# the element Task Scheduler uses 7: Below Normal, with low I/O and memory priority, and in
# these always-busy guests the app's ordinary threads then waited seconds for a CPU
# (FINDINGS.md, 2026-12-13).
Write-Output 'scheduled tasks that run jobs inside the logged-on desktop session'
foreach ($t in @(@{Name = 'QA-User'; Level = 'LeastPrivilege'; Job = 'C:\qa\job-user.json'},
                 @{Name = 'QA-Elevated'; Level = 'HighestAvailable'; Job = 'C:\qa\job-elevated.json'})) {
    $xml = @"
<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <Principals>
    <Principal id="Author"><UserId>qa</UserId><LogonType>InteractiveToken</LogonType><RunLevel>$($t.Level)</RunLevel></Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <ExecutionTimeLimit>PT6H</ExecutionTimeLimit>
    <Priority>4</Priority>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
  </Settings>
  <Triggers />
  <Actions Context="Author">
    <Exec>
      <Command>powershell.exe</Command>
      <Arguments>-NoProfile -ExecutionPolicy Bypass -WindowStyle Minimized -File C:\qa\qa-job.ps1 -Job $($t.Job)</Arguments>
    </Exec>
  </Actions>
</Task>
"@
    $file = "C:\qa\task-$($t.Name).xml"
    Set-Content -Path $file -Value $xml -Encoding Unicode
    & schtasks.exe /create /f /tn $t.Name /xml $file | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "schtasks /create $($t.Name) exited $LASTEXITCODE" }
}
Write-Output 'provisioned'
