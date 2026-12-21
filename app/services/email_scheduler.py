"""
app/services/email_scheduler.py
================================
Background thread that fires scheduled report-generation + email jobs and
monthly net worth email jobs once per day.

Design
------
* Starts a single daemon thread on application startup.
* Wakes every 30 minutes and checks whether any scheduled job is due today.
* Tracks last-run dates in a small JSON sidecar file so it never fires twice
  on the same calendar day for the same schedule.
* All errors are logged — a failure to send one email never prevents others
  from being attempted.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from datetime import date, datetime
from pathlib import Path
from typing import Any

import settings

logger = logging.getLogger(__name__)

_LAST_RUN_FILE = settings.data_path("data", "email_scheduler_last_run.json")
_CHECK_INTERVAL_SECONDS = 30 * 60   # wake up every 30 minutes
_stop_event = threading.Event()
_thread: threading.Thread | None = None


# ---------------------------------------------------------------------------
# Last-run persistence
# ---------------------------------------------------------------------------

def _load_last_run() -> dict[str, str]:
    """Return {schedule_key: iso_date_string} of the last time each job ran."""
    try:
        if Path(_LAST_RUN_FILE).exists():
            with open(_LAST_RUN_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception as exc:
        logger.warning("email_scheduler: could not load last-run file: %s", exc)
    return {}


def _save_last_run(last_run: dict[str, str]) -> None:
    try:
        Path(_LAST_RUN_FILE).parent.mkdir(parents=True, exist_ok=True)
        with open(_LAST_RUN_FILE, "w", encoding="utf-8") as f:
            json.dump(last_run, f, indent=2)
    except Exception as exc:
        logger.warning("email_scheduler: could not save last-run file: %s", exc)


# ---------------------------------------------------------------------------
# Schedule evaluation helpers
# ---------------------------------------------------------------------------

def _is_due(schedule: dict[str, Any], today: date, last_run_date: date | None) -> bool:
    """Return True when *schedule* should fire today and hasn't yet."""
    if not schedule.get("enabled", False):
        return False
    if last_run_date == today:
        return False   # already ran today

    frequency = schedule.get("frequency", "monthly")
    day = int(schedule.get("day_of_month", 1))

    if frequency == "monthly":
        return today.day == day
    if frequency == "quarterly":
        return today.month in (1, 4, 7, 10) and today.day == day
    if frequency == "annually":
        return today.month == 1 and today.day == day
    if frequency == "weekly":
        return today.weekday() == 0  # Monday
    return False


# ---------------------------------------------------------------------------
# Worker loop
# ---------------------------------------------------------------------------

def _run_once() -> None:
    """Check all schedules and fire any that are due today."""
    from app.services import reports_service   # late import to avoid circular

    today = date.today()
    last_run = _load_last_run()
    changed = False

    # ── PDF report schedules ──────────────────────────────────────────────
    for sched in reports_service.list_schedules():
        if not sched.get("email_on_generate"):
            continue
        recipients = sched.get("recipients", [])
        if not recipients:
            continue

        key = f"report:{sched['template_id']}:{sched['frequency']}"
        lr_str = last_run.get(key)
        lr_date = date.fromisoformat(lr_str) if lr_str else None

        if not _is_due(sched, today, lr_date):
            continue

        logger.info("email_scheduler: firing PDF report schedule %s", key)
        try:
            result = reports_service.generate_and_email_report(sched)
            logger.info("email_scheduler: sent %s → %s", result.get("filename"), recipients)
            last_run[key] = today.isoformat()
            changed = True
        except Exception as exc:
            logger.error("email_scheduler: PDF report schedule %s failed: %s", key, exc, exc_info=True)

    # ── Monthly net worth email ───────────────────────────────────────────
    nw_sched = reports_service.get_networth_email_schedule()
    if nw_sched.get("enabled") and nw_sched.get("recipients"):
        key = "networth:monthly"
        lr_str = last_run.get(key)
        lr_date = date.fromisoformat(lr_str) if lr_str else None
        day = int(nw_sched.get("day_of_month", 1))

        if today.day == day and lr_date != today:
            logger.info("email_scheduler: firing monthly net worth email")
            try:
                result = reports_service.send_monthly_networth_email(
                    recipients=nw_sched["recipients"],
                    note=nw_sched.get("note", ""),
                )
                logger.info("email_scheduler: net worth email sent → %s", nw_sched["recipients"])
                last_run[key] = today.isoformat()
                changed = True
            except Exception as exc:
                logger.error("email_scheduler: net worth email failed: %s", exc, exc_info=True)

    if changed:
        _save_last_run(last_run)


def _scheduler_loop() -> None:
    logger.info("email_scheduler: background thread started (interval=%ds)", _CHECK_INTERVAL_SECONDS)
    while not _stop_event.is_set():
        try:
            _run_once()
        except Exception as exc:
            logger.error("email_scheduler: unexpected error in _run_once: %s", exc, exc_info=True)
        _stop_event.wait(timeout=_CHECK_INTERVAL_SECONDS)
    logger.info("email_scheduler: background thread stopped")


# ---------------------------------------------------------------------------
# Public start / stop API
# ---------------------------------------------------------------------------

def start() -> None:
    """Start the email scheduler daemon thread (idempotent)."""
    global _thread
    if _thread and _thread.is_alive():
        return
    _stop_event.clear()
    _thread = threading.Thread(target=_scheduler_loop, name="email-scheduler", daemon=True)
    _thread.start()


def stop() -> None:
    """Signal the scheduler to stop and wait for it to exit (up to 5 s)."""
    _stop_event.set()
    if _thread:
        _thread.join(timeout=5.0)
