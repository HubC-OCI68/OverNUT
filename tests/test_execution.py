"""Arrêt réel : verrous, ordre, annulation. Les hôtes sont factices, aucun ordre ne sort d'ici."""

import asyncio
import sqlite3
import threading
import time

import pytest
from test_planner import cluster, dc, host
from test_simulation import DUE, OK, db  # noqa: F401

from overnut.crypto import Vault
from overnut.db import Database
from overnut.engine import State, Trigger
from overnut.infra import execution, simulation
from overnut.infra import vsphere_actions as esxi
from overnut.infra.planner import Vm
from overnut.infra.simulation import Simulator


class FakeHosts:
    """Remplace la lecture et les ordres. « log » garde l'ordre exact des envois."""

    def __init__(self):
        self.vms = [Vm("web", "A", uuid="1"), Vm("sql1", "A", uuid="2"), Vm("sql2", "B", uuid="3"),
                    Vm("overnut", "A", storage="local", uuid="9")]
        self.log, self.down, self.results = [], set(), {}
        self.hold = threading.Event()
        self.hold.set()

    def read(self, target):
        if target.name in self.down:
            raise simulation.vsphere.ReadError("connexion impossible.")
        return [Vm(**vars(v)) for v in self.vms if v.host == target.name]

    def stop_vms(self, target, orders, stop, report):
        for order in orders:
            vm = next(v for v in self.vms if v.uuid == order.uuid)
            assert vm.host == target.name
            self.log.append(vm.name)
            while not self.hold.wait(0.01):
                if stop.is_set():
                    report(order.uuid, esxi.NOT_WAITED)
                    return
            vm.running = False
            report(order.uuid, self.results.get(vm.name, esxi.STOPPED))

    def stop_host(self, target, timeout_s, stop, report):
        self.log.append(target.name)
        self.down.add(target.name)
        report(target.name, self.results.get(target.name, esxi.HOST_DOWN))


@pytest.fixture
def hosts(monkeypatch):
    fake = FakeHosts()
    monkeypatch.setattr(simulation.vsphere, "read_host", fake.read)
    monkeypatch.setattr(esxi, "stop_vms", fake.stop_vms)
    monkeypatch.setattr(esxi, "stop_host", fake.stop_host)
    return fake


def config(**extra):
    base = {"id": None, "hosts": [host("A"), host("B")], "infra_vms": [], "overnut_vm": "overnut", "armed": True}
    return cluster(**base | extra)


def start(db, fake, allowed=True, **extra):  # noqa: F811
    db.save_cluster(config(**extra))
    alerts = []

    def publish(source, event):
        alerts.append(event)
        db.add_event(source, event.kind, event.severity, event.message)

    sim = Simulator(db, publish, allowed)
    sim.alerts = alerts
    sim.reload()
    sim.inventories[1] = simulation.Inventory(ts=1, vms=fake.read(host("A")) + fake.read(host("B")))
    sim.reload()
    sim.tick({1: OK}, 0)
    return sim


async def finish(sim):
    async with asyncio.timeout(10):
        while sim.active:
            await asyncio.sleep(0.01)


async def until(condition):
    async with asyncio.timeout(10):
        while not condition():
            await asyncio.sleep(0.01)


async def test_real_run_follows_the_plan(db, hosts):  # noqa: F811
    sim = start(db, hosts)
    sim.tick({1: DUE}, 5)
    await finish(sim)
    assert hosts.log[0] == "web" and set(hosts.log[1:3]) == {"sql1", "sql2"} and hosts.log[3:] == ["B", "A"]
    [run] = db.runs(1)
    assert run["real"] and run["status"] == "terminée" and run["finished"]
    assert run["stages"][0]["actions"][0]["result"] == esxi.STOPPED
    assert [e.kind for e in sim.alerts] == ["arret_debut", "arret_fin"]
    assert all("ARRÊT RÉEL" in e["message"] for e in db.events())
    sim.tick({1: DUE}, 10)
    assert not sim.active  # pas de second arrêt pour la même coupure


