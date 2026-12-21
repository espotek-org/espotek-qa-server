# Windows 7 only: installs the update packages (.msu) given as arguments, run over ssh
# (elevated) by `qa vm build windows7` and windows7-x86 before the image settles, with a reboot
# after each. wusa.exe refuses to run from a remote session, so each .msu is unpacked and its
# Windows6.1-KB*.cab added with DISM, which doesn't. Written for PowerShell 2.0.
$ErrorActionPreference = 'Stop'
if ($args.Count -eq 0) { throw 'usage: install-updates.ps1 <update.msu>...' }
foreach ($msu in $args) {
    $dir = Join-Path ([IO.Path]::GetDirectoryName($msu)) ([IO.Path]::GetFileNameWithoutExtension($msu))
    if (Test-Path $dir) { Remove-Item -Recurse -Force $dir }
    New-Item -ItemType Directory $dir | Out-Null
    & expand.exe "-F:*" $msu $dir | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "expand $msu exited $LASTEXITCODE" }
    $cab = @(Get-ChildItem $dir -Filter 'Windows6.1-KB*.cab')
    if ($cab.Count -ne 1) { throw "expected one Windows6.1-KB*.cab in $msu, found $($cab.Count)" }
    & dism.exe /online /add-package "/packagepath:$($cab[0].FullName)" /quiet /norestart | Out-Null
    # 3010: installed, a reboot needed
    if ($LASTEXITCODE -ne 0 -and $LASTEXITCODE -ne 3010) {
        throw "dism /add-package $($cab[0].Name) exited $LASTEXITCODE (see C:\Windows\Logs\DISM\dism.log)"
    }
    "updates: added $($cab[0].Name) (dism exit $LASTEXITCODE)"
}
'updates: installed'
