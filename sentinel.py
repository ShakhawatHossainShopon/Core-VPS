"""
Universal Personal VPS Core (Core-VPS) — Autonomous Sentinel Supervisor
----------------------------------------------------------------------
Preserves 100% of the proven Personal VPS hardware & power nature while
delegating all agent/service lifecycles to `ServiceSupervisor`:
  1. Lenovo Battery Conservation Mode (\\\\.\\EnergyDrv) & AC/DC Windows power locks
     (LIDACTION=0 AC/DC, UNATTENDSLEEP=0 AC/DC, standby=0 AC/DC, RTCWAKE=1 AC/DC).
  2. Win32 RegisterPowerSettingNotification listener for GUID_LIDSWITCH_STATE_CHANGE
     with live `lid_state` persistence in `core_vps.db`.
  3. ES_CONTINUOUS | ES_SYSTEM_REQUIRED wake lock (defeats Unattended Sleep with Lid CLOSED).
  4. Honors SCHEDULED_10_22 (10:00 AM - 10:00 PM BDT) vs FULL_24_7 sleep/wake schedule.
  5. Power-Outage loop: 5s debounce -> graceful reverse-priority stop of all services ->
     S3 Deep Sleep with 5-min hardware RTC Wake Timer -> 30s anti-flash cooldown ->
     on AC return: lock awake, netsh wlan connect Wi-Fi heal, TCP check, ordered priority start!
"""

import ctypes
from ctypes import wintypes
import os
import re
import socket
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional, Tuple

import psutil
import requests

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from core.config import settings
from core.database import init_db
from core.logger import get_logger
from models import core_model
from services.power_service import power_service
from services.supervisor_service import supervisor_service

logger = get_logger("sentinel")

BDT = timezone(timedelta(hours=6))
CREATE_NO_WINDOW = 0x08000000
ERROR_ALREADY_EXISTS = 183
ERROR_NOT_SUPPORTED = 50
POWER_OUTAGE_WAKE_SECONDS = 300  # 5 minutes
CRITICAL_BATTERY_PERCENT = 15
SPURIOUS_WAKE_THRESHOLD_SEC = 15
ANTI_FLASH_COOLDOWN_SEC = 30
CORE_HEALTH_URL = f"http://{settings.HOST}:{settings.PORT}/api/core/health"

WM_POWERBROADCAST = 0x0218
PBT_POWERSETTINGCHANGE = 0x8013
DEVICE_NOTIFY_WINDOW_HANDLE = 0

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001


# ---------- Win32 Structs & Helpers ----------
class SYSTEM_POWER_STATUS(ctypes.Structure):
    _fields_ = [
        ("ACLineStatus", ctypes.c_byte),
        ("BatteryFlag", ctypes.c_byte),
        ("BatteryLifePercent", ctypes.c_byte),
        ("SystemStatusFlag", ctypes.c_byte),
        ("BatteryLifeTime", ctypes.c_ulong),
        ("BatteryFullLifeTime", ctypes.c_ulong),
    ]


class LUID(ctypes.Structure):
    _fields_ = [("LowPart", ctypes.c_uint32), ("HighPart", ctypes.c_int32)]


class TOKEN_PRIVILEGES(ctypes.Structure):
    _fields_ = [
        ("PrivilegeCount", ctypes.c_uint32),
        ("Luid", LUID),
        ("Attributes", ctypes.c_uint32),
    ]


class GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]


# {BA3E0F4D-B817-4094-A2D1-D56379E6A0F3}
GUID_LIDSWITCH_STATE_CHANGE = GUID(
    0xBA3E0F4D, 0xB817, 0x4094, (ctypes.c_ubyte * 8)(0xA2, 0xD1, 0xD5, 0x63, 0x79, 0xE6, 0xA0, 0xF3)
)


class POWERBROADCAST_SETTING(ctypes.Structure):
    _fields_ = [
        ("PowerSetting", GUID),
        ("DataLength", wintypes.DWORD),
        ("Data", ctypes.c_ubyte * 4),
    ]


