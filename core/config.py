import os
from pathlib import Path
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")
_mt5_env = Path(os.getenv("TRADING_VPS_DIR", r"C:\mt5-vps").strip() or r"C:\mt5-vps") / ".env"
if _mt5_env.is_file():
    load_dotenv(_mt5_env, override=False)


def _read_version() -> str:
    vf = BASE_DIR / "VERSION"
    if vf.is_file():
        val = vf.read_text(encoding="utf-8").strip()
        if val:
            return val
    return "10.2.0"


class Settings:
    BASE_DIR: Path = BASE_DIR
    DATA_DIR: Path = BASE_DIR / "data"
    LOG_DIR: Path = BASE_DIR / "logs"
    SERVICE_LOG_DIR: Path = LOG_DIR / "services"
    DASHBOARD_DIR: Path = BASE_DIR / "dashboard"
    DB_PATH: Path = DATA_DIR / "core_vps.db"
    VERSION: str = _read_version()

    HOST: str = os.getenv("CORE_HOST", "127.0.0.1").strip() or "127.0.0.1"
    PORT: int = int(os.getenv("CORE_PORT", "5050"))
    WIFI_SSID: str = os.getenv("WIFI_SSID", "").strip()
    MT5_PATH: str = (
        os.getenv("MT5_TERMINAL_PATH")
        or r"C:\Program Files\MetaTrader 5\terminal64.exe"
    )
    TRADING_VPS_DIR: str = os.getenv("TRADING_VPS_DIR", r"C:\mt5-vps").strip()
    API_BASE_URL: str = (os.getenv("API_BASE_URL", "https://trade.ponnostack.shop/api").strip() or "https://trade.ponnostack.shop/api").rstrip("/")
    VPS_SYNC_URL: str = os.getenv("VPS_SYNC_URL", "").strip() or f"{API_BASE_URL}/vps/sync"
    VPS_API_KEY: str = os.getenv("VPS_API_KEY", "").strip()
    PONNOSTACK_SYNC_URL: str = os.getenv("PONNOSTACK_SYNC_URL", "").strip() or "https://ponnostack.shop/backend/api/vps/sync"

    VALID_MODES = ("SCHEDULED_10_22", "FULL_24_7")

    @classmethod
    def normalize_mode(cls, mode: str) -> str:
        m = (mode or "").strip().upper()
        if m in ("SCHEDULED_11_20", "SCHEDULED_12_20", "SCHEDULED_12_21", "SCHEDULED_10_22"):
            return "SCHEDULED_10_22"
        if m == "FULL_24_7":
            return "FULL_24_7"
        return "SCHEDULED_10_22"

    VPS_MODE: str = normalize_mode.__func__(None, os.getenv("VPS_MODE", "SCHEDULED_10_22"))  # type: ignore


settings = Settings()
