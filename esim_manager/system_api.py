"""Unprivileged system helpers for ModemManager, NetworkManager, hardware detection, and QR/PDF scanning."""

from __future__ import annotations

import glob
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

FM350_RECOVER_BIN = Path("/usr/local/sbin/fm350-recover")

LPA_RE = re.compile(r"LPA:1\$[^\s\"'<>|]+", re.IGNORECASE)
ICCID_TEXT_RE = re.compile(r"(?:Plan\s+)?ICCID[:\s#]+(\d{18,22})", re.IGNORECASE)
APN_TEXT_RE = re.compile(
    r"(?:Add\s+)?APN[:\s]+([a-zA-Z0-9][a-zA-Z0-9._-]*\.[a-zA-Z0-9._-]+|[a-zA-Z0-9][a-zA-Z0-9._-]{2,})",
    re.IGNORECASE,
)
SMDP_TEXT_RE = re.compile(
    r"SM-?DP\+?\s*(?:Address|Server|Domain)?[:\s]+([a-zA-Z0-9.-]+\.[a-zA-Z]{2,})",
    re.IGNORECASE,
)
ACT_CODE_TEXT_RE = re.compile(r"Activation\s+Code[:\s]+([A-Za-z0-9_$-]{8,})", re.IGNORECASE)


@dataclass
class ScannedEsim:
    activation_code: str = ""
    smdp: str = ""
    matching_id: str = ""
    confirmation_required: bool = False
    apn: str = ""
    iccid: str = ""
    suggested_name: str = ""
    source: str = ""
    notes: list[str] = field(default_factory=list)


def parse_lpa_string(raw: str) -> tuple[str, str, str, bool]:
    """Return (normalized_lpa, smdp, matching_id, confirmation_required)."""
    cleaned = raw.strip()
    if not cleaned:
        return "", "", "", False
    if cleaned.upper().startswith("LPA:1$"):
        cleaned = "LPA:1$" + cleaned[6:]
    else:
        return cleaned, "", "", False
    parts = cleaned.split("$")
    smdp = parts[1].strip() if len(parts) > 1 else ""
    matching_id = parts[2].strip() if len(parts) > 2 else ""
    cc_required = len(parts) > 4 and parts[4].strip() == "1"
    return cleaned, smdp, matching_id, cc_required


def build_lpa_string(smdp: str, matching_id: str) -> str:
    smdp = smdp.strip()
    matching_id = matching_id.strip()
    if not smdp:
        return ""
    return f"LPA:1${smdp}${matching_id}"


def _run_cmd(cmd: list[str], timeout: int = 10) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
        )
        return proc.returncode, proc.stdout, proc.stderr
    except FileNotFoundError:
        return 127, "", f"Command not found: {cmd[0]}"
    except subprocess.TimeoutExpired:
        return 124, "", f"Timed out running {' '.join(cmd)}"


def _split_nmcli_escaped(line: str) -> list[str]:
    """Split nmcli -t colon-delimited output while unescaping \\:."""
    fields: list[str] = []
    buf: list[str] = []
    escaped = False
    for ch in line:
        if escaped:
            buf.append(ch)
            escaped = False
        elif ch == "\\":
            escaped = True
        elif ch == ":":
            fields.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
    fields.append("".join(buf))
    return fields


def _parse_mmcli_kv(text: str) -> dict[str, str]:
    result: dict[str, str] = {}
    for line in text.splitlines():
        if ":" not in line:
            continue
        key, val = line.split(":", 1)
        k = key.strip()
        v = val.strip()
        if v == "--":
            v = ""
        result[k] = v
    return result


def find_t7xx_mode() -> tuple[bool, str]:
    """Check if an mtk_t7xx PCIe modem (e.g. Fibocom FM350-GL) is present and read its mode."""
    for p in sorted(Path("/sys/bus/pci/devices").glob("*/t7xx_mode")):
        try:
            return True, p.read_text().strip()
        except OSError:
            return True, "unknown"
    return False, ""


