"""Essai de bout en bout : conteneurs réels, NUT réel, faux onduleur SNMPv3.

    python tests/essai_complet.py [--garder]

Utilise son propre projet Docker, sa propre clé et le port 18443. Supprime tout à la fin,
sauf avec --garder.
"""

import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).parent.parent
URL = "https://127.0.0.1:18443"
PASSWORD = "essai-de-bout-en-bout"
work = tempfile.mkdtemp(prefix="overnut-essai-")
key = Path(work, "cle")
key.write_text("clé d'essai sans valeur " * 3)
key.chmod(0o444)
ENV = os.environ | {"OVERNUT_ALLOW_SHUTDOWN": "oui", "OVERNUT_HTTPS_PORT": "18443", "OVERNUT_KEY_FILE": str(key)}


def compose(*args: str) -> str:
    command = ["docker", "compose", "-p", "overnut-essai", "--profile", "essai", *args]
    result = subprocess.run(command, cwd=ROOT, env=ENV, capture_output=True, text=True)
    if result.returncode:
        sys.exit(f"{' '.join(command)}\n{result.stderr}")
    return result.stdout + result.stderr


def wait(label: str, condition, limit: float = 60):
    start = time.monotonic()
    while time.monotonic() - start < limit:
        try:
            if value := condition():
                print(f"ok  {label} ({time.monotonic() - start:.0f} s)")
                return value
        except httpx.TransportError:
            pass
        time.sleep(1)
    raise SystemExit(f"ÉCHEC  {label}\n{compose('logs', '--tail', '40')}")


def main() -> None:
    compose("up", "-d", "--no-build")
    http = httpx.Client(base_url=URL, verify=False, headers={"Origin": URL})  # noqa: S501
    wait("interface disponible", lambda: http.get("/healthz").status_code == 200)
    code = re.search(r"Code d'installation : (\S+)", compose("logs", "overnut")).group(1)
    account = {"code": code, "username": "essai", "password": PASSWORD}
    http.post("/installation", data=account)
    http.post("/connexion", data=account)
    limits = {"max_battery_s": 600, "min_charge": 50, "min_runtime_s": 0, "comm_grace_s": 10}
    http.post("/reglages/seuils", data=limits)
    ups = {"name": "simulateur", "label": "Onduleur simulé", "host": "simulateur", "mibs": "ietf", "snmp_version": "v3",
           "sec_level": "authPriv", "sec_name": "essai", "auth_protocol": "SHA256", "auth_password": "essai-auth-1628",
           "priv_protocol": "AES", "priv_password": "essai-priv-1628", "enabled": "on"}
    http.post("/onduleurs/ajouter", data=ups)

    def state() -> dict:
        return http.get("/api/onduleurs").json()[0]

    def happened(kind: str) -> bool:
        return any(e["kind"] == kind for e in http.get("/api/evenements").json())

    http.post("/infrastructures/ajouter", data={"name": "Essai", "kind": "vsphere"})
    esxi = {"name": "ESXi", "address": "esxi", "username": "u", "password": "p", "ups_ids": "1"}
    http.post("/infrastructures/1/hotes/ajouter", data=esxi)
    shown = wait("certificat ESXi inconnu signalé",
                 lambda: re.search(r"enregistrez-la : ([0-9A-F:]{95})", http.get("/infrastructures/1").text))
    http.post("/infrastructures/1/hotes/ESXi/modifier", data=esxi | {"fingerprint": shown.group(1)})
    limits = {"name": "Essai", "vm_timeout_s": 10, "datacore_timeout_s": 10, "host_timeout_s": 10,
              "min_charge": 55}
    http.post("/infrastructures/1/modifier", data=limits)
    wait("inventaire ESXi lu", lambda: "ha-host_VM0" in http.get("/infrastructures/1").text)

    found = wait("lecture SNMPv3 (RFC 1628)", lambda: state()["etat"] == "secteur" and state())
    assert found["modele"] == "OverNUT Simulateur 3000" and found["puissance"] == 35, found
    compose("exec", "-T", "simulateur", "ups-sim", "panne", "60", "60")
    wait("passage sur batterie", lambda: state()["etat"] == "batterie")
    wait("condition d'arrêt atteinte", lambda: state()["arret_requis"])
    print("    motif :", state()["raison_arret"])
    assert "seuil de 55 %" in state()["raison_arret"]  # celui de l'infrastructure, pas les 50 % généraux
    wait("simulation d'arrêt déroulée", lambda: happened("simulation_fin"))
    wait("batterie faible", lambda: happened("batterie_faible"), 120)
    compose("exec", "-T", "simulateur", "ups-sim", "retour")
    wait("retour du courant", lambda: state()["etat"] == "secteur" and not state()["arret_requis"])
    compose("stop", "-t", "1", "simulateur")
    wait("onduleur injoignable", lambda: state()["etat"] == "injoignable", 90)
    compose("start", "simulateur")
    wait("communication rétablie", lambda: state()["etat"] == "secteur", 90)
    # Arrêt réel, sur le faux hôte ESXi seulement
    http.post("/infrastructures/1/modifier", data=limits | {"vm_force": "on"})
    armed = http.post("/infrastructures/1/armer", data={"confirmation": "Essai"})
    assert armed.status_code == 303, armed.text
    compose("exec", "-T", "simulateur", "ups-sim", "panne", "60", "60")
    wait("arrêt réel déroulé sur le faux hôte", lambda: happened("arret_fin"), 180)
    page = http.get("/simulations/2").text
    assert page.count("arrêtée de force") == 2 and "accepte pas l&#39;ordre" in page, page
    # Clés et secrets : rien en clair dans les données persistantes.
    raw = compose("exec", "-T", "overnut", "python", "-c",
                  "import pathlib;d=b''.join(p.read_bytes() for p in pathlib.Path('/data').glob('overnut.db*'));"
                  "print(b'essai-auth-1628' in d)")
    assert raw.strip() == "False", raw
    print("ok  secrets chiffrés sur disque")


if __name__ == "__main__":
    try:
        main()
    finally:
        if "--garder" not in sys.argv:
            compose("down", "-v", "-t", "2")
