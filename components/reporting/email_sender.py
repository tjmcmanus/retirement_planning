"""
components/reporting/email_sender.py
=====================================
Gmail SMTP email delivery for generated PDF reports.

Configuration is read from environment variables (see .env.example):
  GMAIL_SENDER       — the "From" Gmail address
  GMAIL_APP_PASSWORD — Gmail App Password (not the account password)
  SMTP_HOST          — defaults to smtp.gmail.com
  SMTP_PORT          — defaults to 587 (STARTTLS)
"""

import os
import smtplib
from email.message import EmailMessage
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from typing import List, Optional


class SMTPConfigError(Exception):
    """Raised when required SMTP environment variables are missing."""


class EmailSender:
    """Send PDF reports via Gmail SMTP using an App Password."""

    DEFAULT_HOST = "smtp.gmail.com"
    DEFAULT_PORT = 587

    def __init__(
        self,
        sender: Optional[str] = None,
        app_password: Optional[str] = None,
        smtp_host: Optional[str] = None,
        smtp_port: Optional[int] = None,
    ):
        """
        Parameters fall back to environment variables when not supplied:
          sender       → GMAIL_SENDER
          app_password → GMAIL_APP_PASSWORD
          smtp_host    → SMTP_HOST  (default: smtp.gmail.com)
          smtp_port    → SMTP_PORT  (default: 587)
        """
        self.sender = sender or os.environ.get("GMAIL_SENDER", "")
        self.app_password = app_password or os.environ.get("GMAIL_APP_PASSWORD", "")
        self.smtp_host = smtp_host or os.environ.get("SMTP_HOST", self.DEFAULT_HOST)
        raw_port = smtp_port or os.environ.get("SMTP_PORT", str(self.DEFAULT_PORT))
        try:
            self.smtp_port = int(raw_port)
        except (TypeError, ValueError):
            self.smtp_port = self.DEFAULT_PORT

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def is_configured(self) -> bool:
        """Return True when both sender and app_password are non-empty."""
        return bool(self.sender and self.app_password)

    def validate_config(self) -> None:
        """Raise SMTPConfigError if configuration is incomplete."""
        missing = []
        if not self.sender:
            missing.append("GMAIL_SENDER")
        if not self.app_password:
            missing.append("GMAIL_APP_PASSWORD")
        if missing:
            raise SMTPConfigError(
                f"Missing required Gmail SMTP configuration: {', '.join(missing)}. "
                "Set these in your .env file (see .env.example for instructions)."
            )

    def send_report(
        self,
        recipients: List[str],
        subject: str,
        body: str,
        pdf_path: str,
        pdf_filename: Optional[str] = None,
    ) -> None:
        """
        Send a PDF report to one or more recipients via Gmail SMTP.

        Parameters
        ----------
        recipients : list[str]
            One or more destination email addresses.
        subject : str
            Email subject line.
        body : str
            Plain-text body of the email.
        pdf_path : str
            Absolute (or relative) path to the PDF file to attach.
        pdf_filename : str, optional
            Name shown for the attachment. Defaults to the basename of pdf_path.
        """
        self.validate_config()

        pdf_path_obj = Path(pdf_path)
        if not pdf_path_obj.exists():
            raise FileNotFoundError(f"Report file not found: {pdf_path}")

        attachment_name = pdf_filename or pdf_path_obj.name

        msg = EmailMessage()
        msg["From"] = self.sender
        msg["To"] = ", ".join(recipients)
        msg["Subject"] = subject
        msg.set_content(body)

        with open(pdf_path_obj, "rb") as fh:
            msg.add_attachment(
                fh.read(),
                maintype="application",
                subtype="pdf",
                filename=attachment_name,
            )

        with smtplib.SMTP(self.smtp_host, self.smtp_port) as server:
            server.ehlo()
            server.starttls()
            server.ehlo()
            server.login(self.sender, self.app_password)
            server.send_message(msg)

    def send_html(
        self,
        recipients: List[str],
        subject: str,
        html_body: str,
        plain_body: Optional[str] = None,
    ) -> None:
        """Send a rich HTML email (no attachment) via Gmail SMTP.

        Parameters
        ----------
        recipients : list[str]
            One or more destination email addresses.
        subject : str
            Email subject line.
        html_body : str
            Full HTML document or fragment for the email body.
        plain_body : str, optional
            Plain-text fallback. Auto-generated from subject when omitted.
        """
        self.validate_config()

        msg = MIMEMultipart("alternative")
        msg["From"] = self.sender
        msg["To"] = ", ".join(recipients)
        msg["Subject"] = subject

        text = plain_body or f"{subject}\n\nPlease view this email in an HTML-capable email client."
        msg.attach(MIMEText(text, "plain"))
        msg.attach(MIMEText(html_body, "html"))

        with smtplib.SMTP(self.smtp_host, self.smtp_port) as server:
            server.ehlo()
            server.starttls()
            server.ehlo()
            server.login(self.sender, self.app_password)
            server.sendmail(self.sender, recipients, msg.as_string())

# Made with Bob