def list_candidate_devices() -> dict[str, list[str]]:
    """Discover present WWAN/MBIM/QMI/AT device nodes on this machine."""
    mbim_wwan = sorted(glob.glob("/dev/wwan*mbim*"))
    cdc_wdm = sorted(glob.glob("/dev/cdc-wdm*"))
    at_ports = sorted(
        glob.glob("/dev/wwan*at*")
        + glob.glob("/dev/ttyUSB*")
        + glob.glob("/dev/ttyACM*")
    )
    return {
        "mbim": mbim_wwan + cdc_wdm,
        "qmi": cdc_wdm + sorted(glob.glob("/dev/wwan*qmi*")),
        "at": at_ports,
    }


def get_modem_status() -> dict[str, Any]:
    """Collect portable read-only ModemManager, NetworkManager, and hardware state."""
    has_t7xx, t7xx_mode = find_t7xx_mode()
    has_fm350_recover = FM350_RECOVER_BIN.is_file()

    try:
        tainted = int(Path("/proc/sys/kernel/tainted").read_text().strip())
    except (OSError, ValueError):
        tainted = -1

    modem: dict[str, str] = {}
    sim: dict[str, str] = {}
    mm_found = False

    rc, out, _ = _run_cmd(["mmcli", "-m", "any", "-K"], timeout=5)
    if rc == 0 and out.strip():
        mm_found = True
        modem = _parse_mmcli_kv(out)
        rc_s, out_s, _ = _run_cmd(["mmcli", "-i", "any", "-K"], timeout=5)
        if rc_s == 0 and out_s.strip():
            sim = _parse_mmcli_kv(out_s)

    # Parse modem ports (e.g. "cdc-wdm0 (qmi)", "ttyUSB2 (at)", "wwan0mbim0 (mbim)")
    ports_by_type: dict[str, list[str]] = {"mbim": [], "qmi": [], "at": [], "net": []}
    for k, v in modem.items():
        if k.startswith("modem.generic.ports.value[") and v:
            m = re.match(r"^([^\s]+)\s+\(([^)]+)\)$", v.strip())
            if m:
                dev_name, ptype = m.group(1), m.group(2).lower()
                if ptype in ports_by_type:
                    ports_by_type[ptype].append(f"/dev/{dev_name}" if ptype != "net" else dev_name)

    primary_port = modem.get("modem.generic.primary-port", "")
    primary_port_type = ""
    for ptype in ("mbim", "qmi", "at"):
        if primary_port and f"/dev/{primary_port}" in ports_by_type[ptype]:
            primary_port_type = ptype
            break

    wwan_dev_name = ""
    wwan_dev_state = "unavailable"
    wwan_active_conn = ""
    wifi_active_conn = ""
    rc_nm, out_nm, _ = _run_cmd(
        ["nmcli", "-t", "-f", "DEVICE,TYPE,STATE,CONNECTION", "device", "status"],
        timeout=5,
    )
    if rc_nm == 0:
        for line in out_nm.splitlines():
            parts = _split_nmcli_escaped(line)
            if len(parts) < 4:
                continue
            dev, dtype, state, conn = parts[0], parts[1], parts[2], parts[3]
            if dtype == "gsm" and (not wwan_dev_name or state == "connected"):
                wwan_dev_name = dev
                wwan_dev_state = state
                wwan_active_conn = conn
            elif dtype == "wifi" and state == "connected":
                wifi_active_conn = conn

    ip4_addr = ""
    ip4_dns: list[str] = []
    if wwan_active_conn and wwan_dev_name:
        rc_d, out_d, _ = _run_cmd(
            ["nmcli", "-t", "-f", "IP4.ADDRESS,IP4.DNS", "device", "show", wwan_dev_name],
            timeout=5,
        )
        if rc_d == 0:
            for line in out_d.splitlines():
                if line.startswith("IP4.ADDRESS"):
                    _, val = line.split(":", 1)
                    if not ip4_addr:
                        ip4_addr = val.strip()
                elif line.startswith("IP4.DNS"):
                    _, val = line.split(":", 1)
                    if val.strip():
                        ip4_dns.append(val.strip())

    access_techs = [
        v for k, v in modem.items() if k.startswith("modem.generic.access-technologies.value[") and v
    ]

    candidates = list_candidate_devices()
    control_port_present = bool(
        candidates["mbim"] or candidates["qmi"] or candidates["at"]
    )

    manufacturer = modem.get("modem.generic.manufacturer", "")
    model = modem.get("modem.generic.model", "")
    modem_label = " ".join(x for x in (manufacturer, model) if x).strip() or (
        "Fibocom FM350-GL" if has_t7xx else "Cellular Modem"
    )

    return {
        "has_t7xx": has_t7xx,
        "t7xx_mode": t7xx_mode,
        "has_fm350_recover": has_fm350_recover,
        "tainted": tainted,
        "control_port_present": control_port_present,
        "mm_found": mm_found,
        "modem_label": modem_label,
        "manufacturer": manufacturer,
        "model": model,
        "firmware": modem.get("modem.generic.revision", ""),
        "drivers": modem.get("modem.generic.drivers.value[1]", ""),
        "primary_port": primary_port,
        "primary_port_type": primary_port_type,
        "ports_by_type": ports_by_type,
        "modem_state": modem.get("modem.generic.state", ""),
        "power_state": modem.get("modem.generic.power-state", ""),
        "signal_quality": modem.get("modem.generic.signal-quality.value", ""),
        "access_tech": ", ".join(t.upper() for t in access_techs),
        "operator_name": modem.get("modem.3gpp.operator-name", ""),
        "operator_code": modem.get("modem.3gpp.operator-code", ""),
        "registration_state": modem.get("modem.3gpp.registration-state", ""),
        "packet_service_state": modem.get("modem.3gpp.packet-service-state", ""),
        "primary_sim_slot": modem.get("modem.generic.primary-sim-slot", ""),
        "sim_operator_name": sim.get("sim.properties.operator-name", ""),
        "sim_iccid": sim.get("sim.properties.iccid", ""),
        "sim_type": sim.get("sim.properties.sim-type", ""),
        "sim_esim_status": sim.get("sim.properties.esim-status", ""),
        "wwan_dev_name": wwan_dev_name,
        "wwan_dev_state": wwan_dev_state,
        "wwan_active_conn": wwan_active_conn,
        "wifi_active_conn": wifi_active_conn,
        "ip4_addr": ip4_addr,
        "ip4_dns": ip4_dns,
    }


