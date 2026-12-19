from __future__ import annotations

import logging
import smtplib
import ssl
from dataclasses import dataclass
from email.message import EmailMessage

from app.core.config import Settings

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SendResult:
    ok: bool
    recipient: str = ""
    error: str | None = None


class SMTPMailer:
    def __init__(self, settings: Settings):
        self.settings = settings

    def recipients(self) -> list[str]:
        return [x.strip() for x in (self.settings.email_to or "").split(",") if x.strip()]

    def is_configured(self) -> bool:
        return bool(self.settings.email_smtp_host.strip() and self.settings.email_from.strip() and self.recipients())

    def send(self, *, subject: str, html_body: str, text_body: str, to: str | None = None) -> SendResult:
        if not self.is_configured():
            return SendResult(ok=False, error="SMTP 未配置（需要 host、from、to）")
        recipients = [to] if to else self.recipients()
        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = self.settings.email_from.strip()
        msg["To"] = ", ".join(recipients)
        msg.set_content(text_body)
        msg.add_alternative(html_body, subtype="html")
        security = (self.settings.email_smtp_security or "ssl").lower()
        host, port = self.settings.email_smtp_host.strip(), int(self.settings.email_smtp_port)
        context = ssl.create_default_context()
        server: smtplib.SMTP | smtplib.SMTP_SSL | None = None
        try:
            if security == "ssl":
                server = smtplib.SMTP_SSL(host, port, timeout=30, context=context)
            else:
                server = smtplib.SMTP(host, port, timeout=30)
                if security == "starttls":
                    server.ehlo()
                    server.starttls(context=context)
                    server.ehlo()
            if self.settings.email_smtp_username:
                server.login(self.settings.email_smtp_username, self.settings.email_smtp_password)
            server.send_message(msg)
        except Exception as exc:  # record readable failure; never log password
            logger.warning("SMTP send failed: %s", type(exc).__name__ + ": " + str(exc)[:300])
            return SendResult(ok=False, recipient=", ".join(recipients), error=f"{type(exc).__name__}: {exc}"[:1000])
        finally:
            if server is not None:
                try:
                    server.quit()
                except Exception:
                    pass
        return SendResult(ok=True, recipient=", ".join(recipients))
