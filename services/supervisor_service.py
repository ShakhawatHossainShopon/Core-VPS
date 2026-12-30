import os
import shlex
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
import psutil
import requests
from core.config import settings
from core.logger import get_logger
from models import core_model

logger = get_logger("services.supervisor_service")
CREATE_NO_WINDOW = 0x08000000


class ServiceSupervisor:
    """
    Universal Agent & Service Supervisor:
      - Starts enabled services in ascending `priority_order` (health-check aware).
      - Stops running services gracefully in reverse `priority_order` before sleep/outage.
      - Auto-restarts crashed services when `auto_restart=True` and within schedule.
      - Tails per-service stdout/stderr logs and records lifecycle events in SQLite.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._procs: Dict[str, subprocess.Popen] = {}
        self._http = requests.Session()

    def _service_log_path(self, service_id: str) -> Path:
        settings.SERVICE_LOG_DIR.mkdir(parents=True, exist_ok=True)
        return settings.SERVICE_LOG_DIR / f"{service_id}.log"

    def _find_matching_process(self, svc: Dict[str, Any]) -> Optional[psutil.Process]:
        sid = svc["service_id"]
        proc = self._procs.get(sid)
        if proc is not None and proc.poll() is None:
            try:
                p = psutil.Process(proc.pid)
                if p.is_running():
                    return p
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass

        saved_pid = svc.get("pid")
        if saved_pid:
            try:
                p = psutil.Process(int(saved_pid))
                if p.is_running() and p.status() != psutil.STATUS_ZOMBIE:
                    return p
            except (psutil.NoSuchProcess, psutil.AccessDenied, ValueError):
                pass

        match_expr = (svc.get("process_match") or "").strip().lower()
        if match_expr:
            tokens = [t.strip() for t in match_expr.split("|") if t.strip()]
            for p in psutil.process_iter(["pid", "name", "cmdline"]):
                try:
                    name = (p.info.get("name") or "").lower()
                    cmdline = " ".join(p.info.get("cmdline") or []).lower()
                    haystack = f"{name} {cmdline}"
                    if all(tok in haystack for tok in tokens):
                        return p
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    continue
        return None

    def _probe_health_and_version(self, svc: Dict[str, Any]) -> Tuple[Optional[bool], Optional[str]]:
        ep = (svc.get("health_endpoint") or "").strip()
        version: Optional[str] = None
        health_ok: Optional[bool] = None
        if ep:
            try:
                r = self._http.get(ep, timeout=2)
                health_ok = r.status_code == 200
                if health_ok:
                    body = r.json()
                    if isinstance(body, dict):
                        data = body.get("data")
                        if isinstance(data, dict) and data.get("version"):
                            version = str(data["version"]).strip()
                        elif body.get("version"):
                            version = str(body["version"]).strip()
            except Exception:
                health_ok = False
        if not version:
            work_dir = (svc.get("work_dir") or "").strip()
            if work_dir:
                vf = Path(work_dir) / "VERSION"
                if vf.is_file():
                    try:
                        val = vf.read_text(encoding="utf-8", errors="ignore").strip()
                        if val:
                            version = val
                    except Exception:
                        pass
        return health_ok, version

    def _check_health(self, svc: Dict[str, Any]) -> Optional[bool]:
        return self._probe_health_and_version(svc)[0]

    def _ensure_trading_prerequisites(self, svc: Dict[str, Any]) -> None:
        """
        For `trading_engine`, ensure MetaTrader 5 (`terminal64.exe`) is launched FIRST
        before starting `C:\\mt5-vps\\main.py`, preserving exact ordered boot nature.
        """
        if svc["service_id"] != "trading_engine":
            return
        mt5_running = False
        for p in psutil.process_iter(["name"]):
            try:
                if (p.info.get("name") or "").lower() == "terminal64.exe":
                    mt5_running = True
                    break
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        if mt5_running:
            return
        mt5_path = settings.MT5_PATH
        if not os.path.isfile(mt5_path):
            logger.warning("MT5 terminal64.exe not found at %s", mt5_path)
            return
        logger.info("Launching MetaTrader 5 FIRST for trading_engine: %s", mt5_path)
        core_model.add_service_log("trading_engine", "INFO", f"Launching MT5 terminal64.exe FIRST: {mt5_path}")
        try:
            subprocess.Popen([mt5_path], cwd=str(Path(mt5_path).parent))
            for _ in range(25):
                for p in psutil.process_iter(["name"]):
                    try:
                        if (p.info.get("name") or "").lower() == "terminal64.exe":
                            time.sleep(4)
                            return
                    except (psutil.NoSuchProcess, psutil.AccessDenied):
                        continue
                time.sleep(1)
        except Exception as exc:
            logger.error("Failed launching MT5: %s", exc)
            core_model.add_service_log("trading_engine", "ERROR", f"MT5 launch failed: {exc}")

    def _stop_trading_mt5(self) -> None:
        for proc in psutil.process_iter(["pid", "name"]):
            try:
                if (proc.info.get("name") or "").lower() == "terminal64.exe":
                    proc.terminate()
                    try:
                        proc.wait(timeout=6)
                    except psutil.TimeoutExpired:
                        proc.kill()
                    logger.info("Stopped MetaTrader 5 (terminal64.exe)")
                    core_model.add_service_log("trading_engine", "INFO", "Stopped MT5 terminal64.exe cleanly")
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue

    def start_service(self, service_id: str, enable_if_disabled: bool = False) -> Tuple[bool, str]:
        with self._lock:
            svc = core_model.get_service(service_id)
            if not svc:
                return False, f"Service '{service_id}' not found"
            if enable_if_disabled and not svc["enabled"]:
                core_model.update_service_runtime(service_id, enabled=True)
                svc["enabled"] = True

            # Check if already healthy or running
            health = self._check_health(svc)
            proc_obj = self._find_matching_process(svc)
            if health is True or proc_obj is not None:
                pid = proc_obj.pid if proc_obj else svc.get("pid")
                core_model.update_service_runtime(service_id, status="RUNNING", pid=pid, last_error=None)
                return True, f"{svc['display_name']} is already running (PID={pid})"

            if not os.path.isdir(svc["work_dir"]):
                msg = f"Working directory not found: {svc['work_dir']}"
                core_model.update_service_runtime(service_id, status="ERROR", last_error=msg)
                core_model.add_service_log(service_id, "ERROR", msg)
                return False, msg

            self._ensure_trading_prerequisites(svc)

            try:
                cmd_parts = shlex.split(svc["start_command"], posix=False)
                cmd_parts = [c.strip('"') for c in cmd_parts]
            except Exception:
                cmd_parts = svc["start_command"].split()

            log_path = self._service_log_path(service_id)
            logger.info("Starting service '%s' (priority=%s): %s", service_id, svc["priority_order"], svc["start_command"])
            core_model.add_service_log(service_id, "INFO", f"Starting service: {svc['start_command']}")
            try:
                log_fh = open(log_path, "a", encoding="utf-8", buffering=1)
                proc = subprocess.Popen(
                    cmd_parts,
                    cwd=svc["work_dir"],
                    creationflags=CREATE_NO_WINDOW,
                    stdout=log_fh,
                    stderr=subprocess.STDOUT,
                )
                self._procs[service_id] = proc
            except Exception as exc:
                msg = f"Failed to start {service_id}: {exc}"
                logger.error(msg)
                core_model.update_service_runtime(service_id, status="ERROR", pid=None, last_error=msg)
                core_model.add_service_log(service_id, "ERROR", msg)
                return False, msg

            now_iso = datetime.now(timezone.utc).isoformat()
            # Wait up to 12s for health endpoint if configured
            if svc.get("health_endpoint"):
                for _ in range(12):
                    if self._check_health(svc) is True:
                        core_model.update_service_runtime(
                            service_id, status="RUNNING", pid=proc.pid, last_started_at=now_iso, last_error=None
                        )
                        core_model.add_service_log(service_id, "INFO", f"Service healthy (PID={proc.pid})")
                        return True, f"Started {svc['display_name']} (PID={proc.pid})"
                    if proc.poll() is not None:
                        msg = f"Exited prematurely with code {proc.returncode}"
                        core_model.update_service_runtime(service_id, status="ERROR", pid=None, last_error=msg)
                        core_model.add_service_log(service_id, "ERROR", msg)
                        return False, msg
                    time.sleep(1)

            core_model.update_service_runtime(
                service_id, status="RUNNING", pid=proc.pid, last_started_at=now_iso, last_error=None
            )
            return True, f"Launched {svc['display_name']} (PID={proc.pid})"

    def stop_service(self, service_id: str, disable: bool = False) -> Tuple[bool, str]:
        with self._lock:
            svc = core_model.get_service(service_id)
            if not svc:
                return False, f"Service '{service_id}' not found"

            stopped_any = False
            proc_handle = self._procs.pop(service_id, None)
            if proc_handle is not None and proc_handle.poll() is None:
                try:
                    proc_handle.terminate()
                    proc_handle.wait(timeout=5)
                    stopped_any = True
                except Exception:
                    try:
                        proc_handle.kill()
                        stopped_any = True
                    except Exception:
                        pass

            # Also terminate any matching OS process (e.g. adopted from prior boot)
            for _ in range(3):
                p = self._find_matching_process(svc)
                if p is None:
                    break
                try:
                    p.terminate()
                    p.wait(timeout=4)
                    stopped_any = True
                except psutil.TimeoutExpired:
                    try:
                        p.kill()
                        stopped_any = True
                    except Exception:
                        break
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    break

            if service_id == "trading_engine":
                self._stop_trading_mt5()

            kwargs: Dict[str, Any] = {"status": "STOPPED", "pid": None}
            if disable:
                kwargs["enabled"] = False
            core_model.update_service_runtime(service_id, **kwargs)
            core_model.add_service_log(service_id, "INFO", "Service stopped cleanly")
            logger.info("Stopped service '%s' (stopped_any=%s)", service_id, stopped_any)
            return True, f"Stopped {svc['display_name']}"

    def restart_service(self, service_id: str) -> Tuple[bool, str]:
        self.stop_service(service_id, disable=False)
        time.sleep(1)
        return self.start_service(service_id, enable_if_disabled=True)

    def pull_and_restart_service(self, service_id: str) -> Tuple[bool, str]:
        """Run `git pull` in the service's work_dir, log output to terminal, and restart if pull succeeds."""
        svc = core_model.get_service(service_id)
        if not svc:
            return False, f"Service '{service_id}' not found"
        work_dir = str(svc.get("work_dir") or "").strip()
        if not work_dir or not os.path.isdir(work_dir):
            msg = f"Work directory not found: {work_dir}"
            core_model.add_service_log(service_id, "ERROR", msg)
            return False, msg
        if not os.path.isdir(os.path.join(work_dir, ".git")):
            msg = f"Not a git repository: {work_dir}"
            core_model.add_service_log(service_id, "ERROR", msg)
            return False, msg

        core_model.add_service_log(service_id, "INFO", f"$ git pull (in {work_dir})")
        logger.info("[%s] Running git pull in %s", service_id, work_dir)
        try:
            proc = subprocess.run(
                ["git", "pull", "--ff-only"],
                cwd=work_dir,
                capture_output=True,
                text=True,
                timeout=60,
                creationflags=CREATE_NO_WINDOW,
            )
        except Exception as exc:
            err = f"git pull error: {exc}"
            core_model.add_service_log(service_id, "ERROR", err)
            logger.error("[%s] %s", service_id, err)
            return False, err

        combined_lines = [
            ln.strip()
            for ln in ((proc.stdout or "") + "\n" + (proc.stderr or "")).splitlines()
            if ln.strip()
        ]
        for ln in combined_lines[:20]:
            lvl = "ERROR" if proc.returncode != 0 else "INFO"
            core_model.add_service_log(service_id, lvl, f"git: {ln}")
            logger.info("[%s] git: %s", service_id, ln)

        if proc.returncode != 0:
            err_detail = combined_lines[-1] if combined_lines else f"exit code {proc.returncode}"
            return False, f"Git pull failed ({err_detail})"

        summary = combined_lines[0] if combined_lines else "Already up to date."
        ok, msg = self.restart_service(service_id)
        return ok, f"Pulled ({summary}) & {msg}"

    def pull_and_restart_all(self) -> Tuple[bool, str]:
        """Pull & restart all registered services in ascending priority_order."""
        services = sorted(core_model.list_services(), key=lambda s: (s["priority_order"], s["service_id"]))
        if not services:
            return False, "No registered services found"
        results: List[str] = []
        all_ok = True
        for svc in services:
            sid = svc["service_id"]
            ok, msg = self.pull_and_restart_service(sid)
            if not ok:
                all_ok = False
            results.append(f"{sid}: {'OK' if ok else 'ERR'}")
        return all_ok, "All services processed (" + ", ".join(results) + ")"

    def ensure_ordered_services(self) -> None:
        """Start enabled services in ascending priority_order and auto-heal crashed ones."""
        services = sorted(core_model.list_services(), key=lambda s: (s["priority_order"], s["service_id"]))
        for svc in services:
            if not svc["enabled"]:
                continue
            sid = svc["service_id"]
            proc_obj = self._find_matching_process(svc)
            health = self._check_health(svc)
            is_alive = (proc_obj is not None) or (health is True)

            if is_alive:
                pid = proc_obj.pid if proc_obj else svc.get("pid")
                if svc["status"] != "RUNNING" or svc.get("pid") != pid:
                    core_model.update_service_runtime(sid, status="RUNNING", pid=pid, last_error=None)
                continue

            # Not running — start if auto_restart is enabled or if it has never been started yet
            if svc["auto_restart"] or svc["status"] == "STOPPED":
                if svc["status"] == "RUNNING":
                    logger.warning("Detected crashed service '%s'; auto-restarting...", sid)
                    core_model.add_service_log(sid, "WARN", "Process died unexpectedly — auto-restarting")
                self.start_service(sid)

    def stop_all_services_reverse(self) -> None:
        """Gracefully stop all running services in descending (reverse) priority_order."""
        services = sorted(core_model.list_services(), key=lambda s: (s["priority_order"], s["service_id"]), reverse=True)
        for svc in services:
            proc_obj = self._find_matching_process(svc)
            if proc_obj is not None or svc["status"] == "RUNNING":
                self.stop_service(svc["service_id"], disable=False)

    def _tail_service_file_logs(self, service_id: str, limit: int = 40) -> List[Dict[str, Any]]:
        path = self._service_log_path(service_id)
        if not path.is_file():
            return []
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()[-limit:]
            return [
                {
                    "source": "stdout",
                    "service_id": service_id,
                    "level": "ERROR" if ("error" in ln.lower() or "traceback" in ln.lower()) else "INFO",
                    "message": ln,
                    "timestamp": "",
                }
                for ln in lines
                if ln.strip()
            ]
        except Exception:
            return []

    def _compute_process_tree_rss_mb(self, proc_obj: Optional[psutil.Process], local_port: Optional[int]) -> Optional[float]:
        seen: Dict[int, psutil.Process] = {}
        if proc_obj is not None:
            try:
                if proc_obj.is_running():
                    seen[proc_obj.pid] = proc_obj
                for child in proc_obj.children(recursive=True):
                    if child.pid not in seen:
                        seen[child.pid] = child
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass
        if local_port and int(local_port) > 0:
            try:
                target_port = int(local_port)
                for conn in psutil.net_connections(kind="inet"):
                    if conn.status == psutil.CONN_LISTEN and conn.laddr and conn.laddr.port == target_port and conn.pid:
                        if conn.pid not in seen:
                            try:
                                seen[conn.pid] = psutil.Process(conn.pid)
                            except (psutil.NoSuchProcess, psutil.AccessDenied):
                                pass
            except (psutil.AccessDenied, Exception):
                pass
        if not seen:
            return None
        total_rss = 0
        for p in seen.values():
            try:
                total_rss += p.memory_info().rss
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        return round(total_rss / (1024 * 1024), 1)

    def get_all_services_snapshot(self) -> Dict[str, Any]:
        services = core_model.list_services()
        enriched: List[Dict[str, Any]] = []
        running_count = 0
        now = time.time()

        for svc in services:
            proc_obj = self._find_matching_process(svc)
            health, svc_version = self._probe_health_and_version(svc)
            is_running = (proc_obj is not None) or (health is True)

            pid = proc_obj.pid if proc_obj else (svc.get("pid") if is_running else None)
            ram_mb = self._compute_process_tree_rss_mb(proc_obj, svc.get("local_port")) if is_running else None
            uptime_sec = 0
            if proc_obj is not None:
                try:
                    uptime_sec = max(0, int(now - proc_obj.create_time()))
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    pass
            elif is_running and svc.get("last_started_at"):
                try:
                    dt = datetime.fromisoformat(str(svc["last_started_at"]).replace("Z", "+00:00"))
                    uptime_sec = max(0, int(now - dt.timestamp()))
                except Exception:
                    pass

            if is_running:
                running_count += 1
                runtime_status = "RUNNING"
            else:
                runtime_status = "DISABLED" if not svc["enabled"] else (svc["status"] if svc["status"] == "ERROR" else "STOPPED")

            enriched.append(
                {
                    **svc,
                    "runtime_status": runtime_status,
                    "pid": pid,
                    "ram_mb": ram_mb,
                    "memory_mb": ram_mb,
                    "uptime_seconds": uptime_sec,
                    "health_ok": health,
                    "version": svc_version,
                    "recent_logs": self._tail_service_file_logs(svc["service_id"], limit=15),
                }
            )

        return {
            "total_count": len(enriched),
            "enabled_count": sum(1 for s in enriched if s["enabled"]),
            "running_count": running_count,
            "services": enriched,
        }


supervisor_service = ServiceSupervisor()