LRESULT = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)


class WNDCLASSW(ctypes.Structure):
    _fields_ = [
        ("style", wintypes.UINT),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HANDLE),
        ("hIcon", wintypes.HANDLE),
        ("hCursor", wintypes.HANDLE),
        ("hbrBackground", wintypes.HANDLE),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
    ]


def set_awake_execution_state(keep_awake: bool) -> None:
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        flags = (ES_CONTINUOUS | ES_SYSTEM_REQUIRED) if keep_awake else ES_CONTINUOUS
        kernel32.SetThreadExecutionState.argtypes = [wintypes.DWORD]
        kernel32.SetThreadExecutionState.restype = wintypes.DWORD
        kernel32.SetThreadExecutionState(flags)
    except Exception as exc:
        logger.warning("SetThreadExecutionState(keep_awake=%s) error: %s", keep_awake, exc)


def start_lid_switch_listener() -> threading.Thread:
    def _listener_loop() -> None:
        try:
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

            user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
            user32.DefWindowProcW.restype = LRESULT
            user32.CreateWindowExW.argtypes = [
                wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
                ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                wintypes.HWND, wintypes.HANDLE, wintypes.HANDLE, wintypes.LPVOID,
            ]
            user32.CreateWindowExW.restype = wintypes.HWND
            user32.RegisterPowerSettingNotification.argtypes = [wintypes.HANDLE, ctypes.POINTER(GUID), wintypes.DWORD]
            user32.RegisterPowerSettingNotification.restype = wintypes.HANDLE
            user32.UnregisterPowerSettingNotification.argtypes = [wintypes.HANDLE]
            user32.DestroyWindow.argtypes = [wintypes.HWND]
            user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
            user32.GetMessageW.restype = wintypes.BOOL
            kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
            kernel32.GetModuleHandleW.restype = wintypes.HANDLE

            def _wnd_proc(hwnd, msg, wparam, lparam):
                if msg == WM_POWERBROADCAST and wparam == PBT_POWERSETTINGCHANGE and lparam:
                    try:
                        pbs = ctypes.cast(lparam, ctypes.POINTER(POWERBROADCAST_SETTING)).contents
                        val = int(pbs.Data[0])
                        lid_str = "OPEN" if val == 1 else "CLOSED"
                        core_model.update_sentinel_meta(lid_state=lid_str)
                        logger.info("Win32 Lid Switch event received -> lid_state=%s", lid_str)
                    except Exception as exc:
                        logger.warning("Lid switch callback error: %s", exc)
                return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

            proc_ref = WNDPROC(_wnd_proc)
            hinst = kernel32.GetModuleHandleW(None)
            cls_name = f"CoreVpsLidListener_{os.getpid()}"
            wc = WNDCLASSW()
            wc.lpfnWndProc = proc_ref
            wc.hInstance = hinst
            wc.lpszClassName = cls_name
            user32.RegisterClassW(ctypes.byref(wc))

            hwnd = user32.CreateWindowExW(0, cls_name, "CoreVpsLidListener", 0, 0, 0, 0, 0, None, None, hinst, None)
            if not hwnd:
                logger.warning("Lid listener CreateWindowExW failed: err=%s", ctypes.get_last_error())
                return

            hnotify = user32.RegisterPowerSettingNotification(
                hwnd, ctypes.byref(GUID_LIDSWITCH_STATE_CHANGE), DEVICE_NOTIFY_WINDOW_HANDLE
            )
            if not hnotify:
                logger.warning("RegisterPowerSettingNotification failed: err=%s", ctypes.get_last_error())
                user32.DestroyWindow(hwnd)
                return

            logger.info("Win32 GUID_LIDSWITCH_STATE_CHANGE listener registered cleanly")
            msg = wintypes.MSG()
            while user32.GetMessageW(ctypes.byref(msg), hwnd, 0, 0) > 0:
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))

            user32.UnregisterPowerSettingNotification(hnotify)
            user32.DestroyWindow(hwnd)
        except Exception as exc:
            logger.warning("Lid switch listener thread error: %s", exc)

    t = threading.Thread(target=_listener_loop, name="win32-lid-listener", daemon=True)
    t.start()
    return t


