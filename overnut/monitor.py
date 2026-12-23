"""Boucle de collecte : lit NUT, met à jour l'état, enregistre et alerte."""

import asyncio
import logging
import time
from dataclasses import dataclass, field, replace

from . import engine, nutconf
from .alerts import Alerter
from .db import Database
from .engine import Event, Reading, State, Thresholds
from .infra.planner import BLOCKING
from .infra.simulation import Simulator
from .models import Ups
from .nutclient import NutClient, NutError
from .rules import Reminders, Target, ongoing, wanted
from .settings import Settings

log = logging.getLogger(__name__)
SAMPLE_ONLINE_S, SAMPLE_BATTERY_S, PURGE_S = 60, 10, 86400


@dataclass
class Live:
    ups: Ups
    state: State
    last_step: float
    last_sample: float = float("-inf")
    variables: dict[str, str] = field(default_factory=dict)
    error: str = ""

    @property
    def status(self) -> str:
        if self.state.comm_lost:
            return "injoignable"
        return self.state.power

    def number(self, *names: str) -> float | None:
        """Plus grande valeur parmi les variables présentes (phases L1 à L3 par exemple)."""
        values = []
        for name in names:
            try:
                values.append(float(self.variables[name]))
            except (KeyError, ValueError):
                continue
        return max(values, default=None)

    @property
    def charge(self) -> float | None:
        return self.number("battery.charge")

    @property
    def runtime_s(self) -> float | None:
        return self.number("battery.runtime")

    @property
    def load(self) -> float | None:
        return self.number("ups.load", *(f"output.L{n}.power.percent" for n in (1, 2, 3)))

    @property
    def input_voltage(self) -> float | None:
        return self.number("input.voltage", "input.L1-N.voltage")


