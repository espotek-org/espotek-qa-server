"""Which targets exist, and which platform (golden image) each runs on."""

from __future__ import annotations

from ..config import Config
from . import Platform, Target
from .linux import DEBIAN_I386, UBUNTU_X86_64, LinuxAppImageTarget, LinuxDebTarget, LinuxPlatform
from .macos import MacPlatform, MacTarget
from .windows import (WINDOWS_7, WINDOWS_7_X86, WINDOWS_10, WINDOWS_10_X86, WINDOWS_11, WindowsPlatform,
                      WindowsTarget)

PLATFORMS: dict[str, Platform] = {
    "linux": LinuxPlatform(UBUNTU_X86_64),
    "linux-i386": LinuxPlatform(DEBIAN_I386),
    "windows7": WindowsPlatform(WINDOWS_7),
    "windows7-x86": WindowsPlatform(WINDOWS_7_X86),
    "windows10": WindowsPlatform(WINDOWS_10),
    "windows10-x86": WindowsPlatform(WINDOWS_10_X86),
    "windows11": WindowsPlatform(WINDOWS_11),
    "macos": MacPlatform(),
}

TARGETS: dict[str, Target] = {
    t.id: t
    for t in (
        LinuxDebTarget(PLATFORMS["linux"]),
        LinuxAppImageTarget(PLATFORMS["linux"]),
        LinuxDebTarget(PLATFORMS["linux-i386"]),
        LinuxAppImageTarget(PLATFORMS["linux-i386"]),
        WindowsTarget(PLATFORMS["windows7"]),
        WindowsTarget(PLATFORMS["windows7-x86"]),
        WindowsTarget(PLATFORMS["windows10"]),
        WindowsTarget(PLATFORMS["windows10-x86"]),
        WindowsTarget(PLATFORMS["windows11"]),
        MacTarget(PLATFORMS["macos"]),
    )
}


def platform(name: str) -> Platform:
    if name not in PLATFORMS:
        raise KeyError(f"unknown platform {name!r}; known: {sorted(PLATFORMS)}")
    return PLATFORMS[name]


def targets_for(cfg: Config, ids: list[str] | None) -> list[Target]:
    """The requested targets, or every target on an enabled platform."""
    unknown_platforms = [p for p in cfg.platforms if p not in PLATFORMS]
    if unknown_platforms:
        raise KeyError(f"config.toml enables unknown platforms {unknown_platforms}; known: {sorted(PLATFORMS)}")
    if ids is None:
        return [t for t in TARGETS.values() if t.platform.name in cfg.platforms]
    unknown = [i for i in ids if i not in TARGETS]
    if unknown:
        raise KeyError(f"unknown targets {unknown}; known: {sorted(TARGETS)}")
    return [TARGETS[i] for i in ids]
