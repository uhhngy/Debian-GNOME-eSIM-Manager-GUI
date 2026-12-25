"""Native GTK4 + Libadwaita GUI for managing eUICC eSIM profiles and APNs on Debian GNOME."""

from __future__ import annotations

import os
import tempfile
import threading
from pathlib import Path
from typing import Any, Callable, Optional

import gi

gi.require_version("Gdk", "4.0")
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk  # noqa: E402

from . import APP_ID, APP_NAME, VERSION
from .client import HelperClient
from .config import BACKEND_CHOICES, BackendSettings, load_settings, save_settings
from . import system_api

CSS = """
.status-pill {
    border-radius: 999px;
    padding: 3px 10px;
    font-size: 0.82em;
    font-weight: 700;
}
.pill-enabled {
    background-color: alpha(@success_bg_color, 0.22);
    color: @success_color;
}
.pill-disabled {
    background-color: alpha(@window_fg_color, 0.10);
    color: alpha(@window_fg_color, 0.72);
}
.pill-warning {
    background-color: alpha(@warning_bg_color, 0.22);
    color: @warning_color;
}
.pill-error {
    background-color: alpha(@error_bg_color, 0.20);
    color: @error_color;
}
.pill-accent {
    background-color: alpha(@accent_bg_color, 0.18);
    color: @accent_color;
}
.log-view {
    font-family: monospace;
    font-size: 0.9em;
    padding: 10px;
}
"""

PROGRESS_LABELS = {
    "es10b_get_euicc_challenge_and_info": "Reading eUICC challenge & info…",
    "es9p_initiate_authentication": "Authenticating with SM-DP+ server…",
    "es10b_authenticate_server": "Verifying SM-DP+ certificate on eUICC…",
    "es9p_authenticate_client": "Authenticating eUICC with carrier server…",
    "es8p_metadata_parse": "Parsing eSIM profile metadata…",
    "es10b_prepare_download": "Preparing eUICC for profile download…",
    "es9p_get_bound_profile_package": "Downloading encrypted profile package…",
    "es10b_load_bound_profile_package": "Installing profile onto eUICC…",
    "es10b_retrieve_notifications_list": "Reading GSMA notifications…",
    "es9p_handle_notification": "Sending GSMA notification to server…",
    "es10b_remove_notification_from_list": "Clearing sent notification…",
}


def esc(text: Any) -> str:
    return GLib.markup_escape_text("" if text is None else str(text))


def friendly_progress(step: str) -> str:
    return PROGRESS_LABELS.get(step, step)


def format_bytes(val: Any) -> str:
    if not isinstance(val, int) or val < 0:
        return "Unknown"
    if val >= 1024 * 1024:
        return f"{val / (1024 * 1024):.2f} MiB ({val:,} B)"
    if val >= 1024:
        return f"{val / 1024:.1f} KiB ({val:,} B)"
    return f"{val:,} B"


def make_pill(text: str, style_class: str) -> Gtk.Label:
    lbl = Gtk.Label(label=text)
    lbl.set_valign(Gtk.Align.CENTER)
    lbl.add_css_class("status-pill")
    lbl.add_css_class(style_class)
    return lbl


def clear_group_rows(group: Adw.PreferencesGroup, tracked: list[Gtk.Widget]) -> None:
    for w in tracked:
        group.remove(w)
    tracked.clear()


class BackendSettingsDialog(Adw.Dialog):
    """Configure eUICC transport backend (Auto, MBIM, QMI, AT, PC/SC) and lpac path."""

    def __init__(self, parent_win: "MainWindow") -> None:
        super().__init__()
        self.parent_win = parent_win
        self.set_title("Backend Settings")
        self.set_content_width(540)
        self.set_content_height(600)

        cur = parent_win.settings
        detected = system_api.list_candidate_devices()
        detected_flat = sorted(set(detected["mbim"] + detected["qmi"] + detected["at"]))
        detected_hint = ", ".join(detected_flat) if detected_flat else "none detected"

        toolbar = Adw.ToolbarView()
        header = Adw.HeaderBar()
        header.set_show_end_title_buttons(False)
        header.set_show_start_title_buttons(False)

        cancel_btn = Gtk.Button(label="Cancel")
        cancel_btn.connect("clicked", lambda *_: self.close())
        header.pack_start(cancel_btn)

        save_btn = Gtk.Button(label="Save")
        save_btn.add_css_class("suggested-action")
        save_btn.connect("clicked", self._on_save)
        header.pack_end(save_btn)
        toolbar.add_top_bar(header)

        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroll.set_vexpand(True)

        page = Adw.PreferencesPage()

        grp = Adw.PreferencesGroup(
            title="eUICC Transport Backend",
            description=esc(
                f"Auto-detect picks FM350 native MBIM, Quectel/QMI proxy bridge (qmicli), MBIM bridge, AT, or PC/SC. "
                f"Detected ports: {detected_hint}"
            ),
        )

        labels = Gtk.StringList.new([label for _, label in BACKEND_CHOICES])
        self.backend_row = Adw.ComboRow(title="Backend Mode", model=labels)
        cur_idx = next((i for i, (k, _) in enumerate(BACKEND_CHOICES) if k == cur.backend), 0)
        self.backend_row.set_selected(cur_idx)
        grp.add(self.backend_row)

        self.device_row = Adw.EntryRow(title="Device Path Override (blank = auto)")
        self.device_row.set_text(cur.device)
        grp.add(self.device_row)

        self.slot_row = Adw.SpinRow.new_with_range(1, 4, 1)
        self.slot_row.set_title("SIM Slot Number (QMI)")
        self.slot_row.set_subtitle("Usually 1 for built-in SIM tray (e.g. Quectel EG25-G)")
        self.slot_row.set_value(cur.sim_slot)
        grp.add(self.slot_row)
        page.add(grp)

        adv_grp = Adw.PreferencesGroup(title="Modem &amp; Driver Options")

        self.proxy_row = Adw.SwitchRow(
            title="Use QMI / MBIM Proxy",
            subtitle="Recommended so lpac coexists safely with ModemManager",
        )
        self.proxy_row.set_active(cur.use_proxy)
        adv_grp.add(self.proxy_row)

        self.skip_slot_row = Adw.SwitchRow(
            title="Skip MBIM Slot Mapping",
            subtitle="Keeps active SIM tray slot selected (important for Fibocom FM350-GL)",
        )
        self.skip_slot_row.set_active(cur.skip_slot_mapping)
        adv_grp.add(self.skip_slot_row)

        self.pause_mm_row = Adw.SwitchRow(
            title="Pause ModemManager During AT Access",
            subtitle="Only used in AT Serial mode if ModemManager locks the AT port",
        )
        self.pause_mm_row.set_active(cur.pause_mm_for_at)
        adv_grp.add(self.pause_mm_row)

        self.lpac_row = Adw.EntryRow(title="Custom lpac Binary Path (blank = auto)")
        self.lpac_row.set_text(cur.lpac_path)
        adv_grp.add(self.lpac_row)
        page.add(adv_grp)

        scroll.set_child(page)
        toolbar.set_content(scroll)
        self.set_child(toolbar)

    def _on_save(self, _btn: Gtk.Button) -> None:
        idx = self.backend_row.get_selected()
        backend_key = BACKEND_CHOICES[idx][0] if 0 <= idx < len(BACKEND_CHOICES) else "auto"
        new_settings = BackendSettings(
            backend=backend_key,
            device=self.device_row.get_text().strip(),
            sim_slot=int(self.slot_row.get_value()),
            use_proxy=self.proxy_row.get_active(),
            skip_slot_mapping=self.skip_slot_row.get_active(),
            pause_mm_for_at=self.pause_mm_row.get_active(),
            lpac_path=self.lpac_row.get_text().strip(),
        )
        save_settings(new_settings)
        self.parent_win.apply_new_settings(new_settings)
        self.close()


