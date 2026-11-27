import re
from pathlib import Path

import pytest
from espotek_qa.platforms import windows
from espotek_qa.platforms.windows import OPENSSH_MSI, WINDOWS_10, WINDOWS_10_X86, WINDOWS_11, autounattend


@pytest.mark.parametrize("version, arch", [(WINDOWS_10, "amd64"), (WINDOWS_11, "amd64"), (WINDOWS_10_X86, "x86")])
def test_answer_file_is_for_the_guests_architecture(version, arch):
    xml = autounattend(version, "pw")
    assert "{{" not in xml
    assert set(re.findall(r'processorArchitecture="([^"]+)"', xml)) == {arch}


def test_each_architecture_gets_its_own_openssh():
    assert OPENSSH_MSI[WINDOWS_10.arch][0] == "OpenSSH-Win64-v10.0.0.0.msi"
    assert OPENSSH_MSI[WINDOWS_10_X86.arch][0] == "OpenSSH-Win32-v10.0.0.0.msi"


def test_32_bit_tools_must_be_put_in_the_cache_by_hand(tmp_path: Path, monkeypatch):
    from espotek_qa.config import Paths

    monkeypatch.setattr(windows, "PATHS", Paths(tmp_path))
    with pytest.raises(FileNotFoundError, match="VMware Tools 12.4.5"):
        windows.vmware_tools_iso(WINDOWS_10_X86)
    iso = tmp_path / "cache" / "vmware-tools-x86" / "VMware-tools-windows-12.4.5-23787635.iso"
    iso.parent.mkdir(parents=True)
    iso.write_bytes(b"x")
    assert windows.vmware_tools_iso(WINDOWS_10_X86) == iso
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
