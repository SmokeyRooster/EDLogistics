"""Online heartbeat for Ananke / Atlas (schema ``ananke-heartbeat/v1``).

Sends a small status beat every ~30 s while the app runs, plus one
``{"status": "shutdown"}`` beat on a clean exit so Ananke can tell a normal
exit from a power loss / connection problem ("lost" after ~95 s of silence).

Privacy: no commander name, Discord name, carrier data, Group Op code or API
key is ever included. Group Op is reported only by its anonymous ``op_id``.
Nothing is sent without an Atlas API key (X-Api-Key header only).
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes
import http.client
import json
import logging
import math
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Callable, Dict, Optional

logger = logging.getLogger("EDLogisticsWebView2.Heartbeat")

HEARTBEAT_URL = "https://gdr.projectgaltea.org/api/v2/heartbeat"
SCHEMA = "ananke-heartbeat/v1"
DEFAULT_INTERVAL_S = 30.0
INITIAL_DELAY_S = 21.0
MIN_INTERVAL_S = 20.0  # server budget: at most 1 per 20 s per key
MAX_BACKOFF_S = 300.0
MAX_BODY_BYTES = 4096
_ED_PROCESS = "EliteDangerous64.exe"


def _utc_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _game_process_running() -> bool:
    """True if the Elite Dangerous process is running (Win32 Toolhelp32 snapshot; False elsewhere)."""
    if sys.platform != "win32":
        return False
    try:
        TH32CS_SNAPPROCESS = 0x00000002
        INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

        class PROCESSENTRY32W(ctypes.Structure):
            _fields_ = [
                ("dwSize", ctypes.wintypes.DWORD),
                ("cntUsage", ctypes.wintypes.DWORD),
                ("th32ProcessID", ctypes.wintypes.DWORD),
                ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
                ("th32ModuleID", ctypes.wintypes.DWORD),
                ("cntThreads", ctypes.wintypes.DWORD),
                ("th32ParentProcessID", ctypes.wintypes.DWORD),
                ("pcPriClassBase", ctypes.c_long),
                ("dwFlags", ctypes.wintypes.DWORD),
                ("szExeFile", ctypes.c_wchar * 260),
            ]

        kernel32 = ctypes.windll.kernel32
        snap = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
        if snap == INVALID_HANDLE_VALUE or not snap:
            return False
        try:
            entry = PROCESSENTRY32W()
            entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
            target = _ED_PROCESS.lower()
            if kernel32.Process32FirstW(snap, ctypes.byref(entry)):
                while True:
                    if str(entry.szExeFile or "").lower() == target:
                        return True
                    if not kernel32.Process32NextW(snap, ctypes.byref(entry)):
                        break
            return False
        finally:
            kernel32.CloseHandle(snap)
    except Exception as exc:
        logger.debug("Heartbeat game-process check failed: %s", exc)
        return False


class HeartbeatEngine:
    def __init__(
        self,
        app_version: str,
        get_api_key: Callable[[], str],
        is_enabled: Callable[[], bool],
        get_group_op: Optional[Callable[[], Dict[str, Any]]] = None,
        url: str = HEARTBEAT_URL,
        interval_s: float = DEFAULT_INTERVAL_S,
    ) -> None:
        self._version = str(app_version or "0")
        self._get_api_key = get_api_key
        self._is_enabled = is_enabled
        self._get_group_op = get_group_op
        self._url = url
        self._interval = max(MIN_INTERVAL_S, float(interval_s))
        self._started = time.time()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        self._post_lock = threading.Lock()
        self._system: Optional[str] = None
        self._system_id64: Optional[int] = None
        self._cmdr_logged_in = False
        self._backoff = 0.0
        self._sent_any = False
        self._auth_failed = False
        self._last_key = ""
        self.last_result: str = "not started"

    # -- state fed from the journal ----------------------------------------
    def forget(self) -> None:
        """The commander playing is ignored: report nothing about them."""
        with self._lock:
            self._cmdr_logged_in = False
            self._system = None
            self._system_id64 = None

    def on_journal_event(self, ev: Dict[str, Any]) -> None:
        name = ev.get("event")
        with self._lock:
            if name == "LoadGame":
                self._cmdr_logged_in = True
            elif name in ("Shutdown", "ShutDown"):
                self._cmdr_logged_in = False
            elif name == "Music" and str(ev.get("MusicTrack") or "") == "MainMenu":
                self._cmdr_logged_in = False
            if name in ("FSDJump", "CarrierJump", "Location") and ev.get("StarSystem"):
                self._system = str(ev.get("StarSystem") or "").strip() or None
                try:
                    self._system_id64 = int(ev.get("SystemAddress")) if ev.get("SystemAddress") else None
                except (TypeError, ValueError):
                    self._system_id64 = None

    # -- payload -----------------------------------------------------------
    def build_payload(self, status: str = "running") -> Dict[str, Any]:
        with self._lock:
            system, id64, logged_in = self._system, self._system_id64, self._cmdr_logged_in
        game = _game_process_running() if status == "running" else False
        if not game:
            logged_in = False
        gop: Optional[Dict[str, Any]] = None
        if self._get_group_op is not None:
            try:
                g = self._get_group_op() or {}
                op_id = g.get("op_id")
                state = g.get("state") or "none"
                if op_id or state != "none":
                    gop = {"op_id": op_id, "state": state}
            except Exception as exc:
                logger.debug("Heartbeat group-op state failed: %s", exc)
        return {
            "schema": SCHEMA,
            "client": f"EDLogistics/{self._version}",
            "status": status,
            "uptime_s": int(time.time() - self._started),
            "game_running": bool(game),
            "cmdr_logged_in": bool(logged_in),
            "system": system if game else None,
            "system_id64": id64 if game else None,
            "group_op": gop,
            "sent_at_utc": _utc_iso(),
        }

    # -- transport ---------------------------------------------------------
    def _post(self, payload: Dict[str, Any], key: str) -> float:
        """POST one beat. Returns seconds to wait before the next (0 = normal)."""
        body = json.dumps(payload).encode("utf-8")
        if len(body) > MAX_BODY_BYTES:
            logger.warning("Heartbeat body too large (%d bytes); not sent", len(body))
            return 0.0
        req = urllib.request.Request(
            self._url, data=body, method="POST",
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                "User-Agent": f"EDLogistics/{self._version}",
                "X-Api-Key": key,
            },
        )
        with self._post_lock:
            try:
                with urllib.request.urlopen(req, timeout=15) as resp:
                    resp_hdrs = getattr(resp, "headers", None)
                    req_id = (resp_hdrs.get("X-Request-Id") if resp_hdrs else None) or "-"
                    raw = resp.read().decode("utf-8", errors="replace")
                try:
                    data = json.loads(raw) if raw.strip() else {}
                except ValueError:
                    data = {}
                nxt = data.get("next_in_s")
                with self._lock:
                    if isinstance(nxt, (int, float)) and math.isfinite(nxt) and nxt >= MIN_INTERVAL_S:
                        self._interval = float(nxt)
                    self._backoff = 0.0
                    self._auth_failed = False
                    self.last_result = f"ok {payload['status']} {_utc_iso()}"
                    first_or_non_run = (not self._sent_any) or (payload["status"] != "running")
                    self._sent_any = True
                log = logger.info if first_or_non_run else logger.debug
                log("Heartbeat %s -> HTTP 200 X-Request-Id=%s next_in_s=%s", payload["status"], req_id, data.get("next_in_s"))
                return 0.0
            except urllib.error.HTTPError as exc:
                req_id = (exc.headers.get("X-Request-Id") if exc.headers else None) or "-"
                retry_after = (exc.headers.get("Retry-After") if exc.headers else None) or ""
                err_body = ""
                try:
                    err_body = exc.read().decode("utf-8", errors="replace").strip()[:200]
                except Exception:
                    err_body = ""
                try:
                    exc.close()
                except Exception:
                    pass
                if exc.code in (401, 403):
                    with self._lock:
                        self._auth_failed = True
                        self.last_result = f"HTTP {exc.code} (check API key)"
                    logger.warning("Heartbeat HTTP %d X-Request-Id=%s: stopping until the API key changes", exc.code, req_id)
                    return 0.0
                if exc.code == 429:
                    wait = 60.0
                    ra_s = str(retry_after or "").strip()
                    if ra_s:
                        try:
                            parsed_ra = float(ra_s)
                            if math.isfinite(parsed_ra):
                                wait = parsed_ra
                        except ValueError:
                            try:
                                dt = parsedate_to_datetime(ra_s)
                                now = datetime.now(dt.tzinfo) if dt.tzinfo else datetime.utcnow()
                                wait = (dt - now).total_seconds()
                            except Exception:
                                wait = 60.0
                    wait = min(MAX_BACKOFF_S, max(MIN_INTERVAL_S, wait))
                    with self._lock:
                        self.last_result = f"HTTP 429, waiting {int(wait)}s"
                    logger.warning("Heartbeat HTTP 429 X-Request-Id=%s Retry-After=%s", req_id, retry_after or "-")
                    return wait
                if 400 <= exc.code < 500:
                    with self._lock:
                        self._backoff = min(MAX_BACKOFF_S, max(30.0, self._backoff * 2 or 30.0))
                        backoff = self._backoff
                        self.last_result = f"HTTP {exc.code} (client error)"
                    logger.warning("Heartbeat HTTP %d X-Request-Id=%s (%s); backing off %.0fs", exc.code, req_id, err_body or "-", backoff)
                    return backoff
                with self._lock:
                    self._backoff = min(MAX_BACKOFF_S, max(30.0, self._backoff * 2 or 30.0))
                    backoff = self._backoff
                    self.last_result = f"HTTP {exc.code}, retry in {int(backoff)}s"
                logger.warning("Heartbeat HTTP %d X-Request-Id=%s; backing off %.0fs", exc.code, req_id, backoff)
                return backoff
            except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError) as exc:
                with self._lock:
                    self._backoff = min(MAX_BACKOFF_S, max(30.0, self._backoff * 2 or 30.0))
                    backoff = self._backoff
                    self.last_result = f"offline, retry in {int(backoff)}s"
                logger.warning("Heartbeat network error (%s); backing off %.0fs", type(exc).__name__, backoff)
                return backoff

    def _active_key(self) -> str:
        try:
            if not self._is_enabled():
                return ""
            return str(self._get_api_key() or "").strip()
        except Exception:
            return ""

    def _loop(self) -> None:
        logger.info("Heartbeat started (interval %.0fs)", self._interval)
        # Short grace period so a quick relaunch doesn't collide with the previous
        # run's shutdown beat (server budget: one beat per 20 s per key).
        if self._stop.wait(INITIAL_DELAY_S):
            return
        while not self._stop.is_set():
            key = self._active_key()
            with self._lock:
                wait = self._interval
                if key and key != self._last_key:
                    self._last_key = key
                    self._auth_failed = False
                auth_failed = self._auth_failed
            if key and not auth_failed:
                wait = self._post(self.build_payload("running"), key) or wait
            elif not key:
                with self._lock:
                    self.last_result = "disabled or no API key"
            if self._stop.wait(wait):
                break
        logger.debug("Heartbeat loop ended")

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="HeartbeatThread", daemon=True)
        self._thread.start()

    def stop(self, send_shutdown: bool = True) -> None:
        """Stop the loop; on a clean exit send one shutdown beat so we are marked offline, not 'lost'."""
        self._stop.set()
        t = self._thread
        if t and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=2.0)
        key = self._active_key()
        with self._lock:
            can_send = bool(send_shutdown and key and self._sent_any and not self._auth_failed)
        if can_send:
            try:
                self._post(self.build_payload("shutdown"), key)
            except Exception as exc:
                logger.debug("Heartbeat shutdown beat failed: %s", exc)
