# Installs VMware Tools from the tools CD (Fusion's own isoimages/x86_x64/windows.iso for
# 64-bit guests, VMware Tools 12.4.5's ISO for 32-bit ones, attached by `qa vm build
# <platform>`), for its SVGA 3D display driver: without it the VM
# has only the Basic Display Adapter, whose OpenGL is 1.1 and far short of the app's 3.2.
# Run over ssh, elevated. Windows needs a reboot afterwards.
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'

# By label: during the image build the Windows install CD is attached too, with a setup.exe
# of its own.
# WMI, not Get-Volume: Windows 7 has no Storage module. DriveType 5 is a CD; DriveLetter has its colon.
$all = @(Get-WmiObject Win32_Volume -Filter 'DriveType=5')
$cds = @($all | Where-Object { $_.Label -eq 'VMware Tools' })
if ($cds.Count -ne 1) {
    throw "expected one CD labelled 'VMware Tools', found: $(($all | ForEach-Object { "$($_.DriveLetter) '$($_.Label)'" }) -join ', ')"
}
$drive = $cds[0].DriveLetter
# Fusion's bundled tools (64-bit only since 12.5) have a single setup.exe; 12.4.5's ISO, for
# 32-bit guests, has setup.exe for 32-bit Windows and setup64.exe for 64-bit.
# (Environment.Is64BitOperatingSystem is .NET 4, which PowerShell 2.0 doesn't run on.)
$is64 = (Get-WmiObject Win32_OperatingSystem).OSArchitecture -eq '64-bit'
$setup = if ($is64 -and (Test-Path "$drive\setup64.exe")) { "$drive\setup64.exe" } else { "$drive\setup.exe" }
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