def get_win32_power_status() -> Tuple[int, int]:
    status = SYSTEM_POWER_STATUS()
    ok = ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(status))
    if not ok:
        bat = psutil.sensors_battery()
        if bat is None:
            return 1, 100
        return (1 if bat.power_plugged else 0), int(round(bat.percent))
    ac = status.ACLineStatus & 0xFF
    pct = status.BatteryLifePercent & 0xFF
    return ac, pct


def enable_shutdown_privilege() -> bool:
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
        h_token = ctypes.c_void_p()
        if not advapi32.OpenProcessToken(kernel32.GetCurrentProcess(), 0x0020 | 0x0008, ctypes.byref(h_token)):
            return False
        try:
            luid = LUID()
            if not advapi32.LookupPrivilegeValueW(None, "SeShutdownPrivilege", ctypes.byref(luid)):
                return False
            tp = TOKEN_PRIVILEGES(PrivilegeCount=1, Luid=luid, Attributes=2)
            return bool(advapi32.AdjustTokenPrivileges(h_token, False, ctypes.byref(tp), 0, None, None))
        finally:
            kernel32.CloseHandle(h_token)
    except Exception as exc:
        logger.warning("Failed enabling SeShutdownPrivilege: %s", exc)
        return False


def enter_s3_with_rtc_wake(seconds: int, reason: str) -> Tuple[bool, float]:
    seconds = max(30, int(seconds))
    enable_shutdown_privilege()
    set_awake_execution_state(False)

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    powrprof = ctypes.WinDLL("powrprof", use_last_error=True)

    kernel32.CreateWaitableTimerW.restype = ctypes.c_void_p
    h_timer = kernel32.CreateWaitableTimerW(None, True, "CORE_VPS_SENTINEL_RTC_WAKE")
    if not h_timer:
        logger.error("CreateWaitableTimerW failed: err=%s", ctypes.get_last_error())
        return False, 0.0

    try:
        due_time = ctypes.c_int64(-1 * seconds * 10_000_000)
        ctypes.set_last_error(0)
        armed = kernel32.SetWaitableTimer(h_timer, ctypes.byref(due_time), 0, None, None, True)
        err = ctypes.get_last_error()
        if not armed or err == ERROR_NOT_SUPPORTED:
            logger.error("SetWaitableTimer(fResume=True) failed: armed=%s err=%s; aborting sleep", armed, err)
            return False, 0.0

        ac_now, pct_now = get_win32_power_status()
        lid_now = core_model.get_sentinel_meta().get("lid_state", "UNKNOWN")
        sleep_start = time.time()
        logger.info(
            "Entering S3 Deep Sleep (%s) | AC=%s Bat=%s%% Lid=%s | RTC wake in %ss",
            reason, ac_now, pct_now, lid_now, seconds,
        )
        ok = bool(powrprof.SetSuspendState(False, False, False))
        slept_sec = max(0.0, time.time() - sleep_start)
        logger.info("Resumed from S3 Deep Sleep (%s): SetSuspendState=%s, slept=%.1fs", reason, ok, slept_sec)
        return ok, slept_sec
    finally:
        kernel32.CloseHandle(h_timer)


def acquire_single_instance_mutex() -> Optional[int]:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.restype = ctypes.c_void_p
    handle = kernel32.CreateMutexW(None, False, "Local\\Core_VPS_Sentinel_Mutex")
    if not handle:
        return None
    if ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
        kernel32.CloseHandle(handle)
        return None
    return handle


def run_hidden(cmd: list) -> str:
    try:
        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            creationflags=CREATE_NO_WINDOW,
            timeout=15,
            check=False,
        )
        return (res.stdout or "").strip()
    except Exception as exc:
        logger.warning("Command failed (%s): %s", cmd, exc)
        return ""