class AddEsimDialog(Adw.Dialog):
    """Modal dialog for scanning QR/PDF or manually entering an eSIM activation code."""

    def __init__(self, parent_win: "MainWindow") -> None:
        super().__init__()
        self.parent_win = parent_win
        self.set_title("Add eSIM Profile")
        self.set_content_width(540)
        self.set_content_height(640)

        self._syncing = False
        self._busy = False
        self._scanned_iccid = ""

        toolbar = Adw.ToolbarView()
        header = Adw.HeaderBar()
        header.set_show_end_title_buttons(False)
        header.set_show_start_title_buttons(False)

        self.cancel_btn = Gtk.Button(label="Cancel")
        self.cancel_btn.connect("clicked", lambda *_: self.close())
        header.pack_start(self.cancel_btn)

        self.install_btn = Gtk.Button(label="Download & Install")
        self.install_btn.add_css_class("suggested-action")
        self.install_btn.connect("clicked", self._on_install_clicked)
        header.pack_end(self.install_btn)
        toolbar.add_top_bar(header)

        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroll.set_vexpand(True)

        page = Adw.PreferencesPage()

        # --- Group 1: QR / PDF Scanner ---
        scan_group = Adw.PreferencesGroup(
            title="Scan QR Code or Voucher",
            description="Open a carrier PDF or QR image, or paste a screenshot/code from your clipboard.",
        )

        scan_row = Adw.ActionRow(
            title="Import from PDF or Image",
            subtitle="Reads QR codes and detects APN hints automatically",
        )
        scan_btn_box = Gtk.Box(spacing=6)
        scan_btn_box.set_valign(Gtk.Align.CENTER)

        self.open_file_btn = Gtk.Button(label="Open File…")
        self.open_file_btn.connect("clicked", self._on_open_file_clicked)
        scan_btn_box.append(self.open_file_btn)

        self.paste_btn = Gtk.Button(label="Paste QR / Code")
        self.paste_btn.connect("clicked", self._on_paste_clicked)
        scan_btn_box.append(self.paste_btn)

        scan_row.add_suffix(scan_btn_box)
        scan_group.add(scan_row)

        self.scan_status_row = Adw.ActionRow(title="Status", subtitle="")
        self.scan_status_row.set_visible(False)
        scan_group.add(self.scan_status_row)
        page.add(scan_group)

        # --- Group 2: Activation Details ---
        code_group = Adw.PreferencesGroup(
            title="Activation Details",
            description="Enter either the full LPA string or the SM-DP+ address and Matching ID.",
        )

        self.lpa_entry = Adw.EntryRow(title="LPA Activation Code (LPA:1$…)")
        self.lpa_entry.connect("changed", self._on_lpa_changed)
        code_group.add(self.lpa_entry)

        self.smdp_entry = Adw.EntryRow(title="SM-DP+ Server Address")
        self.smdp_entry.connect("changed", self._on_parts_changed)
        code_group.add(self.smdp_entry)

        self.mid_entry = Adw.EntryRow(title="Matching ID")
        self.mid_entry.connect("changed", self._on_parts_changed)
        code_group.add(self.mid_entry)

        self.cc_entry = Adw.PasswordEntryRow(title="Confirmation Code (optional)")
        code_group.add(self.cc_entry)
        page.add(code_group)

        # --- Group 3: Provisioning Options ---
        opt_group = Adw.PreferencesGroup(title="Installation Options")

        self.enable_switch = Adw.SwitchRow(
            title="Enable profile after download",
            subtitle="Switches the eUICC to the new profile immediately",
        )
        self.enable_switch.set_active(True)
        opt_group.add(self.enable_switch)

        self.notify_switch = Adw.SwitchRow(
            title="Process GSMA notifications",
            subtitle="Report install/activation to carrier SM-DP+ server",
        )
        self.notify_switch.set_active(True)
        opt_group.add(self.notify_switch)
        page.add(opt_group)

        # --- Group 4: Optional NetworkManager APN Profile ---
        apn_group = Adw.PreferencesGroup(
            title="NetworkManager APN Profile",
            description="Optionally create a matching cellular APN profile bound to the new eSIM.",
        )

        self.create_apn_switch = Adw.SwitchRow(
            title="Create NetworkManager APN profile",
            subtitle="Recommended if your carrier requires a custom APN",
        )
        self.create_apn_switch.set_active(False)
        self.create_apn_switch.connect("notify::active", self._on_apn_toggle)
        apn_group.add(self.create_apn_switch)

        self.conn_name_entry = Adw.EntryRow(title="Connection Name")
        self.conn_name_entry.set_visible(False)
        apn_group.add(self.conn_name_entry)

        self.apn_entry = Adw.EntryRow(title="APN (e.g. internet)")
        self.apn_entry.set_visible(False)
        apn_group.add(self.apn_entry)

        self.roaming_switch = Adw.SwitchRow(
            title="Allow Data Roaming",
            subtitle="Required for most travel eSIMs",
        )
        self.roaming_switch.set_active(True)
        self.roaming_switch.set_visible(False)
        apn_group.add(self.roaming_switch)
        page.add(apn_group)

        # --- Progress Group ---
        self.progress_group = Adw.PreferencesGroup(title="Progress")
        self.progress_group.set_visible(False)
        prog_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        prog_box.set_margin_top(6)
        prog_box.set_margin_bottom(6)
        self.progress_bar = Gtk.ProgressBar()
        self.progress_label = Gtk.Label(label="Starting…", xalign=0)
        self.progress_label.add_css_class("dim-label")
        self.progress_label.set_wrap(True)
        prog_box.append(self.progress_bar)
        prog_box.append(self.progress_label)
        self.progress_group.add(prog_box)
        page.add(self.progress_group)

        scroll.set_child(page)
        toolbar.set_content(scroll)
        self.set_child(toolbar)

        self._pulse_source: Optional[int] = None

    def _on_apn_toggle(self, switch: Adw.SwitchRow, _pspec: Any) -> None:
        vis = switch.get_active()
        self.conn_name_entry.set_visible(vis)
        self.apn_entry.set_visible(vis)
        self.roaming_switch.set_visible(vis)

    def _on_lpa_changed(self, _entry: Adw.EntryRow) -> None:
        if self._syncing:
            return
        self._syncing = True
        try:
            _, smdp, mid, _ = system_api.parse_lpa_string(self.lpa_entry.get_text())
            if smdp or mid:
                self.smdp_entry.set_text(smdp)
                self.mid_entry.set_text(mid)
        finally:
            self._syncing = False

    def _on_parts_changed(self, _entry: Adw.EntryRow) -> None:
        if self._syncing:
            return
        self._syncing = True
        try:
            built = system_api.build_lpa_string(
                self.smdp_entry.get_text(), self.mid_entry.get_text()
            )
            if built:
                self.lpa_entry.set_text(built)
        finally:
            self._syncing = False

    def _apply_scan_result(self, scanned: system_api.ScannedEsim, origin_label: str) -> None:
        self._syncing = True
        try:
            self.lpa_entry.set_text(scanned.activation_code)
            self.smdp_entry.set_text(scanned.smdp)
            self.mid_entry.set_text(scanned.matching_id)
        finally:
            self._syncing = False

        self._scanned_iccid = scanned.iccid
        summary_parts = [f"Loaded from {scanned.source or origin_label}", f"SM-DP+: {scanned.smdp}"]
        if scanned.apn:
            summary_parts.append(f"Detected APN: {scanned.apn}")
            self.create_apn_switch.set_active(True)
            self.apn_entry.set_text(scanned.apn)
            if scanned.suggested_name and not self.conn_name_entry.get_text().strip():
                self.conn_name_entry.set_text(scanned.suggested_name)
        if scanned.confirmation_required:
            summary_parts.append("Confirmation code required")

        self.scan_status_row.set_title("QR / Voucher Parsed")
        self.scan_status_row.set_subtitle(esc(" · ".join(summary_parts)))
        self.scan_status_row.set_visible(True)

    def _on_open_file_clicked(self, _btn: Gtk.Button) -> None:
        fd = Gtk.FileDialog(title="Select eSIM PDF or QR Code Image")
        f_supported = Gtk.FileFilter()
        f_supported.set_name("eSIM PDFs and Images")
        for pat in ("*.pdf", "*.PDF", "*.png", "*.PNG", "*.jpg", "*.jpeg", "*.webp", "*.bmp"):
            f_supported.add_pattern(pat)
        f_all = Gtk.FileFilter()
        f_all.set_name("All Files")
        f_all.add_pattern("*")

        store = Gio.ListStore.new(Gtk.FileFilter)
        store.append(f_supported)
        store.append(f_all)
        fd.set_filters(store)
        fd.set_default_filter(f_supported)

        downloads = Path.home() / "Downloads"
        if downloads.is_dir():
            fd.set_initial_folder(Gio.File.new_for_path(str(downloads)))

        fd.open(self.parent_win, None, self._on_file_selected)

    def _on_file_selected(self, fd: Gtk.FileDialog, res: Gio.AsyncResult) -> None:
        try:
            gfile = fd.open_finish(res)
        except GLib.Error:
            return
        if not gfile:
            return
        path = gfile.get_path()
        if not path:
            return

        self.scan_status_row.set_title("Scanning…")
        self.scan_status_row.set_subtitle(esc(Path(path).name))
        self.scan_status_row.set_visible(True)

        def worker() -> None:
            try:
                scanned = system_api.scan_file_for_esim(path)
                GLib.idle_add(self._apply_scan_result, scanned, Path(path).name)
            except Exception as exc:
                GLib.idle_add(self._show_scan_error, str(exc))

        threading.Thread(target=worker, daemon=True).start()

    def _on_paste_clicked(self, _btn: Gtk.Button) -> None:
        display = Gdk.Display.get_default()
        if not display:
            return
        clipboard = display.get_clipboard()
        clipboard.read_texture_async(None, self._on_clipboard_texture)

    def _on_clipboard_texture(self, clipboard: Gdk.Clipboard, res: Gio.AsyncResult) -> None:
        try:
            texture = clipboard.read_texture_finish(res)
        except GLib.Error:
            texture = None

        if texture is not None:
            fd, tmp_path = tempfile.mkstemp(prefix="esim-qr-clip-", suffix=".png")
            os.close(fd)
            texture.save_to_png(tmp_path)

            def worker() -> None:
                try:
                    scanned = system_api.scan_file_for_esim(tmp_path)
                    GLib.idle_add(self._apply_scan_result, scanned, "clipboard image")
                except Exception as exc:
                    GLib.idle_add(self._show_scan_error, str(exc))
                finally:
                    try:
                        os.unlink(tmp_path)
                    except OSError:
                        pass

            threading.Thread(target=worker, daemon=True).start()
            return

        clipboard.read_text_async(None, self._on_clipboard_text)

    def _on_clipboard_text(self, clipboard: Gdk.Clipboard, res: Gio.AsyncResult) -> None:
        try:
            text = clipboard.read_text_finish(res)
        except GLib.Error:
            text = None

        if not text:
            self._show_scan_error("Clipboard has no image or text.")
            return
        lpa, smdp, mid, cc = system_api.parse_lpa_string(text)
        if not smdp:
            m = system_api.LPA_RE.search(text)
            if m:
                lpa, smdp, mid, cc = system_api.parse_lpa_string(m.group(0))
        if not smdp:
            self._show_scan_error("Clipboard text does not contain an LPA:1$… activation code.")
            return
        scanned = system_api.ScannedEsim(
            activation_code=lpa,
            smdp=smdp,
            matching_id=mid,
            confirmation_required=cc,
            source="clipboard text",
        )
        self._apply_scan_result(scanned, "clipboard text")

    def _show_scan_error(self, message: str) -> None:
        self.scan_status_row.set_title("Scan Failed")
        self.scan_status_row.set_subtitle(esc(message))
        self.scan_status_row.set_visible(True)

    def _set_busy(self, busy: bool, status_text: str = "") -> None:
        self._busy = busy
        self.install_btn.set_sensitive(not busy)
        self.cancel_btn.set_sensitive(not busy)
        self.open_file_btn.set_sensitive(not busy)
        self.paste_btn.set_sensitive(not busy)
        self.set_can_close(not busy)
        self.progress_group.set_visible(busy)
        if status_text:
            self.progress_label.set_text(status_text)
        if busy and self._pulse_source is None:
            self._pulse_source = GLib.timeout_add(120, self._pulse_bar)
        elif not busy and self._pulse_source is not None:
            GLib.source_remove(self._pulse_source)
            self._pulse_source = None

    def _pulse_bar(self) -> bool:
        if not self._busy:
            self._pulse_source = None
            return False
        self.progress_bar.pulse()
        return True

    def _on_install_clicked(self, _btn: Gtk.Button) -> None:
        raw_code = self.lpa_entry.get_text().strip()
        if not raw_code and self.smdp_entry.get_text().strip():
            raw_code = system_api.build_lpa_string(
                self.smdp_entry.get_text(), self.mid_entry.get_text()
            )
        lpa, smdp, _, _ = system_api.parse_lpa_string(raw_code)
        if not smdp:
            self._show_scan_error("Please scan a QR/PDF or enter a valid LPA:1$<smdp>$<matching_id> code.")
            return

        create_apn = self.create_apn_switch.get_active()
        apn_val = self.apn_entry.get_text().strip()
        conn_name = self.conn_name_entry.get_text().strip()
        roaming = self.roaming_switch.get_active()
        if create_apn and not apn_val:
            self._show_scan_error("Please enter an APN or turn off NetworkManager APN profile creation.")
            return

        cc = self.cc_entry.get_text().strip()
        enable_after = self.enable_switch.get_active()
        auto_notify = self.notify_switch.get_active()
        cfg = self.parent_win.settings.to_dict()

        self._set_busy(True, "Authenticating with eUICC helper…")

        def on_progress(step: str) -> None:
            GLib.idle_add(self.progress_label.set_text, friendly_progress(step))

        def worker() -> None:
            try:
                data = self.parent_win.client.call(
                    "profile_download",
                    {
                        "activation_code": lpa,
                        "confirmation_code": cc,
                        "enable_after": enable_after,
                        "auto_notify": auto_notify,
                    },
                    config=cfg,
                    on_progress=on_progress,
                )
                apn_note = ""
                if create_apn:
                    prof = (data or {}).get("profile") or {}
                    sim_id = prof.get("iccid") or self._scanned_iccid
                    final_name = (
                        conn_name
                        or prof.get("serviceProviderName")
                        or prof.get("profileName")
                        or f"{apn_val} eSIM"
                    )
                    try:
                        system_api.upsert_gsm_connection(
                            name=final_name,
                            apn=apn_val,
                            sim_id=sim_id,
                            roaming=roaming,
                            autoconnect=True,
                            metered=True,
                        )
                        apn_note = f" Created NetworkManager profile '{final_name}'."
                    except Exception as exc:
                        apn_note = f" (APN profile failed: {exc})"
                GLib.idle_add(self._on_install_success, data or {}, apn_note)
            except Exception as exc:
                GLib.idle_add(self._on_install_error, str(exc))

        threading.Thread(target=worker, daemon=True).start()

    def _on_install_success(self, data: dict[str, Any], apn_note: str) -> None:
        self._set_busy(False)
        prof = data.get("profile") or {}
        label = prof.get("serviceProviderName") or prof.get("profileName") or prof.get("iccid") or "New eSIM"
        warnings = data.get("warnings") or []
        msg = f"Installed {label}.{apn_note}"
        if warnings:
            msg += f" Note: {warnings[0]}"
        self.close()
        self.parent_win.show_toast(msg, timeout=6)
        self.parent_win.schedule_post_switch_refresh(bool(data.get("sim_refresh_expected")))

    def _on_install_error(self, error_msg: str) -> None:
        self._set_busy(False)
        self._show_scan_error(error_msg)
        self.parent_win.show_toast(f"Install failed: {error_msg}", timeout=6)


