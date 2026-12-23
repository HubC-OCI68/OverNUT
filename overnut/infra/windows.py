"""Lecture d'un hôte Hyper-V et d'un serveur DataCore par PowerShell à distance (WinRM en HTTPS)."""

import json

import requests
from pypsrp.client import Client
from pypsrp.exceptions import AuthenticationError, WinRMError, WinRMTransportError
from requests.adapters import HTTPAdapter

from .models import DEFAULT_PORTS, Host
from .planner import DatacoreInfo, Vm
from .tls import certificate_help, is_certificate_error
from .vsphere import ReadError, worst_storage

HYPERV_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
$drives = @{}
function Get-StorageKind([string]$Path) {
    if ($Path -like '\\*' -or $Path -like '*:\ClusterStorage\*') { return 'partagé' }
    if ($Path -notmatch '^([A-Za-z]):\\') { return 'inconnu' }
    $letter = $Matches[1]
    if (-not $drives.ContainsKey($letter)) {
        $kind = 'inconnu'
        try {
            $disk = Get-Partition -DriveLetter $letter | Get-Disk
            if ("$($disk.Manufacturer) $($disk.FriendlyName)" -like '*DataCore*') { $kind = 'datacore' }
            elseif ("$($disk.BusType)" -in 'SATA', 'SAS', 'NVMe', 'RAID', 'ATA', 'USB', 'SD') { $kind = 'local' }
        } catch { }
        $drives[$letter] = $kind
    }
    return $drives[$letter]
}
$vms = @(Get-VM | ForEach-Object {
    @{
        name = $_.Name
        running = "$($_.State)" -notin 'Off', 'Saved'
        tools = "$($_.Heartbeat)" -like 'Ok*'
        storage = @($_ | Get-VMHardDiskDrive | ForEach-Object { Get-StorageKind $_.Path } | Select-Object -Unique)
    }
})
ConvertTo-Json -InputObject @{ vms = $vms } -Depth 4 -Compress
"""

DATACORE_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
$product = (Get-Item 'HKLM:\Software\DataCore\Executive').GetValue('BaseProductKey')
$path = (Get-Item "HKLM:\$product").GetValue('InstallPath')
Import-Module "$path\DataCore.Executive.Cmdlets.dll" -WarningAction SilentlyContinue
$null = Connect-DcsServer -Server $env:COMPUTERNAME -Connection overnut
try {
    $server = Get-DcsServer -Server $env:COMPUTERNAME -Connection overnut
    $disks = @(Get-DcsVirtualDisk -Server $env:COMPUTERNAME -Connection overnut | ForEach-Object {
        @{ name = "$($_.Alias)"; status = "$($_.DiskStatus)" }
    })
    ConvertTo-Json -InputObject @{
        state = "$($server.State)"; cache = "$($server.CacheState)"; disks = $disks
    } -Depth 4 -Compress
} finally { Disconnect-DcsServer -Connection overnut }
"""


class _PinnedAdapter(HTTPAdapter):
    """N'accepte que le certificat dont l'empreinte est enregistrée."""

    def __init__(self, fingerprint: str):
        self._fingerprint = fingerprint
        super().__init__()

    def init_poolmanager(self, *args, **kwargs):
        super().init_poolmanager(*args, assert_fingerprint=self._fingerprint, **kwargs)


def _client(address: str, port: int, username: str, password: str, fingerprint: str) -> Client:
    # trust_env=False et no_proxy : l'hôte est toujours joint en direct.
    client = Client(address, port=port, username=username, password=password, ssl=True, auth="negotiate",
                    cert_validation=not fingerprint, no_proxy=True, connection_timeout=20, read_timeout=60,
                    operation_timeout=45)
    if fingerprint:
        transport = client.wsman.transport
        build = transport._build_session

        def pinned_session() -> requests.Session:
            session = build()
            session.mount("https://", _PinnedAdapter(fingerprint))
            return session

        transport._build_session = pinned_session
    return client


def run_script(address: str, port: int, username: str, password: str, fingerprint: str, script: str) -> dict:
    try:
        with _client(address, port, username, password, fingerprint) as client:
            output, streams, failed = client.execute_ps(script)
    except AuthenticationError:
        raise ReadError("identifiants refusés.") from None
    except (requests.RequestException, WinRMError, WinRMTransportError, OSError) as exc:
        if "fingerprint" in str(exc).lower():
            raise ReadError("le certificat a changé : son empreinte n'est plus celle enregistrée.") from None
        if is_certificate_error(exc):
            raise ReadError(certificate_help(address, port)) from None
        raise ReadError(f"connexion WinRM impossible ({type(exc).__name__}).") from exc
    if failed:
        detail = str(streams.error[0]) if streams.error else "erreur inconnue"
        raise ReadError(f"PowerShell : {detail[:300]}")
    try:
        return json.loads(output)
    except ValueError:
        raise ReadError("réponse PowerShell inattendue.") from None


def parse_vms(data: dict, host: str) -> list[Vm]:
    return [
        Vm(vm["name"], host, vm["running"], vm["tools"], worst_storage(set(vm["storage"]))) for vm in data["vms"]
    ]


def read_host(host: Host) -> list[Vm]:
    port = host.port or DEFAULT_PORTS["hyperv"]
    return parse_vms(
        run_script(host.address, port, host.username, host.password, host.fingerprint, HYPERV_SCRIPT), host.name
    )


def read_datacore(host: Host) -> DatacoreInfo:
    if host.datacore == "vm":
        access = (host.dc_address, DEFAULT_PORTS["hyperv"], host.dc_username, host.dc_password, host.dc_fingerprint)
    else:
        port = host.port or DEFAULT_PORTS["hyperv"]
        access = (host.address, port, host.username, host.password, host.fingerprint)
    data = run_script(*access, DATACORE_SCRIPT)
    disks = {d["name"]: d["status"] for d in data["disks"]}
    return DatacoreInfo(state=data["state"], cache=data["cache"], disks=disks)
