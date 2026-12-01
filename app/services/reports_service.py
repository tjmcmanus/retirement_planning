"""Reports & PDF Export service for retirement planning.

Provides report template management, asynchronous PDF report generation
with background job progress tracking, report history, printable
expense & healthcare data extraction, HTML preview, and schedule persistence.
"""
from __future__ import annotations

import json
import logging
import os
import re
from datetime import datetime
from pathlib import Path
from typing import Any

import settings
from config import get_config_manager
from components.reporting import ReportBuilder, get_template_manager
from app.services import jobs

logger = logging.getLogger(__name__)


def _get_reports_dir() -> Path:
    """Return directory where PDF reports are stored."""
    rep_dir = Path(settings.data_path("generated_reports"))
    rep_dir.mkdir(parents=True, exist_ok=True)
    return rep_dir


def list_templates() -> list[dict[str, Any]]:
    """List available report templates."""
    try:
        mgr = get_template_manager()
        return mgr.list_templates()
    except Exception as e:
        logger.exception("Error listing report templates: %s", e)
        return []


def get_template_details(template_id: str) -> dict[str, Any] | None:
    """Get full template config with sections."""
    try:
        mgr = get_template_manager()
        tpl = mgr.get_template(template_id)
        if not tpl:
            return None
        return tpl.to_dict()
    except Exception as e:
        logger.exception("Error getting template %s: %s", template_id, e)
        return None


def _sanitize_filename(name: str) -> str:
    """Sanitize string for safe filenames."""
    clean = re.sub(r"[^\w\-.]", "_", name.strip())
    if not clean.lower().endswith(".pdf"):
        clean += ".pdf"
    return clean


def start_report_generation_job(payload: dict[str, Any]) -> str:
    """Start background job to generate PDF report."""
    template_id = payload.get("template_id", "comprehensive")
    custom_title = payload.get("title")
    prepared_for = payload.get("prepared_for")
    filename = payload.get("filename")
    section_overrides = payload.get("sections", {})  # {section_id: bool}

    if not filename:
        slug = re.sub(r"\W+", "_", (custom_title or template_id).lower()).strip("_")
        filename = f"{slug}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.pdf"
    filename = _sanitize_filename(filename)

    out_dir = _get_reports_dir()
    output_path = out_dir / filename

    def _worker(update_progress):
        update_progress(5, "Loading report template...")
        builder = ReportBuilder(template_id)

        # Apply custom title if provided
        if custom_title:
            builder.data["report_title"] = custom_title

        update_progress(8, "Applying section configuration...")
        # Apply section overrides
        if section_overrides:
            for sec in builder.template.sections:
                sec_id = sec.get("section_id")
                if sec_id in section_overrides:
                    sec["enabled"] = bool(section_overrides[sec_id])

        enabled_sections = builder.template.get_enabled_sections()
        total = len(enabled_sections)
        update_progress(10, f"Collecting data for {total} sections...")

        def _progress_cb(msg: str, frac: float):
            # Scale ReportBuilder progress (0.0–1.0) into 10%–95%
            pct = int((0.10 + (frac * 0.85)) * 100)
            update_progress(pct, msg)

        res_path = builder.generate_report(
            output_path=str(output_path),
            prepared_for=prepared_for if prepared_for else None,
            progress_callback=_progress_cb,
        )

        file_size_kb = os.path.getsize(res_path) / 1024
        update_progress(100, f"Report saved — {filename} ({file_size_kb:.1f} KB)")
        return {
            "filename": filename,
            "path": str(res_path),
            "size_kb": round(file_size_kb, 1),
            "generated_at": datetime.now().isoformat(),
        }

    job_id = jobs.submit_job("report_generation", _worker)
    return job_id


def list_report_history() -> list[dict[str, Any]]:
    """List all generated PDF reports."""
    rep_dir = _get_reports_dir()
    if not rep_dir.exists():
        return []

    pdf_files = list(rep_dir.glob("*.pdf"))
    pdf_files.sort(key=lambda x: x.stat().st_mtime, reverse=True)

    results = []
    for f in pdf_files:
        try:
            st = f.stat()
            results.append({
                "filename": f.name,
                "size_kb": round(st.st_size / 1024, 1),
                "modified_at": datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M"),
                "timestamp": st.st_mtime,
            })
        except Exception as e:
            logger.warning("Could not stat report %s: %s", f, e)

    return results


