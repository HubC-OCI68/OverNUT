"""Déroule une séquence d'arrêt réelle, sur vSphere sans DataCore."""

import asyncio
import time
from collections.abc import Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from threading import Event

from . import vsphere_actions as esxi
from .models import Cluster, fold
from .planner import Inventory, Stage, build_plan

PLANNED, RUNNING, DONE, CANCELLED, INTERRUPTED = "prévue", "en cours", "terminée", "annulée", "interrompue"
WITH_ERRORS, FAILED = "terminée avec des erreurs", "échec"
READ_LIMIT_S = 60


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
    committed: bool = False  # un ordre irréversible a été envoyé, ou l'aurait été
    real: bool = False
    manual: bool = False  # lancée à la main : le courant présent ne l'annule pas
    stop: Event = field(default_factory=Event)
    failures: list[str] = field(default_factory=list)
    task: asyncio.Task | None = None  # arrêt réel seulement


Read = Callable[[Cluster, Inventory], Awaitable[Inventory]]


def stage_dict(stage: Stage, status: str = PLANNED) -> dict:
    actions = [asdict(a) | {"result": ""} for a in stage.actions]
    return asdict(stage) | {"actions": actions, "timeout_s": stage.timeout_s, "status": status, "ts": None}


def follow_overnut(cluster: Cluster, inventory: Inventory) -> Cluster:
    """L'hôte arrêté en dernier est celui qui porte vraiment OverNUT au moment de l'arrêt."""
    name = fold(cluster.overnut_vm)
    host = next((vm.host for vm in inventory.vms if name and vm.running and fold(vm.name) == name), "")
    return cluster.model_copy(update={"last_host": host}) if host else cluster


async def read_within_limit(read: Read, cluster: Cluster, previous: Inventory) -> Inventory:
    try:
        return await asyncio.wait_for(read(cluster, previous), READ_LIMIT_S)
    except TimeoutError:
        errors = {h.name: "lecture trop longue." for h in cluster.hosts}
        return Inventory(ts=time.time(), vms=list(previous.vms), errors=errors)


