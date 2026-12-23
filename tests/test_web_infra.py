import pytest
from test_web import UPS, admin, app, reader  # noqa: F401

from overnut.infra import simulation
from overnut.infra.planner import DatacoreInfo, Vm

HOST = {"name": "ESX 1", "address": "192.0.2.21", "username": "lecture", "password": "secret-esx", "ups_ids": "1",
        "min_ups": "1", "datacore": "vm", "dc_vm": "SSV1", "dc_address": "192.0.2.31", "dc_username": "u",
        "dc_password": "secret-ssv"}
CLUSTER = {"name": "Prod <1>", "kind": "vsphere", "overnut_vm": "", "infra_vms": "vcenter\r\nad1\r\n",
           "vm_timeout_s": "300", "datacore_timeout_s": "600", "host_timeout_s": "600"}


@pytest.fixture(autouse=True)
def fake_reads(monkeypatch):
    monkeypatch.setattr(simulation.vsphere, "read_host",
                        lambda host: [Vm("web", host.name), Vm(host.dc_vm, host.name), Vm("vcenter", host.name)])
    monkeypatch.setattr(simulation.windows, "read_datacore", lambda host: DatacoreInfo(state="Online"))


@pytest.fixture
async def infra(app, admin):  # noqa: F811
    await admin.post("/onduleurs/ajouter", data=UPS)
    assert (await admin.post("/infrastructures/ajouter", data=CLUSTER)).headers["location"] == "/infrastructures/1"
    assert (await admin.post("/infrastructures/1/hotes/ajouter", data=HOST)).status_code == 303
    change = CLUSTER | {"last_host": "ESX 1"}
    assert (await admin.post("/infrastructures/1/modifier", data=change)).status_code == 303
    simulator = app.state.monitor.simulator
    while simulator._tasks:
        await next(iter(simulator._tasks))
    return admin


async def test_configuration_and_simulation(app, infra):  # noqa: F811
    text = (await infra.get("/infrastructures/1")).text
    assert "Prod &lt;1&gt;" in text and "Arrêter le serveur DataCore de ESX 1" in text
    answer = await infra.post("/infrastructures/1/simuler")
    text = (await infra.get(answer.headers["location"])).text
    assert "Aucun ordre n&#39;a été envoyé" in text or "Aucun ordre n'a été envoyé" in text
    assert "Arrêter la VM DataCore SSV1" in text
    assert (await infra.get("/infrastructures")).status_code == 200


async def test_host_secrets_never_reach_the_browser(app, infra):  # noqa: F811
    form = (await infra.get("/infrastructures/1/hotes/ESX%201/modifier")).text
    assert "secret-" not in form and 'value="1" checked' in form
    change = HOST | {"password": "", "dc_password": "", "name": "ESX 2"}
    assert (await infra.post("/infrastructures/1/hotes/ESX%201/modifier", data=change)).status_code == 303
    cluster = app.state.db.get_cluster(1)
    assert cluster.hosts[0].password == "secret-esx" and cluster.hosts[0].dc_password == "secret-ssv"
    assert cluster.last_host == "ESX 2"
    refused = await infra.post("/infrastructures/1/hotes/ajouter", data=HOST | {"address": "a b"})
    assert refused.status_code == 400 and "secret-" not in refused.text


async def test_groups(app, infra):  # noqa: F811
    for name in ("Bases", "Web"):
        group = {"name": name, "vms": f"{name}1\n{name}2", "timeout_s": "60"}
        assert (await infra.post("/infrastructures/1/groupes/ajouter", data=group)).status_code == 303
    await infra.post("/infrastructures/1/groupes/Web/monter")
    assert [g.name for g in app.state.db.get_cluster(1).groups] == ["Web", "Bases"]
    clash = {"name": "Autre", "vms": "VCENTER", "timeout_s": "60"}
    answer = await infra.post("/infrastructures/1/groupes/ajouter", data=clash)
    assert answer.status_code == 400 and "deux rôles" in answer.text
    await infra.post("/infrastructures/1/groupes/Web/supprimer")
    assert [g.name for g in app.state.db.get_cluster(1).groups] == ["Bases"]


async def test_ups_in_use_cannot_be_deleted(app, infra):  # noqa: F811
    assert (await infra.post("/onduleurs/1/supprimer")).status_code == 409
    await infra.post("/infrastructures/1/hotes/ESX%201/supprimer")
    assert (await infra.post("/onduleurs/1/supprimer")).status_code == 303


async def test_unknown_ups_is_refused(infra):
    answer = await infra.post("/infrastructures/1/hotes/ajouter", data=HOST | {"name": "X", "ups_ids": "99"})
    assert answer.status_code == 400


async def test_reader_rights(app, infra, reader):  # noqa: F811
    assert (await reader.get("/infrastructures/1")).status_code == 200
    for path in ("ajouter", "1/modifier", "1/supprimer", "1/inventaire", "1/simuler", "1/hotes/ajouter",
                 "1/hotes/ESX%201/modifier", "1/hotes/ESX%201/supprimer", "1/groupes/ajouter", "1/armer", "1/desarmer",
                 "1/arreter", "1/annuler"):
        assert (await reader.post(f"/infrastructures/{path}", data=HOST)).status_code == 403, path
    assert (await reader.get("/infrastructures/1/hotes/ESX%201/modifier")).status_code == 403


