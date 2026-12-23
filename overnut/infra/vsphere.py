"""Lecture d'un hôte ESXi, sans passer par vCenter, qui est éteint pendant la séquence."""

import http.client
from collections.abc import Iterator

from pyVim.connect import Disconnect, SmartConnect
from pyVmomi import vim, vmodl

from .models import DEFAULT_PORTS, Host
from .planner import Vm
from .tls import CertificateChanged, certificate_help, client_context, is_certificate_error

VM_PROPERTIES = ("name", "runtime.powerState", "guest.toolsRunningStatus", "datastore", "config.managedBy")


class ReadError(Exception):
    """Message affichable, sans secret."""


def read_host(host: Host) -> list[Vm]:
    port = host.port or DEFAULT_PORTS["vsphere"]
    try:
        service = SmartConnect(host=host.address, port=port, user=host.username, pwd=host.password,
                               httpConnectionTimeout=20, sslContext=client_context(host.fingerprint))
    except vim.fault.InvalidLogin:
        raise ReadError("identifiants refusés.") from None
    except CertificateChanged:
        raise ReadError("le certificat a changé : son empreinte n'est plus celle enregistrée.") from None
    except (OSError, http.client.HTTPException, vmodl.MethodFault) as exc:
        if is_certificate_error(exc):
            raise ReadError(certificate_help(host.address, port)) from None
        raise ReadError(f"connexion impossible ({type(exc).__name__}).") from exc
    try:
        return _read(service, host)
    except vmodl.MethodFault as exc:
        raise ReadError(f"lecture refusée ({type(exc).__name__}).") from exc
    finally:
        Disconnect(service)


def _read(service, host: Host) -> list[Vm]:
    content = service.RetrieveContent()
    if content.about.apiType == "VirtualCenter":
        raise ReadError("cette adresse est celle d'un vCenter. Indiquez l'adresse de l'hôte ESXi.")
    storage = _datastores(_objects(content, vim.HostSystem)[0])
    return [_vm(properties, host.name, storage) for properties in _vm_properties(content)]


def _vm(properties: dict, host: str, storage: dict[str, str]) -> Vm:
    name = properties["name"]
    return Vm(
        name=name,
        host=host,
        running=properties["runtime.powerState"] != "poweredOff",
        tools=properties.get("guest.toolsRunningStatus") == "guestToolsRunning",
        storage=worst_storage({storage.get(ds._moId, "inconnu") for ds in properties.get("datastore", [])}),
        system=name.startswith("vCLS") and properties.get("config.managedBy") is not None,
    )


def _vm_properties(content) -> Iterator[dict]:
    """Lit toutes les VM en un seul échange, avec les seules propriétés utiles."""
    query = vmodl.query.PropertyCollector
    view = content.viewManager.CreateContainerView(content.rootFolder, [vim.VirtualMachine], True)
    try:
        path = query.TraversalSpec(name="vms", type=vim.view.ContainerView, path="view", skip=False)
        spec = query.FilterSpec(
            objectSet=[query.ObjectSpec(obj=view, skip=True, selectSet=[path])],
            propSet=[query.PropertySpec(type=vim.VirtualMachine, all=False, pathSet=list(VM_PROPERTIES))],
        )
        collector = content.propertyCollector
        batch = collector.RetrievePropertiesEx([spec], query.RetrieveOptions())
        while batch:
            for found in batch.objects:
                properties = {p.name: p.val for p in found.propSet}
                if "name" in properties and "runtime.powerState" in properties:
                    yield properties
            batch = collector.ContinueRetrievePropertiesEx(batch.token) if batch.token else None
    finally:
        view.Destroy()


def worst_storage(kinds: set[str]) -> str:
    return next((k for k in ("datacore", "partagé", "inconnu") if k in kinds), "local" if kinds else "inconnu")


def _objects(content, kind) -> list:
    view = content.viewManager.CreateContainerView(content.rootFolder, [kind], True)
    try:
        return list(view.view)
    finally:
        view.Destroy()


def _datastores(system: vim.HostSystem) -> dict[str, str]:
    """Identifiant de banque de données -> local, datacore, partagé ou inconnu."""
    device = system.config.storageDevice
    disks = {lun.canonicalName: lun for lun in (device.scsiLun if device else [])}
    result = {}
    for datastore in system.datastore:
        info = datastore.info
        if isinstance(info, vim.host.VmfsDatastoreInfo) and info.vmfs:
            result[datastore._moId] = worst_storage({_disk_kind(disks.get(e.diskName)) for e in info.vmfs.extent})
        elif isinstance(info, vim.host.LocalDatastoreInfo):
            result[datastore._moId] = "local"
        else:
            result[datastore._moId] = "partagé"
    return result


def _disk_kind(disk) -> str:
    if disk is None:
        return "inconnu"
    if (disk.vendor or "").strip().lower().startswith("datacore"):
        return "datacore"
    if getattr(disk, "localDisk", None):
        return "local"
    return "inconnu"
