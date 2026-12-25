"""Thread-safe client for the persistent pkexec eUICC helper subprocess."""

from __future__ import annotations

import json
import os
import subprocess
import threading
from pathlib import Path
from typing import Any, Callable, Optional

from . import SYSTEM_HELPER_PATH


class HelperError(RuntimeError):
    """Raised when the privileged eUICC helper fails or authentication is cancelled."""


class HelperClient:
    """Manages a single helper process so Polkit only prompts once per session."""

    def __init__(self, helper_path: Optional[Path] = None) -> None:
        if helper_path is not None:
            self._helper_path = helper_path
            self._is_system_helper = False
        elif SYSTEM_HELPER_PATH.is_file() and os.access(SYSTEM_HELPER_PATH, os.X_OK):
            self._helper_path = SYSTEM_HELPER_PATH
            self._is_system_helper = True
        else:
            self._helper_path = Path(__file__).resolve().parent / "helper.py"
            self._is_system_helper = False

        self._proc: Optional[subprocess.Popen[str]] = None
        self._lock = threading.Lock()
        self._req_counter = 0
        self._running_privileged = False

    @property
    def is_connected(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def ensure_started(self, needs_root: bool = True) -> None:
        if self.is_connected:
            if needs_root and not self._running_privileged and os.geteuid() != 0:
                self._terminate_locked()
            else:
                return

        if os.geteuid() == 0 or not needs_root:
            cmd = (
                [str(self._helper_path)]
                if self._is_system_helper
                else ["/usr/bin/python3", "-u", str(self._helper_path)]
            )
            self._running_privileged = os.geteuid() == 0
        else:
            if self._is_system_helper:
                cmd = ["pkexec", str(self._helper_path)]
            else:
                cmd = ["pkexec", "/usr/bin/python3", "-u", str(self._helper_path)]
            self._running_privileged = True

        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        self._proc = proc

        try:
            self._call_locked("ping", {}, {})
        except Exception:
            self._terminate_locked()
            raise

    def close(self) -> None:
        with self._lock:
            self._terminate_locked()

    def _terminate_locked(self) -> None:
        proc = self._proc
        self._proc = None
        self._running_privileged = False
        if proc is None:
            return
        try:
            if proc.stdin:
                proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()

    def call(
        self,
        action: str,
        params: Optional[dict[str, Any]] = None,
        config: Optional[dict[str, Any]] = None,
        on_progress: Optional[Callable[[str], None]] = None,
        on_log: Optional[Callable[[str], None]] = None,
    ) -> Any:
        cfg = config or {}
        needs_root = cfg.get("backend") != "pcsc" or action == "fm350_recover"
        with self._lock:
            self.ensure_started(needs_root=needs_root)
            return self._call_locked(
                action,
                params or {},
                cfg,
                on_progress=on_progress,
                on_log=on_log,
            )

    def _call_locked(
        self,
        action: str,
        params: dict[str, Any],
        config: dict[str, Any],
        on_progress: Optional[Callable[[str], None]] = None,
        on_log: Optional[Callable[[str], None]] = None,
    ) -> Any:
        proc = self._proc
        if proc is None or proc.stdin is None or proc.stdout is None:
            raise HelperError("Privileged helper is not running")

        self._req_counter += 1
        req_id = self._req_counter
        payload = json.dumps(
            {"id": req_id, "action": action, "params": params, "config": config},
            separators=(",", ":"),
        )

        try:
            proc.stdin.write(payload + "\n")
            proc.stdin.flush()
        except OSError as exc:
            stderr_msg = self._read_stderr_locked(proc)
            self._terminate_locked()
            raise HelperError(stderr_msg or f"Helper connection closed: {exc}") from exc

        while True:
            line = proc.stdout.readline()
            if not line:
                stderr_msg = self._read_stderr_locked(proc)
                rc = proc.poll()
                self._terminate_locked()
                if rc in (126, 127):
                    raise HelperError("Authentication was cancelled or denied.")
                raise HelperError(
                    stderr_msg or f"Privileged helper exited unexpectedly (code {rc})."
                )
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue

            if msg.get("event") == "progress" and msg.get("id") == req_id:
                if on_progress:
                    on_progress(str(msg.get("step", "")))
                continue
            if msg.get("event") == "log" and msg.get("id") == req_id:
                if on_log:
                    on_log(str(msg.get("line", "")))
                continue
            if msg.get("id") == req_id:
                if msg.get("ok"):
                    return msg.get("data")
                raise HelperError(str(msg.get("error") or "Operation failed"))

    @staticmethod
    def _read_stderr_locked(proc: subprocess.Popen[str]) -> str:
        if proc.stderr is None:
            return ""
        try:
            proc.wait(timeout=1)
        except subprocess.TimeoutExpired:
            return ""
        try:
            return proc.stderr.read().strip()
        except OSError:
            return ""
