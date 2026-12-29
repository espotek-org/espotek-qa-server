from pathlib import Path
from types import SimpleNamespace

import pytest

from espotek_qa.checks import Checks
from espotek_qa.platforms.macos import MacTarget


class Guest:
    """A Mac where every command works, except Apple's two checks on a build without EspoTek's signatures."""

    def put(self, *_):
        pass

    def run(self, cmd, **_):
        apple = "stapler validate" in cmd or "spctl --assess" in cmd
        out = "0xba94" if "SPUSB" in cmd else "x86_64 arm64" if "lipo" in cmd else "labrafirm_0019_03.hex"
        return SimpleNamespace(returncode=1 if apple else 0, stdout=out, stderr="rejected" if apple else "")


@pytest.mark.parametrize("signed, failed", [(True, {"install.stapled", "install.gatekeeper"}), (False, set())])
def test_only_a_published_release_has_to_be_notarized(signed, failed):
    checks = Checks("install")
    MacTarget(None).install(Guest(), Path("Labrador-for-macOS.dmg"), signed, checks, Path("log"), lambda _: None)
    assert {i["id"] for i in checks.items if i["status"] == "fail"} == failed
    assert "install.codesign" in {i["id"] for i in checks.items}
