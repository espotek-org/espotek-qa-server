import re

import pytest
from espotek_qa.platforms.windows import (OPENSSH_MSI, WINDOWS_7, WINDOWS_7_X86, WINDOWS_10, WINDOWS_10_X86,
                                          WINDOWS_11, WindowsPlatform, autounattend)


@pytest.mark.parametrize("version, arch", [(WINDOWS_10, "amd64"), (WINDOWS_11, "amd64"), (WINDOWS_10_X86, "x86"),
                                           (WINDOWS_7, "amd64"), (WINDOWS_7_X86, "x86")])
def test_answer_file_is_for_the_guests_architecture(version, arch):
    xml = autounattend(version, "pw")
    assert "{{" not in xml
    assert set(re.findall(r'processorArchitecture="([^"]+)"', xml)) == {arch}
    # Windows 7 and the 32-bit guests boot from BIOS (an MBR layout, no EFI partition), and
    # Windows 7's names its edition
    assert ("<Type>EFI</Type>" in xml) == version.uefi
    assert f"<PartitionID>{3 if version.uefi else 2}</PartitionID></InstallTo>" in xml
    assert ("Windows 7 HOMEPREMIUM" in xml) == (version.family == "win7")


def test_each_architecture_gets_its_own_openssh():
    assert OPENSSH_MSI[WINDOWS_10.arch][0] == "OpenSSH-Win64-v10.0.0.0.msi"
    assert OPENSSH_MSI[WINDOWS_10_X86.arch][0] == "OpenSSH-Win32-v10.0.0.0.msi"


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

    argv = Guest("w", "10.0.0.1", 22, powershell=True).ssh_argv("Get-Content 'C:\\a b\\x' | Select-Object -Last 1")
    words = argv[-1].split()
    assert words[:4] == ["powershell", "-NoProfile", "-NonInteractive", "-InputFormat"] and words[4] == "None"
    assert base64.b64decode(words[-1]).decode("utf-16-le").split("\n", 1)[1] == "Get-Content 'C:\\a b\\x' | Select-Object -Last 1"
    # nothing for cmd.exe to interpret
    assert not set(argv[-1]) & set('"&|<>^%')
    assert Guest("l", "10.0.0.2", 22).ssh_argv("echo ok")[-1] == "echo ok"
