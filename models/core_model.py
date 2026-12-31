import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional
from pydantic import BaseModel, Field
from core.config import settings
from core.database import get_connection, prune_downtime_logs, prune_service_logs

BDT = timezone(timedelta(hours=6))


class ModeUpdateRequest(BaseModel):
    mode: str = Field(..., description="SCHEDULED_10_22 or FULL_24_7")


class ScheduleUpdateRequest(BaseModel):
    start_time: str = Field(..., description="Start time in HH:MM (24h) or HH:MM AM/PM (BDT)")
    end_time: str = Field(..., description="End time in HH:MM (24h) or HH:MM AM/PM (BDT)")
    switch_to_scheduled: bool = Field(default=False)


def parse_time_to_minutes(raw: str) -> int:
    s = (raw or "").strip().upper()
    m12 = re.match(r"^(\d{1,2}):(\d{2})\s*(AM|PM)$", s)
    if m12:
        hh, mm, ap = int(m12.group(1)), int(m12.group(2)), m12.group(3)
        if not (1 <= hh <= 12 and 0 <= mm <= 59):
            raise ValueError(f"Invalid 12h time: {raw}")
        if ap == "AM":
            hh = 0 if hh == 12 else hh
        else:
            hh = 12 if hh == 12 else hh + 12
        return hh * 60 + mm
    m24 = re.match(r"^(\d{1,2}):(\d{2})$", s)
    if m24:
        hh, mm = int(m24.group(1)), int(m24.group(2))
        if not (0 <= hh <= 23 and 0 <= mm <= 59):
            raise ValueError(f"Invalid 24h time: {raw}")
        return hh * 60 + mm
    raise ValueError(f"Unsupported time format '{raw}'. Use HH:MM or HH:MM AM/PM.")


def minutes_to_hhmm(mins: int) -> str:
    m = int(mins) % 1440
    return f"{m // 60:02d}:{m % 60:02d}"


def minutes_to_ampm(mins: int) -> str:
    m = int(mins) % 1440
    h24, mm = m // 60, m % 60
    ap = "AM" if h24 < 12 else "PM"
    h12 = h24 % 12
    if h12 == 0:
        h12 = 12
    return f"{h12}:{mm:02d} {ap}"


def _next_occurrence_bdt(now_bdt: datetime, target_min: int) -> datetime:
    hh, mm = (int(target_min) % 1440) // 60, int(target_min) % 60
    cand = now_bdt.replace(hour=hh, minute=mm, second=0, microsecond=0)
    if cand <= now_bdt:
        cand += timedelta(days=1)
    return cand


