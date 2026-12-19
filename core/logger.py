import logging
from collections import deque
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
import threading
from typing import Any, Deque, Dict, List, Optional
from core.config import settings


class RingLogHandler(logging.Handler):
    def __init__(self, maxlen: int = 500) -> None:
        super().__init__()
        self._lock = threading.RLock()
        self._entries: Deque[Dict[str, Any]] = deque(maxlen=maxlen)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = self.format(record)
            with self._lock:
                self._entries.append(
                    {
                        "source": "core",
                        "service_id": "core",
                        "level": record.levelname,
                        "logger": record.name,
                        "message": record.getMessage(),
                        "line": msg,
                        "timestamp": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(),
                    }
                )
        except Exception:
            pass

    def list_entries(self, limit: int = 120, level: Optional[str] = None) -> List[Dict[str, Any]]:
        with self._lock:
            items = list(self._entries)
        if level:
            lv = level.strip().upper()
            items = [x for x in items if str(x.get("level", "")).upper() == lv]
        return items[-max(1, min(limit, 500)) :]


core_log_buffer = RingLogHandler(maxlen=500)
_FMT = logging.Formatter(
    "%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
core_log_buffer.setFormatter(_FMT)


def get_logger(name: str = "core_vps") -> logging.Logger:
    logger = logging.getLogger(name)
    if logger.handlers:
        if core_log_buffer not in logger.handlers:
            logger.addHandler(core_log_buffer)
        return logger

    settings.LOG_DIR.mkdir(parents=True, exist_ok=True)
    log_file = settings.LOG_DIR / "core_vps.log"

    logger.setLevel(logging.INFO)
    file_handler = RotatingFileHandler(
        log_file, maxBytes=2_000_000, backupCount=4, encoding="utf-8"
    )
    file_handler.setFormatter(_FMT)

    stream_handler = logging.StreamHandler()
    stream_handler.setFormatter(_FMT)

    logger.addHandler(file_handler)
    logger.addHandler(stream_handler)
    logger.addHandler(core_log_buffer)
    logger.propagate = False
    return logger