def apply_power_locks() -> None:
    ok, msg = power_service.enable_conservation_mode()
    logger.info("Conservation Mode enforced: %s (%s)", ok, msg)
    run_hidden(["powercfg", "/setacvalueindex", "SCHEME_CURRENT", "SUB_BUTTONS", "LIDACTION", "0"])
    run_hidden(["powercfg", "/setdcvalueindex", "SCHEME_CURRENT", "SUB_BUTTONS", "LIDACTION", "0"])
    run_hidden(["powercfg", "/setacvalueindex", "SCHEME_CURRENT", "SUB_SLEEP", "UNATTENDSLEEP", "0"])
    run_hidden(["powercfg", "/setdcvalueindex", "SCHEME_CURRENT", "SUB_SLEEP", "UNATTENDSLEEP", "0"])
    run_hidden(["powercfg", "/change", "standby-timeout-ac", "0"])
    run_hidden(["powercfg", "/change", "standby-timeout-dc", "0"])
    run_hidden(["powercfg", "/setacvalueindex", "SCHEME_CURRENT", "SUB_SLEEP", "RTCWAKE", "1"])
    run_hidden(["powercfg", "/setdcvalueindex", "SCHEME_CURRENT", "SUB_SLEEP", "RTCWAKE", "1"])
    run_hidden(["powercfg", "/setactive", "SCHEME_CURRENT"])


