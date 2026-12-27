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


def test_the_test_vm_and_the_board_share_the_slice_that_has_the_weight():
    """A weight in the units themselves counts for nothing: there is no neighbour in the slice they get by default."""
    host = Path(qa_vm.__file__).parent
    for unit in ("qa-vm@.service", "qa-board.service"):
        lines = (host / unit).read_text().splitlines()
        assert "Slice=system-qa.slice" in lines
        assert not [line for line in lines if line.startswith(("CPUWeight=", "IOWeight="))]
    assert "CPUWeight=1000" in (host / "system-qa.slice").read_text().splitlines()
    assert "system-qa.slice" in (host / "setup.sh").read_text()


def test_only_whoever_started_a_vm_can_stop_it(root, monkeypatch, capsys):
    up, stopped = [], []
    monkeypatch.setattr(qa_vm, "RUNTIME", root / "runtime")
    monkeypatch.setattr(qa_vm, "LOCK", root / "lock")
    monkeypatch.setattr(qa_vm, "running", lambda: list(up))
    monkeypatch.setattr(qa_vm, "systemctl", lambda verb, unit: up.append("linux") if verb == "start" else stopped.append(unit))
    monkeypatch.setattr(qa_vm, "short_turns", lambda qmp_socket: None)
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


# --- the relay ----------------------------------------------------------------------------------

@pytest.fixture
def bus(root, monkeypatch):
    """A running session, a relay and a board that enumerates again whenever it gets its power back."""
    devices = root / "usb"
    devices.mkdir()
    (devices / "1-0:1.0").mkdir()  # an interface, which has no ids

    def plug(devnum, product="ba94"):
        d = devices / "1-10"
        d.mkdir(exist_ok=True)
        for name, text in (("idVendor", "03eb"), ("idProduct", product), ("devnum", devnum)):
            (d / name).write_text(f"{text}\n")
    plug(30)
    switched = []

    def switch(on):
        switched.append(on)
        if not on:
            plug(30 + len(switched))
    monkeypatch.setitem(sys.modules, "relay", type("relay", (), {"switch": staticmethod(switch)}))
    for name, value in (("USB_DEVICES", devices), ("RUNTIME", root / "runtime"), ("LOCK", root / "lock"),
                        ("RELAY_FITTED", root / "relay-fitted"), ("BOARD_BACK_S", 0.1)):
        monkeypatch.setattr(qa_vm, name, value)
    (root / "relay-fitted").touch()
    (root / "runtime").mkdir()
    (root / "runtime" / "linux.env").write_text("MODE=run\nSESSION=abc123\n")
    monkeypatch.setattr(qa_vm, "running", lambda: ["linux"])
    started = []

    def run(argv, **kwargs):
        started.append(argv)
        env = dict(line.split("=") for line in (root / "runtime" / "unplug.env").read_text().splitlines())
        qa_vm.cut(*(int(env[k]) for k in ("OFF_MS", "ON_MS", "TIMES")))
        return qa_vm.subprocess.CompletedProcess(argv, 0, "", "")
    monkeypatch.setattr(qa_vm.subprocess, "run", run)
    return type("Bus", (), {"plug": staticmethod(plug), "switched": switched, "started": started, "root": root})


def test_an_unplug_cuts_the_power_and_gives_it_back(bus):
    qa_vm.ctl("unplug linux abc123 50 0 3")
    assert bus.switched == [True, False] * 3 and bus.started == [["systemctl", "start", "qa-unplug.service"]]


@pytest.mark.parametrize("request_line", [
    "unplug linux guess 50 0 1", "unplug windows10 abc123 50 0 1", "unplug linux abc123 49 0 1", "unplug linux abc123 10001 0 1",
    "unplug linux abc123 50 0 0", "unplug linux abc123 50 0 11", "unplug linux abc123 9000 1000 4", "unplug linux abc123 -50 0 1",
    "unplug linux abc123 1.5 0 1", "unplug linux abc123",
])
def test_no_power_is_cut_for_anybody_else_or_outside_the_limits(bus, request_line):
    with pytest.raises(qa_vm.Refused):
        qa_vm.ctl(request_line)
    assert bus.switched == [] and bus.started == []


def test_the_power_is_never_cut_during_a_firmware_flash(bus):
    bus.plug(31, product="2fe4")
    with pytest.raises(qa_vm.Refused, match="bootloader"):
        qa_vm.ctl("unplug linux abc123 50 0 1")
    with pytest.raises(qa_vm.Refused, match="bootloader"):  # and it is looked at again just before the switch
        qa_vm.cut(50, 0, 1)
    assert bus.switched == []


def test_no_relay_no_unplug(bus):
    (bus.root / "relay-fitted").unlink()
    with pytest.raises(qa_vm.Refused, match="no relay"):
        qa_vm.ctl("unplug linux abc123 50 0 1")


def test_a_board_that_never_left_the_bus_was_not_unplugged(bus, monkeypatch):
    monkeypatch.setitem(sys.modules, "relay", type("relay", (), {"switch": staticmethod(lambda on: None)}))
    with pytest.raises(RuntimeError, match="never left the bus"):
        qa_vm.cut(50, 0, 1)


def test_the_power_comes_back_whatever_kills_the_unplug():
    unit = (Path(qa_vm.__file__).parent / qa_vm.UNPLUG_UNIT).read_text().splitlines()
    assert "ExecStopPost=/usr/local/lib/espotek-qa/relay.py off" in unit


def test_the_guests_cpus_get_short_turns_once_qemu_is_up(tmp_path, monkeypatch):
    ran, tries = [], []

    class Qmp:
        def __init__(self, path):
            tries.append(path)
            if len(tries) < 3:
                raise FileNotFoundError(path)

        def execute(self, command):
            assert command == "query-cpus-fast"
            return [{"cpu-index": 0, "thread-id": 71}, {"cpu-index": 1, "thread-id": 72}]

    monkeypatch.setattr(qa_vm, "Qmp", Qmp)
    monkeypatch.setattr(qa_vm.subprocess, "run", lambda argv, check: ran.append(argv))
    qa_vm.short_turns(tmp_path / "qmp.sock")
    assert ran == [["chrt", "--other", "--sched-runtime", "200000", "--pid", "0", tid] for tid in ("71", "72")]
