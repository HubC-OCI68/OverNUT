"""Prépare l'affichage : flux d'énergie des onduleurs et nœuds d'infrastructure. Aucune entrée-sortie."""

from .engine import State
from .infra.models import KINDS, Cluster, Host, fold
from .infra.planner import Inventory, Plan, Vm
from .infra.simulation import lacking
from .monitor import Live

FLOW_TEXTS = {
    "secteur": "Sur secteur : l'entrée alimente la sortie.",
    "batterie": "Sur batterie : la batterie alimente la sortie.",
    "bypass": "En by-pass : l'entrée alimente directement la sortie, sans protection.",
    "arret": "La sortie de l'onduleur est coupée.",
    "inconnu": "Chemin de l'énergie inconnu.",
}


def flow(live: Live) -> dict:
    """Chemin de l'énergie, d'après la dernière mesure seulement.

    L'état mémorisé (State) ne sert pas ici : il garde la dernière alimentation connue quand
    l'onduleur ne répond plus, alors que le schéma ne doit montrer que ce qui est mesuré.
    """
    flags = set(live.variables.get("ups.status", "").split())
    if "OB" in flags:
        mode = "batterie"
    elif "BYPASS" in flags:
        mode = "bypass"
    elif "OFF" in flags:
        mode = "arret"
    elif "OL" in flags:
        mode = "secteur"
    else:
        mode = "inconnu"
    if mode == "batterie" or "DISCHRG" in flags:
        battery = "decharge"
    elif "CHRG" in flags:
        battery = "charge"
    else:
        battery = "repos"
    text = FLOW_TEXTS[mode]
    if battery == "charge":
        text += " La batterie se recharge."
    if mode == "secteur" and flags & {"BOOST", "TRIM"}:
        text += f" La tension d'entrée est {'relevée' if 'BOOST' in flags else 'abaissée'} par l'onduleur."
    return {
        "mode": mode,
        "batterie": battery,
        "batterie_en_defaut": bool(flags & {"RB", "LB"}),
        "surcharge": "OVER" in flags,
        "tension_entree": live.input_voltage,
        "tension_sortie": live.number("output.voltage", "output.L1-N.voltage"),
        "charge": live.charge,
        "puissance": live.load,
        "sorties": _outlets(live.variables, powered=mode in ("secteur", "batterie", "bypass")),
        "texte": text,
    }


def _outlets(variables: dict[str, str], powered: bool) -> list[dict]:
    """Sortie principale, puis groupes de prises s'ils sont publiés (jamais avec la MIB RFC 1628)."""
    numbers = {int(p[1]) for p in (name.split(".") for name in variables)
               if p[0] == "outlet" and len(p) > 2 and p[1].isdecimal() and p[1] != "0"}
    outlets = [
        {"nom": variables.get(f"outlet.{n}.desc") or f"Groupe {n}",
         "active": powered and variables.get(f"outlet.{n}.status", "on").lower() != "off"}
        for n in sorted(numbers)
    ]
    return [{"nom": "Sortie", "active": powered}, *outlets]


def nodes(cluster: Cluster, plan: Plan, inventory: Inventory, live: dict[int, Live], titles: dict[int, str]) -> dict:
    """Une infrastructure avec ses hôtes et leurs VM, telles que lues au dernier inventaire."""
    states = {i: item.state for i, item in live.items()}
    return {
        "id": cluster.id,
        "nom": cluster.name,
        "type": KINDS[cluster.kind],
        "plan": plan,
        "lu": inventory.ts,
        "hotes": [
            {
                "nom": host.name,
                "dernier": host.name == cluster.last_host,
                "erreur": inventory.errors.get(host.name, ""),
                "alimentation": power(host, states, str(cluster.id)),
                "onduleurs": [
                    {"id": i, "titre": titles.get(i, "supprimé"), "etat": live[i].status if i in live else "désactivé"}
                    for i in host.ups_ids
                ],
                "datacore": host.datacore != "non",
                "datacore_etat": inventory.datacore.get(host.name),
                "vms": [
                    {"nom": vm.name, "allumee": vm.running, "role": _role(cluster, host, vm)}
                    for vm in sorted(inventory.vms, key=lambda v: (not v.running, fold(v.name)))
                    if vm.host == host.name and not vm.system
                ],
            }
            for host in cluster.hosts
        ],
    }


def _role(cluster: Cluster, host: Host, vm: Vm) -> str:
    name = fold(vm.name)
    if host.datacore == "vm" and name == fold(host.dc_vm):
        return "DataCore"
    if name == fold(cluster.overnut_vm):
        return "OverNUT"
    return ""


def power(host: Host, states: dict[int, State], key: str) -> str:
    """Alimentation d'un hôte de l'infrastructure « key », avec les mêmes règles que le déclenchement de la séquence."""
    if not host.ups_ids:
        return "aucun"
    if lacking(host, states, lambda s: s.due_for(key)):
        return "arret"
    if lacking(host, states, lambda s: s.power == "batterie"):
        return "batterie"
    on_mains = sum(1 for i in host.ups_ids if i in states and states[i].power == "secteur" and not states[i].comm_lost)
    if on_mains == len(host.ups_ids):
        return "secteur"
    return "reduite" if on_mains >= host.min_ups else "inconnue"