@pytest.mark.parametrize("extra, allowed", [({"armed": False}, True), ({}, False), ({"kind": "hyperv"}, True),
                                            ({"hosts": [dc("A"), dc("B")]}, True)])
async def test_each_lock_keeps_the_simulation(db, hosts, extra, allowed):  # noqa: F811
    sim = start(db, hosts, allowed, **extra)
    sim.tick({1: DUE}, 5)
    sim.tick({1: DUE}, 1e6)
    assert hosts.log == [] and not db.runs(1)[0]["real"]
    with pytest.raises(PermissionError):
        sim.shut_down_now(1, "chef")


async def test_power_back_cancels_without_touching_the_hosts(db, hosts):  # noqa: F811
    sim = start(db, hosts)
    hosts.hold.clear()
    sim.tick({1: DUE}, 5)
    await until(lambda: hosts.log)
    sim.tick({1: OK}, 10)
    await finish(sim)
    assert hosts.log == ["web"]
    [run] = db.runs(1)
    assert run["status"] == "annulée" and {s["status"] for s in run["stages"]} == {"annulée"}
    sim.tick({1: DUE}, 15)
    assert sim.active  # nouvelle coupure, nouvelle séquence
    await sim.close()


async def test_no_cancellation_once_a_host_got_the_order(db, hosts, monkeypatch):  # noqa: F811
    sim, gate = start(db, hosts), threading.Event()
    original = hosts.stop_host
    monkeypatch.setattr(esxi, "stop_host", lambda *a: gate.wait(5) and original(*a))
    sim.tick({1: DUE}, 5)
    await until(lambda: sim.active[1].committed)
    sim.tick({1: OK}, 10)
    assert not sim.cancel(1, "test")
    gate.set()
    await finish(sim)
    assert hosts.down == {"A", "B"}


async def test_manual_run_ignores_mains_but_can_be_cancelled(db, hosts):  # noqa: F811
    sim = start(db, hosts)
    hosts.hold.clear()
    run_id = sim.shut_down_now(1, "chef")
    sim.tick({1: OK}, 5)
    await until(lambda: hosts.log)
    assert sim.active and sim.cancel(1, "chef")
    await finish(sim)
    assert db.get_run(run_id)["status"] == "annulée" and hosts.down == set()


async def test_vm_is_followed_when_it_moves(db, hosts):  # noqa: F811
    sim = start(db, hosts)
    hosts.vms[0].host = "B"  # déplacée après le dernier inventaire
    hosts.vms[3].host = "B"  # OverNUT aussi : B doit s'arrêter en dernier
    sim.tick({1: DUE}, 5)
    await finish(sim)
    assert hosts.log[0] == "web" and hosts.log[-2:] == ["A", "B"]


async def test_overnut_moves_during_the_run(db, hosts):  # noqa: F811
    sim = start(db, hosts)
    hosts.hold.clear()
    sim.tick({1: DUE}, 5)
    await until(lambda: hosts.log)
    hosts.vms[3].host = "B"
    hosts.hold.set()
    await finish(sim)
    assert hosts.log[-2:] == ["A", "B"]


async def test_only_the_hosts_at_risk_are_touched(db, hosts):  # noqa: F811
    sim = start(db, hosts, hosts=[host("A"), host("B", ups_ids=[2])])
    sim.tick({1: OK, 2: DUE}, 5)
    await finish(sim)
    assert hosts.log == ["sql2", "B"]


async def test_failures_do_not_stop_the_run(db, hosts):  # noqa: F811
    sim = start(db, hosts)
    hosts.results["web"] = "toujours allumée après le délai"
    sim.tick({1: DUE}, 5)
    await finish(sim)
    assert hosts.log[-1] == "A" and db.runs(1)[0]["status"] == execution.WITH_ERRORS
    assert "web (toujours allumée" in sim.alerts[-1].message and sim.alerts[-1].severity == "critique"


