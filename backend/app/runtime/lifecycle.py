"""Phase 2 & 5: Container Boot / Restart Diagnostics.

Distinguishes clean deploys (`clean_shutdown`) from unexpected crashes / EC2 OOM kills
(previous heartbeat left in `running` state), records boot ID, PID, memory headroom,
and unexpected restart count in PostgreSQL (`RuntimeHeartbeat` + `SystemLog`).
"""

from __future__ import annotations

from datetime import datetime, timezone
import os
from pathlib import Path
import threading
from typing import Any
import uuid

from sqlalchemy.orm import Session

from app.db.models import RuntimeHeartbeat
from app.observability.alerts import dispatch_alert
from app.observability.logging import record_system_log

LIFECYCLE_WORKER_NAME = "app_lifecycle"

_boot_lock = threading.Lock()
_boot_info: dict[str, Any] = {
    "boot_id": None,
    "started_at_utc": None,
    "pid": os.getpid(),
    "previous_shutdown_clean": True,
    "unexpected_restart_detected": False,
    "total_boots": 0,
    "memory_summary": None,
}


def get_lifecycle_diagnostics() -> dict[str, Any]:
    with _boot_lock:
        info = dict(_boot_info)
    if info.get("started_at_utc"):
        try:
            started = datetime.fromisoformat(str(info["started_at_utc"]))
            info["uptime_seconds"] = max(0, int((datetime.now(timezone.utc) - started).total_seconds()))
        except Exception:
            info["uptime_seconds"] = 0
    return info


def _read_mem_summary() -> str:
    meminfo = Path("/proc/meminfo")
    if not meminfo.is_file():
        return "host_non_linux"
    try:
        vals: dict[str, int] = {}
        for line in meminfo.read_text(encoding="utf-8").splitlines():
            parts = line.split(":")
            if len(parts) == 2:
                tok = parts[1].strip().split()[0]
                if tok.isdigit():
                    vals[parts[0].strip()] = int(tok)
        tot = vals.get("MemTotal", 0) // 1024
        avail = vals.get("MemAvailable", vals.get("MemFree", 0)) // 1024
        if tot > 0:
            return f"{avail}MB/{tot}MB free"
    except Exception:
        pass
    return "unknown"


def record_app_startup(session: Session) -> dict[str, Any]:
    """Record process boot and detect whether previous shutdown was clean or an unexpected crash/OOM."""
    now = datetime.now(timezone.utc)
    boot_id = uuid.uuid4().hex[:12]
    mem_summary = _read_mem_summary()

    hb = session.get(RuntimeHeartbeat, LIFECYCLE_WORKER_NAME)
    prev_clean = True
    unexpected = False
    if hb is None:
        hb = RuntimeHeartbeat(
            worker_name=LIFECYCLE_WORKER_NAME,
            status="running",
            last_heartbeat_at=now,
            last_decision="CLEAN_START",
            cycle_count=1,
            last_error=None,
        )
        session.add(hb)
    else:
        prev_status = (hb.status or "").strip().lower()
        if prev_status == "running":
            prev_clean = False
            unexpected = True
        hb.status = "running"
        hb.last_heartbeat_at = now
        hb.cycle_count = int(hb.cycle_count or 0) + 1
        hb.last_decision = "CRASH_RESTART" if unexpected else "CLEAN_START"
        if unexpected:
            hb.last_error = (
                f"Previous process did not shut down cleanly before boot {boot_id} "
                f"(possible OOM kill / exit 137 or crash; mem={mem_summary})."
            )
    session.commit()

    with _boot_lock:
        _boot_info.update(
            {
                "boot_id": boot_id,
                "started_at_utc": now.isoformat(),
                "pid": os.getpid(),
                "previous_shutdown_clean": prev_clean,
                "unexpected_restart_detected": unexpected,
                "total_boots": int(hb.cycle_count),
                "memory_summary": mem_summary,
            }
        )

    if unexpected:
        msg = (
            f"Unexpected backend restart detected (boot #{hb.cycle_count}, id={boot_id}, mem={mem_summary}). "
            f"Previous process exited without clean shutdown — inspect `docker inspect` OOMKilled & dmesg."
        )
        record_system_log(session, "WARNING", "lifecycle", msg)
        dispatch_alert(session, "WARNING", "unexpected_restart", msg)
    else:
        record_system_log(
            session,
            "INFO",
            "lifecycle",
            f"Backend started cleanly (boot #{hb.cycle_count}, id={boot_id}, mem={mem_summary}).",
        )
    return get_lifecycle_diagnostics()


def record_app_clean_shutdown(session: Session) -> None:
    """Mark clean shutdown so next boot knows the process was stopped intentionally (deploy/restart)."""
    hb = session.get(RuntimeHeartbeat, LIFECYCLE_WORKER_NAME)
    now = datetime.now(timezone.utc)
    if hb is not None:
        hb.status = "clean_shutdown"
        hb.last_heartbeat_at = now
        session.commit()
    record_system_log(session, "INFO", "lifecycle", "Backend shutting down cleanly.")
