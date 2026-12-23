"""Lecture d'inventaire avec de vrais services simulés. Demande Docker, sinon les essais sont sautés."""

import json
import shutil
import subprocess
import time

import pytest
from test_planner import dc, host

from overnut.infra import windows
from overnut.infra.tls import pretty, server_fingerprint
from overnut.infra.vsphere import ReadError, read_host

VCSIM, PWSH = "vmware/vcsim:latest", "mcr.microsoft.com/powershell:latest"


def has_image(name):
    return shutil.which("docker") and not subprocess.run(["docker", "image", "inspect", name],
                                                         capture_output=True).returncode


needs_vcsim = pytest.mark.skipif(not has_image(VCSIM), reason=f"image {VCSIM} absente")
needs_pwsh = pytest.mark.skipif(not has_image(PWSH), reason=f"image {PWSH} absente")


def vcsim(*options):
    command = ["docker", "run", "-d", "--rm", "-p", "127.0.0.1::8989", VCSIM, "-l", "0.0.0.0:8989", *options]
    container = subprocess.check_output(command, text=True).strip()
    published = subprocess.check_output(["docker", "port", container, "8989"], text=True)
    port = int(published.splitlines()[0].rsplit(":", 1)[1])
    for _ in range(50):
        try:
            return container, port, server_fingerprint("127.0.0.1", port)
        except OSError:
            time.sleep(0.2)
    raise RuntimeError("vcsim ne répond pas")


@pytest.fixture(scope="module")
def esxi():
    container, port, print_ = vcsim("-esx")
    yield {"address": "127.0.0.1", "port": port, "fingerprint": print_, "username": "user", "password": "pass"}
    subprocess.run(["docker", "kill", container], capture_output=True)


@needs_vcsim
def test_reads_an_esxi_host(esxi):
    vms = read_host(host("A", **esxi))
    assert len(vms) == 2 and all(v.host == "A" and v.running and not v.system for v in vms)


@needs_vcsim
def test_unknown_certificate_shows_its_fingerprint(esxi):
    with pytest.raises(ReadError) as error:
        read_host(host("A", **esxi | {"fingerprint": ""}))
    assert pretty(esxi["fingerprint"]) in str(error.value)


@needs_vcsim
def test_changed_certificate_is_refused(esxi):
    with pytest.raises(ReadError, match="certificat a changé"):
        read_host(host("A", **esxi | {"fingerprint": "0" * 64}))


@needs_vcsim
def test_vcenter_address_is_refused():
    container, port, print_ = vcsim()
    try:
        with pytest.raises(ReadError, match="vCenter"):
            read_host(host("A", address="127.0.0.1", port=port, fingerprint=print_))
    finally:
        subprocess.run(["docker", "kill", container], capture_output=True)


@needs_vcsim
def test_winrm_checks_the_certificate(esxi):
    """N'importe quel serveur HTTPS suffit pour vérifier le contrôle du certificat."""
    access = ("127.0.0.1", esxi["port"], "u", "p")
    with pytest.raises(ReadError, match="certificat a changé"):
        windows.run_script(*access, "0" * 64, "1")
    with pytest.raises(ReadError) as error:
        windows.run_script(*access, "", "1")
    assert pretty(esxi["fingerprint"]) in str(error.value)
    with pytest.raises(ReadError) as error:
        windows.run_script(*access, esxi["fingerprint"], "1")
    assert "certificat" not in str(error.value)


def test_unreachable_host():
    with pytest.raises(ReadError, match="connexion impossible"):
        read_host(host("A", address="127.0.0.1", port=1))
    with pytest.raises(ReadError, match="WinRM impossible"):
        windows.read_host(host("A", address="127.0.0.1", port=1))


def powershell(mocks, script):
    result = subprocess.run(["docker", "run", "--rm", "-i", PWSH, "pwsh", "-NoProfile", "-NonInteractive", "-Command",
                             "-"], input=mocks + "\n& {\n" + script + "\n}\n\n", capture_output=True, text=True)
    line = next((x for x in result.stdout.splitlines() if '{"' in x), None)
    assert line, result.stdout + result.stderr
    return json.loads(line[line.index('{"'):])  # le terminal ajoute des codes de contrôle


HYPERV_MOCKS = r"""
function Get-VM {
  [pscustomobject]@{Name='web'; State='Running'; Heartbeat='OkApplicationsHealthy'; Disks=@('D:\vm\web.vhdx')}
  [pscustomobject]@{Name='sql'; State='Paused'; Heartbeat='NoContact'; Disks=@('E:\sql.vhdx','D:\x.vhdx')}
  [pscustomobject]@{Name='csv'; State='Off'; Heartbeat=''; Disks=@('C:\ClusterStorage\V1\c.vhdx')}
  [pscustomobject]@{Name='vide'; State='Saved'; Heartbeat=''; Disks=@()}
}
function Get-VMHardDiskDrive { param([Parameter(ValueFromPipeline)]$VM)
  process { $VM.Disks | ForEach-Object { [pscustomobject]@{Path=$_} } } }
function Get-Partition { param($DriveLetter) [pscustomobject]@{L=$DriveLetter} }
function Get-Disk { param([Parameter(ValueFromPipeline)]$P) process {
  if ("$($P.L)" -eq 'E') { [pscustomobject]@{Manufacturer='DataCore'; FriendlyName='DataCore Virtual Disk'; BusType='iSCSI'} }
  else { [pscustomobject]@{Manufacturer=''; FriendlyName='SSD'; BusType='SATA'} } } }
"""  # noqa: E501


