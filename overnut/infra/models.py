"""Description d'une infrastructure : hôtes, serveurs DataCore et groupes de VM."""

import re
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from ..models import normalize_host

KINDS = {"vsphere": "vSphere", "hyperv": "Hyper-V"}
DATACORE = {"non": "Non", "vm": "Oui, dans une VM", "parent": "Oui, dans Windows sur l'hôte"}
DEFAULT_PORTS = {"vsphere": 443, "hyperv": 5986}


# Utilisé dans les adresses des pages : ni barre oblique, ni signe réservé.
NAME = r"^[\w .()-]{1,80}$"


def fold(name: str) -> str:
    """Les noms de VM se comparent sans tenir compte de la casse."""
    return name.strip().casefold()


def clean_fingerprint(value: str) -> str:
    value = re.sub(r"[\s:]", "", value).lower()
    if value and not re.fullmatch(r"[0-9a-f]{64}", value):
        raise ValueError("l'empreinte SHA-256 doit avoir 64 caractères hexadécimaux")
    return value


class Host(BaseModel):
    name: str = Field(pattern=NAME)
    address: str
    port: int | None = Field(default=None, ge=1, le=65535)
    username: str = Field(min_length=1)
    password: str = Field(min_length=1)
    fingerprint: str = ""
    ups_ids: list[int] = []
    min_ups: int = Field(default=1, ge=1, le=8)
    datacore: Literal["non", "vm", "parent"] = "non"
    dc_vm: str = ""
    dc_address: str = ""
    dc_username: str = ""
    dc_password: str = ""
    dc_fingerprint: str = ""

    _address = field_validator("address")(normalize_host)
    _prints = field_validator("fingerprint", "dc_fingerprint")(clean_fingerprint)

    @field_validator("name", "dc_vm")
    @classmethod
    def _strip(cls, value: str) -> str:
        return value.strip()

    @model_validator(mode="after")
    def _complete(self) -> "Host":
        if self.datacore == "vm":
            if not (self.dc_vm and self.dc_address and self.dc_username and self.dc_password):
                raise ValueError("serveur DataCore dans une VM : nom de la VM, adresse et compte sont obligatoires")
            self.dc_address = normalize_host(self.dc_address)
        if self.ups_ids and self.min_ups > len(self.ups_ids):
            raise ValueError("le minimum d'onduleurs sains dépasse le nombre d'onduleurs de cet hôte")
        return self


class VmGroup(BaseModel):
    name: str = Field(pattern=NAME)
    vms: list[str] = Field(min_length=1)
    timeout_s: int = Field(default=300, ge=10, le=7200)
    force: bool = False


class Cluster(BaseModel):
    id: int | None = None
    name: str = Field(min_length=1, max_length=80)
    kind: Literal["vsphere", "hyperv"]
    armed: bool = False  # second verrou des arrêts réels, retiré par toute modification
    failover_cluster: bool = False
    last_host: str = ""
    overnut_vm: str = ""  # vide : OverNUT tourne sur une machine tierce
    infra_vms: list[str] = []  # arrêtées après les autres, une par une
    vm_timeout_s: int = Field(default=300, ge=10, le=7200)
    vm_force: bool = False
    datacore_timeout_s: int = Field(default=600, ge=10, le=7200)
    host_timeout_s: int = Field(default=600, ge=10, le=7200)
    # Seuils d'arrêt propres à cette infrastructure. Sans valeur, le seuil général s'applique.
    max_battery_s: int | None = Field(default=None, ge=10, le=86400)
    min_charge: int | None = Field(default=None, ge=0, le=100)
    min_runtime_s: int | None = Field(default=None, ge=0, le=86400)
    hosts: list[Host] = []
    groups: list[VmGroup] = []

    def host(self, name: str) -> Host | None:
        return next((h for h in self.hosts if h.name == name), None)

    @model_validator(mode="after")
    def _coherent(self) -> "Cluster":
        names = [fold(h.name) for h in self.hosts]
        if len(set(names)) != len(names):
            raise ValueError("deux hôtes portent le même nom")
        groups = [fold(g.name) for g in self.groups]
        if len(set(groups)) != len(groups):
            raise ValueError("deux groupes portent le même nom")
        if self.last_host and not self.host(self.last_host):
            raise ValueError("le dernier hôte ne fait pas partie de l'infrastructure")
        roles = [(vm, f"groupe {g.name}") for g in self.groups for vm in g.vms]
        roles += [(vm, "VM d'infrastructure") for vm in self.infra_vms]
        roles += [(h.dc_vm, "serveur DataCore") for h in self.hosts if h.datacore == "vm"]
        roles += [(self.overnut_vm, "OverNUT")] if self.overnut_vm else []
        seen: dict[str, str] = {}
        for vm, role in roles:
            if other := seen.get(fold(vm)):
                raise ValueError(f"la VM {vm} a deux rôles : {other} et {role}")
            seen[fold(vm)] = role
        return self
