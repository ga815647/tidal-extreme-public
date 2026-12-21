"""Describe the manual update path for the installed player."""

import platform

from version_info import read_version_payload


def normalized_architecture(machine=None):
    value = str(machine if machine is not None else platform.machine()).strip().lower()
    if value in ("x86_64", "amd64"):
        return "amd64"
    if value in ("aarch64", "arm64"):
        return "arm64"
    return "unknown"


def read_update_payload(machine=None):
    """Return manual update information without making a release lookup."""
    return {
        "ok": True,
        "current_version": read_version_payload()["display_version"],
        "latest_version": "unknown",
        "update_available": False,
        "architecture": normalized_architecture(machine),
        "download_url": "",
        "download_kind": "",
        "automatic_check": False,
        "release_url": "",
    }