@needs_pwsh
def test_hyperv_script():
    vms = windows.parse_vms(powershell(HYPERV_MOCKS, windows.HYPERV_SCRIPT), "A")
    assert [(v.name, v.running, v.tools, v.storage) for v in vms] == [
        ("web", True, True, "local"), ("sql", True, False, "datacore"), ("csv", False, False, "partagé"),
        ("vide", False, False, "inconnu"),
    ]


@needs_pwsh
def test_hyperv_script_with_a_single_vm():
    mocks = HYPERV_MOCKS.replace("  [pscustomobject]@{Name='sql'", "  return\n  [pscustomobject]@{Name='sql'")
    assert len(windows.parse_vms(powershell(mocks, windows.HYPERV_SCRIPT), "A")) == 1


DATACORE_MOCKS = r"""
$env:COMPUTERNAME = 'SSV1'
function Get-Item { param($Path)
  if ($Path -eq 'HKLM:\Software\DataCore\Executive') { $r = 'Software\DataCore\SSV' } else { $r = 'C:\DataCore' }
  $o = [pscustomobject]@{V=$r}; $o | Add-Member ScriptMethod GetValue { param($n) $this.V } -PassThru }
function Import-Module { param($Name, $WarningAction) if ($Name -ne 'C:\DataCore\DataCore.Executive.Cmdlets.dll') { throw $Name } }
function Connect-DcsServer { param($Server, $Connection) 'connexion' }
function Disconnect-DcsServer { param($Connection) }
function Get-DcsServer { param($Server, $Connection) [pscustomobject]@{State='Online'; CacheState='WritebackGlobal'} }
function Get-DcsVirtualDisk { param($Server, $Connection)
  [pscustomobject]@{Alias='vd1'; DiskStatus='Online'}; [pscustomobject]@{Alias='vd2'; DiskStatus='FailedRedundancy'} }
"""  # noqa: E501


@needs_pwsh
def test_datacore_script(monkeypatch):
    data = powershell(DATACORE_MOCKS, windows.DATACORE_SCRIPT)
    calls = []
    monkeypatch.setattr(windows, "run_script", lambda *a: calls.append(a) or data)
    info = windows.read_datacore(dc("A"))
    assert (info.state, info.cache) == ("Online", "WritebackGlobal")
    assert info.disks == {"vd1": "Online", "vd2": "FailedRedundancy"}
    assert calls[0][:3] == ("192.0.2.2", 5986, "u")
    windows.read_datacore(host("A", datacore="parent"))
    assert calls[1][0] == "192.0.2.1"


@needs_vcsim
def test_real_orders_on_a_simulated_host(monkeypatch):
    """Vrais appels vSphere : arrêt propre, arrêt forcé, puis ordre à l'hôte."""
    from threading import Event

    from pyVmomi import vim

    from overnut.infra import vsphere_actions as actions
    from overnut.infra.vsphere import session, vm_properties

    def start_tools(target):
        """vcsim change une propriété quand un réglage commence par « SET. »."""
        option = vim.option.OptionValue(key="SET.guest.toolsRunningStatus", value="guestToolsRunning")
        with session(target) as content:
            vm = next(vm for vm, _ in vm_properties(content, actions.WATCHED))
            vm.ReconfigVM_Task(vim.vm.ConfigSpec(extraConfig=[option]))

    monkeypatch.setattr(actions, "POLL_S", 0.5)
    container, port, print_ = vcsim("-esx")
    try:
        target = host("A", address="127.0.0.1", port=port, fingerprint=print_, username="user", password="pass")
        start_tools(target)
        first, second = read_host(target)
        assert first.tools and not second.tools
        results = {}
        actions.stop_vms(target, [actions.VmOrder(first.uuid, 30, False)], Event(), results.__setitem__)
        actions.stop_vms(target, [actions.VmOrder(second.uuid, 1, True)], Event(), results.__setitem__)
        assert results == {first.uuid: actions.STOPPED, second.uuid: actions.FORCED}
        assert not any(v.running for v in read_host(target))
        actions.stop_host(target, 2, Event(), results.__setitem__)
        assert "n'accepte pas" in results["A"]  # vcsim ne sait pas éteindre un hôte
    finally:
        subprocess.run(["docker", "kill", container], capture_output=True)