def list_gsm_connections() -> list[dict[str, Any]]:
    """List saved NetworkManager GSM cellular profiles."""
    rc, out, _ = _run_cmd(["nmcli", "-t", "-f", "NAME,UUID,TYPE,DEVICE", "connection", "show"], timeout=5)
    if rc != 0:
        return []

    conns: list[dict[str, Any]] = []
    fields = [
        "connection.autoconnect",
        "connection.metered",
        "ipv4.route-metric",
        "ipv4.dns-priority",
        "ipv6.method",
        "gsm.apn",
        "gsm.home-only",
        "gsm.sim-id",
        "gsm.username",
    ]
    for line in out.splitlines():
        parts = _split_nmcli_escaped(line)
        if len(parts) < 4 or parts[2] != "gsm":
            continue
        name, uuid, _, device = parts[0], parts[1], parts[2], parts[3]
        rc_d, out_d, _ = _run_cmd(
            ["nmcli", "-g", ",".join(fields), "connection", "show", "uuid", uuid],
            timeout=5,
        )
        vals = out_d.splitlines() if rc_d == 0 else []
        detail = {fields[i]: (vals[i].strip() if i < len(vals) else "") for i in range(len(fields))}
        apn = detail["gsm.apn"].strip().strip('"')
        conns.append(
            {
                "name": name,
                "uuid": uuid,
                "device": device,
                "active": bool(device),
                "apn": apn,
                "sim_id": detail["gsm.sim-id"].strip(),
                "roaming": detail["gsm.home-only"].lower() != "yes",
                "autoconnect": detail["connection.autoconnect"].lower() == "yes",
                "metered": detail["connection.metered"].lower() != "no",
                "route_metric": int(detail["ipv4.route-metric"])
                if detail["ipv4.route-metric"].lstrip("-").isdigit()
                else 1050,
                "dns_priority": int(detail["ipv4.dns-priority"])
                if detail["ipv4.dns-priority"].lstrip("-").isdigit()
                else 120,
                "ipv6_method": detail["ipv6.method"] or "disabled",
                "username": detail["gsm.username"].strip(),
            }
        )
    conns.sort(key=lambda c: (not c["active"], c["name"].lower()))
    return conns


