"""Règles d'alerte : quels événements envoyer, et à quel rythme les rappeler.

Le journal garde tous les événements. Les règles ne décident que des envois.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, Field, field_validator

from .engine import CRITICAL, INFO, WARNING, Event, State, minutes

LEVELS = {INFO: 0, WARNING: 1, CRITICAL: 2}
LEVEL_LABELS = {
    INFO: "Tout, y compris les retours à la normale",
    WARNING: "Attention et critique",
    CRITICAL: "Critique seulement",
}
UPS_ACTIONS = {
    "coupure": "Coupure et retour du courant",
    "batterie": "Batterie faible ou à remplacer, surcharge",
    "communication": "Perte et retour de la communication",
    "arret": "Condition d'arrêt atteinte",
}
INFRA_ACTIONS = {
    "sequence": "Séquence d'arrêt : début, fin, annulation",
    "controle": "Contrôle du plan d'arrêt",
}
ACTIONS = UPS_ACTIONS | INFRA_ACTIONS
KIND_ACTIONS = {
    "sur_batterie": "coupure",
    "retour_secteur": "coupure",
    "batterie_faible": "batterie",
    "batterie_a_remplacer": "batterie",
    "surcharge": "batterie",
    "communication_perdue": "communication",
    "communication_retablie": "communication",
    "arret_requis": "arret",
    "controle": "controle",
}


def action_of(kind: str) -> str:
    """Les autres événements (simulation_debut, arret_fin...) viennent tous d'une séquence d'arrêt."""
    return KIND_ACTIONS.get(kind, "sequence")


def host_key(cluster_id: int, host: str) -> str:
    return f"{cluster_id}:{host}"


@dataclass(frozen=True)
class Target:
    """Ce que l'événement concerne. id=None : infrastructure non identifiée, retenue par toute règle."""

    kind: Literal["onduleur", "infrastructure"]
    id: int | None
    hosts: frozenset[str] = frozenset()  # hôtes concernés d'une infrastructure


class AlertRule(BaseModel):
    id: int = 0
    name: str = Field(min_length=1, max_length=80)
    enabled: bool = True
    level: Literal["info", "attention", "critique"] = INFO
    everything: bool = True  # faux : seulement les cibles choisies ci-dessous
    ups_ids: list[int] = []
    cluster_ids: list[int] = []
    hosts: list[str] = []  # voir host_key
    # Vide : toutes les actions.
    actions: list[Literal["coupure", "batterie", "communication", "arret", "sequence", "controle"]] = []
    repeat_min: int = Field(default=0, ge=0, le=10080)  # 0 : pas de rappel

    @field_validator("name", mode="before")
    @classmethod
    def _strip(cls, value):
        return value.strip() if isinstance(value, str) else value

    @property
    def has_target(self) -> bool:
        return self.everything or bool(self.ups_ids or self.cluster_ids or self.hosts)

    def _covers(self, target: Target) -> bool:
        if self.everything:
            return True
        if target.kind == "onduleur":
            return target.id in self.ups_ids
        if target.id is None or target.id in self.cluster_ids:
            return True
        return any(host_key(target.id, host) in self.hosts for host in target.hosts)

    def matches(self, target: Target, event: Event) -> bool:
        return (
            self.enabled
            and LEVELS[event.severity] >= LEVELS[self.level]
            and (not self.actions or action_of(event.kind) in self.actions)
            and self._covers(target)
        )


DEFAULT_RULES = [AlertRule(id=1, name="Toutes les alertes")]


def wanted(rules: Iterable[AlertRule], target: Target, event: Event) -> bool:
    return any(rule.matches(target, event) for rule in rules)


def ongoing(state: State, charge: float | None) -> list[Event]:
    """Problèmes en cours sur un onduleur, à rappeler. Mêmes types que les événements d'origine."""
    events = []
    on_battery = state.power == "batterie"
    if state.comm_lost:
        severity = CRITICAL if on_battery else WARNING
        events.append(Event("communication_perdue", severity, "onduleur toujours injoignable"))
    if on_battery:
        text = f"sur batterie depuis {minutes(state.battery_s)}"
        if state.comm_lost:
            text += " d'après le dernier état connu"
        elif charge is not None:
            text += f", charge {charge:.0f} %"
        events.append(Event("sur_batterie", WARNING, text))
    if state.low:
        events.append(Event("batterie_faible", CRITICAL, "batterie faible"))
    if state.shutdown_due:
        events.append(Event("arret_requis", CRITICAL, f"condition d'arrêt atteinte ({state.shutdown_reason})"))
    if state.replace_battery:
        events.append(Event("batterie_a_remplacer", WARNING, "batterie à remplacer"))
    if state.overload:
        events.append(Event("surcharge", CRITICAL, "onduleur en surcharge"))
    return events


class Reminders:
    """Décide des rappels. Le premier part un intervalle après le début du problème."""

    def __init__(self):
        self._last: dict[tuple[str, int | None, str], float] = {}

    def due(self, rules: list[AlertRule], target: Target, problems: list[Event], now: float) -> Event | None:
        """Un seul message par cible : si un rappel est dû, il cite tous les problèmes à rappeler."""
        for key in [k for k in self._last if k[:2] == (target.kind, target.id)]:
            if key[2] not in {p.kind for p in problems}:
                del self._last[key]
        late, cited = False, []
        for problem in problems:
            last = self._last.setdefault((target.kind, target.id, problem.kind), now)
            intervals = [r.repeat_min * 60 for r in rules if r.repeat_min and r.matches(target, problem)]
            if intervals:
                cited.append(problem)
                late = late or now - last >= min(intervals)
        if not late:
            return None
        for problem in cited:
            self._last[target.kind, target.id, problem.kind] = now
        severity = max((p.severity for p in cited), key=LEVELS.__getitem__)
        return Event("rappel", severity, f"Rappel : {' ; '.join(p.message for p in cited)}.")
