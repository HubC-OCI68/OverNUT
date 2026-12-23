"""Écrit la configuration lue par le conteneur NUT."""

import os
from collections.abc import Iterable
from pathlib import Path

from .models import Ups

UPSD_CONF = "LISTEN 0.0.0.0 3493\nALLOW_NO_DEVICE true\nMAXAGE 30\n"


def quote(value: str) -> str:
    if any(ord(c) < 32 for c in value):
        raise ValueError("caractère de contrôle interdit")
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def ups_section(ups: Ups) -> str:
    port = ups.host if ups.port == 161 else f"{ups.host}:{ups.port}"
    options = {"driver": "snmp-ups", "port": port, "mibs": ups.mibs, "snmp_version": ups.snmp_version}
    if ups.snmp_version == "v3":
        options |= {"secLevel": ups.sec_level, "secName": ups.sec_name}
        if ups.sec_level != "noAuthNoPriv":
            options |= {"authProtocol": ups.auth_protocol, "authPassword": ups.auth_password}
        if ups.sec_level == "authPriv":
            options |= {"privProtocol": ups.priv_protocol, "privPassword": ups.priv_password}
    else:
        options["community"] = ups.community
    options |= {"pollinterval": "5", "pollfreq": "10"}
    return f"[{ups.name}]\n" + "".join(f"  {k} = {quote(v)}\n" for k, v in options.items())


def write(directory: Path, upses: Iterable[Ups]) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    # ups.conf en dernier : sa présence démarre le superviseur de NUT.
    _replace(directory / "upsd.conf", UPSD_CONF)
    _replace(directory / "upsd.users", "")
    _replace(directory / "ups.conf", "\n".join(ups_section(u) for u in upses if u.enabled))


def _replace(path: Path, text: str) -> None:
    temporary = path.with_name(f".{path.name}.tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)
    os.replace(temporary, path)
