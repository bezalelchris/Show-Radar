"""Send alerts by push (ntfy) and email. Standard library only.

Channels are configured with environment variables; see "Notifications" in the README.
"""

from __future__ import annotations

import os
import smtplib
import urllib.request
from collections.abc import Callable
from email.message import EmailMessage

from . import service
from .store import Store

Channel = Callable[[str], None]


class NotifyError(RuntimeError):
    pass


def ntfy_channel(url: str) -> Channel:
    def send(text: str) -> None:
        req = urllib.request.Request(url, data=text.encode(), headers={"Title": "Show Radar"}, method="POST")
        with urllib.request.urlopen(req, timeout=20):
            pass

    return send


def email_channel(host: str, port: int, user: str, password: str, to: str) -> Channel:
    def send(text: str) -> None:
        msg = EmailMessage()
        n = len(text.splitlines())
        msg["Subject"] = f"Show Radar: {n} new alert{'' if n == 1 else 's'}"
        msg["From"], msg["To"] = user, to
        msg.set_content(text)
        with smtplib.SMTP(host, port, timeout=20) as smtp:
            smtp.starttls()
            smtp.login(user, password)
            smtp.send_message(msg)

    return send


def channels_from_env() -> list[Channel]:
    env = os.environ.get
    channels = []
    if url := env("SHOWRADAR_NTFY_URL"):
        channels.append(ntfy_channel(url))
    if host := env("SHOWRADAR_SMTP_HOST"):
        user = env("SHOWRADAR_SMTP_USER", "")
        channels.append(email_channel(
            host, int(env("SHOWRADAR_SMTP_PORT") or 587), user,
            env("SHOWRADAR_SMTP_PASSWORD", ""), env("SHOWRADAR_EMAIL_TO") or user,
        ))
    return channels


def send_pending(store: Store, channels: list[Channel]) -> int:
    """Send every unsent alert as one message per channel. Returns how many alerts were sent.

    Alerts are marked as sent if any channel worked, so one broken channel can't cause repeats on the other.
    If every channel fails, nothing is marked and the next sync retries.
    """
    pending = service.pending_alerts(store)
    if not pending:
        return 0
    text = "\n".join(service.describe(a) for a in pending)
    errors = []
    for send in channels:
        try:
            send(text)
        except (OSError, smtplib.SMTPException, ValueError) as e:
            errors.append(e)
    if len(errors) == len(channels):
        raise NotifyError(f"Could not send alerts: {'; '.join(type(e).__name__ for e in errors) or 'no channels'}")
    store.mark_notified([service.alert_key(a) for a in pending])
    return len(pending)
