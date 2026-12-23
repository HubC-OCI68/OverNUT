import pytest
from test_planner import cluster, dc, inventory

from overnut.crypto import Vault
from overnut.db import Database
from overnut.engine import State, Thresholds, Trigger
from overnut.infra import simulation
from overnut.infra.planner import DatacoreInfo, Vm
from overnut.infra.simulation import Simulator, lacking, read_inventory
from overnut.infra.vsphere import ReadError

OK, BATTERY = State(power="secteur"), State(power="batterie")
DUE = State(power="batterie", triggers={"1": Trigger(True, "essai")})


@pytest.fixture
def db(tmp_path):
    database = Database(tmp_path / "t.db", Vault("k" * 40))
    yield database
    database.close()


@pytest.fixture
def sim(db):
    return start(db, cluster(id=None))


def start(db, config):
    cluster_id = db.save_cluster(config)
    db.save_inventory(cluster_id, inventory())
    alerts = []

    def publish(source, event):
        alerts.append(event)
        db.add_event(source, event.kind, event.severity, event.message)

    simulator = Simulator(db, publish)
    simulator.alerts = alerts
    simulator.reload()
    simulator.tick({1: OK, 2: OK}, 0)
    return simulator


def kinds(sim):
    return [e.kind for e in sim.alerts]


def test_secrets_and_inventory_survive_storage(db, sim):
    raw = db.one("SELECT config FROM clusters")["config"]
    assert '"password": "p"' not in raw
    assert db.get_cluster(1) == cluster()
    assert db.load_inventory(1) == inventory()


def test_nothing_happens_on_battery_alone(db, sim):
    sim.tick({1: BATTERY}, 5)
    assert sim.active == {} and kinds(sim) == []
    notes = [e["message"] for e in db.events()]
    assert len(notes) == 2 and all("désactivation du cache" in n for n in notes)
    sim.tick({1: OK}, 10)
    assert sum("réactivation" in e["message"] for e in db.events()) == 2


def test_run_goes_through_every_stage_in_order(db, sim):
    sim.tick({1: DUE}, 5)
    total, now = sim.plans[1].duration_s, 5
    while sim.active:
        now += 100
        sim.tick({1: DUE}, now)
        assert now < total + 200
    [run] = db.runs(1)
    assert run["status"] == "terminée" and {s["status"] for s in run["stages"]} == {"terminée"}
    assert now >= total
    assert kinds(sim) == ["simulation_debut", "simulation_fin"]
    sim.tick({1: DUE}, now + 5)
    assert len(db.runs(1)) == 1  # pas de nouvelle séquence pour la même coupure


def test_power_back_before_datacore_cancels(db, sim):
    sim.tick({1: DUE}, 5)
    sim.tick({1: DUE}, 5 + 300 + 10)
    sim.tick({1: OK}, 320)
    [run] = db.runs(1)
    assert run["status"] == "annulée" and run["stages"][0]["status"] == "terminée"
    assert run["stages"][-1]["status"] == "annulée"
    sim.tick({1: DUE}, 400)
    assert len(db.runs(1)) == 2  # nouvelle coupure, nouvelle séquence


def test_power_back_after_first_host_goes_to_the_end(db, sim):
    sim.tick({1: DUE}, 5)
    sim.tick({1: DUE}, 5 + 1500 + 1)
    assert sim.active[1].committed
    sim.tick({1: OK}, 1510)
    assert sim.active
    sim.tick({1: OK}, 100000)
    assert db.runs(1)[0]["status"] == "terminée"


def test_redundant_supplies(db):
    hosts = [dc("A", ups_ids=[1, 2]), dc("B", ups_ids=[1])]
    sim = start(db, cluster(id=None, hosts=hosts))
    sim.tick({1: DUE, 2: OK}, 5)
    assert sim.active[1].targets == {"B"}
    sim.tick({1: DUE, 2: OK}, 100000)
    sim.tick({1: DUE, 2: DUE}, 100005)
    assert sim.active[1].targets == {"A"}


def test_lacking():
    host = dc("A", ups_ids=[1, 2], min_ups=2)
    assert lacking(host, {1: DUE, 2: OK}, lambda s: s.shutdown_due)
    assert not lacking(dc("A", ups_ids=[]), {}, lambda s: True)
    assert not lacking(host, {}, lambda s: s.shutdown_due)  # onduleur sans mesure : pas d'arrêt


