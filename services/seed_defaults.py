from core.database import init_db
from models.core_model import ServiceRegisterRequest, get_service, upsert_service


DEFAULT_SERVICES = [
    ServiceRegisterRequest(
        service_id="trading_engine",
        display_name="MT5 Trading Engine",
        owner_app="trading",
        work_dir=r"C:\mt5-vps",
        start_command=r"C:\mt5-vps\venv\Scripts\pythonw.exe C:\mt5-vps\main.py",
        process_match="main.py|mt5-vps",
        local_port=5000,
        health_endpoint="http://127.0.0.1:5000/api/vps/health",
        priority_order=1,
        schedule_policy="FOLLOW_VPS_MODE",
        auto_restart=True,
        enabled=True,
        default_enabled=True,
    ),
    ServiceRegisterRequest(
        service_id="ponnostack_agent",
        display_name="PonnoStack Agent",
        owner_app="ponnostack",
        work_dir=r"C:\ponnostack-agent",
        start_command=r"C:\ponnostack-agent\venv\Scripts\python.exe main.py",
        process_match="ponnostack-agent",
        local_port=5060,
        health_endpoint="http://127.0.0.1:5060/health",
        priority_order=10,
        schedule_policy="FOLLOW_VPS_MODE",
        auto_restart=True,
        enabled=False,
        default_enabled=False,
    ),
    ServiceRegisterRequest(
        service_id="ponnostack_store_agent",
        display_name="PonnoStack Store Agent",
        owner_app="ponnostack_store",
        work_dir=r"C:\ponnostack-store-agent",
        start_command=r"C:\ponnostack-store-agent\venv\Scripts\python.exe main.py",
        process_match="ponnostack-store-agent",
        local_port=5070,
        health_endpoint="http://127.0.0.1:5070/health",
        priority_order=20,
        schedule_policy="FOLLOW_VPS_MODE",
        auto_restart=True,
        enabled=False,
        default_enabled=False,
    ),
]


def seed_default_services() -> list[str]:
    init_db()
    seeded: list[str] = []
    for svc in DEFAULT_SERVICES:
        if get_service(svc.service_id) is None:
            upsert_service(svc)
            seeded.append(svc.service_id)
    return seeded


if __name__ == "__main__":
    added = seed_default_services()
    print(f"Core-VPS DB initialized. Seeded: {added}")