def compute_schedule_status(
    mode: str,
    start_min: int = 600,
    end_min: int = 1320,
    now_bdt: Optional[datetime] = None,
) -> Dict[str, Any]:
    norm_mode = settings.normalize_mode(mode)
    s_min = int(start_min) % 1440
    e_min = int(end_min) % 1440
    if s_min == e_min:
        s_min, e_min = 600, 1320

    now = now_bdt if now_bdt is not None else datetime.now(BDT)
    cur_min = now.hour * 60 + now.minute

    if s_min < e_min:
        in_active = s_min <= cur_min < e_min
    else:
        # Overnight or midnight-end window (e.g. 12:00 PM [720] -> 12:00 AM [0])
        in_active = (cur_min >= s_min) or (cur_min < e_min)

    start_lbl = minutes_to_ampm(s_min)
    end_lbl = minutes_to_ampm(e_min)
    win_lbl = f"{start_lbl}–{end_lbl}"

    if norm_mode != "SCHEDULED_10_22":
        return {
            "mode": norm_mode,
            "is_scheduled": False,
            "start_min": s_min,
            "end_min": e_min,
            "start_hhmm": minutes_to_hhmm(s_min),
            "end_hhmm": minutes_to_hhmm(e_min),
            "start_label": start_lbl,
            "end_label": end_lbl,
            "window_label": win_lbl,
            "in_active_window": True,
            "should_sleep": False,
            "next_event": "NONE",
            "next_event_iso": None,
            "next_event_label": None,
            "seconds_until_next": None,
        }

    # 2-minute pre-wake grace window right before start_min so RTC wake isn't re-slept
    wake_dt = _next_occurrence_bdt(now, s_min)
    sec_to_wake = int((wake_dt - now).total_seconds())
    in_pre_wake_grace = (not in_active) and (0 < sec_to_wake <= 120)

    if in_active or in_pre_wake_grace:
        sleep_dt = _next_occurrence_bdt(now, e_min)
        sec_until = max(0, int((sleep_dt - now).total_seconds()))
        return {
            "mode": norm_mode,
            "is_scheduled": True,
            "start_min": s_min,
            "end_min": e_min,
            "start_hhmm": minutes_to_hhmm(s_min),
            "end_hhmm": minutes_to_hhmm(e_min),
            "start_label": start_lbl,
            "end_label": end_lbl,
            "window_label": win_lbl,
            "in_active_window": True,
            "should_sleep": False,
            "next_event": "SLEEP",
            "next_event_iso": sleep_dt.isoformat(),
            "next_event_label": end_lbl,
            "seconds_until_next": sec_until,
        }

    return {
        "mode": norm_mode,
        "is_scheduled": True,
        "start_min": s_min,
        "end_min": e_min,
        "start_hhmm": minutes_to_hhmm(s_min),
        "end_hhmm": minutes_to_hhmm(e_min),
        "start_label": start_lbl,
        "end_label": end_lbl,
        "window_label": win_lbl,
        "in_active_window": False,
        "should_sleep": True,
        "next_event": "WAKE",
        "next_event_iso": wake_dt.isoformat(),
        "next_event_label": start_lbl,
        "seconds_until_next": max(0, sec_to_wake),
    }


class ServiceRegisterRequest(BaseModel):
    service_id: str = Field(..., min_length=2, max_length=64)
    display_name: str = Field(..., min_length=2, max_length=120)
    owner_app: str = Field(default="custom", max_length=64)
    work_dir: str = Field(..., min_length=1)
    start_command: str = Field(..., min_length=1)
    process_match: str = Field(default="")
    local_port: Optional[int] = Field(default=None)
    health_endpoint: Optional[str] = Field(default=None)
    priority_order: int = Field(default=50, ge=1, le=999)
    schedule_policy: str = Field(default="FOLLOW_VPS_MODE")
    auto_restart: bool = Field(default=True)
    enabled: bool = Field(default=True)
    default_enabled: Optional[bool] = Field(default=None)


class DefaultPolicyUpdateRequest(BaseModel):
    default_enabled: bool = Field(..., description="Whether this agent auto-starts on Core-VPS / laptop boot")