def upsert_gsm_connection(
    *,
    name: str,
    apn: str,
    sim_id: str = "",
    roaming: bool = True,
    autoconnect: bool = True,
    metered: bool = True,
    route_metric: int = 1050,
    dns_priority: int = 120,
    ipv6_method: str = "disabled",
    uuid: Optional[str] = None,
) -> str:
    name = name.strip()
    apn = apn.strip()
    sim_id = sim_id.strip()
    if not name:
        raise ValueError("Connection name is required")
    if not apn:
        raise ValueError("APN is required")

    common_args = [
        "connection.id",
        name,
        "gsm.apn",
        apn,
        "gsm.home-only",
        "no" if roaming else "yes",
        "gsm.sim-id",
        sim_id,
        "connection.autoconnect",
        "yes" if autoconnect else "no",
        "connection.metered",
        "yes" if metered else "no",
        "ipv4.method",
        "auto",
        "ipv4.route-metric",
        str(route_metric),
        "ipv4.dns-priority",
        str(dns_priority),
        "ipv6.method",
        ipv6_method,
    ]

    if uuid:
        cmd = ["nmcli", "connection", "modify", "uuid", uuid] + common_args
        rc, out, err = _run_cmd(cmd, timeout=10)
        if rc != 0:
            raise RuntimeError(err.strip() or out.strip() or "Failed to modify NetworkManager profile")
        return uuid

    cmd = ["nmcli", "connection", "add", "type", "gsm", "ifname", "*", "con-name", name] + common_args[2:]
    rc, out, err = _run_cmd(cmd, timeout=10)
    if rc != 0:
        raise RuntimeError(err.strip() or out.strip() or "Failed to create NetworkManager profile")
    m = re.search(r"\(([0-9a-f-]{36})\)", out)
    return m.group(1) if m else name


def set_gsm_connection_state(uuid_or_name: str, up: bool) -> None:
    if up:
        cmd = ["nmcli", "-w", "40", "connection", "up", uuid_or_name]
        timeout = 45
    else:
        cmd = ["nmcli", "connection", "down", uuid_or_name]
        timeout = 15
    rc, out, err = _run_cmd(cmd, timeout=timeout)
    if rc != 0:
        raise RuntimeError(err.strip() or out.strip() or "Failed to change connection state")


def delete_gsm_connection(uuid_or_name: str) -> None:
    rc, out, err = _run_cmd(["nmcli", "connection", "delete", uuid_or_name], timeout=10)
    if rc != 0:
        raise RuntimeError(err.strip() or out.strip() or "Failed to delete NetworkManager profile")


def _zbar_scan_image(image_path: Path) -> list[str]:
    if not shutil.which("zbarimg"):
        return []
    rc, out, _ = _run_cmd(
        ["zbarimg", "--raw", "-q", "-Sdisable", "-Sqrcode.enable", str(image_path)],
        timeout=15,
    )
    if rc != 0:
        return []
    return [line.strip() for line in out.splitlines() if line.strip()]


