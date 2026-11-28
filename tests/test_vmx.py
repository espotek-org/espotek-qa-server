from pathlib import Path

from espotek_qa.config import Config
from espotek_qa.fusion import VmSpec, write_vmx


def config(cpus: int) -> Config:
    return Config(release_repo="o/r", release_tag="t", board_lock=Path("/tmp/x.lock"),
                  usb_ids=[(0x03EB, 0xBA94)], platforms=["linux"], vm_memory_mb=4096, vm_cpus=cpus,
                  windows_password="p")


def keys(vmx: Path) -> dict[str, str]:
    return dict(line.split(" = ", 1) for line in vmx.read_text().splitlines())


SPEC = VmSpec(name="qa-linux", guest_os="ubuntu-64", nic="vmxnet3", mac="00:50:56:3a:00:01", vnc_port=5911,
              usb_controller="xhci")


def test_new_vm_runs_on_the_base_disk(tmp_path: Path):
    vmx = write_vmx(config(2), SPEC, tmp_path)
    assert keys(vmx)["nvme0:0.fileName"] == '"disk.vmdk"'


def test_rewrite_keeps_the_snapshot_child_disk_and_applies_the_config(tmp_path: Path):
    vmx = write_vmx(config(4), SPEC, tmp_path)
    # What Fusion leaves after a snapshot: the VM runs on a child of the snapshot's disk.
    vmx.write_text(vmx.read_text().replace('"disk.vmdk"', '"disk-000001.vmdk"') + 'uuid.bios = "56 4d"\n')
    k = keys(write_vmx(config(2), SPEC, tmp_path))
    assert k["nvme0:0.fileName"] == '"disk-000001.vmdk"'
    assert k["numvcpus"] == '"2"'
    assert k["uuid.bios"] == '"56 4d"'


def test_only_the_chosen_usb_controller_is_present(tmp_path: Path):
    for controller, uhci, xhci in (("uhci", '"TRUE"', '"FALSE"'), ("xhci", '"FALSE"', '"TRUE"')):
        spec = VmSpec(name=f"vm-{controller}", guest_os="ubuntu-64", nic="vmxnet3", mac="00:50:56:3a:00:01",
                      vnc_port=5911, usb_controller=controller)
        k = keys(write_vmx(config(2), spec, tmp_path))
        assert (k["usb.present"], k["usb_xhci.present"], k["ehci.present"]) == (uhci, xhci, '"FALSE"')


def test_a_bios_vm_on_ide_keeps_its_snapshot_child_disk(tmp_path: Path):
    from dataclasses import replace

    spec = replace(SPEC, firmware="bios", disk_bus="ide")
    vmx = write_vmx(config(2), spec, tmp_path)
    k = keys(vmx)
    assert (k["firmware"], k["ide0:0.fileName"]) == ('"bios"', '"disk.vmdk"')
    assert "nvme0.present" not in k
    vmx.write_text(vmx.read_text().replace('"disk.vmdk"', '"disk-000001.vmdk"'))
    assert keys(write_vmx(config(2), spec, tmp_path))["ide0:0.fileName"] == '"disk-000001.vmdk"'