class ApnEditDialog(Adw.Dialog):
    """Create or edit a NetworkManager GSM APN connection profile."""

    def __init__(
        self,
        parent_win: "MainWindow",
        existing: Optional[dict[str, Any]] = None,
        prefill_name: str = "",
        prefill_sim_id: str = "",
    ) -> None:
        super().__init__()
        self.parent_win = parent_win
        self.existing = existing
        self.set_title("Edit APN Profile" if existing else "New APN Profile")
        self.set_content_width(480)
        self.set_content_height(560)

        toolbar = Adw.ToolbarView()
        header = Adw.HeaderBar()
        header.set_show_end_title_buttons(False)
        header.set_show_start_title_buttons(False)

        cancel_btn = Gtk.Button(label="Cancel")
        cancel_btn.connect("clicked", lambda *_: self.close())
        header.pack_start(cancel_btn)

        save_btn = Gtk.Button(label="Save")
        save_btn.add_css_class("suggested-action")
        save_btn.connect("clicked", self._on_save)
        header.pack_end(save_btn)
        toolbar.add_top_bar(header)

        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroll.set_vexpand(True)

        page = Adw.PreferencesPage()

        grp = Adw.PreferencesGroup(title="Carrier &amp; SIM Binding")
        self.name_row = Adw.EntryRow(title="Connection Name")
        self.name_row.set_text(existing["name"] if existing else prefill_name)
        grp.add(self.name_row)

        self.apn_row = Adw.EntryRow(title="APN")
        self.apn_row.set_text(existing["apn"] if existing else "")
        grp.add(self.apn_row)

        self.sim_id_row = Adw.EntryRow(title="Bound SIM ICCID (optional)")
        self.sim_id_row.set_text(existing["sim_id"] if existing else prefill_sim_id)
        grp.add(self.sim_id_row)
        page.add(grp)

        net_grp = Adw.PreferencesGroup(title="Routing &amp; Behavior")
        self.roaming_row = Adw.SwitchRow(
            title="Allow Data Roaming",
            subtitle="Sets gsm.home-only = no (needed for travel eSIMs)",
        )
        self.roaming_row.set_active(existing["roaming"] if existing else True)
        net_grp.add(self.roaming_row)

        self.autoconnect_row = Adw.SwitchRow(
            title="Connect Automatically",
            subtitle="Automatically activates when the bound SIM is active",
        )
        self.autoconnect_row.set_active(existing["autoconnect"] if existing else True)
        net_grp.add(self.autoconnect_row)

        self.metered_row = Adw.SwitchRow(title="Metered Connection")
        self.metered_row.set_active(existing["metered"] if existing else True)
        net_grp.add(self.metered_row)

        self.metric_row = Adw.SpinRow.new_with_range(100, 5000, 50)
        self.metric_row.set_title("IPv4 Route Metric")
        self.metric_row.set_subtitle("Higher than Wi-Fi (600) keeps Wi-Fi preferred")
        self.metric_row.set_value(existing["route_metric"] if existing else 1050)
        net_grp.add(self.metric_row)

        self.ipv6_row = Adw.SwitchRow(
            title="Enable IPv6",
            subtitle="Off (disabled) avoids bearer issues on IPv4-only travel APNs",
        )
        self.ipv6_row.set_active((existing["ipv6_method"] != "disabled") if existing else False)
        net_grp.add(self.ipv6_row)
        page.add(net_grp)

        self.err_label = Gtk.Label(xalign=0)
        self.err_label.add_css_class("error")
        self.err_label.set_wrap(True)
        self.err_label.set_margin_start(16)
        self.err_label.set_margin_end(16)
        self.err_label.set_visible(False)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        box.append(page)
        box.append(self.err_label)
        scroll.set_child(box)
        toolbar.set_content(scroll)
        self.set_child(toolbar)

    def _on_save(self, _btn: Gtk.Button) -> None:
        name = self.name_row.get_text().strip()
        apn = self.apn_row.get_text().strip()
        sim_id = self.sim_id_row.get_text().strip()
        roaming = self.roaming_row.get_active()
        autoconnect = self.autoconnect_row.get_active()
        metered = self.metered_row.get_active()
        metric = int(self.metric_row.get_value())
        ipv6_method = "auto" if self.ipv6_row.get_active() else "disabled"
        uuid = self.existing["uuid"] if self.existing else None

        def worker() -> None:
            try:
                system_api.upsert_gsm_connection(
                    name=name,
                    apn=apn,
                    sim_id=sim_id,
                    roaming=roaming,
                    autoconnect=autoconnect,
                    metered=metered,
                    route_metric=metric,
                    ipv6_method=ipv6_method,
                    uuid=uuid,
                )
                GLib.idle_add(self._on_saved, name)
            except Exception as exc:
                GLib.idle_add(self._show_error, str(exc))

        threading.Thread(target=worker, daemon=True).start()

    def _on_saved(self, name: str) -> None:
        self.close()
        self.parent_win.show_toast(f"Saved APN profile '{name}'.")
        self.parent_win.refresh_system_state()

    def _show_error(self, msg: str) -> None:
        self.err_label.set_text(msg)
        self.err_label.set_visible(True)


class RecoverDialog(Adw.Dialog):
    """Live log viewer while running /usr/local/sbin/fm350-recover."""

    def __init__(self, parent_win: "MainWindow") -> None:
        super().__init__()
        self.parent_win = parent_win
        self.set_title("FM350 Modem Recovery")
        self.set_content_width(560)
        self.set_content_height(420)
        self.set_can_close(False)

        toolbar = Adw.ToolbarView()
        header = Adw.HeaderBar()
        header.set_show_end_title_buttons(False)
        header.set_show_start_title_buttons(False)
        self.close_btn = Gtk.Button(label="Close")
        self.close_btn.set_sensitive(False)
        self.close_btn.connect("clicked", lambda *_: self.close())
        header.pack_end(self.close_btn)
        toolbar.add_top_bar(header)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        box.set_margin_top(12)
        box.set_margin_bottom(12)
        box.set_margin_start(14)
        box.set_margin_end(14)

        self.status_label = Gtk.Label(
            label="Running /usr/local/sbin/fm350-recover (this may take 1–2 minutes)…",
            xalign=0,
        )
        self.status_label.set_wrap(True)
        box.append(self.status_label)

        self.progress = Gtk.ProgressBar()
        box.append(self.progress)

        scroll = Gtk.ScrolledWindow()
        scroll.set_vexpand(True)
        scroll.set_hexpand(True)
        scroll.add_css_class("card")

        self.text_view = Gtk.TextView()
        self.text_view.set_editable(False)
        self.text_view.set_cursor_visible(False)
        self.text_view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        self.text_view.add_css_class("log-view")
        self.buf = self.text_view.get_buffer()
        scroll.set_child(self.text_view)
        box.append(scroll)

        toolbar.set_content(box)
        self.set_child(toolbar)

        self._running = True
        self._pulse_id: Optional[int] = GLib.timeout_add(150, self._pulse)

    def _pulse(self) -> bool:
        if not self._running:
            self._pulse_id = None
            return False
        self.progress.pulse()
        return True

    def append_line(self, line: str) -> None:
        end_iter = self.buf.get_end_iter()
        self.buf.insert(end_iter, line + "\n")
        mark = self.buf.create_mark(None, self.buf.get_end_iter(), False)
        self.text_view.scroll_to_mark(mark, 0.0, False, 0.0, 1.0)

    def finish(self, ok: bool, summary: str) -> None:
        self._running = False
        self.progress.set_fraction(1.0 if ok else 0.0)
        self.status_label.set_text(summary)
        self.close_btn.set_sensitive(True)
        self.set_can_close(True)


