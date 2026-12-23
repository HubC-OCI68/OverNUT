import asyncio
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from overnut import alerts
from overnut.crypto import Vault
from overnut.db import Database
from overnut.engine import Event, State
from overnut.models import AlertSettings, ThresholdSettings, Ups
from overnut.monitor import Monitor
from overnut.nutclient import NutClient, NutError, parse_var
from overnut.settings import Settings

ONLINE = {"ups.status": "OL", "battery.charge": "100", "battery.runtime": "1800", "ups.load": "35",
          "input.voltage": "230", "ups.mfr": "EATON", "ups.model": 'Modèle "9PX"'}
BATTERY = ONLINE | {"ups.status": "OB DISCHRG", "battery.charge": "90"}


@pytest.fixture
def make(tmp_path, upsd):
    opened = []

    def build(port=None):
        db = Database(tmp_path / "t.db", Vault("k" * 40))
        opened.append(db)
        settings = Settings(tmp_path, tmp_path / "nut", "127.0.0.1", port or upsd.port, "k" * 40, 0, 1)
        monitor = Monitor(settings, db)
        monitor.reload()
        return monitor

    yield build
    for db in opened:
        db.close()


def add(monitor, name="baie1"):
    ups_id = monitor.db.save_ups(Ups(name=name, host="192.0.2.1", snmp_version="v1", community="public"))
    monitor.reload()
    return monitor.live[ups_id]


def kinds(monitor):
    return [e["kind"] for e in reversed(monitor.db.events())]


async def test_client(upsd):
    upsd.ups = {"a": ONLINE, "b": "DATA-STALE"}
    async with NutClient("127.0.0.1", upsd.port) as client:
        assert (await client.variables("a"))["ups.model"] == 'Modèle "9PX"'
        with pytest.raises(NutError, match="DATA-STALE"):
            await client.variables("b")
        assert (await client.variables("a"))["ups.status"] == "OL"


def test_unexpected_answer():
    with pytest.raises(NutError):
        parse_var("n'importe quoi")


async def test_outage_is_recorded(make, upsd):
    monitor = make()
    live = add(monitor)
    upsd.ups["baie1"] = ONLINE
    await monitor.poll()
    assert live.status == "secteur" and live.load == 35
    upsd.ups["baie1"] = BATTERY
    await monitor.poll()
    upsd.ups["baie1"] = ONLINE
    await monitor.poll()
    assert kinds(monitor) == ["sur_batterie", "retour_secteur"]


async def test_one_failing_ups_does_not_hide_the_others(make, upsd):
    monitor = make()
    good, bad = add(monitor, "bon"), add(monitor, "mauvais")
    upsd.ups = {"bon": ONLINE, "mauvais": "DRIVER-NOT-CONNECTED"}
    await monitor.poll()
    assert good.status == "secteur" and bad.error == "DRIVER-NOT-CONNECTED" and bad.charge is None


async def test_nut_down(make):
    monitor = make(port=1)
    live = add(monitor)
    await monitor.poll()
    live.last_step -= 60
    await monitor.poll()
    assert live.status == "injoignable" and "NUT" in live.error


async def test_three_phase_load_uses_the_highest_phase(make, upsd):
    monitor = make()
    live = add(monitor)
    upsd.ups["baie1"] = {"ups.status": "OL", "output.L1.power.percent": "20", "output.L2.power.percent": "70",
                         "output.L3.power.percent": "40"}
    await monitor.poll()
    assert live.load == 70


async def test_time_on_battery_survives_a_restart(make, upsd):
    first = make()
    live = add(first)
    upsd.ups["baie1"] = BATTERY
    await first.poll()
    first.db.run("UPDATE ups_state SET saved_at = ?", time.time() - 400)
    second = make()
    restored = second.live[live.ups.id]
    assert restored.state.battery_s >= 400 and not restored.state.confirmed
    await second.poll()
    assert kinds(second) == ["sur_batterie", "arret_requis"]


