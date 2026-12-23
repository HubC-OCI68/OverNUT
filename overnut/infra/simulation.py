"""Relit les inventaires et déroule les séquences d'arrêt, en simulation par défaut.

En simulation, rien n'est envoyé aux hôtes : chaque étape est seulement inscrite, puis considérée comme
finie au bout de son délai maximal, ou tout de suite pour une simulation demandée à la main.
Un arrêt réel demande les deux verrous : le réglage du conteneur et l'armement de l'infrastructure.
"""

import asyncio
import logging
import time
from collections.abc import Callable, Coroutine
from dataclasses import replace

from ..engine import CRITICAL, INFO, WARNING, Event, State, Thresholds, minutes
from . import vsphere, windows
from .execution import CANCELLED, DONE, FAILED, INTERRUPTED, RUNNING, Execution, Run, stage_dict
from .models import Cluster, Host
from .planner import BLOCKING, DatacoreInfo, Inventory, Plan, Problem, build_plan
from .planner import WARNING as PLAN_WARNING

log = logging.getLogger(__name__)
REFRESH_S = 86400
OWN_LIMITS = ("max_battery_s", "min_charge", "min_runtime_s")
LOCK = "OVERNUT_ALLOW_SHUTDOWN"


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


class Simulator:
    def __init__(self, db, publish: Callable[[str, Event], None], allow_shutdown: bool = False):
        self.db, self._publish, self.allowed = db, publish, allow_shutdown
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
        self._warn_shared_overnut()
        self.active = {i: run for i, run in self.active.items() if i in self.clusters}

    def close_interrupted(self) -> None:
        """Au démarrage : une séquence encore ouverte a été coupée par l'arrêt d'OverNUT."""
        for cluster in self.clusters.values():
            for run in self.db.runs(cluster.id):
                if run["status"] == RUNNING:
                    real = bool(run["real"])
                    self.db.save_run(run["id"], cluster.id, run["started"], time.time(), INTERRUPTED, run["reason"],
                                     run["stages"], real)
                    self._say(cluster, "interrompue", CRITICAL if real else WARNING,
                              "séquence interrompue par l'arrêt d'OverNUT.", real)

    def _warn_shared_overnut(self) -> None:
        """OverNUT s'éteint avec l'infrastructure qui le porte, et ne peut plus arrêter les autres."""
        for i, cluster in self.clusters.items():
            others = [c.name for j, c in self.clusters.items() if j != i and c.hosts]
            if cluster.overnut_vm and others:
                self.plans[i].problems.append(Problem(PLAN_WARNING, (
                    f"OverNUT s'arrête avec cette infrastructure. Réglez des seuils qui arrêtent les autres avant "
                    f"elle : {', '.join(others)}.")))

    def limits(self, cluster: Cluster, general: Thresholds) -> Thresholds:
        """Seuils d'une infrastructure. L'autonomie doit couvrir sa séquence d'arrêt, en plus de la marge."""
        own = {k: v for k in OWN_LIMITS if (v := getattr(cluster, k)) is not None}
        result = replace(general, label=cluster.name, **own)
        return replace(result, min_runtime_s=result.min_runtime_s + self.plans[cluster.id].duration_s)

    def limits_for(self, ups_id: int, general: Thresholds) -> dict[str, Thresholds]:
        """Seuils de chaque infrastructure alimentée par cet onduleur."""
        return {str(i): self.limits(c, general) for i, c in self.clusters.items()
                if any(ups_id in h.ups_ids for h in c.hosts)}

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
        self._spawn(self._refresh(cluster))

    def _spawn(self, work: Coroutine) -> asyncio.Task:
        task = asyncio.create_task(work)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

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
        for run in self.active.values():
            run.stop.set()  # les fils en attente s'arrêtent sans envoyer d'autre ordre
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    # Verrous de l'arrêt réel

    def is_live(self, cluster: Cluster) -> bool:
        """Vrai si une séquence de cette infrastructure envoie de vrais ordres."""
        return self.allowed and cluster.armed and not self._unsupported(cluster)

    def _unsupported(self, cluster: Cluster) -> str:
        if cluster.kind != "vsphere":
            return "L'arrêt réel n'existe que pour vSphere dans cette version."
        if any(h.datacore != "non" for h in cluster.hosts):
            return "L'arrêt réel d'une infrastructure avec DataCore n'existe pas encore."
        return ""

    def refusals(self, cluster: Cluster) -> list[str]:
        """Raisons de refuser l'arrêt réel."""
        reasons = []
        if not self.allowed:
            reasons.append(f"Le conteneur n'autorise pas les arrêts réels ({LOCK} n'est pas à « oui »).")
        if reason := self._unsupported(cluster):
            reasons.append(reason)
        if self.plans[cluster.id].blocked:
            reasons.append("Le contrôle du plan signale un problème bloquant.")
        elif any(vm.running and not vm.uuid for vm in self.inventories[cluster.id].vms):
            reasons.append("L'inventaire date d'une version précédente : relisez-le.")
        if cluster.id in self.active:
            reasons.append("Une séquence est en cours.")
        return reasons

    def warn_armed(self, cluster: Cluster, username: str) -> None:
        self._publish(cluster.name, Event("arret_arme", WARNING, f"Arrêt réel ARMÉ par {username}. Une coupure "
                                          "arrêtera vraiment les VM et les hôtes."))

    def warn_disarmed(self, cluster: Cluster, reason: str) -> None:
        self._publish(cluster.name, Event("arret_desarme", WARNING, f"Arrêt réel désarmé ({reason}). Une coupure ne "
                                          "déclenche plus qu'une simulation."))

    def busy(self, cluster_id: int | None) -> bool:
        """Vrai pendant un arrêt réel : la configuration est alors figée."""
        run = self.active.get(cluster_id)
        return run is not None and run.real

    # Déroulement

    def _say(self, cluster: Cluster, kind: str, severity: str, text: str, real: bool = False) -> None:
        prefix, title = ("arret", "ARRÊT RÉEL") if real else ("simulation", "SIMULATION")
        self._publish(cluster.name, Event(f"{prefix}_{kind}", severity, f"{title} : {text}"))

    def _note(self, cluster: Cluster, text: str, real: bool = False) -> None:
        """Inscrit au journal sans envoyer d'alerte."""
        kind, title = ("arret", "ARRÊT RÉEL") if real else ("simulation", "SIMULATION")
        self.db.add_event(cluster.name, kind, INFO, f"{title} : {text}")

    def tick(self, states: dict[int, State], now: float) -> None:
        elapsed = 0.0 if self._last_tick is None else max(0.0, now - self._last_tick)
        self._last_tick = now
        for cluster in list(self.clusters.values()):
            self._tick_cluster(cluster, states, elapsed)

    def _tick_cluster(self, cluster: Cluster, states: dict[int, State], elapsed: float) -> None:
        self._write_cache(cluster, states)
        at_risk = frozenset(h.name for h in cluster.hosts if lacking(h, states, lambda s: s.due_for(str(cluster.id))))
        self._handled[cluster.id] = self._handled.get(cluster.id, frozenset()) & at_risk
        run = self.active.get(cluster.id)
        if run is None:
            if targets := at_risk - self._handled[cluster.id]:
                begin = self._begin_real if self.is_live(cluster) else self._begin
                begin(cluster, targets, "seuil d'arrêt atteint")
            return
        if run.real:
            if not run.manual and not run.targets & at_risk:
                self.cancel(cluster.id, "retour du courant")
            return
        if not run.targets & at_risk and not run.committed:
            self._finish(run, CANCELLED)
            self._say(cluster, "annulee", INFO, "retour du courant, séquence annulée avant l'arrêt des "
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
        stages = [stage_dict(s) for s in plan.stages]
        run = Run(None, cluster, targets, time.time(), reason, stages)
        run.id = self.db.save_run(None, cluster.id, run.started, None, RUNNING, reason, stages)
        self.active[cluster.id] = run
        self._handled[cluster.id] = self._handled.get(cluster.id, frozenset()) | targets
        self._say(cluster, "debut", WARNING,
                  f"début de la séquence d'arrêt ({reason}) pour {', '.join(sorted(targets))}. "
                  f"Durée maximale : {minutes(plan.duration_s)}. Aucun ordre n'est envoyé.")
        self._start_stage(run)
        return run

    def _start_stage(self, run: Run) -> None:
        if run.index >= len(run.stages):
            self._finish(run, DONE)
            self._say(run.cluster, "fin", INFO, "séquence d'arrêt terminée.")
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
        self.db.save_run(run.id, run.cluster.id, run.started, finished, status, run.reason, run.stages,
                         run.real)

    def _finish(self, run: Run, status: str) -> None:
        for stage in run.stages:
            if status == CANCELLED and stage["status"] != DONE:
                stage["status"] = CANCELLED
        self._save(run, status, time.time())
        self.active.pop(run.cluster.id, None)

    # Arrêt réel

    def _begin_real(self, cluster: Cluster, targets: frozenset[str], reason: str, manual: bool = False) -> Run:
        plan = build_plan(cluster, self.inventories[cluster.id], targets)
        run = Run(None, cluster, targets, time.time(), reason, [stage_dict(s) for s in plan.stages], real=True,
                  manual=manual)
        run.id = self.db.save_run(None, cluster.id, run.started, None, RUNNING, reason, run.stages, True)
        self.active[cluster.id] = run
        self._handled[cluster.id] = self._handled.get(cluster.id, frozenset()) | targets
        self._say(cluster, "debut", CRITICAL, f"début de la séquence d'arrêt ({reason}) pour "
                  f"{', '.join(sorted(targets))}. Durée maximale : {minutes(plan.duration_s)}.", True)
        run.task = self._spawn(self._carry_out(run))
        return run

    async def _carry_out(self, run: Run) -> None:
        cluster = run.cluster
        status = FAILED
        try:
            execution = Execution(run, read_inventory, lambda *a: self._save(run, *a),
                                  lambda text: self._note(cluster, text, True), lambda: self._others_done(run))
            status = await execution.perform(self.inventories[cluster.id])
        except Exception:
            log.exception("arrêt réel")
        # Une annulation par « close » n'arrive pas ici : le redémarrage la marquera interrompue.
        self._save(run, status, time.time())
        self.active.pop(cluster.id, None)
        if status == CANCELLED:
            self._say(cluster, "annulee", WARNING, "séquence annulée avant l'arrêt des hôtes. Les VM déjà arrêtées "
                      "sont à relancer.", True)
        elif status == FAILED:
            self._say(cluster, "echec", CRITICAL, "erreur inattendue, séquence abandonnée. Agissez à la main.", True)
        elif run.failures:
            self._say(cluster, "fin", CRITICAL, f"séquence terminée, à vérifier : {', '.join(run.failures)}.", True)
        else:
            self._say(cluster, "fin", INFO, "séquence d'arrêt terminée.", True)

    async def _others_done(self, run: Run) -> None:
        """Avant d'éteindre OverNUT, laisse finir les arrêts réels des autres infrastructures."""
        others = [r for r in self.active.values() if r is not run and r.real]
        if not others:
            return
        names = ", ".join(r.cluster.name for r in others)
        self._note(run.cluster, f"attente de la fin des autres arrêts avant d'éteindre OverNUT : {names}.", True)
        limit = max(sum(s["timeout_s"] for s in r.stages) for r in others)
        await asyncio.wait([r.task for r in others], timeout=limit)

    def shut_down_now(self, cluster_id: int, username: str) -> int:
        """Arrêt réel demandé à la main, pour toute l'infrastructure. L'appelant a vérifié les refus."""
        cluster = self.clusters[cluster_id]
        if not self.is_live(cluster) or self.refusals(cluster):
            raise PermissionError("arrêt réel non autorisé")
        everyone = frozenset(h.name for h in cluster.hosts)
        return self._begin_real(cluster, everyone, f"demande de {username}", manual=True).id

    def cancel(self, cluster_id: int, reason: str) -> bool:
        """Annule un arrêt réel, tant qu'aucun hôte n'a reçu l'ordre."""
        run = self.active.get(cluster_id)
        if run is None or not run.real or run.committed:
            return False
        if not run.stop.is_set():
            run.stop.set()
            self._note(run.cluster, f"annulation demandée ({reason}).", True)
        return True

    def simulate_now(self, cluster_id: int, username: str) -> int:
        """Simulation demandée à la main : tout le plan, sans attendre et sans alerte."""
        cluster = self.clusters[cluster_id]
        plan = build_plan(cluster, self.inventories[cluster_id])
        now = time.time()
        stages = [stage_dict(s, DONE) for s in plan.stages]
        self._note(cluster, f"séquence complète déroulée à la demande de {username}.")
        return self.db.save_run(None, cluster.id, now, now, DONE, f"demande de {username}", stages)
