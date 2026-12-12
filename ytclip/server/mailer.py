"""The server's emails: confirm your address, reset your password, your video is ready.

They go over SMTP when `smtp_host` is set (any provider: Amazon SES, Postmark, Mailgun, Gmail with an app
password). Without one, each email is written to the server's log instead, so a test server still works:
the admin reads the link there.
"""

from __future__ import annotations

import smtplib
import ssl
import threading
from email.message import EmailMessage

from .config import ServerConfig


def send(cfg: ServerConfig, to: str, subject: str, text: str, *, log=print, wait: bool = False) -> None:
    """Send in the background (a slow mail server never holds up a web request)."""
    def go():
        try:
            _send(cfg, to, subject, text, log)
        except Exception as exc:  # noqa: BLE001
            log(f"[mail] couldn't send \"{subject}\" to {to}: {exc}")
    if wait or not cfg.smtp_host:  # only written to the log: nothing to wait for
        go()
    else:
        threading.Thread(target=go, name="mail", daemon=True).start()


def _send(cfg: ServerConfig, to: str, subject: str, text: str, log) -> None:
    if not cfg.smtp_host:
        log(f"[mail] (no SMTP server set) to {to}: {subject}\n{text}")
        return
    msg = EmailMessage()
    msg["From"] = cfg.smtp_from or cfg.smtp_user
    msg["To"] = to
    msg["Subject"] = subject
    msg.set_content(text)
    context = ssl.create_default_context()
    if cfg.smtp_tls == "ssl":
        server = smtplib.SMTP_SSL(cfg.smtp_host, cfg.smtp_port, context=context, timeout=20)
    else:
        server = smtplib.SMTP(cfg.smtp_host, cfg.smtp_port, timeout=20)
    with server:
        if cfg.smtp_tls == "starttls":
            server.starttls(context=context)
        if cfg.smtp_user:
            server.login(cfg.smtp_user, cfg.smtp_password)
        server.send_message(msg)


def confirm_text(cfg: ServerConfig, link: str, name: str = "") -> tuple[str, str]:
    hello = f"Hi {name}," if name else "Hi,"
    free = (f"\n\nOnce it's confirmed, {cfg.free_credits} free credits are added so you can make your first "
            "video.") if cfg.free_credits else ""
    return (f"Confirm your email for {cfg.site_name}",
            f"{hello}\n\nConfirm your email address to start making videos:\n\n{link}\n\nThe link works for 3 days."
            f"{free}\n\nIf you didn't sign up, ignore this email.\n\n{cfg.site_name}")


def reset_text(cfg: ServerConfig, link: str) -> tuple[str, str]:
    return (f"Reset your {cfg.site_name} password",
            f"Hi,\n\nSomeone (hopefully you) asked to reset your password. Choose a new one here:\n\n{link}\n\n"
            "The link works for 2 hours. If you didn't ask, ignore this email: your password stays the same."
            f"\n\n{cfg.site_name}")