async def test_restart_after_outage_does_not_ask_for_shutdown(make, upsd):
    first = make()
    live = add(first)
    first.db.save_state(live.ups.id, State(power="batterie", battery_s=250))
    first.db.run("UPDATE ups_state SET saved_at = ?", time.time() - 3600)
    second = make()
    upsd.ups["baie1"] = "DRIVER-NOT-CONNECTED"
    await second.poll()
    upsd.ups["baie1"] = ONLINE
    await second.poll()
    assert kinds(second) == ["retour_secteur"]


async def test_reload_keeps_live_state_and_drops_disabled(make, upsd):
    monitor = make()
    live = add(monitor)
    monitor.reload()
    assert monitor.live[live.ups.id] is live
    monitor.db.save_ups(live.ups.model_copy(update={"enabled": False}))
    monitor.reload()
    assert monitor.live == {}


async def test_thresholds_are_applied(make, upsd):
    monitor = make()
    add(monitor)
    monitor.db.save_thresholds(ThresholdSettings(min_charge=95))
    upsd.ups["baie1"] = BATTERY
    await monitor.poll()
    await monitor.poll()
    assert kinds(monitor) == ["sur_batterie", "arret_requis"]


# Alertes

@pytest.fixture
def webhook():
    received, answers = [], []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            received.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(answers.pop(0) if answers else 200)
            self.end_headers()

        def log_message(self, *_):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    server.received, server.answers = received, answers
    server.url = f"http://127.0.0.1:{server.server_port}/jeton"
    yield server
    server.shutdown()
    server.server_close()


EVENT = Event("sur_batterie", "attention", "Coupure de courant")


async def wait(condition):
    async with asyncio.timeout(5):
        while not condition():
            await asyncio.sleep(0.01)


async def test_webhook_is_retried(webhook, monkeypatch):
    monkeypatch.setattr(alerts, "RETRY_DELAYS", (0, 0, 0))
    webhook.answers += [500, 500]
    failures = []
    cfg = AlertSettings(webhook_enabled=True, webhook_url=webhook.url)
    alerter = alerts.Alerter(lambda: cfg, lambda *a: failures.append(a))
    alerter.publish("Baie 1", EVENT)
    await wait(lambda: len(webhook.received) == 3 and not alerter._tasks)
    assert failures == [] and webhook.received[-1]["type"] == "sur_batterie"


async def test_final_failure_is_reported_without_the_url(webhook, monkeypatch):
    monkeypatch.setattr(alerts, "RETRY_DELAYS", (0,))
    webhook.answers += [500]
    failures = []
    cfg = AlertSettings(webhook_enabled=True, webhook_url=webhook.url)
    alerter = alerts.Alerter(lambda: cfg, lambda *a: failures.append(a))
    alerter.publish("Baie 1", EVENT)
    await wait(lambda: failures)
    assert failures == [("webhook", "réponse HTTP 500")]


async def test_syslog():
    loop, received = asyncio.get_running_loop(), asyncio.Queue()

    class Protocol(asyncio.DatagramProtocol):
        def datagram_received(self, data, _):
            received.put_nowait(data.decode())

    transport, _ = await loop.create_datagram_endpoint(Protocol, ("127.0.0.1", 0))
    port = transport.get_extra_info("sockname")[1]
    cfg = AlertSettings(syslog_enabled=True, syslog_host="127.0.0.1", syslog_port=port)
    alerts.send_syslog(cfg, "Baie 1", EVENT)
    line = await asyncio.wait_for(received.get(), 2)
    transport.close()
    assert line.startswith("<28>1 ") and "Baie 1 : Coupure" in line


def test_email(monkeypatch):
    sent = []

    class Smtp:
        def __init__(self, host, port, timeout):
            sent.append((host, port))

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def starttls(self, context):
            sent.append("starttls")

        def login(self, *credentials):
            sent.append(credentials)

        def send_message(self, message):
            sent.append(message)

    monkeypatch.setattr(alerts.smtplib, "SMTP", Smtp)
    cfg = AlertSettings(email_enabled=True, smtp_host="smtp.lan", smtp_user="u", smtp_password="p",
                        email_from="overnut@example.com", email_to="a@example.com; b@example.com")
    alerts.send_email(cfg, "Baie 1", EVENT)
    assert sent[:3] == [("smtp.lan", 587), "starttls", ("u", "p")]
    assert sent[3]["To"] == "a@example.com, b@example.com" and "Coupure" in sent[3].get_content()
