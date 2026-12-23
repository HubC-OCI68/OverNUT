"""Relit les inventaires et déroule les séquences d'arrêt en simulation.

Rien n'est envoyé aux hôtes : chaque étape est seulement inscrite, puis considérée comme finie
au bout de son délai maximal, ou tout de suite pour une simulation demandée à la main.
"""

import asyncio
import logging
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass

from ..engine import INFO, WARNING, Event, State, minutes
from . import vsphere, windows
from .models import Cluster, Host
from .planner import BLOCKING, DatacoreInfo, Inventory, Plan, build_plan

log = logging.getLogger(__name__)
REFRESH_S = 86400
RUNNING, DONE, CANCELLED, INTERRUPTED = "en cours", "terminée", "annulée", "interrompue"


async def read_inventory(cluster: Cluster, previous: Inventory) -> Inventory:
    """Lit tous les hôtes. Un hôte illisible garde ses dernières VM connues."""
    result = Inventory(ts=time.time())
    read_host = vsphere.read_host if cluster.kind == "vsphere" else windows.read_host

    async def one(host: Host) -> None:
        try:
            result.vms += await asyncio.to_thread(read_host, host)
        except Exception as exc:
            result.errors[host.name] = _message(exc)
            result.vms += [vm for vm in previous.vms if vm.host == host.name]

    async def datacore(host: Host) -> None:
        try:
            result.datacore[host.name] = await asyncio.to_thread(windows.read_datacore, host)
        except Exception as exc:
            result.datacore[host.name] = DatacoreInfo(error=_message(exc))

    await asyncio.gather(*map(one, cluster.hosts), *(datacore(h) for h in cluster.hosts if h.datacore != "non"))
    return result


def _message(exc: Exception) -> str:
    if isinstance(exc, vsphere.ReadError):
        return str(exc)
    log.error("lecture d'inventaire", exc_info=exc)
    return f"erreur inattendue ({type(exc).__name__})."


def lacking(host: Host, states: dict[int, State], failed: Callable[[State], bool]) -> bool:
    """Vrai si trop peu d'onduleurs de cet hôte échappent à la condition « failed »."""
    healthy = sum(1 for i in host.ups_ids if not (i in states and failed(states[i])))
    return bool(host.ups_ids) and healthy < host.min_ups


@dataclass
class Run:
    id: int | None
    cluster: Cluster
    targets: frozenset[str]
    started: float
    reason: str
    stages: list[dict]
    index: int = 0
    left_s: float = 0
    committed: bool = False  # un ordre irréversible aurait été envoyé


