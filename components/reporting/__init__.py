"""
components/reporting/__init__.py
=================================
Report generation module for creating PDF reports and email automation.

This module provides comprehensive report generation capabilities including:
- PDF generation with charts, tables, and formatted text
- Multiple report templates (comprehensive, executive summary, tax planning, etc.)
- Email scheduling and automated delivery
- Report history tracking
"""

from .chart_exporter import ChartExporter
from .email_sender import EmailSender, SMTPConfigError
from .pdf_generator import PDFGenerator
from .report_builder import ReportBuilder
from .report_templates import ReportTemplateManager, get_template_manager

__all__ = [
    'ChartExporter',
    'EmailSender',
    'SMTPConfigError',
    'PDFGenerator',
    'ReportBuilder',
    'ReportTemplateManager',
    'get_template_manager',
]

__version__ = '1.0.0'

# Made with Bob
