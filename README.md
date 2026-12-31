# Core-VPS (`v2.3.0`)

Standalone **Universal Personal VPS Core** for Windows 10/11 64-bit. Decouples laptop hardware/power/lid/RTC/sleep supervision from individual applications so one universal supervisor hosts:
- `trading_engine` (`C:\mt5-vps`, Priority `1`, Port `5000`, **Default ON**, configurable)
- `ponnostack_agent` (`C:\ponnostack-agent`, Priority `10`, Port `5060`, **Default OFF**, configurable)
- `ponnostack_store_agent` (`C:\ponnostack-store-agent`, Priority `20`, Port `5070`, **Default OFF**, configurable)

## Changelog
- **`v2.3.0` (Feature — Configurable Boot Default Toggle + Premium Bento Control Plane UI):**
  - Persisted `default_enabled` in SQLite (`services_registry.default_enabled` with automatic migration) and added `POST /api/core/services/{service_id}/default-policy` (`{"default_enabled": true|false}`) so each agent's Boot Default (ON/OFF) can be toggled anytime from the dashboard or API without disturbing running processes.
  - Redesigned `dashboard/index.html` with a Dribbble/Behance-inspired Light Glass Bento aesthetic (`Plus Jakarta Sans` + `JetBrains Mono`), animated circular Battery gauge, live CPU/RAM bars, Wi-Fi signal bars, shimmer skeleton loaders, per-agent Boot Default animated toggle switches with inline spinners, row-level busy shimmer, spring toast notification stack, instant log search & Copy/Focus shortcuts, and frosted-glass modal.
- **`v2.2.0` (Feature — Per-Agent Default Startup Policy & Manual Start/Stop Control):**
  - Added hardcoded Default Startup Policy (`default_enabled`): `trading_engine` (`mt5-vps`) defaults to `True` (auto-starts on boot/restart), while `ponnostack_agent` and `ponnostack_store_agent` default to `False` (remain `STOPPED` until manually started, and reset to `STOPPED` on next Core-VPS or laptop restart).
  - Exposed `"default_enabled": true|false` on every service object in `GET /api/core/snapshot` (`data.services.services[]`) and returned full enriched service snapshots from `POST /api/core/services/{service_id}/start` and `/stop` (supporting both canonical underscore IDs and hyphenated aliases).
  - Upgraded process matching and termination to track dedicated `local_port` listeners and terminate child process trees cleanly without disturbing any other agent (especially `trading_engine`).
- **`v2.1.0` (Feature — Custom AM/PM Schedule + Live Sleep/Wake Countdown):**
  - Added customizable `schedule_start_min` / `schedule_end_min` columns in `core_vps.db` (`vps_state`, default `10:00 AM–10:00 PM BDT`), `POST /api/core/schedule`, and full daytime + overnight/midnight-crossing window support (`12:00 PM–12:00 AM`, etc.) in `models/core_model.py` & `sentinel.py`.
  - Added Schedule Control bar in `dashboard/index.html` with a live 1-second ticking **`Sleeping in HHh MMm SSs`** / **`Waking in HHh MMm SSs`** countdown (or `24/7 Active · No Scheduled Sleep`) plus a collapsible **`Edit Schedule ▾`** AM/PM picker with quick presets.
- **`v2.0.0` (Major Release — 1-Click `Pull & Restart` + Terminal Logging):**
  - Added `supervisor_service.pull_and_restart_service()` & `pull_and_restart_all()` (`POST /api/core/services/{service_id|all}/pull_restart`) running `git pull --ff-only` inside each agent's `work_dir`, streaming git output directly to the Core-VPS Dashboard Terminal (`service_logs` + `core_log_buffer`), and cleanly restarting the service.
  - Added **`Pull & Restart`** buttons on every agent row and **`Pull & Restart All`** on the Managed Services header with loading spinners and immediate terminal log refresh (`dashboard/index.html`).

## Hardware & Power Guarantees
- Hidden background execution via Windows Task Scheduler (`pythonw.exe`, Highest privileges, `AllowStartIfOnBatteries=True`, `DontStopIfGoingOnBatteries=True`, `WakeToRun=True`).
- `Win32 GUID_LIDSWITCH_STATE_CHANGE` listener + persistent `lid_state`.
- `ES_CONTINUOUS | ES_SYSTEM_REQUIRED` wake lock (prevents unattended sleep with Lid closed).
- Power-plan locks (`LIDACTION=0`, `UNATTENDSLEEP=0`, `standby=0`, `RTCWAKE=1` on AC & DC) + Lenovo `\\.\EnergyDrv` Battery Conservation Mode.
- Power outage handler: 5s debounce -> reverse-priority stop of running agents -> S3 Deep Sleep with 5-minute hardware RTC Wake Timer (`SetWaitableTimer fResume=True`) -> 30s anti-flash cooldown -> AC recovery (`netsh wlan connect`, TCP check, ordered priority restart).
- Schedule modes: `SCHEDULED_10_22` (10:00 AM–10:00 PM BDT) and `FULL_24_7`.

## API & Dashboard (`http://127.0.0.1:5050`)
- `GET /dashboard` — Standalone Tailwind CSS Light-Mode control plane
- `GET /api/core/health` — Core health check
- `GET /api/core/snapshot` — Hardware telemetry, sentinel uptime, downtime logs, registered services, and recent logs
- `POST /api/core/mode` — Switch `SCHEDULED_10_22` / `FULL_24_7`
- `GET /api/core/services` — List registered services/agents
- `POST /api/core/services` — Register or update an agent without editing Core code
- `POST /api/core/services/{service_id}/{start|stop|restart}` — Lifecycle control
- `GET /api/core/logs` — Filterable centralized logs (`source`, `level`, `limit`)

## Adding Future PonnoStack / Custom Agents
Register via `POST /api/core/services` or click **+ Register Agent** on `/dashboard`:
```json
{
  "service_id": "ponnostack_marketing",
  "display_name": "PonnoStack Marketing Agent",
  "owner_app": "ponnostack",
  "work_dir": "C:\\ponnostack-marketing",
  "start_command": "C:\\ponnostack-marketing\\venv\\Scripts\\pythonw.exe main.py",
  "process_match": "ponnostack-marketing",
  "local_port": 5060,
  "health_endpoint": "http://127.0.0.1:5060/health",
  "priority_order": 10,
  "schedule_policy": "FOLLOW_VPS_MODE",
  "auto_restart": true,
  "enabled": true
}
```

## Release Log
- **`v1.0.1`**: Fixed per-agent RAM measurement to sum full recursive process-tree RSS (plus any listening PID on `local_port`, deduplicated by `pid`) instead of only the Windows `venv` stub process.
- **`v1.0.0`**: Initial standalone Universal Personal VPS Core (`0.0.0.0:5050` LAN access + Private firewall rule, per-agent live version probing, Tailwind Light-Mode institutional dashboard with action spinners, Win32 lid/power/S3 RTC sentinel, and automatic `C:\mt5-vps\.env` fallback).
