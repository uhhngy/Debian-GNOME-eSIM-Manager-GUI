# Debian GNOME eSIM Manager GUI

A native **GTK4 + Libadwaita** desktop application for managing consumer eSIM (**SGP.22 eUICC**) profiles, QR code vouchers, GSMA notifications, and NetworkManager cellular APN profiles on Debian GNOME laptops.

Designed to work cleanly across internal laptop WWAN modems (such as **Quectel EG25-G / EG25GGB** over QMI/AT and **Fibocom FM350-GL** over MBIM) as well as USB/ExpressCard **PC/SC** smartcard readers.

## Features
- **Profiles Management**: List, enable, disable, rename, copy ICCID, and delete eSIM profiles stored on your removable eUICC in the SIM tray (or smartcard reader).
- **QR Code & PDF Voucher Scanner**:
  - Open carrier **PDF** vouchers (`pdftoppm` + `zbarimg`) or QR **images** (`.png`, `.jpg`, `.webp`, `.bmp`).
  - **Paste QR / Code** directly from your clipboard (decodes QR screenshots or parses `LPA:1$...` strings).
  - Auto-detects `APN:` hints from voucher PDFs and optionally creates an ICCID-bound NetworkManager GSM connection.
- **Multi-Modem Auto-Detection + Backend Settings**:
  - **QMI Proxy Bridge (`qmicli -p`)**: Works out of the box with stock `lpac` + `libqmi-utils` on **Quectel EG25-G** (`/dev/cdc-wdm0`) while ModemManager keeps running (maintains a persistent QMI UIM client ID during each operation so logical channels stay open).
  - **MBIM (Native `lpac` or `mbimcli -p` bridge)**: Supports **Fibocom FM350-GL** (`/dev/wwan0mbim0` with `mbim-proxy` and `LPAC_APDU_MBIM_SKIP_SLOT_MAPPING=1`) and other MBIM modems.
  - **AT Serial Port (`lpac at`)**: Supports modems exposing AT ports (`/dev/ttyUSB2`, `/dev/ttyACM0`, etc.), with an optional toggle to temporarily pause ModemManager if the AT port is locked.
  - **PC/SC Smartcard Reader (`lpac pcsc`)**: Supports external USB or ExpressCard eUICC readers without needing `pkexec`.
- **Single-Prompt Polkit Helper**: Uses a persistent JSON-RPC helper (`/usr/lib/debian-gnome-esim-manager/esim-manager-helper`) with a dedicated Polkit policy so you authenticate once per session.
- **GSMA Notifications**: Inspect, send (`-r`), and discard install/enable/disable/delete notifications (essential for releasing reusable eSIMs).
- **Bundled GSMA Root CA**: Combines Debian system CAs with the bundled public **GSMA RSP2 Root CI1** certificate for SM-DP+ TLS verification.
- **NetworkManager APN Profiles**: View, connect/disconnect, create, edit, and delete GSM connections matched by SIM ICCID, with sensible defaults (roaming toggle, metered flag, IPv4 metric `1050` so Wi-Fi stays preferred).

## Installation on Debian (e.g. ThinkPad X230 with Quectel EG25-G / X1 with FM350-GL)

### 1. Install `lpac` (LPA engine)
Download and install the latest Debian `.deb` release of [`estkme-group/lpac`](https://github.com/estkme-group/lpac/releases) (or use your device's custom MBIM `lpac` build):

```bash
# Example for amd64 (check GitHub Releases for the latest version):
# sudo apt install ./lpac-linux-x86_64.deb
```

### 2. Build & install this GUI package
```bash
git clone https://github.com/uhhngy/Debian-GNOME-eSIM-Manager-GUI.git
cd Debian-GNOME-eSIM-Manager-GUI
./build.sh
sudo apt install ./debian-gnome-esim-manager_1.0.0_all.deb
```

Installing via `sudo apt install ./debian-gnome-esim-manager_*.deb` automatically pulls in recommended helper tools (`zbar-tools`, `poppler-utils`, `libqmi-utils`, `libmbim-utils`) along with GTK4/Libadwaita Python bindings.

### 3. Launch
- Open **eSIM Manager** from the GNOME Applications overview, or run:
```bash
esim-manager
```

## Notes for Quectel EG25-G (`EG25GGB`) on Debian
- By default, `EG25-G` enumerates in **QMI** mode (`/dev/cdc-wdm0` via `qmi_wwan`) alongside AT ports (`/dev/ttyUSB2`, `/dev/ttyUSB3`).
- In **Auto-detect** mode, **eSIM Manager** detects ModemManager's QMI primary port and automatically uses the built-in **`qmicli -p` proxy bridge** (slot 1) with stock `/usr/bin/lpac` — no need to stop ModemManager or compile a custom `lpac`.
- Make sure `libqmi-utils` (`qmicli >= 1.34`, Debian 13 ships `1.36`) is installed.
- If your EG25-G firmware prefers AT commands over QMI UIM logical channels, open **Menu → Backend Settings…**, choose **AT Serial Port**, set `/dev/ttyUSB2`, and enable **Pause ModemManager During AT Access** if ModemManager holds the port open.

## Notes for Fibocom FM350-GL
- Automatically detects `/usr/local/lib/fm350/esim/lpac` and `/dev/wwan0mbim0` with `LPAC_APDU_MBIM_USE_PROXY=1` and `LPAC_APDU_MBIM_SKIP_SLOT_MAPPING=1`.
- If `/usr/local/sbin/fm350-recover` is installed on the machine, a **Recover FM350** button appears in the **Modem & APNs** tab (and in the top warning banner whenever `t7xx_mode != ready`).

## License
MIT — see [LICENSE](LICENSE).
# Debian-GNOME-eSIM-Manager-GUI
