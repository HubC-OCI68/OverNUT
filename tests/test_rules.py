import re
from pathlib import Path

import pytest
from test_web import UPS, admin, app, reader  # noqa: F401
from test_web_infra import HOST, fake_reads, infra  # noqa: F401

from overnut import rules
from overnut.engine import CRITICAL, INFO, WARNING, Event, State, Trigger
from overnut.rules import AlertRule, Reminders, Target, ongoing, wanted

OUTAGE, RETURN = Event("sur_batterie", WARNING, ""), Event("retour_secteur", INFO, "")
DUE = Event("arret_requis", CRITICAL, "")
START = Event("simulation_debut", WARNING, "")
UPS1, UPS2 = Target("onduleur", 1), Target("onduleur", 2)
RULE = {"name": "Règle", "enabled": "on", "level": "info", "scope": "tout", "repeat_min": "0"}


def rule(**fields):
    return AlertRule(name="r", **fields)


@pytest.mark.parametrize(("level", "expected"), [("info", 3), ("attention", 2), ("critique", 1)])
def test_level(level, expected):
    assert [e for e in (RETURN, OUTAGE, DUE) if rule(level=level).matches(UPS1, e)] == [RETURN, OUTAGE, DUE][-expected:]


def test_targets_and_actions():
    only_first = rule(everything=False, ups_ids=[1])
    assert only_first.matches(UPS1, OUTAGE) and not only_first.matches(UPS2, OUTAGE)
    assert not only_first.matches(Target("infrastructure", 1, frozenset({"A"})), START)
    host = rule(everything=False, hosts=["1:A"])
    assert host.matches(Target("infrastructure", 1, frozenset({"A", "B"})), START)
    assert not host.matches(Target("infrastructure", 1, frozenset({"B"})), START)
    assert not host.matches(Target("infrastructure", 2, frozenset({"A"})), START)
    assert host.matches(Target("infrastructure", None), START)
    assert rule(everything=False, cluster_ids=[1]).matches(Target("infrastructure", 1), START)
    power = rule(actions=["coupure"])
    assert power.matches(UPS1, OUTAGE) and not power.matches(UPS1, DUE)


def test_any_enabled_rule_is_enough():
    assert wanted([rule(level="critique"), rule(actions=["coupure"])], UPS1, OUTAGE)
    assert not wanted([rule(enabled=False)], UPS1, DUE) and not wanted([], UPS1, DUE)


def test_every_ups_event_has_an_action():
    source = (Path(rules.__file__).parent / "engine.py").read_text()
    kinds = set(re.findall(r'Event\(\s*"(\w+)"', source))
    assert len(kinds) >= 8 and kinds <= rules.KIND_ACTIONS.keys()


def test_reminders_follow_the_shortest_interval_and_group_problems():
    reminders, repeat = Reminders(), [rule(repeat_min=60), rule(repeat_min=10, level="critique"), rule()]
    outage = ongoing(State(power="batterie", battery_s=60), 80)
    both = ongoing(State(power="batterie", battery_s=660, triggers={"1": Trigger(True, "x")}), 70)
    assert reminders.due(repeat, UPS1, outage, 0) is None
    assert reminders.due(repeat, UPS1, outage, 700) is None  # niveau attention : 60 min
    assert reminders.due(repeat, UPS1, both, 1000) is None
    sent = reminders.due(repeat, UPS1, both, 1600)
    assert sent.kind == "rappel" and sent.severity == CRITICAL
    assert "sur batterie depuis 11 min, charge 70 %" in sent.message and "condition d'arrêt" in sent.message
    assert reminders.due(repeat, UPS1, both, 1610) is None
    assert reminders.due(repeat, UPS2, both, 1610) is None


def test_a_new_problem_starts_a_new_interval():
    reminders, repeat = Reminders(), [rule(repeat_min=10)]
    outage = ongoing(State(power="batterie"), None)
    reminders.due(repeat, UPS1, outage, 0)
    reminders.due(repeat, UPS1, [], 500)
    assert reminders.due(repeat, UPS1, outage, 700) is None
    assert reminders.due(repeat, UPS1, outage, 1300)
    assert Reminders().due([rule()], UPS1, outage, 0) is None


# Avec le moniteur et les pages

@pytest.fixture
def sent(app, monkeypatch):  # noqa: F811
    messages = []
    monkeypatch.setattr(app.state.monitor.alerter, "publish", lambda source, event: messages.append((source, event)))
    return messages


async def test_default_sends_everything_as_before(app, admin, sent, upsd):  # noqa: F811
    await admin.post("/onduleurs/ajouter", data=UPS | {"label": "Baie"})
    upsd.ups["baie1"] = {"ups.status": "OB"}
    await app.state.monitor.poll()
    assert [(s, e.kind) for s, e in sent] == [("Baie", "sur_batterie")]


