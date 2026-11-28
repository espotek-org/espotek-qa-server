# Windows 7 only: installs Intel's USB 3.0 xHCI driver packages from the directory given
# (iusb3xhc.inf for the controller, iusb3hub.inf for its root hub), run over ssh (elevated)
# by `qa vm build windows7` and windows7-x86. Windows 7 has no xHCI driver of its own, and to
# a Windows 7 guest Fusion's USB 3 controller presents itself as an Intel 8 Series one
# (PCI\VEN_8086&DEV_8C31), which this driver takes. Written for PowerShell 2.0.
param([Parameter(Mandatory = $true)][string]$Dir)
$ErrorActionPreference = 'Stop'

# Whether at least one device matches and every match runs on the service with no problem code.
function Test-Bound([string]$Like, [string]$Service) {
    $devices = @(Get-WmiObject Win32_PnPEntity | Where-Object { $_.DeviceID -like $Like })
    if ($devices.Count -eq 0) { return $false }
    $wrong = @($devices | Where-Object { $_.Service -ne $Service -or $_.ConfigManagerErrorCode -ne 0 })
    return $wrong.Count -eq 0
}

foreach ($inf in 'iusb3xhc.inf', 'iusb3hub.inf') {
    $path = Join-Path $Dir $inf
    if (-not (Test-Path $path)) { throw "$path is missing" }
    # -i installs the package on the devices it matches: the controller first, whose root
    # hub then appears for the second package.
    & pnputil.exe -i -a $path | ForEach-Object { "pnputil: $_" }
    if ($LASTEXITCODE -ne 0) { throw "pnputil -i -a $inf exited $LASTEXITCODE" }
    Start-Sleep -Seconds 5
}

$deadline = (Get-Date).AddSeconds(120)
while (-not ((Test-Bound 'PCI\VEN_8086&DEV_8C31*' 'iusb3xhc') -and (Test-Bound 'IUSB3\ROOT_HUB3*' 'iusb3hub'))) {
    if ((Get-Date) -gt $deadline) {
        Get-WmiObject Win32_PnPEntity |
            Where-Object { $_.DeviceID -like 'PCI\VEN_8086&DEV_8C31*' -or $_.DeviceID -like 'IUSB3\*' } |
            ForEach-Object { "xhci: $($_.DeviceID) service '$($_.Service)' problem code $($_.ConfigManagerErrorCode)" }
        throw 'the xHCI controller and its root hub did not come up on the Intel driver within 120 s'
    }
    Start-Sleep -Seconds 3
}
'xhci: installed'