class Execution:
    def __init__(self, run: Run, read: Read, save: Callable[..., None], note: Callable[[str], None],
                 others_done: Callable[[], Awaitable[None]]):
        self.run, self._read, self._save, self._note = run, read, save, note
        self._others_done = others_done
        targeted = [h for h in run.cluster.hosts if h.name in run.targets]
        self._hosts = {h.name: h for h in targeted}
        self._scope = run.cluster.model_copy(update={"hosts": targeted})
        self._loop = asyncio.get_running_loop()
        self._pool = ThreadPoolExecutor(max(1, len(targeted)), "arret")
        self._state: tuple = (RUNNING,)  # état et date de fin enregistrés avec chaque résultat
        self._closed = False

    async def perform(self, previous: Inventory) -> str:
        """Envoie les ordres étape par étape et renvoie l'état final."""
        run = self.run
        try:
            inventory = await read_within_limit(self._read, run.cluster, previous)
            run.cluster = follow_overnut(run.cluster, inventory)
            run.stages[:] = map(stage_dict, build_plan(run.cluster, inventory, run.targets).stages)
            while run.index < len(run.stages):
                here = await read_within_limit(self._read, self._readable(run.stages[run.index]), Inventory())
                # Aucune attente entre ce contrôle et l'engagement : une annulation ne peut pas s'y glisser.
                if run.stop.is_set() and not run.committed:
                    return self._cancelled()
                if run.stages[run.index]["irreversible"] and not run.committed:
                    self._commit(here)
                stage = run.stages[run.index]
                stage["status"], stage["ts"] = RUNNING, time.time()
                self._store()
                self._note(stage["title"] + ".")
                await (self._stop_hosts if stage["irreversible"] else self._stop_vms)(stage, here)
                if run.stop.is_set() and not run.committed:
                    return self._cancelled()
                self._collect_failures(stage)
                stage["status"] = DONE
                run.index += 1
                self._store()
            return WITH_ERRORS if run.failures else DONE
        finally:
            self._closed = True
            self._pool.shutdown(wait=False)

    def _readable(self, stage: dict) -> Cluster:
        """Hôtes à relire avant une étape. Après l'engagement, les hôtes déjà éteints sont laissés de côté."""
        if not self.run.committed:
            return self._scope
        names = {a["target"] for a in stage["actions"]}
        return self._scope.model_copy(update={"hosts": [h for h in self._scope.hosts if h.name in names]})

    def _store(self) -> None:
        if not self._closed:
            self._save(*self._state)

    def _cancelled(self) -> str:
        for stage in self.run.stages[self.run.index:]:
            stage["status"] = CANCELLED
        return CANCELLED

    def _commit(self, here: Inventory) -> None:
        """Premier ordre à un hôte. OverNUT a pu changer d'hôte pendant l'arrêt des VM."""
        run = self.run
        run.committed = True
        run.cluster = follow_overnut(run.cluster, here)
        hosts_only = build_plan(run.cluster, Inventory(ts=here.ts), run.targets)
        run.stages[run.index:] = map(stage_dict, hosts_only.stages)

    def _reporter(self, actions: dict[str, dict]) -> esxi.Report:
        def report(key: str, result: str) -> None:  # appelé depuis le fil qui envoie les ordres
            actions[key]["result"] = result
            self._loop.call_soon_threadsafe(self._store)

        return report

    async def _stop_vms(self, stage: dict, here: Inventory) -> None:
        """Chaque VM est cherchée sur l'hôte qui la porte maintenant, jamais hors des hôtes à arrêter."""
        located = {vm.uuid: vm.host for vm in here.vms if vm.uuid}
        by_host: dict[str, list[dict]] = {}
        for action in stage["actions"]:
            host = located.get(action["uuid"]) or (action["host"] if action["host"] in here.errors else None)
            if host is None or not action["uuid"]:
                action["result"] = "introuvable sur les hôtes à arrêter"
                continue
            action["host"] = host
            by_host.setdefault(host, []).append(action)
        report = self._reporter({a["uuid"]: a for a in stage["actions"]})
        await asyncio.gather(*(
            self._loop.run_in_executor(
                self._pool, esxi.stop_vms, self._hosts[name],
                [esxi.VmOrder(a["uuid"], a["timeout_s"], a["force"]) for a in actions], self.run.stop, report)
            for name, actions in by_host.items()
        ))

    async def _stop_hosts(self, stage: dict, here: Inventory) -> None:
        run, actions = self.run, {a["target"]: a for a in stage["actions"]}
        overnut = fold(run.cluster.overnut_vm)
        for name in actions:
            left = sorted(v.name for v in here.vms
                          if v.host == name and v.running and not v.system and fold(v.name) != overnut)
            if left:
                self._note(f"VM encore allumées sur {name}, coupées avec l'hôte : {', '.join(left)}.")
        if overnut and run.cluster.last_host in actions:
            await self._others_done()
            # OverNUT s'éteint avec cet hôte : tout est enregistré avant l'ordre.
            stage["status"] = DONE
            self._state = (WITH_ERRORS if run.failures else DONE, time.time())
            self._store()
            self._note("dernier ordre : OverNUT s'arrête avec cet hôte.")
        report = self._reporter(actions)
        await asyncio.gather(*(
            self._loop.run_in_executor(self._pool, esxi.stop_host, self._hosts[name], a["timeout_s"], run.stop, report)
            for name, a in actions.items()
        ))

    def _collect_failures(self, stage: dict) -> None:
        failed = [f"{a['target']} ({a.get('result') or 'aucune réponse'})" for a in stage["actions"]
                  if a.get("result") not in esxi.SUCCESS]
        if failed:
            self._note("à vérifier : " + ", ".join(failed) + ".")
            self.run.failures += failed
