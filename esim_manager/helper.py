#!/usr/bin/python3
"""Privileged JSON-RPC eUICC backend supporting MBIM, QMI, AT, and PC/SC on Debian.

Supports:
- Native lpac drivers (mbim, qmi, at, pcsc)
- Built-in qmicli -p stdio APDU bridge (works with stock lpac + ModemManager on Quectel EG25-G, etc.)
- Built-in mbimcli -p stdio APDU bridge (fallback for MBIM modems with stock lpac)
- Automatic detection of FM350-GL custom lpac, Quectel/QMI modems, MBIM modems, AT modems, and PC/SC readers
"""

from __future__ import annotations

import atexit
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

FM350_LPAC_BIN = "/usr/local/lib/fm350/esim/lpac"
FM350_GSMA_CA = "/usr/local/lib/fm350/esim/gsma.pem"
SYSTEM_CA = "/etc/ssl/certs/ca-certificates.crt"
FM350_RECOVER_BIN = "/usr/local/sbin/fm350-recover"

ICCID_RE = re.compile(r"^\d{18,22}$")
HEX_RE = re.compile(r"^[0-9A-Fa-f]+$")
CA_BUNDLE_PATH: Optional[str] = None


def emit(obj: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(obj, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def find_bundled_gsma_ca() -> Optional[str]:
    here = Path(__file__).resolve()
    candidates = [
        here.parent.parent / "assets" / "gsma-rsp2-root-ci1.pem",
        Path("/usr/share/debian-gnome-esim-manager/gsma-rsp2-root-ci1.pem"),
        Path(FM350_GSMA_CA),
    ]
    for p in candidates:
        if p.is_file():
            return str(p)
    return None


def cleanup_ca_bundle() -> None:
    global CA_BUNDLE_PATH
    if CA_BUNDLE_PATH and os.path.exists(CA_BUNDLE_PATH):
        try:
            os.unlink(CA_BUNDLE_PATH)
        except OSError:
            pass
    CA_BUNDLE_PATH = None


def ensure_ca_bundle() -> Optional[str]:
    """Build a combined CA bundle with system roots + GSMA RSP2 Root CI1."""
    global CA_BUNDLE_PATH
    if CA_BUNDLE_PATH and os.path.exists(CA_BUNDLE_PATH):
        return CA_BUNDLE_PATH

    parts: list[bytes] = []
    if os.path.isfile(SYSTEM_CA):
        try:
            data = Path(SYSTEM_CA).read_bytes()
            if len(data) > 4096:
                parts.append(data)
        except OSError:
            pass

    gsma_ca = find_bundled_gsma_ca()
    if gsma_ca:
        try:
            parts.append(Path(gsma_ca).read_bytes())
        except OSError:
            pass

    if not parts:
        return None

    fd, path = tempfile.mkstemp(prefix="esim-mgr-ca-", suffix=".pem")
    os.chmod(path, 0o600)
    with os.fdopen(fd, "wb") as out:
        for chunk in parts:
            out.write(chunk)
            if not chunk.endswith(b"\n"):
                out.write(b"\n")

    CA_BUNDLE_PATH = path
    atexit.register(cleanup_ca_bundle)
    return path


def _colon_hex(hex_str: str) -> str:
    clean = re.sub(r"[^0-9A-Fa-f]", "", hex_str).upper()
    if len(clean) % 2 != 0 or not clean:
        raise ValueError(f"Invalid hex payload length: {len(clean)}")
    return ":".join(clean[i : i + 2] for i in range(0, len(clean), 2))


def _binary_supports_private_input(lpac_bin: str) -> bool:
    try:
        return b"FM350_PRIVATE_INPUT" in Path(lpac_bin).read_bytes()
    except OSError:
        return False


def _probe_lpac_drivers(lpac_bin: str) -> tuple[list[str], list[str]]:
    """Return (apdu_drivers, http_drivers) supported by lpac_bin."""
    for probe_apdu in ("stdio", "mbim", "qmi", "at", "pcsc"):
        env = os.environ.copy()
        env["LPAC_APDU"] = probe_apdu
        try:
            proc = subprocess.run(
                [lpac_bin, "driver", "list"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
                timeout=5,
            )
        except (OSError, subprocess.TimeoutExpired):
            continue
        for line in proc.stdout.splitlines():
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if obj.get("type") == "driver":
                payload = obj.get("payload") or {}
                apdu = list(payload.get("LPAC_APDU") or [])
                http = list(payload.get("LPAC_HTTP") or [])
                if apdu:
                    return apdu, http
    return [], []


def _query_mm_ports() -> tuple[str, dict[str, list[str]]]:
    """Return (primary_port_type, {'mbim': [...], 'qmi': [...], 'at': [...]}) from ModemManager."""
    ports: dict[str, list[str]] = {"mbim": [], "qmi": [], "at": []}
    if not shutil.which("mmcli"):
        return "", ports
    try:
        proc = subprocess.run(
            ["mmcli", "-m", "any", "-K"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return "", ports
    if proc.returncode != 0:
        return "", ports

    primary = ""
    for line in proc.stdout.splitlines():
        if ":" not in line:
            continue
        k, v = line.split(":", 1)
        k, v = k.strip(), v.strip()
        if k == "modem.generic.primary-port" and v != "--":
            primary = v
        elif k.startswith("modem.generic.ports.value[") and v != "--":
            m = re.match(r"^([^\s]+)\s+\(([^)]+)\)$", v)
            if m:
                dev_name, ptype = m.group(1), m.group(2).lower()
                if ptype in ports:
                    ports[ptype].append(f"/dev/{dev_name}")

    primary_type = ""
    for ptype in ("mbim", "qmi", "at"):
        if primary and f"/dev/{primary}" in ports[ptype]:
            primary_type = ptype
            break
    return primary_type, ports


@dataclass
class ResolvedBackend:
    mode: str  # mbim | mbim_bridge | qmi | qmi_bridge | at | pcsc
    lpac_bin: str
    device: str
    sim_slot: int
    use_proxy: bool
    skip_slot_mapping: bool
    pause_mm_for_at: bool
    private_input: bool
    summary: str


def _pick_lpac_binary(requested_path: str, prefer_fm350: bool) -> str:
    if requested_path:
        if os.path.isfile(requested_path) and os.access(requested_path, os.X_OK):
            return requested_path
        raise RuntimeError(f"Configured lpac binary not found or not executable: {requested_path}")

    if prefer_fm350 and os.path.isfile(FM350_LPAC_BIN) and os.access(FM350_LPAC_BIN, os.X_OK):
        return FM350_LPAC_BIN

    sys_lpac = shutil.which("lpac")
    if sys_lpac:
        return sys_lpac

    if os.path.isfile(FM350_LPAC_BIN) and os.access(FM350_LPAC_BIN, os.X_OK):
        return FM350_LPAC_BIN

    raise RuntimeError(
        "No 'lpac' binary found. Install lpac (https://github.com/estkme-group/lpac/releases) "
        "or configure a custom path in Backend Settings."
    )


def resolve_backend(cfg: dict[str, Any]) -> ResolvedBackend:
    req_backend = str(cfg.get("backend") or "auto")
    req_dev = str(cfg.get("device") or "").strip()
    sim_slot = max(1, min(4, int(cfg.get("sim_slot", 1))))
    use_proxy = bool(cfg.get("use_proxy", True))
    skip_slot_mapping = bool(cfg.get("skip_slot_mapping", True))
    pause_mm_for_at = bool(cfg.get("pause_mm_for_at", False))
    req_lpac = str(cfg.get("lpac_path") or "").strip()

    mm_primary_type, mm_ports = _query_mm_ports()
    wwan_mbims = sorted(glob.glob("/dev/wwan*mbim*"))
    cdc_wdms = sorted(glob.glob("/dev/cdc-wdm*"))
    at_devs = sorted(glob.glob("/dev/wwan*at*") + glob.glob("/dev/ttyUSB*") + glob.glob("/dev/ttyACM*"))

    # FM350 fast path on ThinkPad X1 (custom MBIM lpac + /dev/wwan0mbim0)
    is_fm350_present = os.path.exists("/dev/wwan0mbim0") and os.path.isfile(FM350_LPAC_BIN)

    if req_backend == "auto":
        # 1. FM350 custom native MBIM lpac
        if is_fm350_present and not req_lpac and not req_dev:
            lpac_bin = FM350_LPAC_BIN
            return ResolvedBackend(
                mode="mbim",
                lpac_bin=lpac_bin,
                device="/dev/wwan0mbim0",
                sim_slot=sim_slot,
                use_proxy=True,
                skip_slot_mapping=True,
                pause_mm_for_at=False,
                private_input=_binary_supports_private_input(lpac_bin),
                summary="MBIM (Native lpac) on /dev/wwan0mbim0",
            )

        lpac_bin = _pick_lpac_binary(req_lpac, prefer_fm350=is_fm350_present)
        apdu_drivers, _ = _probe_lpac_drivers(lpac_bin)
        priv_in = _binary_supports_private_input(lpac_bin)

        # 2. ModemManager primary port is QMI (e.g. Quectel EG25-G on ThinkPad X230!)
        qmi_dev = req_dev or (mm_ports["qmi"][0] if mm_ports["qmi"] else (cdc_wdms[0] if mm_primary_type == "qmi" and cdc_wdms else ""))
        if mm_primary_type == "qmi" and qmi_dev:
            if "qmi" in apdu_drivers:
                return ResolvedBackend(
                    mode="qmi",
                    lpac_bin=lpac_bin,
                    device=qmi_dev,
                    sim_slot=sim_slot,
                    use_proxy=use_proxy,
                    skip_slot_mapping=skip_slot_mapping,
                    pause_mm_for_at=False,
                    private_input=priv_in,
                    summary=f"QMI (Native lpac) on {qmi_dev} (slot {sim_slot})",
                )
            if "stdio" in apdu_drivers and shutil.which("qmicli"):
                return ResolvedBackend(
                    mode="qmi_bridge",
                    lpac_bin=lpac_bin,
                    device=qmi_dev,
                    sim_slot=sim_slot,
                    use_proxy=use_proxy,
                    skip_slot_mapping=skip_slot_mapping,
                    pause_mm_for_at=False,
                    private_input=priv_in,
                    summary=f"QMI Proxy Bridge (qmicli) on {qmi_dev} (slot {sim_slot})",
                )

        # 3. ModemManager primary port is MBIM (or /dev/wwan*mbim* exists)
        mbim_dev = req_dev or (mm_ports["mbim"][0] if mm_ports["mbim"] else (wwan_mbims[0] if wwan_mbims else ""))
        if (mm_primary_type == "mbim" or wwan_mbims) and mbim_dev:
            if "mbim" in apdu_drivers:
                return ResolvedBackend(
                    mode="mbim",
                    lpac_bin=lpac_bin,
                    device=mbim_dev,
                    sim_slot=sim_slot,
                    use_proxy=use_proxy,
                    skip_slot_mapping=skip_slot_mapping,
                    pause_mm_for_at=False,
                    private_input=priv_in,
                    summary=f"MBIM (Native lpac) on {mbim_dev}",
                )
            if "stdio" in apdu_drivers and shutil.which("mbimcli"):
                return ResolvedBackend(
                    mode="mbim_bridge",
                    lpac_bin=lpac_bin,
                    device=mbim_dev,
                    sim_slot=sim_slot,
                    use_proxy=use_proxy,
                    skip_slot_mapping=skip_slot_mapping,
                    pause_mm_for_at=False,
                    private_input=priv_in,
                    summary=f"MBIM Proxy Bridge (mbimcli) on {mbim_dev}",
                )

        # 4. Unclassified /dev/cdc-wdm0 fallback (prefer QMI bridge if qmicli present)
        if cdc_wdms:
            dev = req_dev or cdc_wdms[0]
            if "stdio" in apdu_drivers and shutil.which("qmicli"):
                return ResolvedBackend(
                    mode="qmi_bridge",
                    lpac_bin=lpac_bin,
                    device=dev,
                    sim_slot=sim_slot,
                    use_proxy=use_proxy,
                    skip_slot_mapping=skip_slot_mapping,
                    pause_mm_for_at=False,
                    private_input=priv_in,
                    summary=f"QMI Proxy Bridge (qmicli) on {dev} (slot {sim_slot})",
                )

        # 5. AT port fallback (e.g. Quectel EG25-G /dev/ttyUSB2 if QMI unavailable)
        at_dev = req_dev or (mm_ports["at"][0] if mm_ports["at"] else (at_devs[0] if at_devs else ""))
        if at_dev and "at" in apdu_drivers:
            return ResolvedBackend(
                mode="at",
                lpac_bin=lpac_bin,
                device=at_dev,
                sim_slot=sim_slot,
                use_proxy=use_proxy,
                skip_slot_mapping=skip_slot_mapping,
                pause_mm_for_at=pause_mm_for_at,
                private_input=priv_in,
                summary=f"AT Serial (lpac at) on {at_dev}",
            )

        # 6. PC/SC smartcard reader fallback
        if "pcsc" in apdu_drivers:
            return ResolvedBackend(
                mode="pcsc",
                lpac_bin=lpac_bin,
                device=req_dev,
                sim_slot=sim_slot,
                use_proxy=False,
                skip_slot_mapping=False,
                pause_mm_for_at=False,
                private_input=priv_in,
                summary="PC/SC Smartcard Reader (lpac pcsc)",
            )

        raise RuntimeError(
            "Could not auto-detect an eUICC modem or PC/SC reader. "
            "Check modem state or pick a backend manually in Backend Settings."
        )

    # Explicit user-selected backend
    prefer_fm350 = req_backend == "mbim" and is_fm350_present
    lpac_bin = _pick_lpac_binary(req_lpac, prefer_fm350=prefer_fm350)
    priv_in = _binary_supports_private_input(lpac_bin)

    if req_backend in ("mbim", "mbim_bridge"):
        dev = req_dev or (mm_ports["mbim"][0] if mm_ports["mbim"] else (wwan_mbims[0] if wwan_mbims else (cdc_wdms[0] if cdc_wdms else "/dev/wwan0mbim0")))
        label = "MBIM (Native lpac)" if req_backend == "mbim" else "MBIM Proxy Bridge (mbimcli)"
        return ResolvedBackend(
            mode=req_backend,
            lpac_bin=lpac_bin,
            device=dev,
            sim_slot=sim_slot,
            use_proxy=use_proxy,
            skip_slot_mapping=skip_slot_mapping,
            pause_mm_for_at=False,
            private_input=priv_in,
            summary=f"{label} on {dev}",
        )

    if req_backend in ("qmi", "qmi_bridge"):
        dev = req_dev or (mm_ports["qmi"][0] if mm_ports["qmi"] else (cdc_wdms[0] if cdc_wdms else "/dev/cdc-wdm0"))
        label = "QMI (Native lpac)" if req_backend == "qmi" else "QMI Proxy Bridge (qmicli)"
        return ResolvedBackend(
            mode=req_backend,
            lpac_bin=lpac_bin,
            device=dev,
            sim_slot=sim_slot,
            use_proxy=use_proxy,
            skip_slot_mapping=False,
            pause_mm_for_at=False,
            private_input=priv_in,
            summary=f"{label} on {dev} (slot {sim_slot})",
        )

    if req_backend == "at":
        dev = req_dev or (mm_ports["at"][0] if mm_ports["at"] else (at_devs[0] if at_devs else "/dev/ttyUSB2"))
        return ResolvedBackend(
            mode="at",
            lpac_bin=lpac_bin,
            device=dev,
            sim_slot=sim_slot,
            use_proxy=False,
            skip_slot_mapping=False,
            pause_mm_for_at=pause_mm_for_at,
            private_input=priv_in,
            summary=f"AT Serial (lpac at) on {dev}",
        )

    if req_backend == "pcsc":
        return ResolvedBackend(
            mode="pcsc",
            lpac_bin=lpac_bin,
            device=req_dev,
            sim_slot=sim_slot,
            use_proxy=False,
            skip_slot_mapping=False,
            pause_mm_for_at=False,
            private_input=priv_in,
            summary=f"PC/SC Smartcard Reader{f' ({req_dev})' if req_dev else ''}",
        )

    raise ValueError(f"Unsupported backend: {req_backend}")


class QmiStdioBridge:
    """Bridges lpac LPAC_APDU=stdio JSON APDU requests to qmicli UIM commands."""

    def __init__(self, device: str, slot: int = 1, use_proxy: bool = True) -> None:
        self.device = device
        self.slot = slot
        self.use_proxy = use_proxy
        self.cid: Optional[int] = None
        self.channel_id: Optional[int] = None

    def _base_cmd(self) -> list[str]:
        cmd = ["qmicli"]
        if self.use_proxy:
            cmd.append("-p")
        cmd.extend(["-d", self.device])
        return cmd

    def _run_qmi(self, extra_args: list[str], keep_cid: bool = True) -> str:
        cmd = self._base_cmd()
        if self.cid is not None:
            cmd.append(f"--client-cid={self.cid}")
        if keep_cid:
            cmd.append("--client-no-release-cid")
        cmd.extend(extra_args)
        proc = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=20,
        )
        if proc.returncode != 0:
            raise RuntimeError((proc.stderr or proc.stdout).strip() or f"qmicli failed (rc={proc.returncode})")
        return proc.stdout

    def handle(self, func: str, param: Any) -> dict[str, Any]:
        if func == "connect":
            if not os.path.exists(self.device):
                raise RuntimeError(f"QMI device not found: {self.device}")
            out = self._run_qmi(["--uim-noop"], keep_cid=True)
            m = re.search(r"CID:\s*'?(\d+)'?", out)
            if m:
                self.cid = int(m.group(1))
            return {"ecode": 0}

        if func == "disconnect":
            self.cleanup()
            return {"ecode": 0}

        if func == "logic_channel_open":
            aid_colon = _colon_hex(str(param or ""))
            out = self._run_qmi([f"--uim-open-logical-channel={self.slot},{aid_colon}"], keep_cid=True)
            m = re.search(r"Open Logical Channel operation successfully completed:\s*(\d+)", out)
            if not m:
                raise RuntimeError(f"Could not parse QMI logical channel ID from: {out.strip()}")
            self.channel_id = int(m.group(1))
            return {"ecode": self.channel_id}

        if func == "logic_channel_close":
            ch = int(param) if param is not None and str(param).isdigit() else self.channel_id
            if ch is not None:
                try:
                    self._run_qmi([f"--uim-close-logical-channel={self.slot},{ch}"], keep_cid=True)
                finally:
                    self.channel_id = None
            return {"ecode": 0}

        if func == "transmit":
            if self.channel_id is None:
                raise RuntimeError("No QMI logical channel open")
            apdu_colon = _colon_hex(str(param or ""))
            out = self._run_qmi([f"--uim-send-apdu={self.slot},{self.channel_id},{apdu_colon}"], keep_cid=True)
            marker = "Send APDU operation successfully completed:"
            idx = out.find(marker)
            if idx == -1:
                raise RuntimeError(f"Unexpected QMI APDU output: {out.strip()}")
            tail = out[idx + len(marker) :]
            # Stop before any trailing "[/dev/...] Client ID not released:" block
            hex_lines: list[str] = []
            for line in tail.splitlines():
                stripped = line.strip()
                if not stripped:
                    continue
                if stripped.startswith("[") or "Client ID" in stripped:
                    break
                hex_lines.append(stripped)
            resp_hex = re.sub(r"[^0-9A-Fa-f]", "", "".join(hex_lines)).upper()
            if not resp_hex or not HEX_RE.match(resp_hex):
                raise RuntimeError(f"Empty or invalid QMI APDU response: {tail.strip()}")
            return {"ecode": 0, "data": resp_hex}

        raise RuntimeError(f"Unhandled APDU stdio func: {func}")

    def cleanup(self) -> None:
        if self.channel_id is not None:
            try:
                self._run_qmi([f"--uim-close-logical-channel={self.slot},{self.channel_id}"], keep_cid=True)
            except Exception:
                pass
            self.channel_id = None
        if self.cid is not None:
            cid = self.cid
            self.cid = None
            try:
                cmd = self._base_cmd() + [f"--client-cid={cid}", "--uim-noop"]
                subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
            except Exception:
                pass


class MbimStdioBridge:
    """Bridges lpac LPAC_APDU=stdio JSON APDU requests to mbimcli UICC commands."""

    def __init__(self, device: str, use_proxy: bool = True) -> None:
        self.device = device
        self.use_proxy = use_proxy
        self.channel_id: Optional[int] = None

    def _run_mbim(self, arg: str) -> str:
        cmd = ["mbimcli"]
        if self.use_proxy:
            cmd.append("-p")
        cmd.extend(["-d", self.device, arg])
        proc = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=20,
        )
        if proc.returncode != 0:
            raise RuntimeError((proc.stderr or proc.stdout).strip() or f"mbimcli failed (rc={proc.returncode})")
        return proc.stdout

    def handle(self, func: str, param: Any) -> dict[str, Any]:
        if func == "connect":
            if not os.path.exists(self.device):
                raise RuntimeError(f"MBIM device not found: {self.device}")
            return {"ecode": 0}

        if func == "disconnect":
            self.cleanup()
            return {"ecode": 0}

        if func == "logic_channel_open":
            aid = re.sub(r"[^0-9A-Fa-f]", "", str(param or "")).lower()
            out = self._run_mbim(f"--ms-set-uicc-open-channel=application-id={aid},channel-group=1")
            m = re.search(r"channel:\s*(\d+)", out)
            if not m:
                raise RuntimeError(f"Could not parse MBIM channel ID from: {out.strip()}")
            self.channel_id = int(m.group(1))
            return {"ecode": self.channel_id}

        if func == "logic_channel_close":
            ch = int(param) if param is not None and str(param).isdigit() else self.channel_id
            if ch is not None:
                try:
                    self._run_mbim(f"--ms-set-uicc-close-channel=channel={ch}")
                finally:
                    self.channel_id = None
            return {"ecode": 0}

        if func == "transmit":
            if self.channel_id is None:
                raise RuntimeError("No MBIM logical channel open")
            apdu = re.sub(r"[^0-9A-Fa-f]", "", str(param or "")).upper()
            out = self._run_mbim(f"--ms-set-uicc-apdu=channel={self.channel_id},command={apdu}")
            m_status = re.search(r"status:\s*(\d+)", out)
            m_resp = re.search(r"response:\s*(.+)", out)
            if not m_status:
                raise RuntimeError(f"Could not parse MBIM APDU status from: {out.strip()}")
            status_int = int(m_status.group(1))
            sw_be = f"{status_int:04X}"
            sw_hex = sw_be[2:4] + sw_be[0:2]
            resp_raw = (m_resp.group(1).strip() if m_resp else "")
            if resp_raw and resp_raw != "(null)":
                resp_hex = re.sub(r"[^0-9A-Fa-f]", "", resp_raw).upper()
                return {"ecode": 0, "data": f"{resp_hex}{sw_hex}"}
            return {"ecode": 0, "data": sw_hex}

        raise RuntimeError(f"Unhandled APDU stdio func: {func}")

    def cleanup(self) -> None:
        if self.channel_id is not None:
            try:
                self._run_mbim(f"--ms-set-uicc-close-channel=channel={self.channel_id}")
            except Exception:
                pass
            self.channel_id = None


class _PauseModemManager:
    """Optionally pauses ModemManager during direct AT serial port access."""

    def __init__(self, enabled: bool) -> None:
        self.enabled = enabled and os.geteuid() == 0
        self._was_active = False

    def __enter__(self) -> None:
        if not self.enabled:
            return
        res = subprocess.run(
            ["systemctl", "is-active", "--quiet", "ModemManager.service"],
            timeout=5,
        )
        if res.returncode == 0:
            self._was_active = True
            subprocess.run(["systemctl", "stop", "ModemManager.service"], timeout=15)
            time.sleep(0.5)

    def __exit__(self, _exc_type: Any, _exc: Any, _tb: Any) -> None:
        if self._was_active:
            subprocess.run(["systemctl", "start", "--no-block", "ModemManager.service"], timeout=10)


def _build_lpac_env(backend: ResolvedBackend, extra: Optional[dict[str, str]] = None) -> dict[str, str]:
    env = os.environ.copy()
    env["LPAC_HTTP"] = "curl"
    ca = ensure_ca_bundle()
    if ca:
        env["LPAC_HTTP_TRUST_STORE"] = ca

    if backend.mode == "mbim":
        env["LPAC_APDU"] = "mbim"
        env["LPAC_APDU_MBIM_DEVICE"] = backend.device
        env["LPAC_APDU_MBIM_USE_PROXY"] = "1" if backend.use_proxy else "0"
        if backend.skip_slot_mapping:
            env["LPAC_APDU_MBIM_SKIP_SLOT_MAPPING"] = "1"
        else:
            env.pop("LPAC_APDU_MBIM_SKIP_SLOT_MAPPING", None)
    elif backend.mode == "qmi":
        env["LPAC_APDU"] = "qmi"
        env["LPAC_APDU_QMI_DEVICE"] = backend.device
        env["LPAC_APDU_QMI_UIM_SLOT"] = str(backend.sim_slot)
        env["LPAC_APDU_QMI_USE_PROXY"] = "1" if backend.use_proxy else "0"
    elif backend.mode in ("qmi_bridge", "mbim_bridge"):
        env["LPAC_APDU"] = "stdio"
    elif backend.mode == "at":
        env["LPAC_APDU"] = "at"
        env["LPAC_APDU_AT_DEVICE"] = backend.device
    elif backend.mode == "pcsc":
        env["LPAC_APDU"] = "pcsc"
        if backend.device:
            env["LPAC_APDU_PCSC_DRV_NAME"] = backend.device

    if extra:
        env.update(extra)
    return env


def run_lpac(
    backend: ResolvedBackend,
    args: list[str],
    req_id: Any,
    stdin_data: Optional[str] = None,
    extra_env: Optional[dict[str, str]] = None,
    timeout: int = 180,
) -> tuple[int, Optional[dict[str, Any]], str]:
    """Execute lpac using either a native APDU driver or our QMI/MBIM stdio bridge."""
    if backend.mode in ("mbim", "qmi", "at") and backend.device and not os.path.exists(backend.device):
        return (
            -1,
            None,
            f"Modem control device {backend.device} is not present. Check modem state or Backend Settings.",
        )

    use_stdio_bridge = backend.mode in ("qmi_bridge", "mbim_bridge")
    if use_stdio_bridge and stdin_data is not None:
        # Cannot mix FM350_PRIVATE_INPUT stdin with stdio APDU JSON pipe
        raise RuntimeError("Internal error: stdin_data cannot be combined with stdio APDU bridge")

    env = _build_lpac_env(backend, extra_env)

    with _PauseModemManager(backend.mode == "at" and backend.pause_mm_for_at):
        proc = subprocess.Popen(
            [backend.lpac_bin] + args,
            stdin=subprocess.PIPE if (use_stdio_bridge or stdin_data is not None) else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
            env=env,
        )

        if stdin_data is not None and proc.stdin is not None:
            try:
                proc.stdin.write(stdin_data)
                proc.stdin.flush()
                proc.stdin.close()
            except BrokenPipeError:
                pass

        bridge: Optional[Any] = None
        if backend.mode == "qmi_bridge":
            bridge = QmiStdioBridge(backend.device, slot=backend.sim_slot, use_proxy=backend.use_proxy)
        elif backend.mode == "mbim_bridge":
            bridge = MbimStdioBridge(backend.device, use_proxy=backend.use_proxy)

        # Watchdog timer to enforce overall timeout cleanly
        timed_out = False

        def kill_on_timeout() -> None:
            nonlocal timed_out
            timed_out = True
            try:
                proc.kill()
            except OSError:
                pass

        timer = threading.Timer(timeout, kill_on_timeout)
        timer.daemon = True
        timer.start()

        lpa_obj: Optional[dict[str, Any]] = None
        bridge_error: Optional[str] = None
        assert proc.stdout is not None

        try:
            for raw_line in proc.stdout:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    parsed = json.loads(line)
                except json.JSONDecodeError:
                    continue
                msg_type = parsed.get("type")
                if msg_type == "progress":
                    step = parsed.get("payload", {}).get("message", "")
                    if step:
                        emit({"event": "progress", "id": req_id, "step": step})
                elif msg_type == "lpa":
                    lpa_obj = parsed
                elif msg_type == "apdu" and bridge is not None and proc.stdin is not None:
                    req_payload = parsed.get("payload") or {}
                    try:
                        resp_payload = bridge.handle(req_payload.get("func", ""), req_payload.get("param"))
                    except Exception as exc:
                        bridge_error = str(exc)
                        resp_payload = {"ecode": -1}
                    try:
                        proc.stdin.write(json.dumps({"type": "apdu", "payload": resp_payload}) + "\n")
                        proc.stdin.flush()
                    except BrokenPipeError:
                        break
            rc = proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
            timed_out = True
            rc = -1
        finally:
            timer.cancel()
            if bridge is not None:
                bridge.cleanup()

        stderr_text = proc.stderr.read().strip() if proc.stderr else ""
        if timed_out:
            return -1, None, f"lpac {' '.join(args[:2])} timed out after {timeout}s"
        if bridge_error and (rc != 0 or not lpa_obj):
            stderr_text = f"{bridge_error} ({stderr_text})" if stderr_text else bridge_error
        return rc, lpa_obj, stderr_text


def extract_lpa_data(
    rc: int, obj: Optional[dict[str, Any]], stderr_text: str, op_name: str
) -> Any:
    if obj and isinstance(obj.get("payload"), dict):
        payload = obj["payload"]
        if rc == 0 and payload.get("code") == 0:
            return payload.get("data")
        msg = payload.get("message") or "unknown error"
        data = payload.get("data")
        detail = f"{msg}"
        if data:
            detail += f": {data}"
        if stderr_text:
            detail += f" ({stderr_text})"
        raise RuntimeError(f"{op_name} failed: {detail}")
    raise RuntimeError(
        f"{op_name} failed (exit {rc}): {stderr_text or 'no response from eUICC'}"
    )


def validate_iccid(iccid: Any) -> str:
    if not isinstance(iccid, str) or not ICCID_RE.match(iccid.strip()):
        raise ValueError("Invalid ICCID format (expected 18-22 digits)")
    return iccid.strip()


def validate_activation_code(code: Any) -> str:
    if not isinstance(code, str):
        raise ValueError("Activation code must be a string")
    cleaned = code.strip()
    if "\n" in cleaned or "\r" in cleaned:
        raise ValueError("Activation code must be a single line")
    if not cleaned.upper().startswith("LPA:1$"):
        raise ValueError("Activation code must start with LPA:1$")
    cleaned = "LPA:1$" + cleaned[6:]
    parts = cleaned.split("$")
    if len(parts) < 3 or not parts[1].strip():
        raise ValueError("Activation code must include SM-DP+ address (LPA:1$<smdp>$<matching_id>)")
    return cleaned


def list_profiles(backend: ResolvedBackend, req_id: Any) -> list[dict[str, Any]]:
    rc, obj, err = run_lpac(backend, ["profile", "list"], req_id)
    data = extract_lpa_data(rc, obj, err, "profile list")
    return data if isinstance(data, list) else []


def list_notifications(backend: ResolvedBackend, req_id: Any) -> list[dict[str, Any]]:
    rc, obj, err = run_lpac(backend, ["notification", "list"], req_id)
    data = extract_lpa_data(rc, obj, err, "notification list")
    return data if isinstance(data, list) else []


def get_chip_info(backend: ResolvedBackend, req_id: Any) -> dict[str, Any]:
    rc, obj, err = run_lpac(backend, ["chip", "info"], req_id)
    data = extract_lpa_data(rc, obj, err, "chip info")
    return data if isinstance(data, dict) else {}


def process_new_notifications(
    backend: ResolvedBackend, req_id: Any, before_seqs: set[int]
) -> tuple[list[int], list[str]]:
    processed: list[int] = []
    warnings: list[str] = []
    try:
        current = list_notifications(backend, req_id)
    except Exception as exc:
        warnings.append(f"Could not read notifications after change: {exc}")
        return processed, warnings

    new_items = [
        item for item in current if isinstance(item.get("seqNumber"), int) and item["seqNumber"] not in before_seqs
    ]
    for item in new_items:
        seq = item["seqNumber"]
        op = item.get("profileManagementOperation", "notification")
        emit({"event": "progress", "id": req_id, "step": f"Sending GSMA {op} notification (#{seq})"})
        rc, obj, err = run_lpac(backend, ["notification", "process", str(seq), "-r"], req_id)
        try:
            extract_lpa_data(rc, obj, err, f"notification process {seq}")
            processed.append(seq)
        except Exception as exc:
            warnings.append(f"Notification #{seq} ({op}) could not be sent: {exc}")
    return processed, warnings


def handle_request(req: dict[str, Any]) -> dict[str, Any]:
    req_id = req.get("id")
    action = req.get("action")
    params = req.get("params") or {}
    cfg = req.get("config") or {}

    if action == "ping":
        return {"id": req_id, "ok": True, "data": {"uid": os.geteuid()}}

    if action == "detect_backend":
        backend = resolve_backend(cfg)
        return {
            "id": req_id,
            "ok": True,
            "data": {
                "mode": backend.mode,
                "lpac_bin": backend.lpac_bin,
                "device": backend.device,
                "sim_slot": backend.sim_slot,
                "summary": backend.summary,
            },
        }

    if action == "fm350_recover":
        if not os.path.isfile(FM350_RECOVER_BIN):
            raise RuntimeError(f"FM350 recovery script not found at {FM350_RECOVER_BIN}")
        emit({"event": "log", "id": req_id, "line": f"Running {FM350_RECOVER_BIN}..."})
        proc = subprocess.Popen(
            [FM350_RECOVER_BIN],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        lines: list[str] = []
        assert proc.stdout is not None
        for raw_line in proc.stdout:
            line = raw_line.rstrip("\r\n")
            lines.append(line)
            emit({"event": "log", "id": req_id, "line": line})
        rc = proc.wait()
        return {
            "id": req_id,
            "ok": rc == 0,
            "data": {"exit_code": rc, "lines": lines},
            "error": None if rc == 0 else f"fm350-recover exited with code {rc}",
        }

    # All remaining operations talk to the eUICC via resolved backend
    backend = resolve_backend(cfg)

    if action == "snapshot":
        emit({"event": "progress", "id": req_id, "step": f"Reading eUICC profiles ({backend.summary})"})
        profiles = list_profiles(backend, req_id)
        emit({"event": "progress", "id": req_id, "step": "Reading eUICC chip info"})
        chip = get_chip_info(backend, req_id)
        emit({"event": "progress", "id": req_id, "step": "Reading pending notifications"})
        notifications = list_notifications(backend, req_id)
        return {
            "id": req_id,
            "ok": True,
            "data": {
                "profiles": profiles,
                "chip": chip,
                "notifications": notifications,
                "backend": {
                    "mode": backend.mode,
                    "lpac_bin": backend.lpac_bin,
                    "device": backend.device,
                    "sim_slot": backend.sim_slot,
                    "summary": backend.summary,
                },
            },
        }

    if action == "profile_enable":
        iccid = validate_iccid(params.get("iccid"))
        auto_notify = bool(params.get("auto_notify", True))
        # On internal cellular modems (MBIM/QMI/AT), enabling a profile immediately
        # triggers a SIM refresh while ModemManager re-probes the control port;
        # sending immediate MBIM/QMI notification commands can race and crash modem firmware.
        defer_notify = backend.mode != "pcsc"
        before_seqs: set[int] = set()
        if auto_notify and not defer_notify:
            try:
                before_seqs = {
                    n["seqNumber"] for n in list_notifications(backend, req_id) if isinstance(n.get("seqNumber"), int)
                }
            except Exception:
                pass
        emit({"event": "progress", "id": req_id, "step": f"Enabling profile {iccid}"})
        rc, obj, err = run_lpac(backend, ["profile", "enable", iccid], req_id)
        extract_lpa_data(rc, obj, err, "profile enable")

        processed: list[int] = []
        warnings: list[str] = []
        if auto_notify and not defer_notify:
            processed, warnings = process_new_notifications(backend, req_id, before_seqs)
        elif defer_notify:
            warnings.append(
                "Wait ~15s for SIM refresh to finish, then click Reload eUICC to send pending notifications."
            )
        return {
            "id": req_id,
            "ok": True,
            "data": {
                "iccid": iccid,
                "processed_notifications": processed,
                "warnings": warnings,
                "sim_refresh_expected": defer_notify,
            },
        }

    if action == "profile_disable":
        iccid = validate_iccid(params.get("iccid"))
        auto_notify = bool(params.get("auto_notify", True))
        defer_notify = backend.mode != "pcsc"
        before_seqs = set()
        if auto_notify and not defer_notify:
            try:
                before_seqs = {
                    n["seqNumber"] for n in list_notifications(backend, req_id) if isinstance(n.get("seqNumber"), int)
                }
            except Exception:
                pass
        emit({"event": "progress", "id": req_id, "step": f"Disabling profile {iccid}"})
        rc, obj, err = run_lpac(backend, ["profile", "disable", iccid], req_id)
        extract_lpa_data(rc, obj, err, "profile disable")

        processed = []
        warnings = []
        if auto_notify and not defer_notify:
            processed, warnings = process_new_notifications(backend, req_id, before_seqs)
        elif defer_notify:
            warnings.append(
                "Wait ~15s for SIM refresh to finish, then click Reload eUICC to send pending notifications."
            )
        return {
            "id": req_id,
            "ok": True,
            "data": {
                "iccid": iccid,
                "processed_notifications": processed,
                "warnings": warnings,
                "sim_refresh_expected": defer_notify,
            },
        }

    if action == "profile_nickname":
        iccid = validate_iccid(params.get("iccid"))
        nickname = str(params.get("nickname") or "").strip()
        if len(nickname) > 64:
            raise ValueError("Nickname must be 64 characters or fewer")
        if "\n" in nickname or "\r" in nickname:
            raise ValueError("Nickname cannot contain newlines")
        emit({"event": "progress", "id": req_id, "step": f"Updating nickname for {iccid}"})
        args = ["profile", "nickname", iccid]
        if nickname:
            args.append(nickname)
        rc, obj, err = run_lpac(backend, args, req_id)
        extract_lpa_data(rc, obj, err, "profile nickname")
        return {"id": req_id, "ok": True, "data": {"iccid": iccid, "nickname": nickname}}

    if action == "profile_delete":
        iccid = validate_iccid(params.get("iccid"))
        auto_notify = bool(params.get("auto_notify", True))
        before_seqs = set()
        if auto_notify:
            try:
                before_seqs = {
                    n["seqNumber"] for n in list_notifications(backend, req_id) if isinstance(n.get("seqNumber"), int)
                }
            except Exception:
                pass
        emit({"event": "progress", "id": req_id, "step": f"Deleting profile {iccid}"})
        rc, obj, err = run_lpac(backend, ["profile", "delete", iccid], req_id)
        extract_lpa_data(rc, obj, err, "profile delete")

        processed = []
        warnings = []
        if auto_notify:
            processed, warnings = process_new_notifications(backend, req_id, before_seqs)
        return {
            "id": req_id,
            "ok": True,
            "data": {
                "iccid": iccid,
                "processed_notifications": processed,
                "warnings": warnings,
            },
        }

    if action == "profile_download":
        activation_code = validate_activation_code(params.get("activation_code"))
        confirmation_code = str(params.get("confirmation_code") or "").strip()
        if "\n" in confirmation_code or "\r" in confirmation_code:
            raise ValueError("Confirmation code must be a single line")
        enable_after = bool(params.get("enable_after", True))
        auto_notify = bool(params.get("auto_notify", True))

        emit({"event": "progress", "id": req_id, "step": "Checking existing profiles on eUICC"})
        before_profiles = list_profiles(backend, req_id)
        before_iccids = {p.get("iccid") for p in before_profiles if p.get("iccid")}
        before_seqs: set[int] = set()
        if auto_notify:
            try:
                before_seqs = {
                    n["seqNumber"] for n in list_notifications(backend, req_id) if isinstance(n.get("seqNumber"), int)
                }
            except Exception:
                pass

        emit({"event": "progress", "id": req_id, "step": "Downloading eSIM profile from SM-DP+"})
        # Use FM350_PRIVATE_INPUT when supported AND not using stdio APDU bridge
        if backend.private_input and backend.mode not in ("qmi_bridge", "mbim_bridge"):
            rc, obj, err = run_lpac(
                backend,
                ["profile", "download"],
                req_id,
                stdin_data=f"{activation_code}\n{confirmation_code}\n",
                extra_env={"FM350_PRIVATE_INPUT": "1"},
                timeout=240,
            )
        else:
            dl_args = ["profile", "download", "-a", activation_code]
            if confirmation_code:
                dl_args.extend(["-c", confirmation_code])
            rc, obj, err = run_lpac(backend, dl_args, req_id, timeout=240)
        extract_lpa_data(rc, obj, err, "profile download")

        emit({"event": "progress", "id": req_id, "step": "Inspecting installed profile"})
        after_profiles = list_profiles(backend, req_id)
        new_profiles = [p for p in after_profiles if p.get("iccid") not in before_iccids]
        installed_profile = new_profiles[0] if new_profiles else None

        processed: list[int] = []
        warnings: list[str] = []

        # Process install notification BEFORE enabling (since enable triggers SIM refresh on modems)
        if auto_notify:
            p1, w1 = process_new_notifications(backend, req_id, before_seqs)
            processed.extend(p1)
            warnings.extend(w1)
            before_seqs.update(p1)

        enabled = False
        if enable_after and installed_profile and installed_profile.get("iccid"):
            target_iccid = installed_profile["iccid"]
            emit({"event": "progress", "id": req_id, "step": f"Enabling profile {target_iccid}"})
            try:
                rc, obj, err = run_lpac(backend, ["profile", "enable", target_iccid], req_id)
                extract_lpa_data(rc, obj, err, "profile enable")
                enabled = True
                if auto_notify and backend.mode == "pcsc":
                    p2, w2 = process_new_notifications(backend, req_id, before_seqs)
                    processed.extend(p2)
                    warnings.extend(w2)
            except Exception as exc:
                warnings.append(f"Profile downloaded, but enabling failed: {exc}")

        return {
            "id": req_id,
            "ok": True,
            "data": {
                "profile": installed_profile,
                "enabled": enabled,
                "processed_notifications": processed,
                "warnings": warnings,
                "sim_refresh_expected": enabled and backend.mode != "pcsc",
            },
        }

    if action == "notification_process":
        seqs = params.get("seqs")
        remove = bool(params.get("remove", True))
        args = ["notification", "process"]
        if remove:
            args.append("-r")
        if seqs == "all":
            args.append("-a")
            emit({"event": "progress", "id": req_id, "step": "Processing all GSMA notifications"})
        else:
            if not isinstance(seqs, list) or not seqs:
                raise ValueError("seqs must be 'all' or a non-empty list of sequence numbers")
            clean_seqs = []
            for s in seqs:
                if not isinstance(s, int) or s < 0:
                    raise ValueError(f"Invalid notification sequence number: {s!r}")
                clean_seqs.append(str(s))
            args.extend(clean_seqs)
            emit(
                {
                    "event": "progress",
                    "id": req_id,
                    "step": f"Processing notification(s) {', '.join(clean_seqs)}",
                }
            )
        rc, obj, err = run_lpac(backend, args, req_id)
        data = extract_lpa_data(rc, obj, err, "notification process")
        return {"id": req_id, "ok": True, "data": data}

    if action == "notification_remove":
        seqs = params.get("seqs")
        if not isinstance(seqs, list) or not seqs:
            raise ValueError("seqs must be a non-empty list of sequence numbers")
        clean_seqs = []
        for s in seqs:
            if not isinstance(s, int) or s < 0:
                raise ValueError(f"Invalid notification sequence number: {s!r}")
            clean_seqs.append(str(s))
        emit({"event": "progress", "id": req_id, "step": f"Removing notification(s) {', '.join(clean_seqs)}"})
        rc, obj, err = run_lpac(backend, ["notification", "remove"] + clean_seqs, req_id)
        data = extract_lpa_data(rc, obj, err, "notification remove")
        return {"id": req_id, "ok": True, "data": data}

    raise ValueError(f"Unknown action: {action!r}")


def main() -> int:
    try:
        for raw_line in sys.stdin:
            line = raw_line.strip()
            if not line:
                continue
            req_id = None
            try:
                req = json.loads(line)
                req_id = req.get("id")
                resp = handle_request(req)
                emit(resp)
            except Exception as exc:
                emit({"id": req_id, "ok": False, "error": str(exc)})
    finally:
        cleanup_ca_bundle()
    return 0


if __name__ == "__main__":
    sys.exit(main())