async def test_unreadable_host_is_still_stopped(db, hosts):  # noqa: F811
    sim = start(db, hosts)
    hosts.down.add("B")
    sim.tick({1: DUE}, 5)
    await finish(sim)
    assert "sql2" in hosts.log and hosts.log[-2:] == ["B", "A"]


async def test_state_is_saved_before_overnut_stops(db, hosts, monkeypatch):  # noqa: F811
    sim, seen = start(db, hosts), []

    def last(target, *_):
        if target.name == "A":
            seen.append(db.runs(1)[0])
            time.sleep(0.1)  # laisse la boucle traiter le résultat, comme avant la coupure d'OverNUT
            seen.append(db.runs(1)[0])

    monkeypatch.setattr(esxi, "stop_host", lambda t, s, stop, report: (report(t.name, esxi.HOST_SENT), last(t)))
    sim.tick({1: DUE}, 5)
    await finish(sim)
    assert [(r["status"], bool(r["finished"])) for r in seen] == [("terminée", True)] * 2


async def test_unexpected_error_is_reported(db, hosts, monkeypatch):  # noqa: F811
    sim = start(db, hosts)
    monkeypatch.setattr(execution, "build_plan", lambda *a: 1 / 0)
    sim.tick({1: DUE}, 5)
    await finish(sim)
    assert db.runs(1)[0]["status"] == "échec" and sim.alerts[-1].kind == "arret_echec"


async def test_closing_overnut_sends_nothing_more(db, hosts):  # noqa: F811
    sim = start(db, hosts)
    hosts.hold.clear()
    sim.tick({1: DUE}, 5)
    await until(lambda: hosts.log)
    await sim.close()
    hosts.hold.set()
    await asyncio.sleep(0.05)
    assert hosts.log == ["web"]
    again = Simulator(db, sim._publish, True)
    again.reload()
    again.close_interrupted()
    assert db.runs(1)[0]["status"] == "interrompue" and sim.alerts[-1].severity == "critique"


def test_database_of_the_previous_version(tmp_path):
    path = tmp_path / "ancienne.db"
    old = sqlite3.connect(path)
    old.execute("CREATE TABLE runs (id INTEGER PRIMARY KEY, cluster_id INTEGER, started REAL, finished REAL, "
                "status TEXT, reason TEXT, stages TEXT)")
    old.execute("INSERT INTO runs VALUES (1, 1, 1, 2, 'terminée', 'x', '[]')")
    old.commit()
    old.close()
    for _ in range(2):
        database = Database(path, Vault("k" * 40))
        assert database.runs(1)[0]["real"] == 0
        database.close()


async def test_overnut_waits_for_the_other_real_runs(db, hosts, monkeypatch):  # noqa: F811
    sim = start(db, hosts)
    db.save_cluster(config(name="Autre", hosts=[host("C")], last_host="C", overnut_vm=""))
    sim.reload()
    gate, original = threading.Event(), hosts.stop_host
    monkeypatch.setattr(esxi, "stop_host", lambda t, *a: (t.name != "C" or gate.wait(5)) and original(t, *a))
    both = State(power="batterie", triggers={"1": Trigger(True, "x"), "2": Trigger(True, "x")})
    sim.tick({1: both}, 5)
    await until(lambda: any("attente de la fin" in e["message"] for e in db.events()))
    assert "A" not in hosts.log
    gate.set()
    await finish(sim)
    assert hosts.log.index("C") < hosts.log.index("A") and hosts.log[-1] == "A"


# Ordres envoyés à un hôte, avec une session factice


class Machine:
    def __init__(self, uuid, on_order="poweredOff", tools=True, power="poweredOn"):
        self.uuid, self.on_order, self.tools, self.power, self.orders = uuid, on_order, tools, power, []

    def ShutdownGuest(self):  # noqa: N802
        self.orders.append("propre")
        self.power = self.on_order

    def PowerOff(self):  # noqa: N802
        self.orders.append("forcé")
        self.power = "poweredOff"


