"""Calcule la séquence d'arrêt d'une infrastructure. Aucune entrée-sortie."""

from collections.abc import Collection
from dataclasses import dataclass, field

from .models import Cluster, Host, fold

BLOCKING, WARNING = "bloquant", "attention"
HEALTHY_DISK = "Online"


@dataclass
class Vm:
    name: str
    host: str
    running: bool = True
    tools: bool = True  # le système invité peut recevoir un ordre d'arrêt
    storage: str = "inconnu"  # local, datacore, partagé, inconnu
    system: bool = False  # VM gérée par vSphere (vCLS)
    uuid: str = ""


@dataclass
class DatacoreInfo:
    error: str = ""
    state: str = ""
    cache: str = ""
    disks: dict[str, str] = field(default_factory=dict)  # nom du disque virtuel -> état


@dataclass
class Inventory:
    ts: float = 0
    vms: list[Vm] = field(default_factory=list)
    errors: dict[str, str] = field(default_factory=dict)  # hôte -> erreur de lecture
    datacore: dict[str, DatacoreInfo] = field(default_factory=dict)


@dataclass(frozen=True)
class Action:
    kind: str  # vm, cluster, datacore, hote
    target: str
    host: str
    timeout_s: int
    note: str = ""
    force: bool = False
    uuid: str = ""


@dataclass(frozen=True)
class Stage:
    """Actions lancées ensemble. La suivante attend que toutes soient finies."""

    title: str
    actions: tuple[Action, ...]
    irreversible: bool = False

    @property
    def timeout_s(self) -> int:
        return max((a.timeout_s for a in self.actions), default=0)


@dataclass(frozen=True)
class Problem:
    level: str
    message: str


@dataclass
class Plan:
    stages: list[Stage]
    problems: list[Problem]

    @property
    def duration_s(self) -> int:
        return sum(s.timeout_s for s in self.stages)

    @property
    def blocked(self) -> bool:
        return any(p.level == BLOCKING for p in self.problems)


def host_order(cluster: Cluster, targets: Collection[str]) -> tuple[list[Host], list[Host]]:
    """Renvoie (hôtes arrêtés ensemble, hôtes arrêtés un par un), le dernier hôte à la fin."""
    hosts = [h for h in cluster.hosts if h.name in targets]
    single = [h for h in hosts if h.datacore != "non" and h.name != cluster.last_host]
    single += [h for h in hosts if h.name == cluster.last_host]
    return [h for h in hosts if h not in single], single


def build_plan(cluster: Cluster, inventory: Inventory, targets: Collection[str] | None = None) -> Plan:
    """Séquence pour les hôtes « targets », ou pour toute l'infrastructure."""
    everything = targets is None or set(targets) >= {h.name for h in cluster.hosts}
    names = {h.name for h in cluster.hosts} if targets is None else set(targets)
    stages = _vm_stages(cluster, inventory, names)
    if cluster.failover_cluster and everything:
        action = Action("cluster", cluster.name, "", 300)
        stages.append(Stage("Arrêter le service de cluster Windows", (action,)))
    together, single = host_order(cluster, names)
    if together:
        actions = tuple(_host_action(cluster, h) for h in together)
        stages.append(Stage("Arrêter les hôtes sans DataCore", actions, irreversible=True))
    for host in single:
        stages += _single_host_stages(cluster, host)
    return Plan(stages, _problems(cluster, inventory))


def _vm_stages(cluster: Cluster, inventory: Inventory, targets: set[str]) -> list[Stage]:
    reserved = {fold(h.dc_vm) for h in cluster.hosts if h.datacore == "vm"} | {fold(cluster.overnut_vm)}
    running = [
        vm for vm in inventory.vms
        if vm.running and not vm.system and vm.host in targets and fold(vm.name) not in reserved
    ]
    assigned = {fold(n) for g in cluster.groups for n in g.vms} | {fold(n) for n in cluster.infra_vms}

    def stage(title: str, vms: list[Vm], timeout_s: int, force: bool) -> list[Stage]:
        def note(vm: Vm) -> str:
            if not vm.tools:
                return "arrêt propre impossible, " + ("arrêt forcé" if force else "la VM restera allumée")
            return "arrêt forcé après le délai" if force else ""

        actions = tuple(Action("vm", v.name, v.host, timeout_s, note(v), force, v.uuid)
                        for v in sorted(vms, key=lambda v: v.name))
        return [Stage(title, actions)] if actions else []

    others = [v for v in running if fold(v.name) not in assigned]
    stages = stage("Arrêter les VM sans groupe", others, cluster.vm_timeout_s, cluster.vm_force)
    for group in cluster.groups:
        members = {fold(n) for n in group.vms}
        found = [v for v in running if fold(v.name) in members]
        stages += stage(f"Arrêter le groupe {group.name}", found, group.timeout_s, group.force)
    for name in cluster.infra_vms:
        found = [v for v in running if fold(v.name) == fold(name)]
        stages += stage(f"Arrêter la VM d'infrastructure {name}", found, cluster.vm_timeout_s, cluster.vm_force)
    return stages


def _host_action(cluster: Cluster, host: Host) -> Action:
    hosts_overnut = bool(cluster.overnut_vm) and host.name == cluster.last_host
    note = "porte OverNUT : dernier ordre envoyé, sans confirmation possible" if hosts_overnut else ""
    return Action("hote", host.name, host.name, cluster.host_timeout_s, note)