class Simulator:
    def __init__(self, db, publish: Callable[[str, Event], None]):
        self.db, self._publish = db, publish
        self.clusters: dict[int, Cluster] = {}
        self.inventories: dict[int, Inventory] = {}
        self.plans: dict[int, Plan] = {}
        self.active: dict[int, Run] = {}
        self.refreshing: set[int] = set()
        self._handled: dict[int, frozenset[str]] = {}
        self._uncached: dict[int, frozenset[str]] = {}
        self._reported: dict[int, set[str]] = {}
        self._last_tick: float | None = None
        self._tasks: set[asyncio.Task] = set()

    # Configuration et inventaire

    def reload(self) -> None:
        self.clusters = {c.id: c for c in self.db.list_clusters()}
        self.inventories = {i: self.inventories.get(i) or self.db.load_inventory(i) for i in self.clusters}
        self.plans = {i: build_plan(c, self.inventories[i]) for i, c in self.clusters.items()}
        self.active = {i: run for i, run in self.active.items() if i in self.clusters}

    def close_interrupted(self) -> None:
        """Au démarrage : une séquence encore ouverte a été coupée par l'arrêt d'OverNUT."""
        for cluster in self.clusters.values():
            for run in self.db.runs(cluster.id):
                if run["status"] == RUNNING:
                    self.db.save_run(run["id"], cluster.id, run["started"], time.time(), INTERRUPTED, run["reason"],
                                     run["stages"])
                    self._say(cluster, "simulation_interrompue", WARNING, "séquence interrompue par l'arrêt d'OverNUT.")

    def duration_for(self, ups_id: int) -> int:
        """Durée de la plus longue séquence qui dépend de cet onduleur."""
        return max(
            (self.plans[i].duration_s for i, c in self.clusters.items() if any(ups_id in h.ups_ids for h in c.hosts)),
            default=0,
        )

    def refresh_if_old(self) -> None:
        for cluster_id in self.clusters:
            if time.time() - self.inventories[cluster_id].ts > REFRESH_S:
                self.refresh(cluster_id)

    def refresh(self, cluster_id: int) -> None:
        """Relit l'inventaire en tâche de fond."""
        cluster = self.clusters[cluster_id]
        if cluster_id in self.refreshing or not cluster.hosts:
            return
        self.refreshing.add(cluster_id)
        task = asyncio.create_task(self._refresh(cluster))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _refresh(self, cluster: Cluster) -> None:
        try:
            inventory = await read_inventory(cluster, self.inventories[cluster.id])
        finally:
            self.refreshing.discard(cluster.id)
        if cluster.id not in self.clusters:
            return
        self.inventories[cluster.id] = inventory
        self.db.save_inventory(cluster.id, inventory)
        self.reload()
        self._report_problems(cluster)

    def _report_problems(self, cluster: Cluster) -> None:
        blocking = {p.message for p in self.plans[cluster.id].problems if p.level == BLOCKING}
        if blocking and blocking != self._reported.get(cluster.id):
            text = " ".join(sorted(blocking))
            self._publish(cluster.name, Event("controle", WARNING, f"Contrôle du plan d'arrêt : {text}"))
        elif not blocking and self._reported.get(cluster.id):
            self._publish(cluster.name, Event("controle", INFO, "Contrôle du plan d'arrêt : tout est en ordre."))
        self._reported[cluster.id] = blocking

    async def close(self) -> None:
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    # Déroulement

    def _say(self, cluster: Cluster, kind: str, severity: str, text: str) -> None:
        self._publish(cluster.name, Event(kind, severity, f"SIMULATION : {text}"))

    def _note(self, cluster: Cluster, text: str) -> None:
        """Inscrit au journal sans envoyer d'alerte."""
        self.db.add_event(cluster.name, "simulation", INFO, f"SIMULATION : {text}")

    def tick(self, states: dict[int, State], now: float) -> None:
        elapsed = 0.0 if self._last_tick is None else max(0.0, now - self._last_tick)
        self._last_tick = now
        for cluster in list(self.clusters.values()):
            self._tick_cluster(cluster, states, elapsed)

    def _tick_cluster(self, cluster: Cluster, states: dict[int, State], elapsed: float) -> None:
        self._write_cache(cluster, states)
        at_risk = frozenset(h.name for h in cluster.hosts if lacking(h, states, lambda s: s.shutdown_due))
        self._handled[cluster.id] = self._handled.get(cluster.id, frozenset()) & at_risk
        run = self.active.get(cluster.id)
        if run is None:
            if targets := at_risk - self._handled[cluster.id]:
                self._begin(cluster, targets, "seuil d'arrêt atteint")
            return
        if not run.targets & at_risk and not run.committed:
            self._finish(run, CANCELLED)
            self._say(cluster, "simulation_annulee", INFO, "retour du courant, séquence annulée avant l'arrêt des "
                      "serveurs DataCore et des hôtes. Les VM déjà arrêtées seraient à relancer.")
            return
        self._advance(run, elapsed)

    def _write_cache(self, cluster: Cluster, states: dict[int, State]) -> None:
        servers = [h for h in cluster.hosts if h.datacore != "non"]
        off = frozenset(h.name for h in servers if lacking(h, states, lambda s: s.power == "batterie"))
        before = self._uncached.get(cluster.id, frozenset())
        self._uncached[cluster.id] = off
        for name in sorted(off - before):
            self._note(cluster, f"désactivation du cache d'écriture DataCore sur {name}.")
        for name in sorted(before - off):
            self._note(cluster, f"réactivation du cache d'écriture DataCore sur {name}.")

    def _begin(self, cluster: Cluster, targets: frozenset[str], reason: str) -> Run:
        plan = build_plan(cluster, self.inventories[cluster.id], targets)
        stages = [asdict(s) | {"timeout_s": s.timeout_s, "status": "prévue", "ts": None} for s in plan.stages]
        run = Run(None, cluster, targets, time.time(), reason, stages)
        run.id = self.db.save_run(None, cluster.id, run.started, None, RUNNING, reason, stages)
        self.active[cluster.id] = run
        self._handled[cluster.id] = self._handled.get(cluster.id, frozenset()) | targets
        self._say(cluster, "simulation_debut", WARNING,
                  f"début de la séquence d'arrêt ({reason}) pour {', '.join(sorted(targets))}. "
                  f"Durée maximale : {minutes(plan.duration_s)}. Aucun ordre n'est envoyé.")
        self._start_stage(run)
        return run

    def _start_stage(self, run: Run) -> None:
        if run.index >= len(run.stages):
            self._finish(run, DONE)
            self._say(run.cluster, "simulation_fin", INFO, "séquence d'arrêt terminée.")
            return
        stage = run.stages[run.index]
        stage["status"], stage["ts"] = RUNNING, time.time()
        run.left_s = stage["timeout_s"]
        run.committed = run.committed or stage["irreversible"]
        self._save(run, RUNNING)
        self._note(run.cluster, stage["title"] + ".")

    def _advance(self, run: Run, elapsed: float) -> None:
        run.left_s -= elapsed
        while self.active.get(run.cluster.id) is run and run.left_s <= 0:
            late = run.left_s
            run.stages[run.index]["status"] = DONE
            run.index += 1
            self._start_stage(run)
            run.left_s += late

    def _save(self, run: Run, status: str, finished: float | None = None) -> None:
        self.db.save_run(run.id, run.cluster.id, run.started, finished, status, run.reason, run.stages)

    def _finish(self, run: Run, status: str) -> None:
        for stage in run.stages:
            if status == CANCELLED and stage["status"] != DONE:
                stage["status"] = CANCELLED
        self._save(run, status, time.time())
        self.active.pop(run.cluster.id, None)

    def simulate_now(self, cluster_id: int, username: str) -> int:
        """Simulation demandée à la main : tout le plan, sans attendre et sans alerte."""
        cluster = self.clusters[cluster_id]
        plan = build_plan(cluster, self.inventories[cluster_id])
        now = time.time()
        stages = [asdict(s) | {"timeout_s": s.timeout_s, "status": DONE, "ts": None} for s in plan.stages]
        self._note(cluster, f"séquence complète déroulée à la demande de {username}.")
        return self.db.save_run(None, cluster.id, now, now, DONE, f"demande de {username}", stages)