@pytest.fixture
def order(monkeypatch):
    from contextlib import nullcontext

    monkeypatch.setattr(esxi, "POLL_S", 0.01)
    monkeypatch.setattr(esxi, "session", lambda host: nullcontext())

    def go(machines, timeout_s=0, force=False, stop=None):
        def properties(*_):
            for m in machines:
                tools = "guestToolsRunning" if m.tools else "guestToolsNotRunning"
                yield m, {"name": m.uuid, "runtime.powerState": m.power, "config.instanceUuid": m.uuid,
                          "guest.toolsRunningStatus": tools}

        monkeypatch.setattr(esxi, "vm_properties", properties)
        results = {}
        orders = [esxi.VmOrder(m.uuid, timeout_s, force) for m in machines] + [esxi.VmOrder("absente", 0, True)]
        esxi.stop_vms(host("A"), orders, stop or threading.Event(), results.__setitem__)
        assert results.pop("absente")
        return results

    return go


def test_vm_orders(order):
    clean, stuck = Machine("propre"), Machine("bloquée", on_order="poweredOn")
    mute, off, asleep = Machine("muette", tools=False), Machine("éteinte", power="poweredOff"), Machine(
        "suspendue", power="suspended")
    results = order([clean, stuck, mute, off, asleep])
    assert results == {"propre": esxi.STOPPED, "bloquée": "toujours allumée après le délai", "éteinte":
                       esxi.ALREADY_OFF, "muette": "laissée allumée, outils invités absents ou muets",
                       "suspendue": "suspendue, laissée telle quelle"}
    assert mute.orders == off.orders == asleep.orders == [] and stuck.orders == ["propre"]


def test_forced_only_when_asked(order):
    stuck, mute = Machine("bloquée", on_order="poweredOn"), Machine("muette", tools=False)
    results = order([stuck, mute], force=True)
    assert set(results.values()) == {esxi.FORCED}
    assert stuck.orders == ["propre", "forcé"] and mute.orders == ["forcé"]


def test_never_forced_after_a_cancellation(order):
    stuck, stop = Machine("bloquée", on_order="poweredOn"), threading.Event()
    timer = threading.Timer(0.1, stop.set)
    timer.start()
    assert order([stuck], timeout_s=60, force=True, stop=stop) == {"bloquée": esxi.NOT_WAITED}
    assert stuck.orders == ["propre"]
    untouched = Machine("intacte")
    order([untouched], force=True, stop=stop)
    assert untouched.orders == []


class System:
    def __init__(self, supported=True, error=None):
        self.capability = type("C", (), {"shutdownSupported": supported})
        self.error, self.orders = error, 0

    def Shutdown(self, force):  # noqa: N802
        self.orders += 1
        if self.error:
            raise self.error


@pytest.mark.parametrize("system, answers, expected, orders", [
    (System(), False, esxi.HOST_DOWN, 1),
    (System(), True, "répond encore après le délai", 1),
    (System(error=ConnectionResetError()), False, esxi.HOST_DOWN, 1),  # coupé avant de répondre : pas de second envoi
    (System(supported=False), True, "échec : cet hôte n'accepte pas l'ordre d'arrêt à distance.", 0),
    (System(error=esxi.vim.fault.NoPermission()), True, "échec (vim.fault.NoPermission)", 1),
])
def test_host_order(order, monkeypatch, system, answers, expected, orders):
    monkeypatch.setattr(esxi, "host_system", lambda content: system)
    monkeypatch.setattr(esxi, "_answers", lambda host: answers)
    results, begun = {}, time.monotonic()
    esxi.stop_host(host("A"), 0.1, threading.Event(), results.__setitem__)
    assert results == {"A": expected} and system.orders == orders and time.monotonic() - begun < 5