def scan_file_for_esim(filepath: str | Path) -> ScannedEsim:
    """Extract LPA activation code, APN hint, ICCID, and suggested name from a PDF or image."""
    path = Path(filepath)
    if not path.is_file():
        raise FileNotFoundError(f"File not found: {path}")

    result = ScannedEsim()
    ext = path.suffix.lower()
    qr_payloads: list[str] = []
    pdf_text = ""

    if ext == ".pdf":
        if shutil.which("pdftotext"):
            rc_t, out_t, _ = _run_cmd(["pdftotext", str(path), "-"], timeout=15)
            if rc_t == 0:
                pdf_text = out_t

        if shutil.which("pdftoppm") and shutil.which("zbarimg"):
            with tempfile.TemporaryDirectory(prefix="esim-qr-") as tmpdir:
                prefix = Path(tmpdir) / "page"
                rc_p, _, _ = _run_cmd(
                    ["pdftoppm", "-png", "-r", "200", "-f", "1", "-l", "5", str(path), str(prefix)],
                    timeout=30,
                )
                if rc_p == 0:
                    for png in sorted(Path(tmpdir).glob("page-*.png")):
                        qr_payloads.extend(_zbar_scan_image(png))
        else:
            result.notes.append("Install zbar-tools and poppler-utils for PDF QR scanning.")
    else:
        if not shutil.which("zbarimg"):
            raise RuntimeError("zbarimg (zbar-tools) is not installed.")
        qr_payloads.extend(_zbar_scan_image(path))

    for payload in qr_payloads:
        m = LPA_RE.search(payload)
        if m:
            lpa, smdp, mid, cc = parse_lpa_string(m.group(0))
            result.activation_code = lpa
            result.smdp = smdp
            result.matching_id = mid
            result.confirmation_required = cc
            result.source = "QR code"
            break

    if not result.activation_code and pdf_text:
        m = LPA_RE.search(pdf_text)
        if m:
            lpa, smdp, mid, cc = parse_lpa_string(m.group(0))
            result.activation_code = lpa
            result.smdp = smdp
            result.matching_id = mid
            result.confirmation_required = cc
            result.source = "PDF text"
        else:
            m_smdp = SMDP_TEXT_RE.search(pdf_text)
            m_act = ACT_CODE_TEXT_RE.search(pdf_text)
            if m_smdp and m_act and not m_act.group(1).upper().startswith("LPA:"):
                result.smdp = m_smdp.group(1).strip()
                result.matching_id = m_act.group(1).strip()
                result.activation_code = build_lpa_string(result.smdp, result.matching_id)
                result.source = "PDF text fields"

    if pdf_text:
        m_apn = APN_TEXT_RE.search(pdf_text)
        if m_apn:
            apn_cand = m_apn.group(1).strip().rstrip(".,;)")
            if apn_cand.lower() not in ("before", "name", "names", "settings"):
                result.apn = apn_cand
        m_iccid = ICCID_TEXT_RE.search(pdf_text)
        if m_iccid:
            result.iccid = m_iccid.group(1).strip()

        for keyword, label in [
            ("docomo", "Docomo eSIM"),
            ("softbank", "SoftBank eSIM"),
            ("kddi", "KDDI eSIM"),
            ("rakuten", "Rakuten eSIM"),
            ("cmlink", "CMLink eSIM"),
            ("airalo", "Airalo eSIM"),
            ("ubigi", "Ubigi eSIM"),
            ("voye", "Voye eSIM"),
            ("nomad", "Nomad eSIM"),
            ("holafly", "Holafly eSIM"),
        ]:
            if keyword in pdf_text.lower():
                result.suggested_name = label
                break

    if not result.activation_code:
        raise ValueError("No eSIM LPA activation code (LPA:1$...) was found in the selected file.")

    return result
