from fastapi import APIRouter, Query
from controllers import core_controller
from models.core_model import (
    DefaultPolicyUpdateRequest,
    ModeUpdateRequest,
    ScheduleUpdateRequest,
    ServiceRegisterRequest,
)

router = APIRouter(prefix="/api/core", tags=["Core VPS"])


@router.get("/health")
def health():
    return core_controller.get_health()


@router.get("/snapshot")
def snapshot():
    return core_controller.get_snapshot()


@router.post("/mode")
def update_mode(req: ModeUpdateRequest):
    return core_controller.update_mode(req)


@router.post("/schedule")
def update_schedule(req: ScheduleUpdateRequest):
    return core_controller.update_schedule(req)


@router.get("/services")
def list_services():
    return core_controller.list_services()


@router.post("/services")
def register_service(req: ServiceRegisterRequest):
    return core_controller.register_service(req)


@router.post("/services/{service_id}/default-policy")
@router.post("/services/{service_id}/default_policy")
def update_service_default_policy(service_id: str, req: DefaultPolicyUpdateRequest):
    return core_controller.update_service_default_policy(service_id, req)


@router.post("/services/{service_id}/{action}")
def service_action(service_id: str, action: str):
    return core_controller.service_action(service_id, action)


@router.get("/logs")
def get_logs(
    source: str = Query(default="all"),
    level: str = Query(default="all"),
    limit: int = Query(default=120, ge=1, le=300),
):
    return core_controller.get_logs(source=source, level=level, limit=limit)
