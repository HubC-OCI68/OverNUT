"""Suivi d'un onduleur : transforme des mesures en événements.

Ce module ne fait aucune entrée-sortie. Le temps lui est fourni en durée écoulée (dt),
mesurée par l'appelant sur une horloge monotone : un changement d'heure système
ne peut donc pas déclencher un arrêt.
"""

from dataclasses import asdict, dataclass, fields

INFO, WARNING, CRITICAL = "info", "attention", "critique"


@dataclass(frozen=True)
class Thresholds:
    max_battery_s: int = 300
    min_charge: int = 50
    min_runtime_s: int = 300
    comm_grace_s: int = 30


@dataclass(frozen=True)
class Reading:
    """Mesure d'un onduleur. reachable=False si NUT n'a pas de donnée fraîche."""

    reachable: bool
    flags: frozenset[str] = frozenset()
    charge: float | None = None
    runtime_s: float | None = None


@dataclass(frozen=True)
class Event:
    kind: str
    severity: str
    message: str


@dataclass
class State:
    power: str = "inconnu"  # inconnu, secteur, batterie
    battery_s: float = 0
    unreachable_s: float = 0
    comm_lost: bool = False
    low: bool = False
    low_measures: int = 0
    shutdown_due: bool = False
    shutdown_reason: str = ""
    replace_battery: bool = False
    overload: bool = False
    # Faux après un redémarrage d'OverNUT, jusqu'à la première mesure reçue. Un état
    # « batterie » relu sur disque peut dater d'une coupure terminée : il ne doit pas
    # déclencher d'arrêt à lui seul.
    confirmed: bool = True

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "State":
        known = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in data.items() if k in known})


def minutes(seconds: float) -> str:
    seconds = round(seconds)
    if seconds < 60:
        return f"{seconds} s"
    whole, rest = divmod(seconds, 60)
    return f"{whole} min {rest} s" if rest else f"{whole} min"


def step(state: State, reading: Reading, dt: float, limits: Thresholds) -> list[Event]:
    """Met à jour state et renvoie les événements survenus."""
    events: list[Event] = []
    was_on_battery = state.power == "batterie"
    if was_on_battery:
        # Le décompte continue aussi quand l'onduleur ne répond plus.
        state.battery_s += max(0.0, dt)

    if reading.reachable:
        _communication_ok(state, events)
        _power(state, reading, events, was_on_battery)
        _health(state, reading, events)
    else:
        _communication_failed(state, dt, limits, events)

    if state.power == "batterie" and state.confirmed:
        _shutdown_conditions(state, reading, limits, events)
    return events


def _communication_ok(state: State, events: list[Event]) -> None:
    state.unreachable_s = 0
    state.confirmed = True
    if state.comm_lost:
        state.comm_lost = False
        events.append(Event("communication_retablie", INFO, "Communication rétablie."))


def _communication_failed(state: State, dt: float, limits: Thresholds, events: list[Event]) -> None:
    state.unreachable_s += max(0.0, dt)
    state.low_measures = 0
    if state.comm_lost or state.unreachable_s < limits.comm_grace_s:
        return
    state.comm_lost = True
    if state.power == "batterie" and not state.confirmed:
        message = "Onduleur injoignable depuis le démarrage d'OverNUT. Dernier état connu : sur batterie."
        events.append(Event("communication_perdue", CRITICAL, message))
    elif state.power == "batterie":
        message = "Onduleur injoignable alors qu'il était sur batterie. Le décompte continue."
        events.append(Event("communication_perdue", CRITICAL, message))
    else:
        events.append(Event("communication_perdue", WARNING, "Onduleur injoignable."))


def _power(state: State, reading: Reading, events: list[Event], was_on_battery: bool) -> None:
    # OB l'emporte si l'onduleur annonce aussi OL. Sans l'un ni l'autre
    # (bypass, sortie coupée), l'état précédent est conservé.
    if "OB" in reading.flags:
        if not was_on_battery:
            state.power, state.battery_s = "batterie", 0
            details = f" Charge {reading.charge:.0f} %." if reading.charge is not None else ""
            events.append(Event("sur_batterie", WARNING, f"Coupure de courant, passage sur batterie.{details}"))
        if "LB" in reading.flags and not state.low:
            state.low = True
            events.append(Event("batterie_faible", CRITICAL, "Batterie faible signalée par l'onduleur."))
    elif "OL" in reading.flags:
        if was_on_battery:
            events.append(
                Event("retour_secteur", INFO, f"Retour du courant après {minutes(state.battery_s)} sur batterie.")
            )
        state.power, state.battery_s = "secteur", 0
        state.low = state.shutdown_due = False
        state.low_measures, state.shutdown_reason = 0, ""


def _health(state: State, reading: Reading, events: list[Event]) -> None:
    replace, overload = "RB" in reading.flags, "OVER" in reading.flags
    if replace and not state.replace_battery:
        events.append(Event("batterie_a_remplacer", WARNING, "L'onduleur demande le remplacement de sa batterie."))
    if overload and not state.overload:
        events.append(Event("surcharge", CRITICAL, "Onduleur en surcharge."))
    state.replace_battery, state.overload = replace, overload


def _shutdown_conditions(state: State, reading: Reading, limits: Thresholds, events: list[Event]) -> None:
    if state.shutdown_due:
        return
    reason = ""
    if state.low:
        reason = "batterie faible"
    elif state.battery_s >= limits.max_battery_s:
        reason = f"plus de {minutes(limits.max_battery_s)} sur batterie"
    elif reading.reachable:
        if reading.charge is not None and reading.charge < limits.min_charge:
            reason = f"charge de {reading.charge:.0f} %, sous le seuil de {limits.min_charge} %"
        elif reading.runtime_s is not None and reading.runtime_s < limits.min_runtime_s:
            reason = (
                f"autonomie de {minutes(reading.runtime_s)}, sous le seuil de {minutes(limits.min_runtime_s)}"
            )
        # Une mesure isolée peut être fausse : il en faut deux de suite.
        state.low_measures = state.low_measures + 1 if reason else 0
        if state.low_measures < 2:
            return
    if reason:
        state.shutdown_due, state.shutdown_reason = True, reason
        events.append(Event("arret_requis", CRITICAL, f"Condition d'arrêt atteinte : {reason}."))
