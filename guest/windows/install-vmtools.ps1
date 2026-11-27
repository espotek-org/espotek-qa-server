# Installs VMware Tools from the tools CD (Fusion's own isoimages/x86_x64/windows.iso,
# attached by `qa vm build windows`), for its SVGA 3D display driver: without it the VM
# has only the Basic Display Adapter, whose OpenGL is 1.1 and far short of the app's 3.2.
# Run over ssh, elevated. Windows needs a reboot afterwards.
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'

# By label: during the image build the Windows install CD is attached too, with a setup.exe
# of its own.
$cds = @(Get-Volume | Where-Object { $_.DriveType -eq 'CD-ROM' -and $_.FileSystemLabel -eq 'VMware Tools' })
if ($cds.Count -ne 1) {
    $all = (Get-Volume | Where-Object DriveType -eq 'CD-ROM' | ForEach-Object { "$($_.DriveLetter): '$($_.FileSystemLabel)'" }) -join ', '
    throw "expected one CD labelled 'VMware Tools', found: $all"
}
$drive = "$($cds[0].DriveLetter):"
$setup = if (Test-Path "$drive\setup64.exe") { "$drive\setup64.exe" } else { "$drive\setup.exe" }
$sig = Get-AuthenticodeSignature $setup
Write-Output "vmtools: $setup, signature $($sig.Status) by $($sig.SignerCertificate.Subject)"
if ($sig.Status -ne 'Valid') { throw "VMware Tools setup is not validly signed: $($sig.Status)" }
if ($sig.SignerCertificate.Subject -notmatch 'O=(VMware|Broadcom)') {
    throw "VMware Tools setup is signed by someone else: $($sig.SignerCertificate.Subject)"
}
$p = Start-Process -FilePath $setup -ArgumentList '/S', '/v"/qn REBOOT=R /l*v C:\qa\vmtools-install.log"' `
    -Wait -PassThru
# 3010: installed, reboot needed
if ($p.ExitCode -ne 0 -and $p.ExitCode -ne 3010) { throw "VMware Tools setup exited $($p.ExitCode)" }
Write-Output "vmtools: installed (setup exit $($p.ExitCode))"
