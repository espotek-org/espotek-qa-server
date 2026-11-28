import re
from pathlib import Path

import pytest
from espotek_qa.platforms import windows
from espotek_qa.platforms.windows import (OPENSSH_MSI, WINDOWS_7, WINDOWS_7_X86, WINDOWS_10, WINDOWS_10_X86,
                                          WINDOWS_11, WindowsPlatform, autounattend)


@pytest.mark.parametrize("version, arch", [(WINDOWS_10, "amd64"), (WINDOWS_11, "amd64"), (WINDOWS_10_X86, "x86"),
                                           (WINDOWS_7, "amd64"), (WINDOWS_7_X86, "x86")])
def test_answer_file_is_for_the_guests_architecture(version, arch):
    xml = autounattend(version, "pw")
    assert "{{" not in xml
    assert set(re.findall(r'processorArchitecture="([^"]+)"', xml)) == {arch}
    # Windows 7 boots from BIOS (an MBR layout, no EFI partition) and names its edition
    assert ("<Type>EFI</Type>" in xml) == (version.family == "win10")
    assert ("Windows 7 HOMEPREMIUM" in xml) == (version.family == "win7")


def test_windows_7_gets_hardware_it_can_drive():
    # BIOS, IDE and e1000 have drivers in Windows 7 itself; xHCI gets Intel's from the build
    spec = WindowsPlatform(WINDOWS_7_X86)._spec(cds=[], usb=True)
    assert (spec.firmware, spec.disk_bus, spec.nic, spec.usb_controller) == ("bios", "ide", "e1000", "xhci")
    spec = WindowsPlatform(WINDOWS_10)._spec(cds=[], usb=True)
    assert (spec.firmware, spec.disk_bus, spec.nic, spec.usb_controller) == ("efi", "nvme", "e1000e", "xhci")
    # 32-bit Windows 10's NVMe driver crashes on Fusion's controller
    assert WindowsPlatform(WINDOWS_10_X86)._spec(cds=[], usb=True).disk_bus == "ide"


def test_each_architecture_gets_its_own_openssh():
    assert OPENSSH_MSI[WINDOWS_10.arch][0] == "OpenSSH-Win64-v10.0.0.0.msi"
    assert OPENSSH_MSI[WINDOWS_10_X86.arch][0] == "OpenSSH-Win32-v10.0.0.0.msi"


def test_tools_12_4_5_must_be_put_in_the_cache_by_hand(tmp_path: Path, monkeypatch):
    from espotek_qa.config import Paths

    monkeypatch.setattr(windows, "PATHS", Paths(tmp_path))
    with pytest.raises(FileNotFoundError, match="VMware Tools 12.4.5"):
        windows.vmware_tools_iso(WINDOWS_10_X86)
    iso = tmp_path / "cache" / "vmware-tools-12.4.5" / "VMware-tools-windows-12.4.5-23787635.iso"
    iso.parent.mkdir(parents=True)
    iso.write_bytes(b"x")
    for version in (WINDOWS_10_X86, WINDOWS_7, WINDOWS_7_X86):
        assert windows.vmware_tools_iso(version) == iso
    assert windows.vmware_tools_iso(WINDOWS_10).name == "windows.iso"


def test_linux_targets_per_architecture():
    from espotek_qa.platforms.registry import TARGETS

    assert TARGETS["linux-deb"].asset_name == "Labrador-for-Linux-x86_64.deb"
    assert TARGETS["linux-appimage-i386"].asset_name == "Labrador-for-Linux-i386.AppImage"
    assert TARGETS["linux-deb-i386"].platform.name == "linux-i386"


@pytest.mark.parametrize("name", ["UBUNTU_X86_64", "DEBIAN_I386"])
def test_user_data_is_filled_in_for_each_distribution(name):
    from espotek_qa.platforms import linux

    text = linux.user_data(getattr(linux, name), "ssh-ed25519 AAAA qa")
    assert "{{" not in text and "ssh-ed25519 AAAA qa" in text


def test_windows_commands_reach_powershell_through_any_default_shell():
    import base64

    from espotek_qa.guest import Guest

    argv = Guest("w", "10.0.0.1", powershell=True).ssh_argv("Get-Content 'C:\\a b\\x' | Select-Object -Last 1")
    words = argv[-1].split()
    assert words[:4] == ["powershell", "-NoProfile", "-NonInteractive", "-InputFormat"] and words[4] == "None"
    assert base64.b64decode(words[-1]).decode("utf-16-le").split("\n", 1)[1] == "Get-Content 'C:\\a b\\x' | Select-Object -Last 1"
    # nothing for cmd.exe to interpret
    assert not set(argv[-1]) & set('"&|<>^%')
    assert Guest("l", "10.0.0.2").ssh_argv("echo ok")[-1] == "echo ok"


def test_embedded_cabinet_is_the_header_whose_size_fits():
    from espotek_qa.platforms.windows import embedded_cabinet

    cabinet = b"MSCF\0\0\0\0" + (20).to_bytes(4, "little") + b"12345678"
    stray = b"MSCF\0\0\0\0" + (10_000).to_bytes(4, "little")  # the same bytes by chance, size past the end
    assert embedded_cabinet(b"MZ..." + stray + b"...." + cabinet + b"tail", "x.exe") == cabinet
    for data in (b"MZ no cabinet here", b"MZ" + cabinet + cabinet):
        try:
            embedded_cabinet(data, "x.exe")
        except ValueError as e:
            assert "expected one embedded cabinet" in str(e)
        else:
            raise AssertionError("expected a ValueError")
