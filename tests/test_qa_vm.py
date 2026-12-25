"""host/qa_vm.py: what the controller may ask of the VM host, and the VMs it gets."""

import importlib.util
import sys
from pathlib import Path

import pytest

from espotek_qa.platforms.registry import PLATFORMS

spec = importlib.util.spec_from_file_location("qa_vm", Path(__file__).parents[1] / "host" / "qa_vm.py")
assert spec is not None and spec.loader is not None
qa_vm = importlib.util.module_from_spec(spec)
sys.modules["qa_vm"] = qa_vm  # dataclasses look their module up
spec.loader.exec_module(qa_vm)


@pytest.fixture
def root(tmp_path: Path, monkeypatch) -> Path:
    monkeypatch.setattr(qa_vm, "ROOT", tmp_path)
    for name in qa_vm.VMS:
        for d in ("run", "build"):
            (tmp_path / name / d).mkdir(parents=True)
    (tmp_path / "macos" / "osk").write_text("key\n")
    return tmp_path


def test_every_platform_has_a_vm_on_the_host():
    assert set(PLATFORMS) == set(qa_vm.VMS)


@pytest.mark.parametrize("request_line", [
    "", "id", "status extra", "start", "start linux extra", "start ../linux", "start Linux", "start linux;id",
    "start linux\nstop linux", "stop linux", "log linux ../../etc/shadow", "build-put linux ../golden.qcow2", "build-drop linux disk.qcow2",
    "launch linux", "start $(id)", "start " + "a" * 200,
])
def test_anything_but_a_known_request_on_a_known_vm_is_refused(root, monkeypatch, request_line):
    monkeypatch.setattr(qa_vm, "running", lambda: [])
    monkeypatch.setattr(qa_vm, "systemctl", lambda *args: pytest.fail(f"ran systemctl {args}"))
    monkeypatch.setattr(qa_vm, "LOCK", root / "lock")
    with pytest.raises(qa_vm.Refused):
        qa_vm.ctl(request_line)


def test_a_second_vm_is_refused(root, monkeypatch):
    monkeypatch.setattr(qa_vm, "running", lambda: ["linux"])
    with pytest.raises(qa_vm.Refused, match="linux is running"):
        qa_vm.start("windows10", "run")


@pytest.mark.parametrize("name", list(qa_vm.VMS))
def test_a_session_gets_the_board_and_never_the_golden_disk(root, name):
    args = " ".join(qa_vm.argv(name, "run"))
    assert f"{root / name}/run/disk.qcow2" in args and "golden.qcow2" not in args
    assert "path=/run/qa-board/board.sock" in args and "usb-redir,chardev=board" in args
    assert "hostfwd=tcp:127.0.0.1:2240-:22" in args


def test_a_build_boots_its_cds_and_leaves_the_board_alone(root):
    (root / "windows10" / "build" / "cd0.iso").touch()
    (root / "windows10" / "build" / "cd1.iso").touch()
    args = " ".join(qa_vm.argv("windows10", "build"))
    assert "build/cd0.iso" in args and "build/cd1.iso" in args and "usb-redir" not in args


def test_32_bit_guests_boot_from_bios(root):
    assert "pflash" not in " ".join(qa_vm.argv("windows10-x86", "run"))
    assert "pflash" in " ".join(qa_vm.argv("windows10", "run"))


@pytest.mark.parametrize("name", list(qa_vm.VMS))
def test_32_bit_guests_get_a_32_bit_cpu(root, name):
    cpu = qa_vm.argv(name, "run")[qa_vm.argv(name, "run").index("-cpu") + 1]
    assert ("lm=off" in cpu.split(",")) == name.endswith(("-i386", "-x86"))


def test_the_units_make_what_the_script_and_the_sandbox_expect():
    """The folder in memory is named in three files, and QEMU's threads must not keep its main thread's priority."""
    host = Path(qa_vm.__file__).parent
    unit = (host / "qa-vm@.service").read_text().splitlines()
    assert f"RuntimeDirectory={qa_vm.scratch('%i').name}" in unit
    assert "owner /run/qa-vm-*/** rwk," in (host / "qa-vm.apparmor").read_text()
    assert "CPUSchedulingResetOnFork=yes" in unit
    priority = next(int(line.split("=")[1]) for line in unit if line.startswith("CPUSchedulingPriority="))
    assert f"CPUSchedulingPriority={priority + 1}" in (host / "qa-board.service").read_text().splitlines()


def test_only_whoever_started_a_vm_can_stop_it(root, monkeypatch, capsys):
    up, stopped = [], []
    monkeypatch.setattr(qa_vm, "RUNTIME", root / "runtime")
    monkeypatch.setattr(qa_vm, "LOCK", root / "lock")
    monkeypatch.setattr(qa_vm, "running", lambda: list(up))
    monkeypatch.setattr(qa_vm, "systemctl", lambda verb, unit: up.append("linux") if verb == "start" else stopped.append(unit))
    (root / "linux" / "golden.qcow2").touch()
    qa_vm.ctl("start linux")
    session = capsys.readouterr().out.strip()
    with pytest.raises(qa_vm.Refused, match="linux is running"):
        qa_vm.ctl("start linux")
    assert capsys.readouterr().out == ""
    for guess in ("0" * 16, "linux", ""):
        with pytest.raises(qa_vm.Refused):
            qa_vm.ctl(f"stop linux {guess}")
    assert stopped == []
    qa_vm.ctl(f"stop linux {session}")
    assert stopped == ["qa-vm@linux.service"]