async def test_delete_and_missing(infra):
    for path in ("/infrastructures/9", "/simulations/9", "/infrastructures/1/hotes/Z/modifier"):
        assert (await infra.get(path)).status_code == 404
    await infra.post("/infrastructures/1/supprimer")
    assert (await infra.get("/infrastructures/1")).status_code == 404


ESX = HOST | {"datacore": "non", "dc_vm": "", "dc_address": "", "dc_username": "", "dc_password": ""}


@pytest.fixture
async def armable(app, admin, monkeypatch):  # noqa: F811
    monkeypatch.setattr(simulation.vsphere, "read_host", lambda host: [Vm("web", host.name, uuid="1")])
    simulator = app.state.monitor.simulator
    monkeypatch.setattr(simulator, "allowed", True)
    await admin.post("/onduleurs/ajouter", data=UPS)
    await admin.post("/infrastructures/ajouter", data=CLUSTER | {"infra_vms": ""})
    await admin.post("/infrastructures/1/hotes/ajouter", data=ESX)
    while simulator._tasks:
        await next(iter(simulator._tasks))
    return admin


async def test_arming_needs_the_exact_name_and_any_change_disarms(app, armable):  # noqa: F811
    simulator, name = app.state.monitor.simulator, {"confirmation": CLUSTER["name"]}
    assert (await armable.post("/infrastructures/1/arreter", data=name)).status_code == 409
    assert (await armable.post("/infrastructures/1/armer", data={"confirmation": "Prod"})).status_code == 400
    assert not simulator.is_live(simulator.clusters[1])
    assert (await armable.post("/infrastructures/1/armer", data=name)).status_code == 303
    assert simulator.is_live(simulator.clusters[1])
    assert "Arrêt réel armé" in (await armable.get("/infrastructures/1")).text
    group = {"name": "Web", "vms": "web", "timeout_s": "60"}
    await armable.post("/infrastructures/1/groupes/ajouter", data=group)
    assert not simulator.is_live(simulator.clusters[1])
    kinds = [e["kind"] for e in app.state.db.events()]
    assert "arret_arme" in kinds and "arret_desarme" in kinds


async def test_arming_is_refused_without_the_container_lock(app, armable, monkeypatch):  # noqa: F811
    monkeypatch.setattr(app.state.monitor.simulator, "allowed", False)
    answer = await armable.post("/infrastructures/1/armer", data={"confirmation": CLUSTER["name"]})
    assert answer.status_code == 409 and "OVERNUT_ALLOW_SHUTDOWN" in answer.text


async def test_datacore_cannot_be_armed(app, infra, monkeypatch):  # noqa: F811
    monkeypatch.setattr(app.state.monitor.simulator, "allowed", True)
    answer = await infra.post("/infrastructures/1/armer", data={"confirmation": CLUSTER["name"]})
    assert answer.status_code == 409 and "DataCore" in answer.text


async def test_manual_shutdown_freezes_the_configuration(app, armable, monkeypatch):  # noqa: F811
    simulator, name = app.state.monitor.simulator, {"confirmation": CLUSTER["name"]}
    monkeypatch.setattr("overnut.infra.vsphere_actions.stop_vms",
                        lambda host, orders, stop, report: stop.wait(5) and report("1", "arrêt demandé"))
    await armable.post("/infrastructures/1/armer", data=name)
    page = (await armable.post("/infrastructures/1/arreter", data=name)).headers["location"]
    assert "Annuler la séquence" in (await armable.get(page)).text
    for path in ("supprimer", "desarmer", "groupes/ajouter", "arreter"):
        data = {"name": "Web", "vms": "web", "timeout_s": "60"} | name
        assert (await armable.post(f"/infrastructures/1/{path}", data=data)).status_code == 409, path
    assert (await armable.post("/infrastructures/1/annuler")).status_code == 303
    while simulator._tasks:
        await next(iter(simulator._tasks))
    text = (await armable.get(page)).text
    assert "annulée" in text and "Annuler la séquence" not in text
    assert (await armable.post("/infrastructures/1/annuler")).status_code == 409


async def test_own_thresholds_form(app, infra):  # noqa: F811
    text = (await infra.get("/infrastructures/1")).text
    assert text.count("réglage général") == 3
    change = CLUSTER | {"last_host": "ESX 1", "max_battery_s": "120", "min_charge": "0", "min_runtime_s": ""}
    assert (await infra.post("/infrastructures/1/modifier", data=change)).status_code == 303
    cluster = app.state.db.get_cluster(1)
    assert (cluster.max_battery_s, cluster.min_charge, cluster.min_runtime_s) == (120, 0, None)
    text = (await infra.get("/infrastructures/1")).text
    assert "Plus de 2 min sur batterie" in text and text.count("propre à cette infrastructure") == 2
    assert 'name="min_charge" min="0" max="100" value="0"' in (await infra.get("/infrastructures/1/modifier")).text
    await infra.post("/infrastructures/1/modifier", data=change | {"max_battery_s": "", "min_charge": ""})
    assert app.state.db.get_cluster(1).max_battery_s is None
    refused = await infra.post("/infrastructures/1/modifier", data=change | {"min_charge": "150"})
    assert refused.status_code == 400