def get_report_file_path(filename: str) -> Path | None:
    """Get absolute path to a generated report if it exists and is secure."""
    sanitized = _sanitize_filename(filename)
    rep_dir = _get_reports_dir()
    target = (rep_dir / sanitized).resolve()
    if target.is_relative_to(rep_dir.resolve()) and target.is_file():
        return target
    return None


def delete_report(filename: str) -> bool:
    """Delete a generated PDF report."""
    target = get_report_file_path(filename)
    if target and target.exists():
        target.unlink()
        return True
    return False


def clear_all_reports() -> int:
    """Delete all generated PDF reports."""
    rep_dir = _get_reports_dir()
    if not rep_dir.exists():
        return 0
    count = 0
    for f in rep_dir.glob("*.pdf"):
        try:
            f.unlink()
            count += 1
        except Exception as e:
            logger.warning("Failed to delete %s: %s", f, e)
    return count


def get_expense_healthcare_data() -> dict[str, Any]:
    """Extract live configuration for the Expense & Healthcare printable summary."""
    cfg = get_config_manager()

    p1_name = cfg.get("personal_info", "person1_name", "Person 1")
    p2_name = cfg.get("personal_info", "person2_name", "Person 2")
    p1_bd = cfg.get("personal_info", "person1_birth_date", "1966-01-01")
    p2_bd = cfg.get("personal_info", "person2_birth_date", "1967-01-01")
    p1_ret = cfg.get("personal_info", "person1_retirement_date", "2026-01-01")
    p2_ret = cfg.get("personal_info", "person2_retirement_date", "2027-01-01")
    state = cfg.get("personal_info", "retirement_state", "")
    is_single = cfg.get("personal_info", "is_single_person", False)

    living = cfg.get_section("expenses").get("living_expenses", {})
    entertain = cfg.get_section("expenses").get("entertainment_expenses", {})
    fin = cfg.get_section("financial_assumptions")
    hc = cfg.get_section("healthcare")
    char = cfg.get_section("charitable_giving")
    ss = cfg.get_section("social_security")

    def _calc_age_yr(ret_date: str, birth_date: str):
        try:
            by = int(birth_date.split("-")[0])
            ry = int(ret_date.split("-")[0])
            return ry - by, ry
        except Exception:
            return 65, 2031

    p1_ret_age, p1_ret_yr = _calc_age_yr(p1_ret, p1_bd)
    p2_ret_age, p2_ret_yr = _calc_age_yr(p2_ret, p2_bd)

    p1_med_age = hc.get("person1_medicare_start_age", 65)
    p2_med_age = hc.get("person2_medicare_start_age", 65)
    p1_birth_yr = int(p1_bd.split("-")[0]) if "-" in str(p1_bd) else 1966
    p2_birth_yr = int(p2_bd.split("-")[0]) if "-" in str(p2_bd) else 1967
    p1_med_yr = p1_birth_yr + p1_med_age
    p2_med_yr = p2_birth_yr + p2_med_age

    living_items = [
        {"category": k.replace("_", " ").title(), "amount": float(v)}
        for k, v in living.items()
        if isinstance(v, (int, float)) and v > 0
    ]
    entertain_items = [
        {"category": k.replace("_", " ").title(), "amount": float(v)}
        for k, v in entertain.items()
        if isinstance(v, (int, float)) and v > 0
    ]

    total_living = sum(item["amount"] for item in living_items)
    total_entertain = sum(item["amount"] for item in entertain_items)

    return {
        "personal": {
            "p1_name": p1_name,
            "p2_name": p2_name,
            "is_single": is_single,
            "state": state,
            "p1_ret_age": p1_ret_age,
            "p1_ret_yr": p1_ret_yr,
            "p2_ret_age": p2_ret_age,
            "p2_ret_yr": p2_ret_yr,
            "p1_med_age": p1_med_age,
            "p1_med_yr": p1_med_yr,
            "p2_med_age": p2_med_age,
            "p2_med_yr": p2_med_yr,
        },
        "financial": {
            "expected_annual_expenses": float(fin.get("expected_annual_expenses", 80_000)),
            "expense_inflation_rate": float(fin.get("expense_inflation_rate", 3.0)),
            "expected_rate_of_return": float(fin.get("expected_rate_of_return", 6.0)),
            "years_of_expenses_in_cash": float(fin.get("years_of_expenses_in_cash", 2)),
            "accumulation_cash_buffer_months": int(fin.get("accumulation_cash_buffer_months", 6)),
        },
        "living_expenses": living_items,
        "total_living": total_living,
        "entertainment_expenses": entertain_items,
        "total_entertainment": total_entertain,
        "healthcare": {
            "p1_pre_medicare_annual": float(hc.get("person1_pre_medicare_annual", 0)),
            "p2_pre_medicare_annual": float(hc.get("person2_pre_medicare_annual", 0)),
            "p1_medicare_supplement_annual": float(hc.get("person1_medicare_supplement_annual", 0)),
            "p2_medicare_supplement_annual": float(hc.get("person2_medicare_supplement_annual", 0)),
            "p1_out_of_pocket_annual": float(hc.get("person1_out_of_pocket_annual", 0)),
            "p2_out_of_pocket_annual": float(hc.get("person2_out_of_pocket_annual", 0)),
            "annual_inflation": float(hc.get("healthcare_inflation_rate", 5.0)),
        },
        "charitable": {
            "annual_giving": float(char.get("annual_giving_amount", 0)),
            "qcd_eligible": char.get("use_qcd", False),
        },
        "social_security": {
            "p1_amount": float(ss.get("person1_expected_benefit", 0)),
            "p1_age": int(ss.get("person1_start_age", 67)),
            "p2_amount": float(ss.get("person2_expected_benefit", 0)),
            "p2_age": int(ss.get("person2_start_age", 67)),
        },
    }


