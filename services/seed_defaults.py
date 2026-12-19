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
    ),
    ServiceRegisterRequest(
        service_id="ponnostack_marketing",
        display_name="PonnoStack Marketing Agent",
        owner_app="ponnostack",
        work_dir=r"C:\ponnostack-marketing",
        start_command=r"C:\ponnostack-marketing\venv\Scripts\pythonw.exe main.py",
        process_match="ponnostack-marketing",
        local_port=5060,
        health_endpoint="http://127.0.0.1:5060/health",
        priority_order=10,
        schedule_policy="FOLLOW_VPS_MODE",
        auto_restart=True,
        enabled=False,
    ),
    ServiceRegisterRequest(
        service_id="ponnostack_automation",
        display_name="PonnoStack Automation Agent",
        owner_app="ponnostack",
        work_dir=r"C:\ponnostack-automation",
        start_command=r"C:\ponnostack-automation\venv\Scripts\pythonw.exe main.py",
        process_match="ponnostack-automation",
        local_port=5070,
        health_endpoint="http://127.0.0.1:5070/health",
        priority_order=20,
        schedule_policy="FOLLOW_VPS_MODE",
        auto_restart=True,
        enabled=False,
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
