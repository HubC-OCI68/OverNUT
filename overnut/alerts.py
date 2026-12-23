"""Envoi des alertes par courriel, webhook et syslog."""

import asyncio
import datetime as dt
import logging
import smtplib
import socket
import ssl
from email.message import EmailMessage

import httpx

from .engine import CRITICAL, WARNING, Event
from .models import AlertSettings

log = logging.getLogger(__name__)
RETRY_DELAYS = (0, 10, 30, 120, 300)
SYSLOG_SEVERITY = {CRITICAL: 2, WARNING: 4}


def send_email(cfg: AlertSettings, source: str, event: Event) -> None:
    message = EmailMessage()
    message["Subject"] = f"[OverNUT] {event.severity} : {source}"
    message["From"] = cfg.email_from
    message["To"] = ", ".join(cfg.recipients)
    message["Date"] = dt.datetime.now(dt.UTC)
    message.set_content(f"{source}\n\n{event.message}\n")
    context = ssl.create_default_context()
    if cfg.smtp_security == "tls":
        smtp = smtplib.SMTP_SSL(cfg.smtp_host, cfg.smtp_port, timeout=15, context=context)
    else:
        smtp = smtplib.SMTP(cfg.smtp_host, cfg.smtp_port, timeout=15)
    with smtp:
        if cfg.smtp_security == "starttls":
            smtp.starttls(context=context)
        if cfg.smtp_user:
            smtp.login(cfg.smtp_user, cfg.smtp_password)
        smtp.send_message(message)


def send_webhook(cfg: AlertSettings, source: str, event: Event) -> None:
    body = {
        "text": f"[OverNUT] {source} : {event.message}",
        "source": source,
        "type": event.kind,
        "gravite": event.severity,
        "message": event.message,
        "date": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
    }
    httpx.post(cfg.webhook_url, json=body, timeout=15).raise_for_status()


def send_syslog(cfg: AlertSettings, source: str, event: Event) -> None:
    priority = 3 * 8 + SYSLOG_SEVERITY.get(event.severity, 6)  # 3 = daemon
    now = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
    line = f"<{priority}>1 {now} {socket.gethostname()} overnut - {event.kind} - \ufeff{source} : {event.message}"
    family, kind, proto, _, address = socket.getaddrinfo(cfg.syslog_host, cfg.syslog_port, type=socket.SOCK_DGRAM)[0]
    with socket.socket(family, kind, proto) as sock:
        sock.sendto(line.encode(), address)


def channels(cfg: AlertSettings) -> dict:
    enabled = {}
    if cfg.email_enabled:
        enabled["courriel"] = send_email
    if cfg.webhook_enabled:
        enabled["webhook"] = send_webhook
    if cfg.syslog_enabled:
        enabled["syslog"] = send_syslog
    return enabled


def describe(error: Exception) -> str:
    """Résumé sans l'adresse du webhook, qui contient souvent un jeton."""
    if isinstance(error, httpx.HTTPStatusError):
        return f"réponse HTTP {error.response.status_code}"
    if isinstance(error, httpx.HTTPError):
        return type(error).__name__
    return f"{type(error).__name__} : {error}"


class Alerter:
    """Envoie chaque alerte en tâche de fond, avec de nouveaux essais en cas d'échec."""

    def __init__(self, load_settings, on_failure):
        self._load, self._on_failure = load_settings, on_failure
        self._tasks: set[asyncio.Task] = set()

    def publish(self, source: str, event: Event) -> None:
        cfg = self._load()
        for name, send in channels(cfg).items():
            task = asyncio.create_task(self._deliver(name, send, cfg, source, event))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    async def _deliver(self, name, send, cfg, source, event) -> None:
        for delay in RETRY_DELAYS:
            await asyncio.sleep(delay)
            try:
                await asyncio.to_thread(send, cfg, source, event)
                return
            except Exception as exc:
                reason = describe(exc)
                log.warning("alerte %s non envoyée : %s", name, reason)
        self._on_failure(name, reason)

    async def test(self) -> dict[str, str]:
        """Essaie chaque canal une fois. Renvoie {canal: erreur, ou vide si réussi}."""
        cfg, results = self._load(), {}
        event = Event("essai", "info", "Ceci est un essai d'alerte OverNUT.")
        for name, send in channels(cfg).items():
            try:
                await asyncio.to_thread(send, cfg, "OverNUT", event)
                results[name] = ""
            except Exception as exc:
                results[name] = describe(exc)
        return results

    async def close(self) -> None:
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