# ---------------------------------------------------------------------------
# HTML Preview (2.6)
# ---------------------------------------------------------------------------

def generate_report_preview(payload: dict[str, Any]) -> dict[str, Any]:
    """Generate a lightweight HTML preview of the report structure.

    Returns ``{"html": "<html>…</html>"}`` showing section titles,
    enabled/disabled state, and a data-availability summary — without
    running the full PDF pipeline.
    """
    template_id = payload.get("template_id", "comprehensive")
    custom_title = payload.get("title")
    prepared_for = payload.get("prepared_for")
    section_overrides = payload.get("sections", {})

    try:
        mgr = get_template_manager()
        tpl = mgr.get_template(template_id)
        if not tpl:
            return {"html": "<p>Template not found.</p>"}

        title = custom_title or tpl.name
        prepared_line = f"Prepared for: <strong>{prepared_for}</strong><br>" if prepared_for else ""
        generated = datetime.now().strftime("%B %d, %Y")

        sections_html = ""
        enabled_count = 0
        for idx, sec in enumerate(tpl.sections, 1):
            sec_id = sec.get("section_id", "")
            sec_title = sec.get("title", sec_id)
            sec_desc = sec.get("description", "")

            # Respect overrides from the UI
            if sec_id in section_overrides:
                enabled = bool(section_overrides[sec_id])
            else:
                enabled = sec.get("enabled", True)

            if enabled:
                enabled_count += 1
                badge = '<span style="background:#e8f0fe;color:#3b82d4;padding:1px 7px;border-radius:10px;font-size:11px;font-weight:600;">Included</span>'
            else:
                badge = '<span style="background:#f3f4f6;color:#6b7280;padding:1px 7px;border-radius:10px;font-size:11px;">Skipped</span>'

            desc_row = f'<div style="font-size:11.5px;color:#57606a;margin-top:3px;">{sec_desc}</div>' if sec_desc else ""
            sections_html += f"""
            <tr style="{'background:#f9fafb;' if idx % 2 == 0 else ''}">
              <td style="padding:6px 10px;color:#57606a;font-size:12px;white-space:nowrap;">§ {idx}</td>
              <td style="padding:6px 10px;font-weight:{'600' if enabled else '400'};color:{'#1f2328' if enabled else '#9ca3af'};">
                {sec_title}{desc_row}
              </td>
              <td style="padding:6px 10px;text-align:right;">{badge}</td>
            </tr>"""

        html = f"""
<div style="font-family:-apple-system,'Segoe UI',system-ui,sans-serif;font-size:13.5px;line-height:1.6;color:#1f2328;max-width:720px;margin:0 auto;">
  <div style="border-bottom:2px solid #e5e7eb;padding-bottom:12px;margin-bottom:20px;">
    <h1 style="font-size:18px;font-weight:700;margin:0 0 4px 0;">{title}</h1>
    <div style="font-size:11.5px;color:#57606a;">
      {prepared_line}
      Template: <strong>{tpl.name}</strong> &nbsp;·&nbsp;
      {enabled_count} of {len(tpl.sections)} sections included &nbsp;·&nbsp;
      ~{max(2, enabled_count * 2)} est. pages &nbsp;·&nbsp;
      Preview generated {generated}
    </div>
  </div>

  <table style="width:100%;border-collapse:collapse;border:1px solid #e5e7eb;border-radius:6px;overflow:hidden;">
    <thead>
      <tr style="background:#f7f8fa;">
        <th style="padding:7px 10px;text-align:left;font-size:10.5px;text-transform:uppercase;letter-spacing:.04em;color:#57606a;font-weight:600;">#</th>
        <th style="padding:7px 10px;text-align:left;font-size:10.5px;text-transform:uppercase;letter-spacing:.04em;color:#57606a;font-weight:600;">Section</th>
        <th style="padding:7px 10px;text-align:right;font-size:10.5px;text-transform:uppercase;letter-spacing:.04em;color:#57606a;font-weight:600;">Status</th>
      </tr>
    </thead>
    <tbody>{sections_html}</tbody>
  </table>

  <p style="margin-top:14px;font-size:11.5px;color:#57606a;">
    <strong>Note:</strong> This preview shows report structure only.
    The generated PDF will include full financial data, charts, and analysis based on your current portfolio and configuration.
  </p>
</div>"""
        return {"html": html}

    except Exception as exc:
        logger.exception("Report preview failed: %s", exc)
        return {"html": f"<p style='color:red;'>Preview error: {exc}</p>"}


