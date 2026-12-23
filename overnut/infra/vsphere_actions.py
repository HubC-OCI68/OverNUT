"""Ordres d'arrêt envoyés aux hôtes ESXi. Seul fichier d'OverNUT qui contient des commandes d'arrêt.

Ces fonctions sont bloquantes et tournent chacune dans son fil. « stop » interrompt l'attente :
après lui, plus aucun ordre n'est envoyé, et surtout aucun arrêt forcé.
"""

import http.client
import socket
import time
from collections.abc import Callable
from dataclasses import dataclass
from threading import Event

from pyVmomi import vim, vmodl

from .models import DEFAULT_PORTS, Host
from .vsphere import ReadError, host_system, session, vm_properties

POLL_S = 5
ATTEMPTS = 3
FORCED_OFF_S = 60  # temps laissé à un arrêt forcé
WATCHED = ("name", "runtime.powerState", "guest.toolsRunningStatus", "config.instanceUuid")
NETWORK_ERRORS = (OSError, http.client.HTTPException)

STOPPED, ALREADY_OFF, FORCED = "arrêtée", "déjà éteinte", "arrêtée de force"
NOT_WAITED = "arrêt demandé, attente interrompue"
HOST_SENT, HOST_DOWN = "ordre envoyé", "ne répond plus"
SUCCESS = {STOPPED, ALREADY_OFF, FORCED, HOST_SENT, HOST_DOWN}

Report = Callable[[str, str], None]


@dataclass(frozen=True)
class VmOrder:
    uuid: str
    timeout_s: int
    force: bool


def _retry(host: Host, stop: Event, action: Callable):
    """Ouvre une session et lance « action ». Recommence si le réseau échoue."""
    for attempt in range(1, ATTEMPTS + 1):
        try:
            with session(host) as content:
                return action(content)
        except (ReadError, *NETWORK_ERRORS):
            if attempt == ATTEMPTS or stop.wait(POLL_S):
                raise


def stop_vms(host: Host, orders: list[VmOrder], stop: Event, report: Report) -> None:
    """Arrête des VM d'un hôte. « report » reçoit l'uuid et le résultat de chacune."""
    begun = time.monotonic()
    pending = {o.uuid: o for o in orders}
    asked: set[str] = set()
    forced: dict[str, float] = {}

    def done(uuid: str, result: str) -> None:
        del pending[uuid]
        report(uuid, result)

    def force_off(uuid: str, vm) -> None:
        if (error := _send(vm.PowerOff)) is None:
            forced[uuid] = time.monotonic()
            report(uuid, "arrêt forcé demandé")
        else:
            done(uuid, f"arrêt forcé refusé ({error})")

    def handle(uuid: str, vm, properties: dict) -> None:
        order, power = pending[uuid], properties["runtime.powerState"]
        if power == "poweredOff":
            done(uuid, FORCED if uuid in forced else STOPPED if uuid in asked else ALREADY_OFF)
        elif power != "poweredOn":
            done(uuid, "suspendue, laissée telle quelle")
        elif uuid in forced:
            if time.monotonic() - forced[uuid] > FORCED_OFF_S:
                done(uuid, "toujours allumée malgré l'arrêt forcé")
        elif uuid not in asked and properties.get("guest.toolsRunningStatus") == "guestToolsRunning":
            asked.add(uuid)
            if (error := _send(vm.ShutdownGuest)) is None:
                report(uuid, "arrêt demandé")
            elif order.force:
                force_off(uuid, vm)
            else:
                done(uuid, f"arrêt refusé ({error})")
        elif uuid not in asked:
            if order.force:
                force_off(uuid, vm)
            else:
                done(uuid, "laissée allumée, outils invités absents ou muets")
        elif time.monotonic() - begun >= order.timeout_s:
            if order.force:
                force_off(uuid, vm)
            else:
                done(uuid, "toujours allumée après le délai")

    def loop(content) -> None:
        while pending and not stop.is_set():
            found = set()
            for vm, properties in vm_properties(content, WATCHED):
                uuid = properties.get("config.instanceUuid")
                if uuid in pending and not stop.is_set():
                    found.add(uuid)
                    handle(uuid, vm, properties)
            for uuid in pending.keys() - found:
                if not stop.is_set():
                    done(uuid, "introuvable sur l'hôte")
            if pending:
                stop.wait(POLL_S)

    try:
        _retry(host, stop, loop)
    except (ReadError, vmodl.MethodFault, *NETWORK_ERRORS) as exc:
        for uuid in list(pending):
            done(uuid, _failure(exc))
    for uuid in list(pending):
        done(uuid, NOT_WAITED if uuid in asked or uuid in forced else "non arrêtée, séquence annulée")


def stop_host(host: Host, timeout_s: int, stop: Event, report: Report) -> None:
    """Éteint un hôte, même s'il porte encore des VM, puis attend qu'il ne réponde plus."""
    sent = False

    def order(content) -> None:
        nonlocal sent
        system = host_system(content)
        if not system.capability.shutdownSupported:
            raise ReadError("cet hôte n'accepte pas l'ordre d'arrêt à distance.")
        if stop.is_set() or sent:
            return
        sent = True  # avant l'envoi : l'hôte peut couper la connexion sans répondre
        system.Shutdown(force=True)

    try:
        _retry(host, stop, order)
    except vmodl.MethodFault as exc:
        report(host.name, _failure(exc))
        return
    except (ReadError, *NETWORK_ERRORS) as exc:
        if not sent:
            report(host.name, _failure(exc))
            return
    if not sent:
        report(host.name, "non arrêté, séquence interrompue")
        return
    report(host.name, HOST_SENT)
    deadline, silent = time.monotonic() + timeout_s, 0
    while time.monotonic() < deadline and not stop.wait(POLL_S):
        silent = 0 if _answers(host) else silent + 1
        if silent == 2:
            report(host.name, HOST_DOWN)
            return
    if not stop.is_set():
        report(host.name, "répond encore après le délai")


def _send(order: Callable) -> str | None:
    """Envoie un ordre. Renvoie le nom de l'erreur s'il est refusé."""
    try:
        order()
    except vim.fault.InvalidPowerState:
        return None  # déjà éteinte : la lecture suivante le confirmera
    except vmodl.MethodFault as exc:
        return type(exc).__name__
    return None


def _failure(exc: Exception) -> str:
    return f"échec : {exc}" if isinstance(exc, ReadError) else f"échec ({type(exc).__name__})"


def _answers(host: Host) -> bool:
    try:
        socket.create_connection((host.address, host.port or DEFAULT_PORTS["vsphere"]), timeout=POLL_S).close()
    except OSError:
        return False
    return True