class MainWindow(Adw.ApplicationWindow):
    def __init__(self, app: Adw.Application) -> None:
        super().__init__(application=app, title=APP_NAME)
        self.set_default_size(880, 700)

        self.settings: BackendSettings = load_settings()
        self.client = HelperClient()
        self._busy = False
        self._euicc_loaded = False
        self._resolved_backend_summary = ""
        self._modem_status: dict[str, Any] = {}
        self._gsm_conns: list[dict[str, Any]] = []
        self._profiles: list[dict[str, Any]] = []
        self._notifications: list[dict[str, Any]] = []
        self._chip_info: dict[str, Any] = {}

        self._profile_widgets: list[Gtk.Widget] = []
        self._notif_widgets: list[Gtk.Widget] = []
        self._chip_widgets: list[Gtk.Widget] = []
        self._apn_widgets: list[Gtk.Widget] = []
        self._expanded_iccids: Optional[set[str]] = None
        self._last_profiles_key: Any = None
        self._last_apns_key: Any = None

        self._build_ui()
        self.connect("close-request", self._on_close_request)

        self.refresh_system_state()
        self._timer_id = GLib.timeout_add_seconds(12, self._periodic_refresh)

    def _build_ui(self) -> None:
        self.toast_overlay = Adw.ToastOverlay()
        toolbar = Adw.ToolbarView()

        # --- HeaderBar ---
        header = Adw.HeaderBar()

        self.add_btn = Gtk.Button()
        add_content = Adw.ButtonContent(icon_name="list-add-symbolic", label="Add eSIM")
        self.add_btn.set_child(add_content)
        self.add_btn.add_css_class("suggested-action")
        self.add_btn.connect("clicked", self._on_add_esim_clicked)
        header.pack_start(self.add_btn)

        self.stack = Adw.ViewStack()
        self.switcher = Adw.ViewSwitcher()
        self.switcher.set_stack(self.stack)
        self.switcher.set_policy(Adw.ViewSwitcherPolicy.WIDE)
        header.set_title_widget(self.switcher)

        self.refresh_btn = Gtk.Button(icon_name="view-refresh-symbolic", tooltip_text="Refresh status & eUICC")
        self.refresh_btn.connect("clicked", self._on_refresh_clicked)

        menu = Gio.Menu()
        menu.append("Unlock / Reload eUICC", "win.unlock")
        menu.append("Backend Settings…", "win.settings")
        menu.append("Lock Privileged Helper", "win.lock")
        menu.append("About eSIM Manager", "win.about")
        menu_btn = Gtk.MenuButton(icon_name="open-menu-symbolic", menu_model=menu)

        header.pack_end(menu_btn)
        header.pack_end(self.refresh_btn)

        self.spinner = Gtk.Spinner()
        self.spinner.set_visible(False)
        header.pack_end(self.spinner)

        toolbar.add_top_bar(header)

        # --- Top contextual banner ---
        self.banner = Adw.Banner()
        self.banner.connect("button-clicked", self._on_banner_action)
        self._banner_mode = ""
        toolbar.add_top_bar(self.banner)

        # --- Page 1: Profiles ---
        profiles_scroll = Gtk.ScrolledWindow()
        profiles_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        profiles_page = Adw.PreferencesPage()

        overview_group = Adw.PreferencesGroup(title="Active Connection &amp; eUICC")
        self.overview_modem_row = Adw.ActionRow(title="Cellular Modem", subtitle="Checking…")
        self.overview_modem_pill = make_pill("Checking", "pill-disabled")
        self.overview_modem_row.add_suffix(self.overview_modem_pill)
        overview_group.add(self.overview_modem_row)

        self.overview_euicc_row = Adw.ActionRow(
            title="Removable eUICC (SIM Tray)",
            subtitle="Locked — click Unlock to inspect profiles",
        )
        self.unlock_inline_btn = Gtk.Button(label="Unlock eUICC")
        self.unlock_inline_btn.set_valign(Gtk.Align.CENTER)
        self.unlock_inline_btn.add_css_class("suggested-action")
        self.unlock_inline_btn.connect("clicked", lambda *_: self.load_euicc_snapshot())
        self.overview_euicc_row.add_suffix(self.unlock_inline_btn)
        overview_group.add(self.overview_euicc_row)
        profiles_page.add(overview_group)

        self.profiles_group = Adw.PreferencesGroup(
            title="Installed eSIM Profiles",
            description="Switch, rename, configure APN, or remove profiles stored on your eUICC.",
        )
        profiles_page.add(self.profiles_group)
        profiles_scroll.set_child(profiles_page)

        self.profiles_stack_page = self.stack.add_titled_with_icon(
            profiles_scroll, "profiles", "Profiles", "network-cellular-symbolic"
        )

        # --- Page 2: Notifications ---
        notif_scroll = Gtk.ScrolledWindow()
        notif_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        notif_page = Adw.PreferencesPage()

        self.notif_group = Adw.PreferencesGroup(
            title="Pending GSMA Notifications",
            description="Send notifications to carrier SM-DP+ servers after installing, switching, or deleting profiles.",
        )
        self.process_all_btn = Gtk.Button(label="Process All & Clear")
        self.process_all_btn.add_css_class("suggested-action")
        self.process_all_btn.set_valign(Gtk.Align.CENTER)
        self.process_all_btn.set_visible(False)
        self.process_all_btn.connect("clicked", self._on_process_all_notifications)
        self.notif_group.set_header_suffix(self.process_all_btn)
        notif_page.add(self.notif_group)
        notif_scroll.set_child(notif_page)

        self.notif_stack_page = self.stack.add_titled_with_icon(
            notif_scroll, "notifications", "Notifications", "mail-send-receive-symbolic"
        )

        # --- Page 3: Modem & APNs ---
        modem_scroll = Gtk.ScrolledWindow()
        modem_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        modem_page = Adw.PreferencesPage()

        self.hw_group = Adw.PreferencesGroup(title="Cellular Modem &amp; eUICC Backend")
        hw_hdr_box = Gtk.Box(spacing=6)
        hw_hdr_box.set_valign(Gtk.Align.CENTER)

        self.backend_cfg_btn = Gtk.Button(label="Backend Settings…")
        self.backend_cfg_btn.connect("clicked", lambda *_: self._open_backend_settings())
        hw_hdr_box.append(self.backend_cfg_btn)

        self.recover_btn = Gtk.Button(label="Recover FM350")
        self.recover_btn.set_visible(False)
        self.recover_btn.connect("clicked", lambda *_: self.run_fm350_recover())
        hw_hdr_box.append(self.recover_btn)
        self.hw_group.set_header_suffix(hw_hdr_box)

        self.hw_state_row = Adw.ActionRow(title="Modem &amp; Control Port", subtitle="Checking…")
        self.hw_group.add(self.hw_state_row)

        self.backend_row = Adw.ActionRow(title="eUICC Backend", subtitle="Mode: Auto-detect")
        self.hw_group.add(self.backend_row)

        self.reg_row = Adw.ActionRow(title="Network Registration", subtitle="Checking…")
        self.hw_group.add(self.reg_row)

        self.active_sim_row = Adw.ActionRow(title="Active SIM (SIM Tray)", subtitle="Checking…")
        self.copy_active_iccid_btn = Gtk.Button(icon_name="edit-copy-symbolic", tooltip_text="Copy active ICCID")
        self.copy_active_iccid_btn.set_valign(Gtk.Align.CENTER)
        self.copy_active_iccid_btn.add_css_class("flat")
        self.copy_active_iccid_btn.set_visible(False)
        self.copy_active_iccid_btn.connect("clicked", self._on_copy_active_iccid)
        self.active_sim_row.add_suffix(self.copy_active_iccid_btn)
        self.hw_group.add(self.active_sim_row)
        modem_page.add(self.hw_group)

        self.chip_group = Adw.PreferencesGroup(title="eUICC Chip Information")
        modem_page.add(self.chip_group)

        self.apn_group = Adw.PreferencesGroup(
            title="Cellular APN Profiles (NetworkManager)",
            description="Profiles are automatically matched to each eSIM by ICCID.",
        )
        new_apn_btn = Gtk.Button(label="New APN")
        new_apn_btn.set_valign(Gtk.Align.CENTER)
        new_apn_btn.connect("clicked", lambda *_: self._open_apn_dialog())
        self.apn_group.set_header_suffix(new_apn_btn)
        modem_page.add(self.apn_group)

        modem_scroll.set_child(modem_page)
        self.modem_stack_page = self.stack.add_titled_with_icon(
            modem_scroll, "modem", "Modem & APNs", "network-cellular-signal-excellent-symbolic"
        )

        # --- Bottom responsive switcher bar ---
        switcher_bar = Adw.ViewSwitcherBar()
        switcher_bar.set_stack(self.stack)
        toolbar.add_bottom_bar(switcher_bar)

        toolbar.set_content(self.stack)
        self.toast_overlay.set_child(toolbar)
        self.set_content(self.toast_overlay)

        # Window actions
        self._add_action("unlock", lambda *_: self.load_euicc_snapshot())
        self._add_action("settings", lambda *_: self._open_backend_settings())
        self._add_action("lock", lambda *_: self._lock_helper())
        self._add_action("about", lambda *_: self._show_about())

        self._render_profiles(force=True)
        self._render_notifications()
        self._render_chip_info()

    def _add_action(self, name: str, callback: Callable[..., None]) -> None:
        act = Gio.SimpleAction.new(name, None)
        act.connect("activate", callback)
        self.add_action(act)

    def _on_close_request(self, _win: Gtk.Window) -> bool:
        if self._timer_id:
            GLib.source_remove(self._timer_id)
            self._timer_id = 0
        self.client.close()
        return False

    def show_toast(self, message: str, timeout: int = 4) -> None:
        toast = Adw.Toast.new(message)
        toast.set_timeout(timeout)
        self.toast_overlay.add_toast(toast)

    def copy_to_clipboard(self, text: str, label: str) -> None:
        display = Gdk.Display.get_default()
        if display:
            display.get_clipboard().set(text)
            self.show_toast(f"Copied {label} to clipboard.")

    def _set_busy(self, busy: bool) -> None:
        self._busy = busy
        self.spinner.set_visible(busy)
        if busy:
            self.spinner.start()
        else:
            self.spinner.stop()
        self.add_btn.set_sensitive(not busy)
        self.refresh_btn.set_sensitive(not busy)
        self.recover_btn.set_sensitive(not busy)
        self.backend_cfg_btn.set_sensitive(not busy)
        self.process_all_btn.set_sensitive(not busy)
        self.unlock_inline_btn.set_sensitive(not busy)

    def _periodic_refresh(self) -> bool:
        if not self._busy and self.is_visible():
            self.refresh_system_state()
        return True

    def _on_refresh_clicked(self, _btn: Gtk.Button) -> None:
        self.refresh_system_state()
        if self._euicc_loaded or self.client.is_connected:
            self.load_euicc_snapshot()

    def _on_add_esim_clicked(self, _btn: Gtk.Button) -> None:
        dlg = AddEsimDialog(self)
        dlg.present(self)

    def _open_backend_settings(self) -> None:
        dlg = BackendSettingsDialog(self)
        dlg.present(self)

    def apply_new_settings(self, new_settings: BackendSettings) -> None:
        self.settings = new_settings
        self._resolved_backend_summary = ""
        self.show_toast("Saved backend settings.")
        self._render_modem_details()
        if self._euicc_loaded or self.client.is_connected:
            self.load_euicc_snapshot()

    def _on_banner_action(self, _banner: Adw.Banner) -> None:
        if self._banner_mode == "recover":
            self.run_fm350_recover()
        elif self._banner_mode == "unlock":
            self.load_euicc_snapshot()
        elif self._banner_mode == "notifications":
            self.stack.set_visible_child_name("notifications")
        elif self._banner_mode == "settings":
            self._open_backend_settings()

    def _lock_helper(self) -> None:
        self.client.close()
        self._euicc_loaded = False
        self._resolved_backend_summary = ""
        self._profiles = []
        self._notifications = []
        self._chip_info = {}
        self._expanded_iccids = None
        self._last_profiles_key = None
        self._render_profiles(force=True)
        self._render_notifications()
        self._render_chip_info()
        self._render_modem_details()
        self._update_banner_and_overview()
        self.show_toast("Privileged eUICC helper closed.")

    def _show_about(self) -> None:
        about = Adw.AboutDialog(
            application_name=APP_NAME,
            application_icon="io.github.uhhngy.EsimManager",
            version=VERSION,
            website="https://github.com/uhhngy/Debian-GNOME-eSIM-Manager-GUI",
            comments="Native GTK4/Libadwaita eUICC & APN manager for Debian GNOME (MBIM, QMI, AT, and PC/SC).",
            license_type=Gtk.License.MIT_X11,
        )
        about.present(self)

    # ------------------------------------------------------------------
    # Unprivileged system state refresh (ModemManager + NetworkManager)
    # ------------------------------------------------------------------

    def refresh_system_state(self) -> None:
        def worker() -> None:
            status = system_api.get_modem_status()
            conns = system_api.list_gsm_connections()
            GLib.idle_add(self._apply_system_state, status, conns)

        threading.Thread(target=worker, daemon=True).start()

    def _apply_system_state(self, status: dict[str, Any], conns: list[dict[str, Any]]) -> None:
        self._modem_status = status
        self._gsm_conns = conns
        self._update_banner_and_overview()
        self._render_modem_details()
        self._render_apn_connections()
        if self._euicc_loaded:
            self._render_profiles()

    def _update_banner_and_overview(self) -> None:
        st = self._modem_status
        has_t7xx = bool(st.get("has_t7xx"))
        t7xx_mode = st.get("t7xx_mode", "")
        has_recover = bool(st.get("has_fm350_recover"))
        modem_state = st.get("modem_state", "")
        op = st.get("operator_name") or "No Carrier"
        tech = st.get("access_tech", "")
        sig = st.get("signal_quality", "")
        reg = st.get("registration_state", "")
        active_conn = st.get("wwan_active_conn", "")
        ip4 = st.get("ip4_addr", "")

        # Contextual top banner
        if has_t7xx and t7xx_mode != "ready":
            if has_recover:
                self._banner_mode = "recover"
                self.banner.set_title(
                    f"FM350 modem is not ready (t7xx_mode={t7xx_mode}). Run recovery or cold-reboot."
                )
                self.banner.set_button_label("Recover FM350")
            else:
                self._banner_mode = ""
                self.banner.set_title(
                    f"FM350 modem is not ready (t7xx_mode={t7xx_mode})."
                )
                self.banner.set_button_label("")
            self.banner.set_revealed(True)
        elif not self._euicc_loaded:
            self._banner_mode = "unlock"
            self.banner.set_title("Unlock eUICC to view and manage eSIM profiles (authenticates once per session).")
            self.banner.set_button_label("Unlock eUICC")
            self.banner.set_revealed(True)
        elif self._notifications:
            self._banner_mode = "notifications"
            n = len(self._notifications)
            self.banner.set_title(f"{n} pending GSMA notification{'s' if n != 1 else ''} waiting on the eUICC.")
            self.banner.set_button_label("View")
            self.banner.set_revealed(True)
        else:
            self._banner_mode = ""
            self.banner.set_revealed(False)

        # Overview modem row
        for cls in ("pill-enabled", "pill-disabled", "pill-warning", "pill-error", "pill-accent"):
            self.overview_modem_pill.remove_css_class(cls)

        if not st.get("mm_found"):
            self.overview_modem_row.set_title(esc(f"{st.get('modem_label') or 'Cellular Modem'} Not Ready"))
            sub = (
                f"t7xx_mode: {t7xx_mode}"
                if has_t7xx
                else "No cellular modem reported by ModemManager (PC/SC readers still work)"
            )
            self.overview_modem_row.set_subtitle(esc(sub))
            self.overview_modem_pill.set_text((t7xx_mode or "Offline").upper())
            self.overview_modem_pill.add_css_class("pill-error" if has_t7xx else "pill-disabled")
        else:
            title_parts = [op]
            if tech:
                title_parts.append(tech)
            if sig:
                title_parts.append(f"{sig}%")
            if reg == "roaming":
                title_parts.append("Roaming")
            self.overview_modem_row.set_title(esc(" · ".join(title_parts)))

            sub_parts = []
            if active_conn:
                sub_parts.append(f"Profile: {active_conn}")
            if ip4:
                sub_parts.append(f"IP: {ip4}")
            if not sub_parts:
                sub_parts.append(f"Modem state: {modem_state or 'idle'} · Cellular disconnected")
            self.overview_modem_row.set_subtitle(esc(" · ".join(sub_parts)))

            if modem_state == "connected" or active_conn:
                self.overview_modem_pill.set_text("Connected")
                self.overview_modem_pill.add_css_class("pill-enabled")
            elif modem_state == "registered":
                self.overview_modem_pill.set_text("Registered")
                self.overview_modem_pill.add_css_class("pill-accent")
            else:
                self.overview_modem_pill.set_text((modem_state or "Idle").capitalize())
                self.overview_modem_pill.add_css_class("pill-warning")

        # Overview eUICC row
        if self._euicc_loaded:
            ext_res = (self._chip_info.get("EUICCInfo2") or {}).get("extCardResource") or {}
            free_nv = ext_res.get("freeNonVolatileMemory")
            enabled_prof = next((p for p in self._profiles if p.get("profileState") == "enabled"), None)
            active_name = ""
            if enabled_prof:
                active_name = (
                    enabled_prof.get("profileNickname")
                    or enabled_prof.get("serviceProviderName")
                    or enabled_prof.get("profileName")
                    or enabled_prof.get("iccid")
                    or ""
                )
            sub_bits = [f"{len(self._profiles)} profile(s)"]
            if active_name:
                sub_bits.append(f"Active: {active_name}")
            if isinstance(free_nv, int):
                sub_bits.append(f"Free NV: {free_nv / 1024:.1f} KiB")
            if self._resolved_backend_summary:
                sub_bits.append(self._resolved_backend_summary)
            self.overview_euicc_row.set_title("Removable eUICC Unlocked (SIM Tray)")
            self.overview_euicc_row.set_subtitle(esc(" · ".join(sub_bits)))
            self.unlock_inline_btn.set_label("Reload eUICC")
            self.unlock_inline_btn.remove_css_class("suggested-action")
        else:
            sim_op = st.get("sim_operator_name")
            sim_iccid = st.get("sim_iccid")
            sub = (
                f"Active SIM: {sim_op} ({sim_iccid}) · Unlock to list/switch profiles"
                if sim_iccid
                else "Click Unlock to authenticate once and load eUICC profiles"
            )
            self.overview_euicc_row.set_title("Removable eUICC Locked (SIM Tray)")
            self.overview_euicc_row.set_subtitle(esc(sub))
            self.unlock_inline_btn.set_label("Unlock eUICC")
            self.unlock_inline_btn.add_css_class("suggested-action")

    # ------------------------------------------------------------------
    # Privileged eUICC operations
    # ------------------------------------------------------------------

    def load_euicc_snapshot(self) -> None:
        if self._busy:
            return
        self._set_busy(True)
        cfg = self.settings.to_dict()

        def worker() -> None:
            try:
                data = self.client.call("snapshot", config=cfg)
                GLib.idle_add(self._on_snapshot_loaded, data)
            except Exception as exc:
                GLib.idle_add(self._on_euicc_error, str(exc))

        threading.Thread(target=worker, daemon=True).start()

    def _on_snapshot_loaded(self, data: dict[str, Any]) -> None:
        self._set_busy(False)
        self._euicc_loaded = True
        self._profiles = data.get("profiles") or []
        self._chip_info = data.get("chip") or {}
        self._notifications = data.get("notifications") or []
        backend_info = data.get("backend") or {}
        if backend_info.get("summary"):
            self._resolved_backend_summary = str(backend_info["summary"])
        self._render_profiles()
        self._render_notifications()
        self._render_chip_info()
        self._render_modem_details()
        self._update_banner_and_overview()

    def _on_euicc_error(self, message: str) -> None:
        self._set_busy(False)
        self.show_toast(message, timeout=6)
        self._update_banner_and_overview()

    def schedule_post_switch_refresh(self, expect_refresh: bool) -> None:
        self.refresh_system_state()
        if expect_refresh:
            for delay in (4, 10, 18):
                GLib.timeout_add_seconds(delay, self._delayed_system_refresh)
            GLib.timeout_add_seconds(12, self._delayed_euicc_refresh)
        else:
            self.load_euicc_snapshot()

    def _delayed_system_refresh(self) -> bool:
        self.refresh_system_state()
        return False

    def _delayed_euicc_refresh(self) -> bool:
        if not self._busy and (self._modem_status.get("control_port_present") or self.settings.backend == "pcsc"):
            self.load_euicc_snapshot()
        return False

    def _find_matching_apn(self, iccid: str) -> Optional[dict[str, Any]]:
        if not iccid:
            return None
        for conn in self._gsm_conns:
            if conn.get("sim_id") == iccid:
                return conn
        return None

    # ------------------------------------------------------------------
    # Rendering: Profiles Tab (preserves user expand/collapse state)
    # ------------------------------------------------------------------

    def _profiles_render_key(self) -> Any:
        return (
            self._euicc_loaded,
            tuple(
                (
                    str(p.get("iccid") or ""),
                    str(p.get("profileState") or ""),
                    str(p.get("profileNickname") or ""),
                    str(p.get("serviceProviderName") or ""),
                    str(p.get("profileName") or ""),
                    str(p.get("isdpAid") or ""),
                    str(p.get("profileClass") or ""),
                )
                for p in self._profiles
            ),
            tuple(
                (
                    c["uuid"],
                    c["name"],
                    c["apn"],
                    c["sim_id"],
                    c["roaming"],
                    c["active"],
                )
                for c in self._gsm_conns
            ),
        )

    def _on_profile_expanded_toggled(
        self, row: Adw.ExpanderRow, _pspec: Any, iccid: str
    ) -> None:
        if self._expanded_iccids is None:
            self._expanded_iccids = set()
        if row.get_expanded():
            self._expanded_iccids.add(iccid)
        else:
            self._expanded_iccids.discard(iccid)

    def _render_profiles(self, force: bool = False) -> None:
        key = self._profiles_render_key()
        if not force and key == self._last_profiles_key:
            return
        self._last_profiles_key = key

        clear_group_rows(self.profiles_group, self._profile_widgets)

        if not self._euicc_loaded:
            row = Adw.ActionRow(
                title="eUICC Profiles Hidden Until Unlocked",
                subtitle="Click Unlock eUICC above to authenticate once and view installed profiles.",
            )
            self.profiles_group.add(row)
            self._profile_widgets.append(row)
            return

        if not self._profiles:
            row = Adw.ActionRow(
                title="No eSIM Profiles Installed",
                subtitle="Click Add eSIM in the top-left corner to scan a QR code or enter an activation code.",
            )
            self.profiles_group.add(row)
            self._profile_widgets.append(row)
            return

        if self._expanded_iccids is None:
            self._expanded_iccids = {
                str(p.get("iccid") or "")
                for p in self._profiles
                if p.get("profileState") == "enabled"
            }

        ordered = sorted(
            self._profiles,
            key=lambda p: (
                p.get("profileState") != "enabled",
                (p.get("profileNickname") or p.get("serviceProviderName") or p.get("profileName") or "").lower(),
            ),
        )

        for prof in ordered:
            iccid = str(prof.get("iccid") or "")
            provider = str(prof.get("serviceProviderName") or "")
            pname = str(prof.get("profileName") or "")
            nickname = str(prof.get("profileNickname") or "")
            state = str(prof.get("profileState") or "disabled")
            is_enabled = state == "enabled"
            aid = str(prof.get("isdpAid") or "")
            pclass = str(prof.get("profileClass") or "")
            matched_apn = self._find_matching_apn(iccid)

            title = nickname or (
                f"{provider} — {pname}"
                if provider and pname and provider != pname
                else (provider or pname or iccid)
            )
            sub_parts = []
            if nickname and (provider or pname):
                sub_parts.append(f"{provider} ({pname})" if provider and pname else (provider or pname))
            sub_parts.append(f"ICCID: {iccid}")
            if matched_apn:
                sub_parts.append(f"APN: {matched_apn['apn']}")

            exp = Adw.ExpanderRow(title=esc(title), subtitle=esc(" · ".join(sub_parts)))
            exp.set_expanded(iccid in self._expanded_iccids)
            exp.connect("notify::expanded", self._on_profile_expanded_toggled, iccid)

            suffix_box = Gtk.Box(spacing=8)
            suffix_box.set_valign(Gtk.Align.CENTER)
            pill = make_pill(
                "Enabled" if is_enabled else "Disabled",
                "pill-enabled" if is_enabled else "pill-disabled",
            )
            suffix_box.append(pill)

            toggle_btn = Gtk.Button(label="Disable" if is_enabled else "Enable")
            toggle_btn.set_valign(Gtk.Align.CENTER)
            if not is_enabled:
                toggle_btn.add_css_class("suggested-action")
            toggle_btn.connect("clicked", self._on_toggle_profile, iccid, not is_enabled, title)
            suffix_box.append(toggle_btn)
            exp.add_suffix(suffix_box)

            iccid_row = Adw.ActionRow(title="ICCID", subtitle=esc(iccid))
            copy_btn = Gtk.Button(icon_name="edit-copy-symbolic", tooltip_text="Copy ICCID")
            copy_btn.set_valign(Gtk.Align.CENTER)
            copy_btn.add_css_class("flat")
            copy_btn.connect("clicked", lambda _b, val=iccid: self.copy_to_clipboard(val, "ICCID"))
            iccid_row.add_suffix(copy_btn)
            exp.add_row(iccid_row)

            meta_row = Adw.ActionRow(
                title="Profile Details",
                subtitle=esc(
                    f"Provider: {provider or '—'} · Name: {pname or '—'} · Class: {pclass or '—'} · AID: {aid or '—'}"
                ),
            )
            exp.add_row(meta_row)

            if matched_apn:
                apn_sub = (
                    f"{matched_apn['name']} · APN: {matched_apn['apn']} · "
                    f"Roaming: {'On' if matched_apn['roaming'] else 'Off'} · "
                    f"{'Connected' if matched_apn['active'] else 'Disconnected'}"
                )
                apn_row = Adw.ActionRow(title="NetworkManager APN", subtitle=esc(apn_sub))
                apn_btns = Gtk.Box(spacing=6)
                apn_btns.set_valign(Gtk.Align.CENTER)
                if is_enabled:
                    conn_btn = Gtk.Button(label="Disconnect" if matched_apn["active"] else "Connect")
                    conn_btn.connect(
                        "clicked",
                        lambda _b, u=matched_apn["uuid"], up=not matched_apn["active"], n=matched_apn["name"]: self._toggle_gsm_conn(u, up, n),
                    )
                    apn_btns.append(conn_btn)
                edit_apn_btn = Gtk.Button(label="Edit APN")
                edit_apn_btn.connect("clicked", lambda _b, c=matched_apn: self._open_apn_dialog(existing=c))
                apn_btns.append(edit_apn_btn)
                apn_row.add_suffix(apn_btns)
            else:
                apn_row = Adw.ActionRow(
                    title="NetworkManager APN",
                    subtitle="No cellular APN profile bound to this ICCID yet",
                )
                create_apn_btn = Gtk.Button(label="Configure APN")
                create_apn_btn.set_valign(Gtk.Align.CENTER)
                create_apn_btn.connect(
                    "clicked",
                    lambda _b, n=f"{provider or pname or 'eSIM'} eSIM", i=iccid: self._open_apn_dialog(
                        prefill_name=n, prefill_sim_id=i
                    ),
                )
                apn_row.add_suffix(create_apn_btn)
            exp.add_row(apn_row)

            act_row = Adw.ActionRow(title="Manage Profile")
            act_box = Gtk.Box(spacing=8)
            act_box.set_valign(Gtk.Align.CENTER)

            ren_btn = Gtk.Button(label="Rename")
            ren_btn.connect("clicked", lambda _b, i=iccid, cur=nickname: self._prompt_rename(i, cur))
            act_box.append(ren_btn)

            del_btn = Gtk.Button(label="Delete")
            del_btn.add_css_class("destructive-action")
            if is_enabled:
                del_btn.set_sensitive(False)
                del_btn.set_tooltip_text("Disable this profile before deleting it")
            else:
                del_btn.connect("clicked", lambda _b, i=iccid, lbl=title: self._prompt_delete_profile(i, lbl))
            act_box.append(del_btn)
            act_row.add_suffix(act_box)
            exp.add_row(act_row)

            self.profiles_group.add(exp)
            self._profile_widgets.append(exp)

    def _on_toggle_profile(self, _btn: Gtk.Button, iccid: str, enable: bool, label: str) -> None:
        if self._busy:
            return
        verb = "Enable" if enable else "Disable"
        dlg = Adw.AlertDialog.new(
            f"{verb} '{label}'?",
            "Switching eSIM profiles triggers a SIM refresh on cellular modems, which briefly interrupts cellular connectivity (Wi-Fi stays connected).",
        )
        dlg.add_response("cancel", "Cancel")
        dlg.add_response("confirm", verb)
        dlg.set_response_appearance("confirm", Adw.ResponseAppearance.SUGGESTED)
        dlg.set_default_response("confirm")
        dlg.set_close_response("cancel")

        def on_resp(_d: Adw.AlertDialog, resp: str) -> None:
            if resp != "confirm":
                return
            self._run_profile_toggle(iccid, enable, label)

        dlg.connect("response", on_resp)
        dlg.present(self)

    def _run_profile_toggle(self, iccid: str, enable: bool, label: str) -> None:
        self._set_busy(True)
        action = "profile_enable" if enable else "profile_disable"
        verb = "Enabled" if enable else "Disabled"
        cfg = self.settings.to_dict()

        def worker() -> None:
            try:
                data = self.client.call(action, {"iccid": iccid, "auto_notify": True}, config=cfg)
                GLib.idle_add(self._on_profile_toggle_done, verb, label, data or {})
            except Exception as exc:
                GLib.idle_add(self._on_euicc_error, str(exc))

        threading.Thread(target=worker, daemon=True).start()

    def _on_profile_toggle_done(self, verb: str, label: str, data: dict[str, Any]) -> None:
        self._set_busy(False)
        expect_refresh = bool(data.get("sim_refresh_expected", True))
        msg = f"{verb} '{label}'." + (" Waiting for SIM refresh…" if expect_refresh else "")
        warnings = data.get("warnings") or []
        if warnings:
            msg += f" ({warnings[0]})"
        self.show_toast(msg, timeout=6)
        self.schedule_post_switch_refresh(expect_refresh)

    def _prompt_rename(self, iccid: str, current_nick: str) -> None:
        dlg = Adw.AlertDialog.new("Set Profile Nickname", f"Leave blank to clear the nickname for {iccid}.")
        entry = Gtk.Entry()
        entry.set_text(current_nick)
        entry.set_placeholder_text("e.g. Travel eSIM")
        dlg.set_extra_child(entry)
        dlg.add_response("cancel", "Cancel")
        dlg.add_response("save", "Save")
        dlg.set_response_appearance("save", Adw.ResponseAppearance.SUGGESTED)
        dlg.set_default_response("save")

        def on_resp(_d: Adw.AlertDialog, resp: str) -> None:
            if resp != "save":
                return
            new_nick = entry.get_text().strip()
            self._set_busy(True)
            cfg = self.settings.to_dict()

            def worker() -> None:
                try:
                    self.client.call("profile_nickname", {"iccid": iccid, "nickname": new_nick}, config=cfg)
                    GLib.idle_add(self._on_simple_euicc_done, "Updated profile nickname.")
                except Exception as exc:
                    GLib.idle_add(self._on_euicc_error, str(exc))

            threading.Thread(target=worker, daemon=True).start()

        dlg.connect("response", on_resp)
        dlg.present(self)

    def _prompt_delete_profile(self, iccid: str, label: str) -> None:
        dlg = Adw.AlertDialog.new(
            f"Delete '{label}' permanently?",
            f"ICCID: {iccid}\n\nDeleting an eSIM profile cannot be undone. Most carriers require a brand-new activation code to reinstall.",
        )
        notify_check = Gtk.CheckButton(label="Send GSMA delete notification to carrier (recommended)")
        notify_check.set_active(True)
        dlg.set_extra_child(notify_check)
        dlg.add_response("cancel", "Cancel")
        dlg.add_response("delete", "Delete Profile")
        dlg.set_response_appearance("delete", Adw.ResponseAppearance.DESTRUCTIVE)
        dlg.set_default_response("cancel")
        dlg.set_close_response("cancel")

        def on_resp(_d: Adw.AlertDialog, resp: str) -> None:
            if resp != "delete":
                return
            auto_notify = notify_check.get_active()
            self._set_busy(True)
            cfg = self.settings.to_dict()

            def worker() -> None:
                try:
                    data = self.client.call(
                        "profile_delete",
                        {"iccid": iccid, "auto_notify": auto_notify},
                        config=cfg,
                    )
                    msg = f"Deleted profile '{label}'."
                    warnings = (data or {}).get("warnings") or []
                    if warnings:
                        msg += f" Note: {warnings[0]}"
                    GLib.idle_add(self._on_simple_euicc_done, msg)
                except Exception as exc:
                    GLib.idle_add(self._on_euicc_error, str(exc))

            threading.Thread(target=worker, daemon=True).start()

        dlg.connect("response", on_resp)
        dlg.present(self)

    def _on_simple_euicc_done(self, toast_msg: str) -> None:
        self._set_busy(False)
        self.show_toast(toast_msg, timeout=5)
        self.load_euicc_snapshot()

    # ------------------------------------------------------------------
    # Rendering: Notifications Tab
    # ------------------------------------------------------------------

    def _render_notifications(self) -> None:
        clear_group_rows(self.notif_group, self._notif_widgets)
        count = len(self._notifications)
        self.notif_stack_page.set_badge_number(count)
        self.notif_stack_page.set_needs_attention(count > 0)
        self.process_all_btn.set_visible(self._euicc_loaded and count > 0)

        if not self._euicc_loaded:
            row = Adw.ActionRow(
                title="eUICC Locked",
                subtitle="Unlock the eUICC from the Profiles tab or menu to inspect notifications.",
            )
            self.notif_group.add(row)
            self._notif_widgets.append(row)
            return

        if not self._notifications:
            row = Adw.ActionRow(
                title="No Pending Notifications",
                subtitle="All GSMA install, switch, and delete notifications have been processed.",
            )
            self.notif_group.add(row)
            self._notif_widgets.append(row)
            return

        for item in self._notifications:
            seq = item.get("seqNumber")
            op = str(item.get("profileManagementOperation") or "unknown")
            iccid = str(item.get("iccid") or "—")
            addr = str(item.get("notificationAddress") or "—")

            row = Adw.ActionRow(
                title=esc(f"#{seq} · {op.capitalize()}"),
                subtitle=esc(f"ICCID: {iccid} · Server: {addr}"),
            )
            btn_box = Gtk.Box(spacing=6)
            btn_box.set_valign(Gtk.Align.CENTER)

            send_btn = Gtk.Button(label="Send & Clear")
            send_btn.add_css_class("suggested-action")
            send_btn.connect("clicked", lambda _b, s=seq: self._process_notifications([s]))
            btn_box.append(send_btn)

            rm_btn = Gtk.Button(label="Discard")
            rm_btn.connect("clicked", lambda _b, s=seq: self._remove_notification(s))
            btn_box.append(rm_btn)

            row.add_suffix(btn_box)
            self.notif_group.add(row)
            self._notif_widgets.append(row)

    def _on_process_all_notifications(self, _btn: Gtk.Button) -> None:
        self._process_notifications("all")

    def _process_notifications(self, seqs: Any) -> None:
        if self._busy:
            return
        self._set_busy(True)
        cfg = self.settings.to_dict()

        def worker() -> None:
            try:
                self.client.call("notification_process", {"seqs": seqs, "remove": True}, config=cfg)
                GLib.idle_add(self._on_simple_euicc_done, "Processed and cleared notification(s).")
            except Exception as exc:
                GLib.idle_add(self._on_euicc_error, str(exc))

        threading.Thread(target=worker, daemon=True).start()

    def _remove_notification(self, seq: int) -> None:
        if self._busy:
            return
        dlg = Adw.AlertDialog.new(
            f"Discard notification #{seq} without sending?",
            "Discarding a delete notification without sending it may prevent the carrier from releasing a reusable eSIM.",
        )
        dlg.add_response("cancel", "Cancel")
        dlg.add_response("discard", "Discard")
        dlg.set_response_appearance("discard", Adw.ResponseAppearance.DESTRUCTIVE)
        dlg.set_default_response("cancel")

        def on_resp(_d: Adw.AlertDialog, resp: str) -> None:
            if resp != "discard":
                return
            self._set_busy(True)
            cfg = self.settings.to_dict()

            def worker() -> None:
                try:
                    self.client.call("notification_remove", {"seqs": [seq]}, config=cfg)
                    GLib.idle_add(self._on_simple_euicc_done, f"Removed notification #{seq}.")
                except Exception as exc:
                    GLib.idle_add(self._on_euicc_error, str(exc))

            threading.Thread(target=worker, daemon=True).start()

        dlg.connect("response", on_resp)
        dlg.present(self)

    # ------------------------------------------------------------------
    # Rendering: Modem, Chip Info & APNs Tab
    # ------------------------------------------------------------------

    def _render_modem_details(self) -> None:
        st = self._modem_status
        has_t7xx = bool(st.get("has_t7xx"))
        self.recover_btn.set_visible(bool(st.get("has_fm350_recover")))

        hw_bits = []
        if st.get("modem_label"):
            hw_bits.append(st["modem_label"])
        if st.get("primary_port"):
            ptype = st.get("primary_port_type") or ""
            hw_bits.append(f"Port: /dev/{st['primary_port']}" + (f" ({ptype.upper()})" if ptype else ""))
        if has_t7xx:
            hw_bits.append(f"t7xx_mode: {st.get('t7xx_mode')}")
        if st.get("drivers"):
            hw_bits.append(f"Driver: {st['drivers']}")
        self.hw_state_row.set_subtitle(esc(" · ".join(hw_bits) if hw_bits else "No modem detected"))

        mode_label = dict(BACKEND_CHOICES).get(self.settings.backend, self.settings.backend)
        if self._resolved_backend_summary:
            backend_sub = f"{self._resolved_backend_summary} (setting: {mode_label})"
        else:
            dev_note = f" · Device: {self.settings.device}" if self.settings.device else ""
            backend_sub = f"Configured: {mode_label}{dev_note} (unlock to resolve)"
        self.backend_row.set_subtitle(esc(backend_sub))

        if st.get("mm_found"):
            op = st.get("operator_name") or "—"
            code = st.get("operator_code") or "—"
            reg = st.get("registration_state") or "—"
            pkt = st.get("packet_service_state") or "—"
            tech = st.get("access_tech") or "—"
            sig = st.get("signal_quality") or "—"
            self.reg_row.set_subtitle(
                esc(f"{op} ({code}) · {reg} · {tech} · Signal {sig}% · Packet: {pkt}")
            )
        else:
            self.reg_row.set_subtitle("No modem detected by ModemManager")

        sim_iccid = st.get("sim_iccid", "")
        if sim_iccid:
            sim_op = st.get("sim_operator_name") or "Unknown"
            sim_type = st.get("sim_type") or "sim"
            self.active_sim_row.set_subtitle(esc(f"{sim_op} · Type: {sim_type} · ICCID: {sim_iccid}"))
            self.copy_active_iccid_btn.set_visible(True)
        else:
            self.active_sim_row.set_subtitle("No active SIM reported")
            self.copy_active_iccid_btn.set_visible(False)

    def _on_copy_active_iccid(self, _btn: Gtk.Button) -> None:
        iccid = self._modem_status.get("sim_iccid", "")
        if iccid:
            self.copy_to_clipboard(iccid, "active ICCID")

    def _render_chip_info(self) -> None:
        clear_group_rows(self.chip_group, self._chip_widgets)
        if not self._euicc_loaded or not self._chip_info:
            row = Adw.ActionRow(
                title="Chip Info Unavailable",
                subtitle="Unlock the eUICC to read EID, free memory, and firmware details.",
            )
            self.chip_group.add(row)
            self._chip_widgets.append(row)
            return

        eid = str(self._chip_info.get("eidValue") or "—")
        info2 = self._chip_info.get("EUICCInfo2") or {}
        addrs = self._chip_info.get("EuiccConfiguredAddresses") or {}
        ext = info2.get("extCardResource") or {}

        eid_row = Adw.ActionRow(title="EID", subtitle=esc(eid))
        if eid != "—":
            cbtn = Gtk.Button(icon_name="edit-copy-symbolic", tooltip_text="Copy EID")
            cbtn.set_valign(Gtk.Align.CENTER)
            cbtn.add_css_class("flat")
            cbtn.connect("clicked", lambda _b, val=eid: self.copy_to_clipboard(val, "EID"))
            eid_row.add_suffix(cbtn)
        self.chip_group.add(eid_row)
        self._chip_widgets.append(eid_row)

        mem_row = Adw.ActionRow(
            title="Free eUICC Memory",
            subtitle=esc(
                f"Non-Volatile: {format_bytes(ext.get('freeNonVolatileMemory'))} · "
                f"Volatile: {format_bytes(ext.get('freeVolatileMemory'))}"
            ),
        )
        self.chip_group.add(mem_row)
        self._chip_widgets.append(mem_row)

        ver_row = Adw.ActionRow(
            title="Firmware &amp; Specification",
            subtitle=esc(
                f"Firmware: {info2.get('euiccFirmwareVer') or '—'} · "
                f"Profile Version: {info2.get('profileVersion') or '—'} · "
                f"SAS: {info2.get('sasAcreditationNumber') or '—'}"
            ),
        )
        self.chip_group.add(ver_row)
        self._chip_widgets.append(ver_row)

        addr_row = Adw.ActionRow(
            title="Configured Addresses",
            subtitle=esc(
                f"Default SM-DP+: {addrs.get('defaultDpAddress') or '—'} · "
                f"Root SM-DS: {addrs.get('rootDsAddress') or '—'}"
            ),
        )
        self.chip_group.add(addr_row)
        self._chip_widgets.append(addr_row)

    def _render_apn_connections(self, force: bool = False) -> None:
        key = tuple(
            (
                c["uuid"],
                c["name"],
                c["apn"],
                c["sim_id"],
                c["roaming"],
                c["autoconnect"],
                c["metered"],
                c["route_metric"],
                c["ipv6_method"],
                c["active"],
            )
            for c in self._gsm_conns
        )
        if not force and key == self._last_apns_key:
            return
        self._last_apns_key = key

        clear_group_rows(self.apn_group, self._apn_widgets)
        if not self._gsm_conns:
            row = Adw.ActionRow(title="No Saved Cellular APN Profiles", subtitle="Click New APN to create one.")
            self.apn_group.add(row)
            self._apn_widgets.append(row)
            return

        for conn in self._gsm_conns:
            sub_bits = [f"APN: {conn['apn'] or '—'}"]
            if conn["sim_id"]:
                sub_bits.append(f"SIM: {conn['sim_id']}")
            sub_bits.append(f"Roaming: {'On' if conn['roaming'] else 'Off'}")
            sub_bits.append(f"Auto: {'Yes' if conn['autoconnect'] else 'No'}")
            sub_bits.append(f"Metric: {conn['route_metric']}")

            row = Adw.ActionRow(title=esc(conn["name"]), subtitle=esc(" · ".join(sub_bits)))
            box = Gtk.Box(spacing=6)
            box.set_valign(Gtk.Align.CENTER)

            if conn["active"]:
                box.append(make_pill("Connected", "pill-enabled"))

            toggle_btn = Gtk.Button(label="Disconnect" if conn["active"] else "Connect")
            toggle_btn.connect(
                "clicked",
                lambda _b, u=conn["uuid"], up=not conn["active"], n=conn["name"]: self._toggle_gsm_conn(u, up, n),
            )
            box.append(toggle_btn)

            edit_btn = Gtk.Button(icon_name="document-edit-symbolic", tooltip_text="Edit APN profile")
            edit_btn.add_css_class("flat")
            edit_btn.connect("clicked", lambda _b, c=conn: self._open_apn_dialog(existing=c))
            box.append(edit_btn)

            del_btn = Gtk.Button(icon_name="user-trash-symbolic", tooltip_text="Delete APN profile")
            del_btn.add_css_class("flat")
            del_btn.connect("clicked", lambda _b, c=conn: self._prompt_delete_apn(c))
            box.append(del_btn)

            row.add_suffix(box)
            self.apn_group.add(row)
            self._apn_widgets.append(row)

    def _open_apn_dialog(
        self,
        existing: Optional[dict[str, Any]] = None,
        prefill_name: str = "",
        prefill_sim_id: str = "",
    ) -> None:
        if not existing and not prefill_sim_id:
            prefill_sim_id = self._modem_status.get("sim_iccid", "")
        dlg = ApnEditDialog(self, existing=existing, prefill_name=prefill_name, prefill_sim_id=prefill_sim_id)
        dlg.present(self)

    def _toggle_gsm_conn(self, uuid: str, up: bool, name: str) -> None:
        self._set_busy(True)

        def worker() -> None:
            try:
                system_api.set_gsm_connection_state(uuid, up)
                GLib.idle_add(self._on_gsm_toggle_done, f"{'Connected' if up else 'Disconnected'} '{name}'.")
            except Exception as exc:
                GLib.idle_add(self._on_euicc_error, str(exc))

        threading.Thread(target=worker, daemon=True).start()

    def _on_gsm_toggle_done(self, msg: str) -> None:
        self._set_busy(False)
        self.show_toast(msg)
        self.refresh_system_state()

    def _prompt_delete_apn(self, conn: dict[str, Any]) -> None:
        dlg = Adw.AlertDialog.new(
            f"Delete NetworkManager profile '{conn['name']}'?",
            "This only removes the saved APN configuration from NetworkManager; it does not touch the eSIM profile on your eUICC.",
        )
        dlg.add_response("cancel", "Cancel")
        dlg.add_response("delete", "Delete")
        dlg.set_response_appearance("delete", Adw.ResponseAppearance.DESTRUCTIVE)
        dlg.set_default_response("cancel")

        def on_resp(_d: Adw.AlertDialog, resp: str) -> None:
            if resp != "delete":
                return

            def worker() -> None:
                try:
                    system_api.delete_gsm_connection(conn["uuid"])
                    GLib.idle_add(self._on_gsm_toggle_done, f"Deleted APN profile '{conn['name']}'.")
                except Exception as exc:
                    GLib.idle_add(self._on_euicc_error, str(exc))

            threading.Thread(target=worker, daemon=True).start()

        dlg.connect("response", on_resp)
        dlg.present(self)

    # ------------------------------------------------------------------
    # Optional FM350 Recovery
    # ------------------------------------------------------------------

    def run_fm350_recover(self) -> None:
        if self._busy:
            return
        dlg = RecoverDialog(self)
        dlg.present(self)
        self._set_busy(True)

        def on_log(line: str) -> None:
            GLib.idle_add(dlg.append_line, line)

        def worker() -> None:
            try:
                self.client.call("fm350_recover", {}, config=self.settings.to_dict(), on_log=on_log)
                GLib.idle_add(self._on_recover_done, dlg, True, "FM350 recovery succeeded.")
            except Exception as exc:
                GLib.idle_add(self._on_recover_done, dlg, False, f"Recovery failed: {exc}")

        threading.Thread(target=worker, daemon=True).start()

    def _on_recover_done(self, dlg: RecoverDialog, ok: bool, summary: str) -> None:
        self._set_busy(False)
        dlg.finish(ok, summary)
        self.show_toast(summary, timeout=6)
        self.refresh_system_state()


class EsimManagerApp(Adw.Application):
    def __init__(self) -> None:
        super().__init__(application_id=APP_ID)
        self.connect("activate", self._on_activate)

    def _on_activate(self, _app: Adw.Application) -> None:
        win = self.props.active_window
        if not win:
            provider = Gtk.CssProvider()
            provider.load_from_string(CSS)
            display = Gdk.Display.get_default()
            if display:
                Gtk.StyleContext.add_provider_for_display(
                    display, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
                )
            win = MainWindow(self)
        win.present()


def main() -> int:
    app = EsimManagerApp()
    return app.run(None)
