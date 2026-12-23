import struct
import zlib

import pytest

from espotek_qa.vmhost import DistinctScreens, png_from_ppm


def test_a_screendump_becomes_a_png_with_the_same_pixels():
    pixels = bytes(range(18))  # 3x2, RGB
    png = png_from_ppm(b"P6\n3 2\n255\n" + pixels)
    assert png.startswith(b"\x89PNG\r\n\x1a\n") and struct.unpack(">II", png[16:24]) == (3, 2)
    n, at = struct.unpack(">I", png[33:37])[0], 41
    assert zlib.decompress(png[at:at + n]) == b"\0" + pixels[:9] + b"\0" + pixels[9:]


@pytest.mark.parametrize("ppm", [b"", b"\x89PNG", b"P6\n3 2\n255\n" + b"x" * 17])
def test_a_broken_screendump_raises(ppm):
    with pytest.raises(ValueError):
        png_from_ppm(ppm)


class PoweringOff:
    """A VM whose screen can't be read, and which then is or isn't off."""

    def __init__(self, exits: bool):
        self.exits = exits

    def screendump(self, path):
        raise RuntimeError("the VM host refused or failed `screendump linux-i386` (exit 1)")

    def wait_exit(self, timeout):
        return self.exits


def test_an_installer_may_power_off_while_its_screen_is_read(tmp_path):
    screens = DistinctScreens(PoweringOff(exits=True), tmp_path)
    screens.take(1.0)
    assert screens.count == 0
    with pytest.raises(RuntimeError, match="screendump"):
        DistinctScreens(PoweringOff(exits=False), tmp_path).take(1.0)
