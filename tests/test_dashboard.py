import pytest
from test_web import UPS, admin, app, reader  # noqa: F401
from test_web_infra import fake_reads, infra  # noqa: F401

from overnut.dashboard import flow, power
from overnut.engine import State, Trigger
from overnut.infra.models import Host
from overnut.models import Ups
from overnut.monitor import Live


def live(status="", **variables):
    ups = Ups(name="u", host="192.0.2.1", snmp_version="v1", community="c")
    names = {k.replace("_", "."): v for k, v in variables.items()}
    return Live(ups, State(power="secteur"), 0, variables={"ups.status": status} | names if status else names)


@pytest.mark.parametrize(("status", "mode", "battery"), [
    ("OL", "secteur", "repos"), ("OL CHRG", "secteur", "charge"), ("OL DISCHRG", "secteur", "decharge"),
    ("OB LB", "batterie", "decharge"), ("OL OB", "batterie", "decharge"), ("OL BYPASS", "bypass", "repos"),
    ("BYPASS", "bypass", "repos"), ("OFF", "arret", "repos"), ("RB", "inconnu", "repos"), ("WAIT", "inconnu", "repos"),
])
def test_flow_follows_the_measured_status(status, mode, battery):
    result = flow(live(status))
    assert (result["mode"], result["batterie"]) == (mode, battery)
    assert result["sorties"][0]["active"] == (mode in ("secteur", "batterie", "bypass"))


def test_flow_of_a_silent_ups_shows_nothing_active():
    """L'état mémorisé dit « secteur », mais plus rien n'est mesuré."""
    result = flow(live())
    assert result["mode"] == "inconnu" and not result["sorties"][0]["active"]


def test_flow_lists_outlet_groups_when_published():
    item = live("OL", outlet_1_status="on", outlet_2_status="off", outlet_2_desc="Baie", outlet_count="2",
                outlet_id="0", outlet_desc="Main Outlet", outlet_group_1_name="x")
    assert [(s["nom"], s["active"]) for s in flow(item)["sorties"]] == [
        ("Sortie", True), ("Groupe 1", True), ("Baie", False)]
    item.variables["ups.status"] = "OFF"
    assert not any(s["active"] for s in flow(item)["sorties"])


def test_host_power():
    host = Host(name="h", address="192.0.2.2", username="u", password="p", ups_ids=[1, 2], min_ups=1)
    mains, battery = State(power="secteur"), State(power="batterie")
    due = State(power="batterie", triggers={"1": Trigger(True, "essai")})
    lost = State(power="secteur", comm_lost=True)
    assert power(host, {1: mains, 2: mains}, "1") == "secteur"
    assert power(host, {1: mains, 2: battery}, "1") == power(host, {1: mains, 2: lost}, "1") == "reduite"
    assert power(host, {1: battery, 2: battery}, "1") == "batterie"
    assert power(host, {1: due, 2: due}, "1") == "arret"
    assert power(host, {}, "1") == power(host, {1: lost, 2: lost}, "1") == "inconnue"
    assert power(host.model_copy(update={"ups_ids": []}), {}, "1") == "aucun"
    assert power(host, {1: due, 2: due}, "2") == "batterie"  # seuil d'une autre infrastructure


async def test_infrastructure_nodes_are_on_the_dashboard(app, infra, reader):  # noqa: F811
    for path in ("/", "/fragments/tableau"):
        text = (await reader.get(path)).text
        assert "Prod &lt;1&gt;" in text and "ESX 1" in text and "3 VM, dont 3 allumées" in text
        for icon in ("onduleur", "hyperviseur", "serveur", "vm", "stockage"):
            assert f'href="#i-{icon}"' in text
        assert "<1>" not in text


async def test_ups_fragment(app, admin):  # noqa: F811
    await admin.post("/onduleurs/ajouter", data=UPS)
    app.state.monitor.live[1].variables = {"ups.status": "OB", "battery.charge": "71"}
    text = (await admin.get("/fragments/onduleurs/1")).text
    assert "la batterie alimente la sortie" in text and "71" in text
    app.state.monitor.live[1].variables = {"ups.status": "OL BYPASS"}
    assert "sans protection" in (await admin.get("/fragments/tableau")).text
    assert (await admin.get("/fragments/onduleurs/9")).status_code == 404
    await admin.post("/onduleurs/1/modifier", data={k: v for k, v in UPS.items() if k != "enabled"})
    assert "Désactivé" in (await admin.get("/onduleurs/1")).text


async def test_back_links(infra):  # noqa: F811
    pages = {
        "/onduleurs/1": "/", "/onduleurs/ajouter": "/", "/onduleurs/1/modifier": "/onduleurs/1",
        "/infrastructures/1": "/infrastructures", "/infrastructures/ajouter": "/infrastructures",
        "/infrastructures/1/modifier": "/infrastructures/1", "/infrastructures/1/hotes/ajouter": "/infrastructures/1",
        "/infrastructures/1/hotes/ESX%201/modifier": "/infrastructures/1",
        "/infrastructures/1/groupes/ajouter": "/infrastructures/1",
    }
    for path, target in pages.items():
        assert f'<p class="back"><a href="{target}">' in (await infra.get(path)).text, path
    for referer, target in (("https://test/", "/"), ("https://ailleurs/", "/infrastructures")):
        text = (await infra.get("/infrastructures/1", headers={"Referer": referer})).text
        assert f'<p class="back"><a href="{target}">' in text
