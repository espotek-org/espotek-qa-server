# Run by `qa vm build` before the golden snapshot, in two steps with a wait for a quiet guest after
# each (sessions revert to the snapshot, so any post-install work left undone is redone in all of
# them). `-Step updates-off` turns automatic updates off (owner's decision, 2026-11-27); the wait
# after it lets whatever Windows was already installing finish. `-Step work` then does the rest of
# the post-install work: Defender's signatures and quick scan, .NET's queued compilations, and
# Automatic Maintenance.
param([Parameter(Mandatory = $true)][ValidateSet('updates-off', 'work')][string]$Step)
$ErrorActionPreference = 'Stop'

if ($Step -eq 'updates-off') {
    $au = 'HKLM:\SOFTWARE\Policies\Microsoft\Windows\WindowsUpdate\AU'
    New-Item -Force $au | Out-Null
    New-ItemProperty $au -Name NoAutoUpdate -PropertyType DWord -Value 1 -Force | Out-Null
    'automatic updates: off by policy'
    'settle: updates-off done'
    exit 0
}

# Defender's update can still meet one of its own: 0x80070652 (another installation in progress)
# or 0x800706BE (the RPC failed while Defender's service restarted for a platform update). Wait for
# those, up to 30 minutes, and fail on anything else.
for ($try = 1; ; $try++) {
    try { Update-MpSignature; break }
    catch {
        $transient = $_.FullyQualifiedErrorId -like 'HRESULT 0x80070652*' -or $_.FullyQualifiedErrorId -like 'HRESULT 0x800706be*'
        if (-not $transient -or $try -ge 30) { throw }
        "Defender signatures: $($_.FullyQualifiedErrorId.Split(',')[0]); waiting (try $try)"
        Start-Sleep 60
    }
}
'Defender signatures: ' + (Get-MpComputerStatus).AntivirusSignatureVersion
Start-MpScan -ScanType QuickScan
'Defender quick scan: done'

# 32-bit Windows has only the 32-bit framework.
$ngens = @("$env:windir\Microsoft.NET\Framework\v4.0.30319\ngen.exe")
if ([Environment]::Is64BitOperatingSystem) { $ngens += "$env:windir\Microsoft.NET\Framework64\v4.0.30319\ngen.exe" }
foreach ($ngen in $ngens) {
    & $ngen executeQueuedItems /nologo | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "$ngen executeQueuedItems exited $LASTEXITCODE" }
    ".NET queue flushed: $ngen"
}

& "$env:windir\System32\MSchedExe.exe" Start
'Automatic Maintenance: started'

# The policy above stops Windows Update's own schedule, not what each fresh session of a VM starts by
# itself: update scans, Store apps, Delivery Optimization and Edge. They took 250 to 470% CPU for minutes.
# Last, because Defender's update above needs some of these services.
foreach ($p in @(@('WindowsStore', 'AutoDownload', 2), @('Windows\DeliveryOptimization', 'DODownloadMode', 99))) {
    New-Item -Force "HKLM:\SOFTWARE\Policies\Microsoft\$($p[0])" | Out-Null
    New-ItemProperty "HKLM:\SOFTWARE\Policies\Microsoft\$($p[0])" -Name $p[1] -PropertyType DWord -Value $p[2] -Force | Out-Null
}
foreach ($s in 'UsoSvc', 'wuauserv', 'DoSvc', 'BITS', 'InstallService', 'edgeupdate', 'edgeupdatem') {
    $key = "HKLM:\SYSTEM\CurrentControlSet\Services\$s"
    if (Test-Path $key) { Set-ItemProperty $key -Name Start -Value 4; "service off from the next start: $s" }
}
'settle: work done'
