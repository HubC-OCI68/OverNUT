from overnut.engine import Reading, State, Thresholds, step

LIMITS = Thresholds()


def on(*flags, charge=100, runtime=1800):
    return Reading(True, frozenset(flags), charge, runtime)


LOST = Reading(False)


def play(state, *steps, limits=LIMITS):
    """Déroule des (mesure, durée) et renvoie les types d'événements."""
    return [e.kind for reading, dt in steps for e in step(state, reading, dt, limits)]


def on_battery():
    state = State()
    assert play(state, (on("OL"), 0), (on("OB", "DISCHRG"), 5)) == ["sur_batterie"]
    return state


def test_first_online_reading_is_silent():
    state = State()
    assert play(state, (on("OL"), 0)) == []
    assert state.power == "secteur"


def test_outage_then_return_before_threshold():
    state = on_battery()
    assert play(state, (on("OB"), 100), (on("OL", "CHRG", charge=40, runtime=60), 5)) == ["retour_secteur"]
    assert state.battery_s == 0 and not state.shutdown_due


def test_shutdown_after_time_on_battery():
    state = on_battery()
    assert play(state, (on("OB"), 299)) == []
    assert play(state, (on("OB"), 1), (on("OB"), 60)) == ["arret_requis"]


def test_low_charge_needs_two_readings():
    state = on_battery()
    assert play(state, (on("OB", charge=49), 5), (on("OB", charge=60), 5), (on("OB", charge=49), 5)) == []
    assert play(state, (on("OB", charge=49), 5)) == ["arret_requis"]
    assert "49 %" in state.shutdown_reason


def test_charge_at_threshold_does_not_trigger():
    state = on_battery()
    assert play(state, (on("OB", charge=50), 5), (on("OB", charge=50), 5)) == []


def test_short_runtime():
    state = on_battery()
    assert play(state, (on("OB", runtime=299), 5), (on("OB", runtime=299), 5)) == ["arret_requis"]


def test_low_battery_is_immediate():
    state = on_battery()
    assert play(state, (on("OB", "LB"), 5)) == ["batterie_faible", "arret_requis"]


def test_low_battery_on_mains_does_not_trigger():
    assert play(State(), (on("OL", "LB", charge=5, runtime=10), 5), (on("OL", "LB", charge=5, runtime=10), 5)) == []


def test_missing_measures_still_trigger_on_time():
    state = on_battery()
    assert play(state, (on("OB", charge=None, runtime=None), 300)) == ["arret_requis"]


def test_unreachable_on_mains_only_warns():
    state = State()
    assert play(state, (on("OL"), 0), (LOST, 29)) == []
    assert play(state, (LOST, 1), (LOST, 5000)) == ["communication_perdue"]
    assert not state.shutdown_due
    assert play(state, (on("OL"), 5)) == ["communication_retablie"]


def test_countdown_continues_when_unreachable_on_battery():
    state = on_battery()
    assert play(state, (LOST, 30), (LOST, 269)) == ["communication_perdue"]
    assert play(state, (LOST, 1)) == ["arret_requis"]


def test_bypass_keeps_previous_power_state():
    state = on_battery()
    assert play(state, (on("BYPASS"), 5)) == []
    assert state.power == "batterie"


def test_battery_wins_when_both_flags_are_present():
    state = State()
    play(state, (on("OL", "OB"), 0))
    assert state.power == "batterie"


def test_health_events_fire_once():
    assert play(State(), (on("OL", "RB", "OVER"), 0), (on("OL", "RB", "OVER"), 5)) == [
        "batterie_a_remplacer", "surcharge",
    ]


def test_stale_battery_state_after_restart_does_not_trigger_alone():
    """L'hôte d'OverNUT a redémarré après la coupure et NUT n'est pas encore prêt."""
    state = State(power="batterie", battery_s=5000, confirmed=False)
    assert play(state, (LOST, 5), (LOST, 30)) == ["communication_perdue"]
    assert not state.shutdown_due
    assert play(state, (on("OL"), 5)) == ["communication_retablie", "retour_secteur"]


def test_battery_confirmed_after_restart_triggers():
    state = State(power="batterie", battery_s=5000, confirmed=False)
    assert play(state, (on("OB"), 5)) == ["arret_requis"]


def test_negative_elapsed_time_is_ignored():
    state = on_battery()
    play(state, (on("OB"), -1000))
    assert state.battery_s == 0


def test_state_survives_serialisation():
    state = on_battery()
    assert State.from_dict({**state.to_dict(), "champ_futur": 1}) == state


def test_each_infrastructure_has_its_own_trigger():
    state = on_battery()
    rules = {"1": Thresholds(max_battery_s=60, label="Essais"), "2": Thresholds(max_battery_s=600, label="Prod")}
    [event] = step(state, on("OB"), 60, LIMITS, rules)
    assert "« Essais »" in event.message
    assert state.due_for("1") and not state.due_for("2") and state.shutdown_due
    assert step(state, on("OB"), 300, LIMITS, rules) == []  # le seuil général ne compte plus
    [event] = step(state, on("OB"), 300, LIMITS, rules)
    assert "« Prod »" in event.message and "10 min" in state.shutdown_reason
    step(state, on("OL"), 5, LIMITS, rules)
    assert not state.shutdown_due


def test_two_low_measures_are_needed_for_each_infrastructure():
    state = on_battery()
    rules = {"1": Thresholds(min_charge=80), "2": Thresholds(min_charge=60)}
    step(state, on("OB", charge=70), 5, LIMITS, rules)
    step(state, on("OB", charge=50), 5, LIMITS, rules)
    assert state.due_for("1") and not state.due_for("2")
    step(state, on("OB", charge=50), 5, LIMITS, rules)
    assert state.due_for("2")


def test_triggers_survive_storage_and_old_states_load():
    state = on_battery()
    step(state, on("OB", "LB"), 5, LIMITS, {"7": LIMITS})
    assert State.from_dict(state.to_dict()) == state and state.due_for("7")
    old = State.from_dict({"power": "batterie", "battery_s": 90, "shutdown_due": True, "low_measures": 1})
    assert old.battery_s == 90 and not old.shutdown_due