def get_vps_state() -> Dict[str, Any]:
    with get_connection() as conn:
        row = conn.execute("SELECT * FROM vps_state WHERE id = 1").fetchone()
        if not row:
            return {
                "mode": settings.VPS_MODE,
                "status": "ONLINE",
                "last_sync_at": None,
                "last_sync_ok": False,
                "last_sync_error": None,
                "battery_percent": None,
                "ac_online": None,
                "charging": None,
                "conservation_mode": None,
                "uptime_seconds": 0,
                "schedule_start_min": 600,
                "schedule_end_min": 1320,
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
        data = dict(row)
        data["mode"] = settings.normalize_mode(data.get("mode", "SCHEDULED_10_22"))
        data["last_sync_ok"] = bool(data.get("last_sync_ok"))
        data["ac_online"] = None if data["ac_online"] is None else bool(data["ac_online"])
        data["charging"] = None if data["charging"] is None else bool(data["charging"])
        data["conservation_mode"] = (
            None if data["conservation_mode"] is None else bool(data["conservation_mode"])
        )
        data["schedule_start_min"] = int(data.get("schedule_start_min") if data.get("schedule_start_min") is not None else 600) % 1440
        data["schedule_end_min"] = int(data.get("schedule_end_min") if data.get("schedule_end_min") is not None else 1320) % 1440
        return data


def get_schedule_window() -> Dict[str, Any]:
    st = get_vps_state()
    return compute_schedule_status(
        mode=st.get("mode", "SCHEDULED_10_22"),
        start_min=int(st.get("schedule_start_min", 600)),
        end_min=int(st.get("schedule_end_min", 1320)),
    )


def set_schedule_window(start_min: int, end_min: int, switch_to_scheduled: bool = False) -> Dict[str, Any]:
    s_min = int(start_min) % 1440
    e_min = int(end_min) % 1440
    if s_min == e_min:
        raise ValueError("Start time and End time cannot be identical. Use Full 24/7 mode for 24-hour uptime.")
    now_iso = datetime.now(timezone.utc).isoformat()
    with get_connection() as conn:
        if switch_to_scheduled:
            conn.execute(
                "UPDATE vps_state SET schedule_start_min = ?, schedule_end_min = ?, mode = 'SCHEDULED_10_22', updated_at = ? WHERE id = 1",
                (s_min, e_min, now_iso),
            )
        else:
            conn.execute(
                "UPDATE vps_state SET schedule_start_min = ?, schedule_end_min = ?, updated_at = ? WHERE id = 1",
                (s_min, e_min, now_iso),
            )
    return get_schedule_window()


def upsert_vps_state(
    *,
    mode: Optional[str] = None,
    status: Optional[str] = None,
    last_sync_at: Optional[str] = None,
    last_sync_ok: Optional[bool] = None,
    last_sync_error: Optional[str] = None,
    battery_percent: Optional[int] = None,
    ac_online: Optional[bool] = None,
    charging: Optional[bool] = None,
    conservation_mode: Optional[bool] = None,
    uptime_seconds: Optional[int] = None,
) -> Dict[str, Any]:
    current = get_vps_state()
    now_iso = datetime.now(timezone.utc).isoformat()

    new_mode = settings.normalize_mode(mode) if mode is not None else settings.normalize_mode(current["mode"])
    new_status = status if status is not None else current["status"]
    new_last_sync_at = last_sync_at if last_sync_at is not None else current["last_sync_at"]
    new_last_sync_ok = int(last_sync_ok) if last_sync_ok is not None else int(current["last_sync_ok"])
    new_last_sync_err = last_sync_error if last_sync_ok is not None else current["last_sync_error"]
    new_bat = battery_percent if battery_percent is not None else current["battery_percent"]
    new_ac = int(ac_online) if ac_online is not None else (None if current["ac_online"] is None else int(current["ac_online"]))
    new_chg = int(charging) if charging is not None else (None if current["charging"] is None else int(current["charging"]))
    new_cons = (
        int(conservation_mode)
        if conservation_mode is not None
        else (None if current["conservation_mode"] is None else int(current["conservation_mode"]))
    )
    new_up = uptime_seconds if uptime_seconds is not None else current.get("uptime_seconds", 0)

    with get_connection() as conn:
        conn.execute(
            """
            INSERT INTO vps_state (
                id, mode, status, last_sync_at, last_sync_ok, last_sync_error,
                battery_percent, ac_online, charging, conservation_mode, uptime_seconds, updated_at
            ) VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                mode=excluded.mode,
                status=excluded.status,
                last_sync_at=excluded.last_sync_at,
                last_sync_ok=excluded.last_sync_ok,
                last_sync_error=excluded.last_sync_error,
                battery_percent=excluded.battery_percent,
                ac_online=excluded.ac_online,
                charging=excluded.charging,
                conservation_mode=excluded.conservation_mode,
                uptime_seconds=excluded.uptime_seconds,
                updated_at=excluded.updated_at
            """,
            (
                new_mode,
                new_status,
                new_last_sync_at,
                new_last_sync_ok,
                new_last_sync_err,
                new_bat,
                new_ac,
                new_chg,
                new_cons,
                new_up,
                now_iso,
            ),
        )
    return get_vps_state()


def set_vps_mode(mode: str) -> Dict[str, Any]:
    raw = (mode or "").strip().upper()
    if raw not in ("SCHEDULED_10_22", "SCHEDULED_12_21", "SCHEDULED_12_20", "SCHEDULED_11_20", "FULL_24_7"):
        raise ValueError(f"Invalid mode '{mode}'. Expected one of {settings.VALID_MODES}")
    return upsert_vps_state(mode=settings.normalize_mode(raw))


def add_downtime_log(
    started_at: str,
    ended_at: Optional[str] = None,
    duration_seconds: int = 0,
    reason: str = "UNEXPECTED_OFFLINE",
) -> None:
    now_iso = datetime.now(timezone.utc).isoformat()
    with get_connection() as conn:
        conn.execute(
            """
            INSERT INTO downtime_logs (started_at, ended_at, duration_seconds, reason, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (started_at, ended_at, int(duration_seconds), reason, now_iso),
        )
        prune_downtime_logs(conn, max_rows=20)


def get_downtime_logs(limit: int = 10) -> List[Dict[str, Any]]:
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT id, started_at, ended_at, duration_seconds, reason, created_at FROM downtime_logs ORDER BY id DESC LIMIT ?",
            (min(limit, 20),),
        ).fetchall()
        return [dict(r) for r in rows]


def get_sentinel_meta() -> Dict[str, Any]:
    with get_connection() as conn:
        row = conn.execute("SELECT * FROM sentinel_meta WHERE id = 1").fetchone()
        if not row:
            return {
                "last_active_ts": None,
                "outage_start_ts": None,
                "last_sleep_reason": None,
                "lid_state": "UNKNOWN",
                "sentinel_started_ts": None,
                "continuous_start_ts": None,
                "state_code": "ACTIVE",
                "updated_at": None,
            }
        data = dict(row)
        data.setdefault("lid_state", "UNKNOWN")
        data.setdefault("sentinel_started_ts", None)
        data.setdefault("continuous_start_ts", None)
        data.setdefault("state_code", "ACTIVE")
        return data


def update_sentinel_meta(
    *,
    last_active_ts: Any = ...,
    outage_start_ts: Any = ...,
    last_sleep_reason: Any = ...,
    lid_state: Any = ...,
    sentinel_started_ts: Any = ...,
    continuous_start_ts: Any = ...,
    state_code: Any = ...,
) -> Dict[str, Any]:
    cur = get_sentinel_meta()
    now_iso = datetime.now(timezone.utc).isoformat()
    new_active = cur["last_active_ts"] if last_active_ts is ... else last_active_ts
    new_outage = cur["outage_start_ts"] if outage_start_ts is ... else outage_start_ts
    new_reason = cur["last_sleep_reason"] if last_sleep_reason is ... else last_sleep_reason
    new_lid = cur.get("lid_state", "UNKNOWN") if lid_state is ... else lid_state
    new_sent_start = cur.get("sentinel_started_ts") if sentinel_started_ts is ... else sentinel_started_ts
    new_cont_start = cur.get("continuous_start_ts") if continuous_start_ts is ... else continuous_start_ts
    new_state_code = cur.get("state_code", "ACTIVE") if state_code is ... else state_code

    with get_connection() as conn:
        conn.execute(
            """
            INSERT INTO sentinel_meta (
                id, last_active_ts, outage_start_ts, last_sleep_reason,
                lid_state, sentinel_started_ts, continuous_start_ts, state_code, updated_at
            )
            VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                last_active_ts=excluded.last_active_ts,
                outage_start_ts=excluded.outage_start_ts,
                last_sleep_reason=excluded.last_sleep_reason,
                lid_state=excluded.lid_state,
                sentinel_started_ts=excluded.sentinel_started_ts,
                continuous_start_ts=excluded.continuous_start_ts,
                state_code=excluded.state_code,
                updated_at=excluded.updated_at
            """,
            (
                new_active,
                new_outage,
                new_reason,
                new_lid,
                new_sent_start,
                new_cont_start,
                new_state_code,
                now_iso,
            ),
        )
    return get_sentinel_meta()


# ---------- Services Registry & Service Logs ----------
# Hardcoded per-agent Default Startup Policy (v2.2.0):
# - trading_engine (mt5-vps) -> Default ON (auto-starts on boot/restart)
# - ponnostack_agent & ponnostack_store_agent -> Default OFF (manual start only)
DEFAULT_STARTUP_POLICY: Dict[str, bool] = {
    "trading_engine": True,
    "ponnostack_agent": False,
    "ponnostack_store_agent": False,
}

SERVICE_ID_ALIASES: Dict[str, str] = {
    "mt5-vps": "trading_engine",
    "mt5_vps": "trading_engine",
    "trading-engine": "trading_engine",
    "ponnostack-agent": "ponnostack_agent",
    "ponnostack-store-agent": "ponnostack_store_agent",
}


def resolve_service_id(service_id: str) -> str:
    raw = (service_id or "").strip().lower()
    return SERVICE_ID_ALIASES.get(raw, raw)


def get_default_enabled(service_id: str) -> bool:
    canonical = resolve_service_id(service_id)
    if canonical in DEFAULT_STARTUP_POLICY:
        return bool(DEFAULT_STARTUP_POLICY[canonical])
    return True


def _normalize_service_row(row: Any) -> Dict[str, Any]:
    d = dict(row)
    d["auto_restart"] = bool(d.get("auto_restart"))
    d["enabled"] = bool(d.get("enabled"))
    raw_def = d.get("default_enabled")
    d["default_enabled"] = get_default_enabled(d["service_id"]) if raw_def is None else bool(raw_def)
    d["priority_order"] = int(d.get("priority_order") or 50)
    d["local_port"] = int(d["local_port"]) if d.get("local_port") is not None else None
    d["pid"] = int(d["pid"]) if d.get("pid") is not None else None
    return d


def list_services() -> List[Dict[str, Any]]:
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT * FROM services_registry ORDER BY priority_order ASC, service_id ASC"
        ).fetchall()
        return [_normalize_service_row(r) for r in rows]


def get_service(service_id: str) -> Optional[Dict[str, Any]]:
    raw = (service_id or "").strip()
    canonical = resolve_service_id(raw)
    with get_connection() as conn:
        row = conn.execute(
            "SELECT * FROM services_registry WHERE service_id = ?", (raw,)
        ).fetchone()
        if not row and canonical != raw:
            row = conn.execute(
                "SELECT * FROM services_registry WHERE service_id = ?", (canonical,)
            ).fetchone()
        return _normalize_service_row(row) if row else None


def upsert_service(req: ServiceRegisterRequest) -> Dict[str, Any]:
    sid = req.service_id.strip().lower().replace(" ", "_")
    now_iso = datetime.now(timezone.utc).isoformat()
    def_enabled = (
        int(bool(req.default_enabled))
        if req.default_enabled is not None
        else int(get_default_enabled(sid))
    )
    with get_connection() as conn:
        conn.execute(
            """
            INSERT INTO services_registry (
                service_id, display_name, owner_app, work_dir, start_command, process_match,
                local_port, health_endpoint, priority_order, schedule_policy,
                auto_restart, enabled, default_enabled, status, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'STOPPED', ?)
            ON CONFLICT(service_id) DO UPDATE SET
                display_name=excluded.display_name,
                owner_app=excluded.owner_app,
                work_dir=excluded.work_dir,
                start_command=excluded.start_command,
                process_match=excluded.process_match,
                local_port=excluded.local_port,
                health_endpoint=excluded.health_endpoint,
                priority_order=excluded.priority_order,
                schedule_policy=excluded.schedule_policy,
                auto_restart=excluded.auto_restart,
                enabled=excluded.enabled,
                default_enabled=excluded.default_enabled,
                updated_at=excluded.updated_at
            """,
            (
                sid,
                req.display_name.strip(),
                req.owner_app.strip().lower(),
                req.work_dir.strip(),
                req.start_command.strip(),
                req.process_match.strip(),
                req.local_port,
                (req.health_endpoint or "").strip() or None,
                int(req.priority_order),
                req.schedule_policy.strip().upper(),
                int(req.auto_restart),
                int(req.enabled),
                def_enabled,
                now_iso,
            ),
        )
    return get_service(sid)  # type: ignore


def set_service_default_enabled(service_id: str, default_enabled: bool) -> Optional[Dict[str, Any]]:
    cur = get_service(service_id)
    if not cur:
        return None
    canonical_id = cur["service_id"]
    now_iso = datetime.now(timezone.utc).isoformat()
    val = int(bool(default_enabled))
    with get_connection() as conn:
        conn.execute(
            """
            UPDATE services_registry
            SET default_enabled = ?, updated_at = ?
            WHERE service_id = ?
            """,
            (val, now_iso, canonical_id),
        )
    add_service_log(
        canonical_id,
        "INFO",
        f"Boot default startup policy updated -> {'ON (auto-start on boot)' if val else 'OFF (manual start only)'}",
    )
    return get_service(canonical_id)


def update_service_runtime(
    service_id: str,
    *,
    status: Optional[str] = None,
    pid: Any = ...,
    last_started_at: Any = ...,
    last_error: Any = ...,
    enabled: Optional[bool] = None,
) -> Optional[Dict[str, Any]]:
    cur = get_service(service_id)
    if not cur:
        return None
    canonical_id = cur["service_id"]
    now_iso = datetime.now(timezone.utc).isoformat()
    new_status = status if status is not None else cur["status"]
    new_pid = cur["pid"] if pid is ... else pid
    new_started = cur["last_started_at"] if last_started_at is ... else last_started_at
    new_err = cur["last_error"] if last_error is ... else last_error
    new_enabled = int(enabled) if enabled is not None else int(cur["enabled"])
    with get_connection() as conn:
        conn.execute(
            """
            UPDATE services_registry
            SET status = ?, pid = ?, last_started_at = ?, last_error = ?, enabled = ?, updated_at = ?
            WHERE service_id = ?
            """,
            (new_status, new_pid, new_started, new_err, new_enabled, now_iso, canonical_id),
        )
    return get_service(canonical_id)


def add_service_log(service_id: str, level: str, message: str) -> None:
    now_iso = datetime.now(timezone.utc).isoformat()
    with get_connection() as conn:
        conn.execute(
            """
            INSERT INTO service_logs (service_id, level, message, created_at)
            VALUES (?, ?, ?, ?)
            """,
            (service_id, level.upper(), message[:1000], now_iso),
        )
        prune_service_logs(conn, max_rows=600)


def get_service_logs(
    service_id: Optional[str] = None,
    level: Optional[str] = None,
    limit: int = 120,
) -> List[Dict[str, Any]]:
    clauses: List[str] = []
    params: List[Any] = []
    if service_id and service_id != "all":
        clauses.append("service_id = ?")
        params.append(service_id)
    if level and level != "all":
        clauses.append("UPPER(level) = ?")
        params.append(level.upper())
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(max(1, min(limit, 400)))
    with get_connection() as conn:
        rows = conn.execute(
            f"SELECT id, service_id, level, message, created_at FROM service_logs {where} ORDER BY id DESC LIMIT ?",
            tuple(params),
        ).fetchall()
        return [
            {
                "source": "service",
                "service_id": r["service_id"],
                "level": r["level"],
                "message": r["message"],
                "timestamp": r["created_at"],
            }
            for r in reversed(rows)
        ]