class Monitor:
    def __init__(self, settings: Settings, db: Database):
        self.settings, self.db = settings, db
        self.alerter = Alerter(db.alerts, self._alert_failed)
        self.live: dict[int, Live] = {}
        self.simulator = Simulator(db, self.publish)
        self.last_poll: float | None = None
        self._last_purge = float("-inf")
        self._lock = asyncio.Lock()
        self.reminders = Reminders()
        self._run_targets: dict[int, frozenset[str]] = {}

    def _alert_failed(self, channel: str, reason: str) -> None:
        self.db.add_event("OverNUT", "alerte_echec", engine.WARNING, f"Alerte {channel} non envoyée : {reason}")

    def reload(self) -> None:
        """Relit la liste des onduleurs et réécrit la configuration de NUT."""
        upses = self.db.list_ups()
        nutconf.write(self.settings.nut_conf_dir, upses)
        live = {}
        for ups in upses:
            if not ups.enabled:
                continue
            if current := self.live.get(ups.id):
                current.ups = ups
                live[ups.id] = current
                continue
            state = State()
            if saved := self.db.load_state(ups.id):
                state, saved_at = saved
                state.confirmed, state.unreachable_s = False, 0
                if state.power == "batterie":
                    # OverNUT a pu être arrêté pendant la coupure : ce temps compte.
                    state.battery_s += max(0.0, time.time() - saved_at)
            live[ups.id] = Live(ups, state, time.monotonic())
        self.live = live

    async def run(self) -> None:
        while True:
            try:
                await self.poll()
                self.simulator.refresh_if_old()
            except Exception:
                log.exception("erreur de collecte")
            await asyncio.sleep(self.settings.poll_interval)

    async def poll(self) -> None:
        async with self._lock:
            targets = list(self.live.values())
            await self._read(targets)
            limits = Thresholds(**self.db.thresholds().model_dump())
            for live in targets:
                if self.live.get(live.ups.id) is live:
                    # L'autonomie doit couvrir la séquence d'arrêt, en plus de la marge réglée.
                    needed = self.simulator.duration_for(live.ups.id)
                    self._update(live, replace(limits, min_runtime_s=limits.min_runtime_s + needed))
            self.simulator.tick({ups_id: live.state for ups_id, live in self.live.items()}, time.monotonic())
            self._remind(time.monotonic())
            self.last_poll = time.monotonic()
            if self.last_poll - self._last_purge > PURGE_S:
                self.db.purge()
                self._last_purge = self.last_poll

    async def _read(self, targets: list[Live]) -> None:
        if not targets:
            return
        try:
            async with NutClient(self.settings.nut_host, self.settings.nut_port) as client:
                for live in targets:
                    try:
                        live.variables, live.error = await client.variables(live.ups.name), ""
                    except NutError as exc:
                        live.variables, live.error = {}, str(exc)
        except (OSError, TimeoutError) as exc:
            for live in targets:
                live.variables, live.error = {}, f"service NUT injoignable ({type(exc).__name__})"

    def _update(self, live: Live, limits: Thresholds) -> None:
        now = time.monotonic()
        flags = frozenset(live.variables.get("ups.status", "").split())
        reachable = bool(flags) and "WAIT" not in flags
        if not reachable and not live.error:
            live.error = "en attente des premières mesures"
        reading = Reading(reachable, flags, live.charge, live.runtime_s)
        events = engine.step(live.state, reading, now - live.last_step, limits)
        live.last_step = now
        for event in events:
            self._emit(live.ups.title, event, Target("onduleur", live.ups.id))
        if events or live.state.power == "batterie":
            self.db.save_state(live.ups.id, live.state)
        period = SAMPLE_BATTERY_S if live.state.power == "batterie" else SAMPLE_ONLINE_S
        if events or now - live.last_sample >= period:
            live.last_sample = now
            self.db.save_state(live.ups.id, live.state)
            self.db.add_sample(
                live.ups.id, time.time(), live.status, live.charge, live.runtime_s, live.load, live.input_voltage
            )

    def _emit(self, source: str, event: Event, target: Target) -> None:
        """Inscrit l'événement au journal, et l'envoie si une règle d'alerte le retient."""
        log.info("%s: %s", source, event.message)
        self.db.add_event(source, event.kind, event.severity, event.message)
        if wanted(self.db.alert_rules(), target, event):
            self.alerter.publish(source, event)

    def publish(self, source: str, event: Event) -> None:
        """Événement d'une infrastructure, désignée par son nom."""
        self._emit(source, event, self._infra_target(source, event))

    def _infra_target(self, name: str, event: Event) -> Target:
        """Hôtes concernés : ceux de la séquence, ou tous ceux de l'infrastructure."""
        cluster = next((c for c in self.simulator.clusters.values() if c.name == name), None)
        if cluster is None:
            return Target("infrastructure", None)
        hosts = None
        if event.kind != "controle":
            if run := self.simulator.active.get(cluster.id):
                hosts = self._run_targets[cluster.id] = run.targets
            else:  # la séquence vient de finir : l'événement parle encore de ses hôtes
                hosts = self._run_targets.pop(cluster.id, None)
        return Target("infrastructure", cluster.id, hosts or frozenset(h.name for h in cluster.hosts))

    def _remind(self, now: float) -> None:
        rules = self.db.alert_rules()
        problems = [(live.ups.title, Target("onduleur", ups_id), ongoing(live.state, live.charge))
                    for ups_id, live in self.live.items()]
        for cluster_id, cluster in self.simulator.clusters.items():
            hosts = frozenset(h.name for h in cluster.hosts)
            blocking = [p.message for p in self.simulator.plans[cluster_id].problems if p.level == BLOCKING]
            text = f"contrôle du plan d'arrêt : {' '.join(blocking)}".rstrip(".")
            found = [Event("controle", engine.WARNING, text)] if hosts and blocking else []
            problems.append((cluster.name, Target("infrastructure", cluster_id, hosts), found))
        for source, target, found in problems:
            if event := self.reminders.due(rules, target, found, now):
                log.info("%s: %s", source, event.message)
                self.alerter.publish(source, event)