async def test_filtered_event_stays_in_the_journal_and_reminder_is_sent(app, admin, sent, upsd):  # noqa: F811
    monitor = app.state.monitor
    await admin.post("/onduleurs/ajouter", data=UPS | {"label": "Baie"})
    monitor.db.save_alert_rules([rule(level="critique")])
    upsd.ups["baie1"] = {"ups.status": "OB"}
    await monitor.poll()
    assert sent == [] and monitor.db.events(1)[0]["kind"] == "sur_batterie"
    monitor.db.save_alert_rules([rule(repeat_min=5)])
    for key in monitor.reminders._last:
        monitor.reminders._last[key] -= 300
    await monitor.poll()
    await monitor.poll()
    assert [e.kind for _, e in sent] == ["rappel"]
    assert "rappel" not in {e["kind"] for e in monitor.db.events()}


async def test_sequence_alerts_concern_the_stopped_hosts(app, infra, sent):  # noqa: F811
    monitor = app.state.monitor
    await infra.post("/onduleurs/ajouter", data=UPS | {"name": "baie2"})
    await infra.post("/infrastructures/1/hotes/ajouter",
                     data=HOST | {"name": "ESX 2", "ups_ids": "2", "datacore": "non"})
    monitor.db.save_alert_rules([rule(everything=False, hosts=["1:ESX 2"], actions=["sequence"])])
    states = {1: State(power="batterie", triggers={"1": Trigger(True, "x")}), 2: State(power="secteur")}
    monitor.simulator.tick(states, 0)
    monitor.simulator.tick({1: State(power="secteur"), 2: State(power="secteur")}, 1)
    assert sent == [] and monitor.simulator.active == {}
    states = {1: State(power="secteur"), 2: State(power="batterie", triggers={"1": Trigger(True, "x")})}
    monitor.simulator.tick(states, 2)
    monitor.simulator.tick(states, 9999)
    assert [e.kind for _, e in sent] == ["simulation_debut", "simulation_fin"]


async def test_rule_pages(app, infra):  # noqa: F811
    db = app.state.db
    assert "Toutes les alertes" in (await infra.get("/reglages")).text
    data = RULE | {"name": "Baie <1>", "level": "critique", "scope": "choix", "ups_ids": ["1"], "hosts": ["1:ESX 1"],
                   "actions": ["arret", "sequence"], "repeat_min": "90"}
    assert (await infra.post("/reglages/regles/ajouter", data=data)).status_code == 303
    saved = db.alert_rules()[1]
    assert (saved.id, saved.level, saved.repeat_min) == (2, "critique", 90)
    assert (saved.ups_ids, saved.hosts) == ([1], ["1:ESX 1"])
    text = (await infra.get("/reglages")).text
    assert "Baie &lt;1&gt;" in text and "Toutes les 90 min" in text and "ESX 1 (Prod &lt;1&gt;)" in text
    form = (await infra.get("/reglages/regles/2/modifier")).text
    assert 'value="1:ESX 1" checked' in form and 'value="arret" checked' in form
    await infra.post("/reglages/regles/2/modifier", data=RULE | {"name": "Tout", "ups_ids": "1"})
    assert db.alert_rules()[1].everything and db.alert_rules()[1].ups_ids == []
    for rule_id in (1, 2):
        assert (await infra.post(f"/reglages/regles/{rule_id}/supprimer")).status_code == 303
    assert db.alert_rules() == [] and "aucune alerte n'est envoyée" in (await infra.get("/reglages")).text
    assert (await infra.get("/reglages/regles/2/modifier")).status_code == 404


@pytest.mark.parametrize("change", [
    {"name": " "}, {"level": "x"}, {"repeat_min": "-1"}, {"repeat_min": "abc"}, {"actions": "x"}, {"scope": "choix"},
    {"scope": "choix", "ups_ids": "1", "actions": "sequence"},
    {"scope": "choix", "cluster_ids": "1", "actions": "coupure"},
])
async def test_useless_or_invalid_rules_are_refused(app, admin, change):  # noqa: F811
    answer = await admin.post("/reglages/regles/ajouter", data=RULE | change)
    assert answer.status_code == 400 and 'role="alert"' in answer.text and len(app.state.db.alert_rules()) == 1


async def test_rules_follow_renamed_and_deleted_targets(app, infra):  # noqa: F811
    db = app.state.db
    db.save_alert_rules([rule(everything=False, ups_ids=[1], cluster_ids=[1], hosts=["1:ESX 1"])])
    await infra.post("/infrastructures/1/hotes/ESX%201/modifier", data=HOST | {"name": "ESX 9"})
    assert db.alert_rules()[0].hosts == ["1:ESX 9"]
    await infra.post("/infrastructures/1/hotes/ESX%209/supprimer")
    assert db.alert_rules()[0].hosts == []
    await infra.post("/infrastructures/1/supprimer")
    await infra.post("/onduleurs/1/supprimer")
    assert not db.alert_rules()[0].has_target


async def test_readers_cannot_touch_rules(admin, reader):  # noqa: F811
    for path in ("ajouter", "1/modifier", "1/supprimer"):
        assert (await reader.post(f"/reglages/regles/{path}", data=RULE)).status_code == 403
    assert (await reader.get("/reglages/regles/ajouter")).status_code == 403