def test_interrupted_run_is_closed_at_start(db, sim):
    sim.tick({1: DUE}, 5)
    again = Simulator(db, lambda *a: None)
    again.reload()
    again.close_interrupted()
    assert db.runs(1)[0]["status"] == "interrompue"
    again.tick({1: DUE}, 0)
    assert len(db.runs(1)) == 2


def test_runtime_must_cover_the_sequence(sim):
    limits = sim.limits_for(1, Thresholds(min_runtime_s=60))
    assert limits["1"].min_runtime_s == 60 + sim.plans[1].duration_s > 60
    assert sim.limits_for(2, Thresholds()) == {}


def test_own_thresholds_replace_the_general_ones(db):
    sim = start(db, cluster(id=None, max_battery_s=60, min_charge=0))
    limits = sim.limits_for(1, Thresholds(max_battery_s=300, min_charge=50, min_runtime_s=120))["1"]
    assert (limits.max_battery_s, limits.min_charge) == (60, 0)  # zéro est une valeur, pas une absence
    assert limits.min_runtime_s == 120 + sim.plans[1].duration_s and limits.label == "Prod"


def test_only_the_infrastructure_whose_threshold_is_reached_runs(db):
    db.save_cluster(cluster(id=None))
    db.save_inventory(1, inventory())
    sim = start(db, cluster(id=None, name="Essais"))
    sim.tick({1: State(power="batterie", triggers={"1": Trigger(), "2": Trigger(True, "x")})}, 5)
    assert set(sim.active) == {2}
    sim.tick({1: State(power="batterie", triggers={"1": Trigger(True, "y"), "2": Trigger(True, "x")})}, 10)
    assert set(sim.active) == {1, 2}


def test_warns_when_overnut_goes_down_with_one_of_several(db):
    db.save_cluster(cluster(id=None, name="Autre"))
    sim = start(db, cluster(id=None, overnut_vm="web"))
    assert any("Autre" in p.message for p in sim.plans[2].problems)
    assert not any("OverNUT s'arrête avec cette" in p.message for p in sim.plans[1].problems)


def test_manual_simulation(db, sim):
    run = db.get_run(sim.simulate_now(1, "chef"))
    assert run["status"] == "terminée" and len(run["stages"]) == 11
    assert kinds(sim) == []


def test_deleted_cluster_stops_its_run(db, sim):
    sim.tick({1: DUE}, 5)
    db.delete_cluster(1)
    sim.reload()
    sim.tick({1: DUE}, 10)
    assert sim.active == {}


async def test_unreadable_host_keeps_known_vms(monkeypatch):
    def read(host):
        if host.name == "B":
            raise ReadError("connexion impossible.")
        if host.name == "C":
            raise RuntimeError("secret interne")
        return [Vm("nouvelle", "A")]

    monkeypatch.setattr(simulation.vsphere, "read_host", read)
    monkeypatch.setattr(simulation.windows, "read_datacore", lambda host: DatacoreInfo(state="Online"))
    result = await read_inventory(cluster(), inventory())
    assert {v.name for v in result.vms if v.host == "A"} == {"nouvelle"}
    assert {v.name for v in result.vms if v.host == "B"} == {"sql2", "vcenter", "SSV-B"}
    assert result.errors["B"] == "connexion impossible." and "secret" not in result.errors["C"]
    assert set(result.datacore) == {"A", "B"}


async def test_problems_are_reported_once(db, sim, monkeypatch):
    monkeypatch.setattr(simulation.vsphere, "read_host", lambda host: [])
    monkeypatch.setattr(simulation.windows, "read_datacore", lambda host: DatacoreInfo(state="Online"))
    for _ in range(2):
        sim.refresh(1)
        while sim.refreshing:
            await __import__("asyncio").sleep(0.01)
    assert kinds(sim) == ["controle"]
    await sim.close()


def test_shutdown_commands_stay_in_one_file():
    """Garantie : la simulation ne peut rien arrêter, et seul l'arrêt réel utilise le fichier des ordres."""
    from pathlib import Path

    forbidden = ("Stop-", "Disable-", "Restart-", "ShutdownGuest", "PowerOff", "ShutdownHost", "Shutdown_Task",
                 ".Shutdown(", "TerminateVM", "shutdown.exe", "Suspend-")
    for path in (Path(__file__).parent.parent / "overnut").rglob("*.py"):
        if path.name == "vsphere_actions.py":
            continue
        assert "vsphere_actions" not in path.read_text() or path.name == "execution.py"
        for word in forbidden:
            assert word not in path.read_text(), f"{word} dans {path.name}"
