"""Objets configurables, avec leurs règles de validation."""

import ipaddress
import re
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

# Valeur NUT -> libellé affiché.
MIBS = {
    "ietf": "RFC 1628 (par défaut)",
    "auto": "Détection automatique",
    "eaton_pw_nm2": "Eaton xUPS / Powerware",
    "mge": "Eaton Pulsar / MGE",
    "eaton_pxg_ups": "Eaton PXG",
    "apcc": "APC",
    "bestpower": "Best Power",
    "cpqpower": "HP / Compaq",
    "cyberpower": "CyberPower",
    "delta_ups": "Delta",
    "huawei": "Huawei",
    "netvision": "Socomec Netvision",
    "tripplite": "Tripp Lite",
    "xppc": "XPPC (Tescom, etc.)",
}
AUTH_PROTOCOLS = ("SHA256", "SHA384", "SHA512", "SHA", "MD5")
PRIV_PROTOCOLS = ("AES", "AES192", "AES256", "DES")
_HOSTNAME = re.compile(r"(?!-)[A-Za-z0-9_-]{1,63}(?:\.[A-Za-z0-9_-]{1,63})*")


class Ups(BaseModel):
    id: int | None = None
    name: str = Field(pattern=r"^[A-Za-z0-9_-]{1,32}$")
    label: str = Field(default="", max_length=80)
    host: str
    port: int = Field(default=161, ge=1, le=65535)
    mibs: str = "ietf"
    snmp_version: Literal["v1", "v2c", "v3"] = "v3"
    community: str = ""
    sec_level: Literal["noAuthNoPriv", "authNoPriv", "authPriv"] = "authPriv"
    sec_name: str = ""
    auth_protocol: Literal[AUTH_PROTOCOLS] = "SHA256"
    auth_password: str = ""
    priv_protocol: Literal[PRIV_PROTOCOLS] = "AES"
    priv_password: str = ""
    enabled: bool = True

    @property
    def title(self) -> str:
        return self.label or self.name

    @field_validator("host")
    @classmethod
    def _host(cls, value: str) -> str:
        value = value.strip()
        try:
            address = ipaddress.ip_address(value)
        except ValueError:
            if len(value) <= 253 and _HOSTNAME.fullmatch(value):
                return value
            raise ValueError("adresse IP ou nom d'hôte invalide") from None
        return f"[{address}]" if address.version == 6 else str(address)

    @field_validator("mibs")
    @classmethod
    def _mibs(cls, value: str) -> str:
        if value not in MIBS:
            raise ValueError("MIB inconnue")
        return value

    @field_validator("community", "sec_name", "auth_password", "priv_password")
    @classmethod
    def _printable(cls, value: str) -> str:
        if any(ord(c) < 32 for c in value):
            raise ValueError("caractère de contrôle interdit")
        return value

    @model_validator(mode="after")
    def _credentials(self) -> "Ups":
        if self.snmp_version != "v3":
            if not self.community:
                raise ValueError("la communauté SNMP est obligatoire en v1 et v2c")
            return self
        if not self.sec_name:
            raise ValueError("le nom d'utilisateur SNMPv3 est obligatoire")
        if self.sec_level != "noAuthNoPriv" and len(self.auth_password) < 8:
            raise ValueError("le mot de passe d'authentification doit avoir au moins 8 caractères")
        if self.sec_level == "authPriv" and len(self.priv_password) < 8:
            raise ValueError("le mot de passe de chiffrement doit avoir au moins 8 caractères")
        return self


class ThresholdSettings(BaseModel):
    max_battery_s: int = Field(default=300, ge=10, le=86400)
    min_charge: int = Field(default=50, ge=0, le=100)
    min_runtime_s: int = Field(default=300, ge=0, le=86400)
    comm_grace_s: int = Field(default=30, ge=5, le=3600)


class AlertSettings(BaseModel):
    email_enabled: bool = False
    smtp_host: str = ""
    smtp_port: int = Field(default=587, ge=1, le=65535)
    smtp_security: Literal["starttls", "tls", "aucune"] = "starttls"
    smtp_user: str = ""
    smtp_password: str = ""
    email_from: str = ""
    email_to: str = ""
    webhook_enabled: bool = False
    webhook_url: str = ""
    syslog_enabled: bool = False
    syslog_host: str = ""
    syslog_port: int = Field(default=514, ge=1, le=65535)

    @property
    def recipients(self) -> list[str]:
        return [a.strip() for a in self.email_to.replace(";", ",").split(",") if a.strip()]

    @field_validator("smtp_host", "smtp_user", "email_from", "email_to", "syslog_host")
    @classmethod
    def _single_line(cls, value: str) -> str:
        if any(ord(c) < 32 for c in value):
            raise ValueError("caractère de contrôle interdit")
        return value.strip()

    @model_validator(mode="after")
    def _complete(self) -> "AlertSettings":
        if self.email_enabled and not (self.smtp_host and self.email_from and self.recipients):
            raise ValueError("courriel : serveur, expéditeur et destinataire sont obligatoires")
        if self.webhook_enabled and not self.webhook_url.startswith(("https://", "http://")):
            raise ValueError("webhook : l'adresse doit commencer par https:// ou http://")
        if self.syslog_enabled and not self.syslog_host:
            raise ValueError("syslog : le serveur est obligatoire")
        return self
