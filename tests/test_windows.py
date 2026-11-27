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
