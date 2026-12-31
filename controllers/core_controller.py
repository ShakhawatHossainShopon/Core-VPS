import socket
from datetime import datetime, timezone
from typing import Any, Dict, Optional
from core.config import settings
from core.logger import core_log_buffer
from models import core_model
from models.core_model import (
    DefaultPolicyUpdateRequest,
    ModeUpdateRequest,
    ScheduleUpdateRequest,
    ServiceRegisterRequest,
)
from services.power_service import power_service
from services.supervisor_service import supervisor_service


def _get_lan_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(0.5)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        if ip and not ip.startswith("127."):
            return ip
    except Exception:
        pass
    try:
        return socket.gethostbyname(socket.gethostname())
    except Exception:
        return "127.0.0.1"


def get_health() -> Dict[str, Any]:
    return {
        "success": True,
        "data": {
            "service": "core-vps",
            "version": settings.VERSION,
            "lan_ip": _get_lan_ip(),
            "status": "OK",
            "timestamp": datetime.now(timezone.utc).isoformat(),
        },
        "message": "Core-VPS Healthy",
    }


def get_snapshot() -> Dict[str, Any]:
    state = core_model.get_vps_state()
    meta = core_model.get_sentinel_meta()
    power = power_service.get_power_telemetry()
    system_health = power_service.get_system_health()
    services_snap = supervisor_service.get_all_services_snapshot()
    downtime_logs = core_model.get_downtime_logs(limit=10)
    logs = get_logs(source="all", level="all", limit=100)["data"]
    schedule = core_model.compute_schedule_status(
        mode=state.get("mode", "SCHEDULED_10_22"),
        start_min=int(state.get("schedule_start_min", 600)),
        end_min=int(state.get("schedule_end_min", 1320)),
    )

    return {
        "success": True,
        "data": {
            "version": settings.VERSION,
            "lan_ip": _get_lan_ip(),
            "vps_status": state.get("status", "ONLINE"),
            "state_code": meta.get("state_code", "ACTIVE"),
            "vps_mode": state.get("mode", "SCHEDULED_10_22"),
            "schedule": schedule,
            "lid_state": meta.get("lid_state", "UNKNOWN"),
            "power": power,
            "system_health": system_health,
            "downtime_logs": downtime_logs,
            "services": services_snap,
            "logs": logs,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        },
        "message": "Core-VPS snapshot retrieved",
    }


def update_mode(req: ModeUpdateRequest) -> Dict[str, Any]:
    try:
        state = core_model.set_vps_mode(req.mode)
        sched = core_model.get_schedule_window()
        return {
            "success": True,
            "data": {"mode": state["mode"], "schedule": sched},
            "message": f"VPS mode set to {state['mode']}",
        }
    except Exception as exc:
        return {"success": False, "data": None, "message": str(exc)}


def update_schedule(req: ScheduleUpdateRequest) -> Dict[str, Any]:
    try:
        start_min = core_model.parse_time_to_minutes(req.start_time)
        end_min = core_model.parse_time_to_minutes(req.end_time)
        sched = core_model.set_schedule_window(
            start_min,
            end_min,
            switch_to_scheduled=bool(req.switch_to_scheduled),
        )
        return {
            "success": True,
            "data": sched,
            "message": f"Schedule updated to {sched['window_label']} BDT",
        }
    except Exception as exc:
        return {"success": False, "data": None, "message": str(exc)}


def list_services() -> Dict[str, Any]:
    return {
        "success": True,
        "data": supervisor_service.get_all_services_snapshot(),
        "message": "Registered services retrieved",
    }


def register_service(req: ServiceRegisterRequest) -> Dict[str, Any]:
    try:
        svc = core_model.upsert_service(req)
        return {
            "success": True,
            "data": svc,
            "message": f"Service '{svc['service_id']}' registered (priority={svc['priority_order']})",
        }
    except Exception as exc:
        return {"success": False, "data": None, "message": str(exc)}


def update_service_default_policy(service_id: str, req: DefaultPolicyUpdateRequest) -> Dict[str, Any]:
    canonical_id = core_model.resolve_service_id(service_id)
    updated = core_model.set_service_default_enabled(canonical_id, req.default_enabled)
    if not updated:
        return {"success": False, "data": None, "message": f"Service '{service_id}' not found"}
    svc_snap = supervisor_service.get_service_snapshot(canonical_id)
    state_label = "ON (Auto-Start on boot)" if req.default_enabled else "OFF (Manual only on boot)"
    return {
        "success": True,
        "data": svc_snap,
        "message": f"{updated['display_name']} boot default set to {state_label}",
    }


def service_action(service_id: str, action: str) -> Dict[str, Any]:
    act = (action or "").strip().lower()
    raw_id = (service_id or "").strip()
    if raw_id == "all" and act in ("pull_restart", "pull-restart", "pull_and_restart"):
        ok, msg = supervisor_service.pull_and_restart_all()
        return {"success": ok, "data": supervisor_service.get_all_services_snapshot(), "message": msg}

    canonical_id = core_model.resolve_service_id(raw_id)
    if act == "start":
        ok, msg = supervisor_service.start_service(canonical_id, enable_if_disabled=True)
    elif act == "stop":
        ok, msg = supervisor_service.stop_service(canonical_id, disable=True)
    elif act == "restart":
        ok, msg = supervisor_service.restart_service(canonical_id)
    elif act in ("pull_restart", "pull-restart", "pull_and_restart"):
        ok, msg = supervisor_service.pull_and_restart_service(canonical_id)
    else:
        return {"success": False, "data": None, "message": f"Unsupported action '{action}'"}
    svc_snap = supervisor_service.get_service_snapshot(canonical_id)
    return {"success": ok, "data": svc_snap, "message": msg}


def get_logs(
    source: str = "all",
    level: str = "all",
    limit: int = 120,
) -> Dict[str, Any]:
    src = (source or "all").strip().lower()
    lvl = (level or "all").strip().upper()
    lvl_filter: Optional[str] = None if lvl == "ALL" else lvl
    items = []

    if src in ("all", "core"):
        items.extend(core_log_buffer.list_entries(limit=limit, level=lvl_filter))
    if src != "core":
        sid = None if src == "all" else src
        items.extend(core_model.get_service_logs(service_id=sid, level=lvl_filter, limit=limit))

    items.sort(key=lambda x: str(x.get("timestamp") or ""))
    return {
        "success": True,
        "data": items[-max(1, min(limit, 300)) :],
        "message": "Logs retrieved",
    }