class CoreVpsSentinel:
    def __init__(self) -> None:
        self._core_api_proc: Optional[subprocess.Popen] = None
        self._last_active_write = 0.0
        self._last_telemetry_write = 0.0
        self._last_good_ssid: Optional[str] = settings.WIFI_SSID or None
        self._session = requests.Session()

    # --- Wi-Fi Detection & Forced Reconnect ---
    def capture_current_ssid(self) -> Optional[str]:
        out = run_hidden(["netsh", "wlan", "show", "interfaces"])
        for line in out.splitlines():
            m = re.match(r"^\s*SSID\s*:\s*(.+)$", line)
            if m and m.group(1).strip():
                self._last_good_ssid = m.group(1).strip()
                return self._last_good_ssid
        if not self._last_good_ssid:
            prof = run_hidden(["netsh", "wlan", "show", "profiles"])
            for line in prof.splitlines():
                m = re.match(r"^\s*All User Profile\s*:\s*(.+)$", line)
                if m and m.group(1).strip():
                    self._last_good_ssid = m.group(1).strip()
                    break
        return self._last_good_ssid

    def force_wifi_reconnect(self) -> None:
        ssid = self._last_good_ssid or self.capture_current_ssid()
        if ssid:
            out = run_hidden(["netsh", "wlan", "connect", f"name={ssid}"])
            logger.info("Forced Wi-Fi reconnect (SSID=%s): %s", ssid, out or "sent")
        else:
            logger.warning("No saved Wi-Fi SSID found for forced reconnect")

    def is_tcp_online(self) -> bool:
        for host, port in (("1.1.1.1", 443), ("trade.ponnostack.shop", 443)):
            try:
                with socket.create_connection((host, port), timeout=3):
                    return True
            except Exception:
                continue
        return False

    def wait_for_internet(self, max_seconds: int = 60, force_reconnect: bool = False) -> bool:
        start = time.time()
        if force_reconnect and not self.is_tcp_online():
            self.force_wifi_reconnect()
        last_reconnect_try = start
        while (time.time() - start) < max_seconds:
            if self.is_tcp_online():
                self.capture_current_ssid()
                return True
            if force_reconnect and (time.time() - last_reconnect_try) >= 15:
                self.force_wifi_reconnect()
                last_reconnect_try = time.time()
            time.sleep(3)
        return False

    # --- Core API / Dashboard Process Management (127.0.0.1:5050) ---
    def is_core_api_healthy(self) -> bool:
        try:
            r = self._session.get(CORE_HEALTH_URL, timeout=2)
            return r.status_code == 200
        except Exception:
            return False

    def ensure_core_api(self) -> None:
        if self.is_core_api_healthy():
            return
        for p in psutil.process_iter(["name", "cmdline"]):
            try:
                name = (p.info.get("name") or "").lower()
                if name in ("python.exe", "pythonw.exe"):
                    cmd = " ".join(p.info.get("cmdline") or []).lower()
                    if "main.py" in cmd and "core-vps" in cmd:
                        return
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue

        venv_pythonw = BASE_DIR / "venv" / "Scripts" / "pythonw.exe"
        py_exec = str(venv_pythonw if venv_pythonw.exists() else (BASE_DIR / "venv" / "Scripts" / "python.exe"))
        main_py = str(BASE_DIR / "main.py")
        logger.info("Launching Core-VPS FastAPI & Dashboard on %s:%s", settings.HOST, settings.PORT)
        try:
            self._core_api_proc = subprocess.Popen(
                [py_exec, main_py],
                cwd=str(BASE_DIR),
                creationflags=CREATE_NO_WINDOW,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            for _ in range(10):
                if self.is_core_api_healthy():
                    logger.info("Core-VPS API healthy on %s", CORE_HEALTH_URL)
                    return
                time.sleep(0.5)
        except Exception as exc:
            logger.error("Failed launching Core-VPS main.py: %s", exc)

    def stop_core_api(self) -> None:
        if self._core_api_proc is not None and self._core_api_proc.poll() is None:
            try:
                self._core_api_proc.terminate()
                self._core_api_proc.wait(timeout=4)
            except Exception:
                try:
                    self._core_api_proc.kill()
                except Exception:
                    pass
        self._core_api_proc = None

    def push_remote_state(self, status: str, state_code: str, state_reason: str) -> None:
        now_iso = datetime.now(timezone.utc).isoformat()
        state = core_model.get_vps_state()
        meta = core_model.get_sentinel_meta()
        ac, pct = get_win32_power_status()
        power = {
            "battery_percent": None if pct == 255 else int(pct),
            "ac_online": bool(ac == 1),
            "charging": bool(ac == 1),
            "lid_state": meta.get("lid_state", "UNKNOWN"),
        }
        if settings.VPS_SYNC_URL and settings.VPS_API_KEY:
            try:
                requests.post(
                    settings.VPS_SYNC_URL,
                    json={
                        "vps_status": status,
                        "state_code": state_code,
                        "state_reason": state_reason,
                        "vps_mode": state.get("mode", settings.VPS_MODE),
                        "lid_state": meta.get("lid_state", "UNKNOWN"),
                        "power": power,
                        "timestamp": now_iso,
                    },
                    headers={"Content-Type": "application/json", "X-VPS-Key": settings.VPS_API_KEY},
                    timeout=2.5,
                )
            except Exception:
                pass
        if settings.PONNOSTACK_SYNC_URL:
            try:
                p_payload = {
                    "agent_status": {
                        "service": "core_vps_sentinel",
                        "version": settings.VERSION,
                        "status": status,
                    },
                    "core_vps": {
                        "version": settings.VERSION,
                        "vps_status": status,
                        "vps_mode": state.get("mode", settings.VPS_MODE),
                        "lid_state": meta.get("lid_state", "UNKNOWN"),
                        "power": power,
                    },
                    "timestamp": now_iso,
                }
                p_headers = {"Content-Type": "application/json", "User-Agent": "PonnoStackAgent/1.0"}
                if settings.VPS_API_KEY:
                    p_payload["vps_key"] = settings.VPS_API_KEY
                    p_headers["X-VPS-Key"] = settings.VPS_API_KEY
                requests.post(settings.PONNOSTACK_SYNC_URL, json=p_payload, headers=p_headers, timeout=2.5)
            except Exception:
                pass

    # --- Schedule Window (Custom BDT Start–End Time from core_vps.db) ---
    def should_night_sleep(self, mode: str) -> Tuple[bool, Optional[datetime]]:
        if settings.normalize_mode(mode) != "SCHEDULED_10_22":
            return False, None
        st = core_model.get_vps_state()
        now_bdt = datetime.now(BDT)
        sched = core_model.compute_schedule_status(
            mode=mode,
            start_min=int(st.get("schedule_start_min", 600)),
            end_min=int(st.get("schedule_end_min", 1320)),
            now_bdt=now_bdt,
        )
        if not sched.get("should_sleep"):
            return False, None
        next_iso = sched.get("next_event_iso")
        if not next_iso:
            return False, None
        exact_wake = datetime.fromisoformat(next_iso)
        # Wake 1 minute early so services are ready right at Start Time
        next_wake = exact_wake - timedelta(minutes=1)
        if next_wake <= now_bdt:
            return False, None
        return True, next_wake

    def handle_night_sleep(self, next_wake_bdt: datetime) -> None:
        self.capture_current_ssid()
        now_bdt = datetime.now(BDT)
        sleep_seconds = max(60, int((next_wake_bdt - now_bdt).total_seconds()))
        logger.info(
            "Outside SCHEDULED_10_22 window (%s BDT). Stopping services in reverse priority and entering NIGHT_SLEEP until %s BDT",
            now_bdt.strftime("%H:%M"),
            next_wake_bdt.strftime("%Y-%m-%d %H:%M"),
        )
        core_model.upsert_vps_state(status="NIGHT_SLEEP")
        core_model.update_sentinel_meta(state_code="NIGHT_SLEEP", last_sleep_reason="NIGHT_SLEEP")
        self.push_remote_state("NIGHT_SLEEP", "NIGHT_SLEEP", f"Outside SCHEDULED_10_22; sleeping until {next_wake_bdt.strftime('%H:%M')} BDT")
        supervisor_service.stop_all_services_reverse()
        sleep_start = time.time()
        core_model.update_sentinel_meta(last_active_ts=sleep_start, last_sleep_reason="NIGHT_SLEEP")

        _, slept_sec = enter_s3_with_rtc_wake(sleep_seconds, "NIGHT_SLEEP")
        if slept_sec < SPURIOUS_WAKE_THRESHOLD_SEC:
            self._anti_flash_cooldown(abort_on_ac_return=False)

        set_awake_execution_state(True)
        wake_ts = time.time()
        apply_power_locks()
        gap = int(wake_ts - sleep_start)
        if gap >= 30:
            core_model.add_downtime_log(
                datetime.fromtimestamp(sleep_start, tz=timezone.utc).isoformat(),
                datetime.fromtimestamp(wake_ts, tz=timezone.utc).isoformat(),
                gap,
                "NIGHT_SLEEP",
            )
        core_model.upsert_vps_state(status="ONLINE")
        core_model.update_sentinel_meta(
            last_active_ts=wake_ts,
            last_sleep_reason=None,
            continuous_start_ts=wake_ts,
            state_code="ACTIVE",
        )
        self.wait_for_internet(max_seconds=60, force_reconnect=True)
        self.push_remote_state("TRYING_ACTIVE", "TRYING_ACTIVE", "Woke from NIGHT_SLEEP; starting services")

    # --- Power-Outage S3 + 5-Min RTC Wake Loop ---
    def handle_low_battery_shutdown(self) -> None:
        logger.critical("CRITICAL LOW BATTERY (<=%s%%) on DC! Initiating safe shutdown...", CRITICAL_BATTERY_PERCENT)
        core_model.upsert_vps_state(status="LOW_BATTERY_SHUTDOWN")
        core_model.update_sentinel_meta(last_sleep_reason="LOW_BATTERY_SHUTDOWN", state_code="LOW_BATTERY_SHUTDOWN")
        self.push_remote_state("LOW_BATTERY_SHUTDOWN", "LOW_BATTERY_SHUTDOWN", "Critical low battery shutdown")
        supervisor_service.stop_all_services_reverse()
        self.stop_core_api()
        run_hidden(["shutdown", "/s", "/t", "5", "/c", "Core-VPS: Critical low battery safe shutdown"])
        sys.exit(0)

    def _anti_flash_cooldown(self, abort_on_ac_return: bool = True) -> bool:
        logger.warning(
            "Spurious/short S3 wake (<%ss) detected — holding %ss anti-flash cooldown",
            SPURIOUS_WAKE_THRESHOLD_SEC,
            ANTI_FLASH_COOLDOWN_SEC,
        )
        deadline = time.time() + ANTI_FLASH_COOLDOWN_SEC
        while time.time() < deadline:
            if abort_on_ac_return:
                ac, pct = get_win32_power_status()
                if ac == 1:
                    logger.info("AC returned during anti-flash cooldown! Aborting sleep retry.")
                    return True
                if pct != 255 and pct <= CRITICAL_BATTERY_PERCENT:
                    self.handle_low_battery_shutdown()
            time.sleep(2)
        return False

    def handle_power_outage(self) -> None:
        self.capture_current_ssid()
        logger.warning("AC power drop detected; running 5-second debounce...")
        time.sleep(5)
        ac, pct = get_win32_power_status()
        if ac != 0:
            logger.info("AC power flicker resolved (AC=%s); staying online.", ac)
            return

        meta = core_model.get_sentinel_meta()
        outage_start = meta.get("outage_start_ts") or time.time()
        core_model.upsert_vps_state(status="POWER_CUT_SLEEP")
        core_model.update_sentinel_meta(
            outage_start_ts=outage_start,
            last_sleep_reason="POWER_CUT_SLEEP",
            state_code="POWER_CUT_SLEEP",
        )
        self.push_remote_state("POWER_CUT_SLEEP", "POWER_CUT_SLEEP", f"AC power outage (Battery={pct}%); entering S3 RTC loop")
        logger.warning("Confirmed AC power outage (Battery=%s%%). Stopping services in reverse priority & entering S3 RTC loop.", pct)
        supervisor_service.stop_all_services_reverse()

        while True:
            ac, pct = get_win32_power_status()
            if ac == 1:
                break
            if pct != 255 and pct <= CRITICAL_BATTERY_PERCENT:
                self.handle_low_battery_shutdown()

            ok, slept_sec = enter_s3_with_rtc_wake(POWER_OUTAGE_WAKE_SECONDS, f"POWER_CUT_SLEEP(bat={pct}%)")
            ac_after, pct_after = get_win32_power_status()
            logger.info("Post-S3 power check: AC=%s, Battery=%s%%, slept=%.1fs", ac_after, pct_after, slept_sec)
            if ac_after == 1:
                break
            if pct_after != 255 and pct_after <= CRITICAL_BATTERY_PERCENT:
                self.handle_low_battery_shutdown()
            if (not ok) or (slept_sec < SPURIOUS_WAKE_THRESHOLD_SEC):
                if self._anti_flash_cooldown(abort_on_ac_return=True):
                    break

        set_awake_execution_state(True)
        wake_ts = time.time()
        downtime_sec = max(0, int(wake_ts - float(outage_start)))
        lid_now = core_model.get_sentinel_meta().get("lid_state", "UNKNOWN")
        logger.info("AC electricity RETURNED after %ss (Lid=%s)! Recovering Wi-Fi & ordered services...", downtime_sec, lid_now)
        apply_power_locks()
        core_model.add_downtime_log(
            datetime.fromtimestamp(float(outage_start), tz=timezone.utc).isoformat(),
            datetime.fromtimestamp(wake_ts, tz=timezone.utc).isoformat(),
            downtime_sec,
            "POWER_CUT_SLEEP",
        )
        core_model.upsert_vps_state(status="ONLINE")
        core_model.update_sentinel_meta(
            last_active_ts=wake_ts,
            outage_start_ts=None,
            last_sleep_reason=None,
            continuous_start_ts=wake_ts,
            state_code="ACTIVE",
        )
        self.wait_for_internet(max_seconds=60, force_reconnect=True)
        self.push_remote_state("TRYING_ACTIVE", "TRYING_ACTIVE", "Woke from NIGHT_SLEEP; starting services")
        self.ensure_core_api()
        supervisor_service.ensure_ordered_services()

    def record_prior_downtime_on_boot(self) -> None:
        meta = core_model.get_sentinel_meta()
        now_ts = time.time()
        last_ts = meta.get("outage_start_ts") or meta.get("last_active_ts")
        if last_ts is not None:
            gap = int(now_ts - float(last_ts))
            if gap >= 60:
                reason = meta.get("last_sleep_reason") or "OFFLINE_GAP"
                started_iso = datetime.fromtimestamp(float(last_ts), tz=timezone.utc).isoformat()
                ended_iso = datetime.fromtimestamp(now_ts, tz=timezone.utc).isoformat()
                core_model.add_downtime_log(started_iso, ended_iso, gap, reason)
                logger.info("Recorded prior downtime on startup: %ss (%s)", gap, reason)
        core_model.upsert_vps_state(status="ONLINE")
        core_model.update_sentinel_meta(
            last_active_ts=now_ts,
            outage_start_ts=None,
            last_sleep_reason=None,
            sentinel_started_ts=now_ts,
            continuous_start_ts=now_ts,
            state_code="ACTIVE",
        )

    def run_forever(self) -> None:
        init_db()
        from services.seed_defaults import seed_default_services
        seed_default_services()
        policy_summary = supervisor_service.apply_default_startup_policy()
        logger.info("Applied default startup policy on boot: %s", policy_summary)
        set_awake_execution_state(True)
        start_lid_switch_listener()
        apply_power_locks()
        self.capture_current_ssid()
        self.record_prior_downtime_on_boot()
        self.wait_for_internet(max_seconds=25, force_reconnect=True)
        self.ensure_core_api()

        logger.info("Core-VPS Sentinel active (v%s, PID=%s, SSID=%s)", settings.VERSION, os.getpid(), self._last_good_ssid)

        while True:
            try:
                ac, _ = get_win32_power_status()
                if ac == 0:
                    self.handle_power_outage()
                    continue

                set_awake_execution_state(True)
                self.ensure_core_api()

                mode = settings.normalize_mode(core_model.get_vps_state()["mode"])
                go_sleep, next_wake = self.should_night_sleep(mode)
                if go_sleep and next_wake is not None:
                    self.handle_night_sleep(next_wake)
                    continue

                supervisor_service.ensure_ordered_services()

                now_ts = time.time()
                if (now_ts - self._last_active_write) >= 5.0:
                    core_model.update_sentinel_meta(last_active_ts=now_ts, outage_start_ts=None, state_code="ACTIVE")
                    self._last_active_write = now_ts
                if (now_ts - self._last_telemetry_write) >= 10.0:
                    pwr = power_service.get_power_telemetry()
                    core_model.upsert_vps_state(
                        status="ONLINE",
                        battery_percent=pwr.get("battery_percent"),
                        ac_online=pwr.get("ac_online"),
                        charging=pwr.get("charging"),
                        conservation_mode=pwr.get("conservation_mode"),
                        uptime_seconds=pwr.get("uptime_seconds"),
                    )
                    self._last_telemetry_write = now_ts
            except Exception as exc:
                logger.exception("Unhandled error in Core-VPS Sentinel loop: %s", exc)

            time.sleep(2)


def main() -> None:
    mutex = acquire_single_instance_mutex()
    if not mutex:
        logger.info("Another Core-VPS Sentinel instance is already running. Exiting.")
        return
    try:
        CoreVpsSentinel().run_forever()
    finally:
        set_awake_execution_state(False)
        ctypes.windll.kernel32.CloseHandle(mutex)


if __name__ == "__main__":
    main()
