"""Debian GNOME eSIM Manager — native GTK4/Libadwaita eUICC & APN manager."""

from __future__ import annotations

from pathlib import Path

APP_ID = "io.github.uhhngy.EsimManager"
APP_NAME = "eSIM Manager"
PKG_NAME = "debian-gnome-esim-manager"
VERSION = "1.0.1"

PACKAGE_DIR = Path(__file__).resolve().parent
REPO_ROOT = PACKAGE_DIR.parent

SYSTEM_DATA_DIR = Path("/usr/share/debian-gnome-esim-manager")
SYSTEM_HELPER_PATH = Path("/usr/lib/debian-gnome-esim-manager/esim-manager-helper")


def find_asset(filename: str) -> Path:
    """Locate a bundled asset in the repo or installed /usr/share directory."""
    candidates = [
        REPO_ROOT / "assets" / filename,
        SYSTEM_DATA_DIR / filename,
    ]
    for path in candidates:
        if path.is_file():
            return path
    return candidates[0]
