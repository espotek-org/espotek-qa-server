"""App reports shaped like the tester's real ones (the windows11 target of run
20261128-051028-dba7a80), in schema 2 and in schema 3 as the contract defines it."""

from __future__ import annotations

# A slice of the suite's real ids, the 831 Hz battery's included.
IDS = ["hw.board.present", "hw.wiring.sg1", "hw.wiring.sg2", "hw.noise.ch1", "hw.siggen.ch1.sine_831hz",
       "hw.siggen.ch2.square_831hz", "hw.gain.x4", "hw.gain.x4_831hz", "hw.gain.x64_831hz",
       "hw.trigger.ch1_rising_831hz", "hw.transport.iso6.measure_831hz",
       "gui.desktop_1280x720.classic-dark.scope.text100.board", "firmware.round_trip"]

APP = {"version": "2.0.43", "labrador": r"C:\Program Files\EspoTek Labrador\labrador.exe", "labrador_cli": None,
       "firmware": "labrafirm_000D_03.hex"}
PLATFORM = {"os": "Windows", "os_version": "10.0.26300", "arch": "x86_64", "hostname": "QA-WINDOWS"}


def result(test_id: str, status: str = "pass", iteration: int | None = None) -> dict:
    t = {"id": test_id, "group": test_id.split(".")[0], "title": f"title of {test_id}", "status": status,
         "duration_s": 3.4, "message": "" if status == "pass" else "out of range",
         "measurements": [{"name": "freq", "unit": "Hz", "value": 831.2, "expected": 831.0, "min": 829.0,
                           "max": 833.0}],
         "artifacts": [{"path": f"plots/{test_id}.png", "kind": "png", "caption": "plot"}]}
    return t if iteration is None else t | {"iteration": iteration}


def counts(tests: list[dict]) -> dict:
    c = {"pass": 0, "fail": 0, "skip": 0, "error": 0}
    for t in tests:
        c[t["status"]] += 1
    return c


def schema2(tests: list[dict], *, complete: bool) -> dict:
    return {"schema_version": 2, "suite": {"name": "labrador --auto-qa", "commit": None}, "app": APP,
            "platform": PLATFORM, "started_at": "2026-11-28T06:39:04Z",
            "finished_at": "2026-11-28T06:51:33Z" if complete else None, "complete": complete,
            "result": ("pass" if all(t["status"] == "pass" for t in tests) else "fail") if complete else None,
            "counts": counts(tests), "tests": tests,
            "screenshots": [{"id": IDS[11], "path": "screenshots/desktop.png", "caption": "desktop",
                             "expect": "the scope at 1280x720"}]}


def planned(ids: list[str], repeat: int = 1, prerequisites: tuple[str, ...] = ()) -> list[dict]:
    return [{"id": i, "group": i.split(".")[0], "title": f"title of {i}", "level": "standard", "iteration": k,
             "prerequisite": i in prerequisites}
            for k in range(1, repeat + 1) for i in ids]


def schema3(plan: list[dict], done: int, *, level: str = "standard", selection: list[str] | None = None,
            repeat: int = 1, failing: tuple[tuple[str, int], ...] = ()) -> dict:
    """The app's report after `done` of the planned executions, complete once all have run."""
    tests = [result(p["id"], "fail" if (p["id"], p["iteration"]) in failing else "pass", p["iteration"])
             for p in plan[:done]]
    complete = done == len(plan)
    return schema2(tests, complete=complete) | {"schema_version": 3, "level": level, "selection": selection,
                                                "repeat": repeat, "planned": plan}
