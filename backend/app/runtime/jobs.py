"""Lightweight thread-safe background job runner with live progress & double-click dedup.

Used so heavy dashboard actions (Backfill Data, Train Model, Train All Bots, Run AI Scan)
respond in < 50ms immediately, prevent duplicate concurrent runs, and report live progress
percentage + stage via GET /api/jobs and GET /api/jobs/{job_id}.
"""

from __future__ import annotations

from datetime import datetime, timezone
import threading
import time
from typing import Any, Callable
import uuid

from app.observability.logging import record_system_log, redact_text

MAX_STORED_JOBS = 50

_jobs_lock = threading.Lock()
_jobs: dict[str, dict[str, Any]] = {}
_job_order: list[str] = []


def reset_jobs() -> None:
    """Clear stored job history (used in tests)."""
    with _jobs_lock:
        _jobs.clear()
        _job_order.clear()


def _utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _snapshot(job: dict[str, Any]) -> dict[str, Any]:
    return dict(job)


def get_job(job_id: str) -> dict[str, Any] | None:
    with _jobs_lock:
        j = _jobs.get(job_id)
        return _snapshot(j) if j is not None else None


def list_jobs(limit: int = 20) -> list[dict[str, Any]]:
    with _jobs_lock:
        ids = list(reversed(_job_order[-max(1, min(int(limit), MAX_STORED_JOBS)) :]))
        return [_snapshot(_jobs[jid]) for jid in ids if jid in _jobs]


def start_background_job(
    *,
    kind: str,
    label: str,
    runner: Callable[[Callable[[int, str], None]], dict[str, Any]],
    dedup_running: bool = True,
    on_complete: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """Start a daemon background job immediately (< 5ms) with double-click deduplication.

    If a job of the same `kind` is already queued/running and `dedup_running=True`, returns
    the existing active job snapshot with `deduplicated=True` instead of spawning a duplicate.
    """
    norm_kind = kind.strip().lower()
    with _jobs_lock:
        if dedup_running:
            for jid in reversed(_job_order):
                existing = _jobs.get(jid)
                if existing and existing["kind"] == norm_kind and existing["status"] in ("queued", "running"):
                    snap = _snapshot(existing)
                    snap["deduplicated"] = True
                    return snap

        job_id = f"job_{norm_kind}_{uuid.uuid4().hex[:10]}"
        now_iso = _utc_iso()
        job: dict[str, Any] = {
            "job_id": job_id,
            "kind": norm_kind,
            "label": label,
            "status": "queued",
            "progress_pct": 5,
            "stage": "Queued...",
            "started_at": now_iso,
            "updated_at": now_iso,
            "finished_at": None,
            "duration_ms": None,
            "result": None,
            "error": None,
            "deduplicated": False,
        }
        _jobs[job_id] = job
        _job_order.append(job_id)
        while len(_job_order) > MAX_STORED_JOBS:
            oldest = _job_order.pop(0)
            _jobs.pop(oldest, None)
        initial_snap = _snapshot(job)

    def _progress(pct: int, stage: str) -> None:
        clamped = max(0, min(99, int(pct)))
        with _jobs_lock:
            cur = _jobs.get(job_id)
            if cur is not None and cur["status"] in ("queued", "running"):
                cur["status"] = "running"
                cur["progress_pct"] = clamped
                cur["stage"] = stage
                cur["updated_at"] = _utc_iso()

    def _worker() -> None:
        t0 = time.monotonic()
        with _jobs_lock:
            cur = _jobs.get(job_id)
            if cur is not None:
                cur["status"] = "running"
                cur["progress_pct"] = max(10, int(cur["progress_pct"]))
                cur["stage"] = "Starting..."
                cur["updated_at"] = _utc_iso()
        try:
            res = runner(_progress)
            dur_ms = round((time.monotonic() - t0) * 1000.0, 1)
            if on_complete is not None:
                try:
                    on_complete()
                except Exception:
                    pass
            with _jobs_lock:
                cur = _jobs.get(job_id)
                if cur is not None:
                    cur["status"] = "completed"
                    cur["progress_pct"] = 100
                    cur["stage"] = "Completed"
                    cur["result"] = res
                    cur["finished_at"] = _utc_iso()
                    cur["updated_at"] = cur["finished_at"]
                    cur["duration_ms"] = dur_ms
        except Exception as exc:
            dur_ms = round((time.monotonic() - t0) * 1000.0, 1)
            safe_err = redact_text(str(exc))
            record_system_log(None, "ERROR", "jobs", f"Background job {job_id} ({norm_kind}) failed: {safe_err}")
            with _jobs_lock:
                cur = _jobs.get(job_id)
                if cur is not None:
                    cur["status"] = "failed"
                    cur["stage"] = "Failed"
                    cur["error"] = safe_err
                    cur["finished_at"] = _utc_iso()
                    cur["updated_at"] = cur["finished_at"]
                    cur["duration_ms"] = dur_ms

    thread = threading.Thread(target=_worker, name=f"aegis-bg-{job_id}", daemon=True)
    thread.start()
    return initial_snap
