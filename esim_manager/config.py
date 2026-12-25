"""Persistent user configuration for backend & modem preferences."""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

BACKEND_CHOICES: list[tuple[str, str]] = [
    ("auto", "Auto-detect (Recommended)"),
    ("mbim", "MBIM (Native lpac driver)"),
    ("mbim_bridge", "MBIM (mbimcli proxy bridge)"),
    ("qmi", "QMI (Native lpac driver)"),
    ("qmi_bridge", "QMI (qmicli proxy bridge — Quectel EG25-G, etc.)"),
    ("at", "AT Serial Port (lpac at driver)"),
    ("pcsc", "PC/SC Smartcard Reader (USB / ExpressCard)"),
]


@dataclass
class BackendSettings:
    backend: str = "auto"
    device: str = ""
    sim_slot: int = 1
    use_proxy: bool = True
    skip_slot_mapping: bool = True
    pause_mm_for_at: bool = False
    lpac_path: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "BackendSettings":
        valid_backends = {k for k, _ in BACKEND_CHOICES}
        backend = str(raw.get("backend") or "auto")
        if backend not in valid_backends:
            backend = "auto"
        try:
            sim_slot = max(1, min(4, int(raw.get("sim_slot", 1))))
        except (TypeError, ValueError):
            sim_slot = 1
        return cls(
            backend=backend,
            device=str(raw.get("device") or "").strip(),
            sim_slot=sim_slot,
            use_proxy=bool(raw.get("use_proxy", True)),
            skip_slot_mapping=bool(raw.get("skip_slot_mapping", True)),
            pause_mm_for_at=bool(raw.get("pause_mm_for_at", False)),
            lpac_path=str(raw.get("lpac_path") or "").strip(),
        )


def config_file_path() -> Path:
    base = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config"))
    return base / "debian-gnome-esim-manager" / "settings.json"


def load_settings() -> BackendSettings:
    path = config_file_path()
    if not path.is_file():
        return BackendSettings()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return BackendSettings.from_dict(data)
    except (OSError, json.JSONDecodeError):
        pass
    return BackendSettings()


def save_settings(settings: BackendSettings) -> None:
    path = config_file_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(settings.to_dict(), indent=2) + "\n", encoding="utf-8")
