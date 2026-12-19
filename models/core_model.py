from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from pydantic import BaseModel, Field
from core.config import settings
from core.database import get_connection, prune_downtime_logs, prune_service_logs


class ModeUpdateRequest(BaseModel):
    mode: str = Field(..., description="SCHEDULED_10_22 or FULL_24_7")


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
        return data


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
def _normalize_service_row(row: Any) -> Dict[str, Any]:
    d = dict(row)
    d["auto_restart"] = bool(d.get("auto_restart"))
    d["enabled"] = bool(d.get("enabled"))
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
    with get_connection() as conn:
        row = conn.execute(
            "SELECT * FROM services_registry WHERE service_id = ?", (service_id.strip(),)
        ).fetchone()
        return _normalize_service_row(row) if row else None


def upsert_service(req: ServiceRegisterRequest) -> Dict[str, Any]:
    sid = req.service_id.strip().lower().replace(" ", "_")
    now_iso = datetime.now(timezone.utc).isoformat()
    with get_connection() as conn:
        conn.execute(
            """
            INSERT INTO services_registry (
                service_id, display_name, owner_app, work_dir, start_command, process_match,
                local_port, health_endpoint, priority_order, schedule_policy,
                auto_restart, enabled, status, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'STOPPED', ?)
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
                now_iso,
            ),
        )
    return get_service(sid)  # type: ignore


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
            (new_status, new_pid, new_started, new_err, new_enabled, now_iso, service_id),
        )
    return get_service(service_id)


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
