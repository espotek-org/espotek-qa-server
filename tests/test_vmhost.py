import struct
import zlib

import pytest

from espotek_qa.vmhost import png_from_ppm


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