def _single_host_stages(cluster: Cluster, host: Host) -> list[Stage]:
    stages = []
    if host.datacore != "non":
        action = Action("datacore", host.dc_vm or host.name, host.name, cluster.datacore_timeout_s)
        stages.append(Stage(f"Arrêter le serveur DataCore de {host.name}", (action,), irreversible=True))
    if host.datacore == "vm":
        action = Action("vm", host.dc_vm, host.name, cluster.vm_timeout_s)
        stages.append(Stage(f"Arrêter la VM DataCore {host.dc_vm}", (action,), irreversible=True))
    stages.append(Stage(f"Arrêter l'hôte {host.name}", (_host_action(cluster, host),), irreversible=True))
    return stages


def _problems(cluster: Cluster, inventory: Inventory) -> list[Problem]:
    problems: list[Problem] = []

    def add(level: str, message: str) -> None:
        problems.append(Problem(level, message))

    if not cluster.hosts:
        add(BLOCKING, "Aucun hôte n'est configuré.")
        return problems
    last, with_datacore = cluster.host(cluster.last_host), [h for h in cluster.hosts if h.datacore != "non"]
    if last is None and (len(with_datacore) > 1 or cluster.overnut_vm):
        add(BLOCKING, "Choisissez le dernier hôte à arrêter.")
    if last and cluster.overnut_vm and any(set(h.ups_ids) - set(last.ups_ids) for h in cluster.hosts):
        add(WARNING, f"Tous les hôtes n'ont pas les mêmes onduleurs que {last.name}, qui porte OverNUT : s'il s'arrête "
                     "seul, les autres hôtes ne sont plus surveillés.")
    if last and with_datacore and last.datacore == "non":
        add(BLOCKING, f"Le dernier hôte, {last.name}, ne porte pas de serveur DataCore : les VM restantes perdraient "
                      "leur stockage avant lui.")
    if not inventory.ts:
        add(BLOCKING, "L'inventaire n'a pas encore été lu.")
        return problems

    for host in cluster.hosts:
        if error := inventory.errors.get(host.name):
            add(BLOCKING, f"Hôte {host.name} illisible : {error}")
        if not host.ups_ids:
            add(WARNING, f"L'hôte {host.name} n'est relié à aucun onduleur : il ne sera jamais arrêté.")
    by_name: dict[str, list[Vm]] = {}
    for vm in inventory.vms:
        by_name.setdefault(fold(vm.name), []).append(vm)
    _overnut_problems(cluster, by_name, add)
    _datacore_problems(with_datacore, inventory, by_name, add)

    if not inventory.errors:
        for name in [n for g in cluster.groups for n in g.vms] + cluster.infra_vms:
            if fold(name) not in by_name:
                add(WARNING, f"VM introuvable : {name}.")
    for vms in by_name.values():
        if len(vms) > 1 and not vms[0].system:
            add(WARNING, f"Plusieurs VM portent le nom {vms[0].name} : elles suivront la même règle.")
    if mute := sorted(v.name for v in inventory.vms if v.running and not v.tools and not v.system):
        shown = ", ".join(mute[:10]) + (f" et {len(mute) - 10} autres" if len(mute) > 10 else "")
        add(WARNING, f"Arrêt propre impossible, outils invités absents ou muets : {shown}.")
    return problems


def _overnut_problems(cluster: Cluster, by_name: dict[str, list[Vm]], add) -> None:
    if not cluster.overnut_vm:
        return
    found = by_name.get(fold(cluster.overnut_vm), [])
    if not found:
        add(BLOCKING, f"La VM d'OverNUT, {cluster.overnut_vm}, est introuvable.")
        return
    vm = found[0]
    if cluster.last_host and vm.host != cluster.last_host:
        add(BLOCKING, f"OverNUT tourne sur {vm.host}, mais le dernier hôte est {cluster.last_host}.")
    if vm.storage == "datacore":
        add(BLOCKING, "La VM d'OverNUT est sur un disque virtuel DataCore. Placez-la sur un stockage local.")
    elif vm.storage != "local":
        add(WARNING, f"Stockage de la VM d'OverNUT : {vm.storage}. Vérifiez qu'il est local à l'hôte.")


def _datacore_problems(hosts: list[Host], inventory: Inventory, by_name: dict[str, list[Vm]], add) -> None:
    bad_disks: dict[str, str] = {}
    for host in hosts:
        if host.datacore == "vm" and host.name not in inventory.errors:
            found = by_name.get(fold(host.dc_vm), [])
            if not any(vm.host == host.name for vm in found):
                add(BLOCKING, f"La VM DataCore {host.dc_vm} est introuvable sur {host.name}.")
        info = inventory.datacore.get(host.name)
        if info is None:
            continue
        if info.error:
            add(BLOCKING, f"Serveur DataCore de {host.name} illisible : {info.error}")
            continue
        if info.state != "Online":
            add(BLOCKING, f"Le serveur DataCore de {host.name} n'est pas en ligne (état : {info.state or 'inconnu'}).")
        bad_disks |= {name: state for name, state in info.disks.items() if state != HEALTHY_DISK}
    if bad_disks:
        shown = ", ".join(f"{n} ({s})" for n, s in sorted(bad_disks.items())[:10])
        add(BLOCKING, f"Miroirs DataCore à vérifier avant tout arrêt : {shown}. Le dernier serveur doit détenir des "
                      "données à jour.")