# ---------------------------------------------------------------------------
# Schedule Persistence (2.4)
# ---------------------------------------------------------------------------

_SCHEDULES_FILE = settings.data_path("data", "report_schedules.json")


def _load_schedules() -> list[dict[str, Any]]:
    try:
        if _SCHEDULES_FILE.exists():
            with open(_SCHEDULES_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, list) else []
    except Exception as exc:
        logger.warning("Could not load report schedules: %s", exc)
    return []


def _save_schedules(schedules: list[dict[str, Any]]) -> None:
    try:
        _SCHEDULES_FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(_SCHEDULES_FILE, "w", encoding="utf-8") as f:
            json.dump(schedules, f, indent=2)
    except Exception as exc:
        logger.warning("Could not save report schedules: %s", exc)


def list_schedules() -> list[dict[str, Any]]:
    """Return all saved report schedules."""
    return _load_schedules()


def upsert_schedule(payload: dict[str, Any]) -> dict[str, Any]:
    """Save or update a schedule. Each (template_id, frequency) pair is unique.

    Returns the saved schedule dict.
    """
    template_id = str(payload.get("template_id", "comprehensive"))
    frequency = str(payload.get("frequency", "monthly"))
    day_of_month = int(payload.get("day_of_month", 1))
    recipients = [str(r) for r in payload.get("recipients", [])]
    enabled = bool(payload.get("enabled", False))

    schedules = _load_schedules()
    # Remove any existing entry for the same template+frequency
    schedules = [s for s in schedules if not (
        s.get("template_id") == template_id and s.get("frequency") == frequency
    )]
    entry: dict[str, Any] = {
        "template_id": template_id,
        "frequency": frequency,
        "day_of_month": max(1, min(28, day_of_month)),
        "recipients": recipients,
        "enabled": enabled,
        "updated_at": datetime.now().isoformat(),
    }
    schedules.append(entry)
    _save_schedules(schedules)
    return entry
