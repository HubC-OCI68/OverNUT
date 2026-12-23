"""Lance upsd et un pilote snmp-ups par onduleur, à partir de la configuration écrite par OverNUT.

Un pilote qui s'arrête (carte injoignable au démarrage, par exemple) est relancé sans fin.
Un pilote qui tourne sans donnée fraîche est aussi relancé : après le redémarrage d'une carte,
sa session SNMPv3 peut rester bloquée.
Quand ups.conf change, seuls les pilotes concernés sont relancés.
"""

import os
import re
import signal
import socket
import subprocess
import time
from pathlib import Path

CONF = Path(os.environ.get("NUT_CONFPATH", "/etc/overnut-nut"))
UPS_CONF = CONF / "ups.conf"
DRIVER = os.environ.get("NUT_SNMP_DRIVER", "/lib/nut/snmp-ups")
# /usr/sbin/upsd est un script qui refuse de démarrer sans /etc/nut/nut.conf.
UPSD = os.environ.get("NUT_UPSD", "/lib/nut/upsd")
RETRY_MIN, RETRY_MAX = 5, 30
CHECK_EVERY, STALE_LIMIT = 10, 40


def log(message: str) -> None:
    print(f"superviseur: {message}", flush=True)


def read_sections() -> dict[str, str] | None:
    """Renvoie {nom: texte de la section}, ou None si OverNUT n'a encore rien écrit."""
    try:
        text = UPS_CONF.read_text()
    except FileNotFoundError:
        return None
    sections: dict[str, str] = {}
    name = None
    for line in text.splitlines():
        header = re.fullmatch(r"\[([A-Za-z0-9_-]+)\]", line.strip())
        if header:
            name = header.group(1)
            sections[name] = ""
        elif name:
            sections[name] += line + "\n"
    return sections


def is_fresh(name: str) -> bool:
    """Demande à upsd si l'onduleur a des données fraîches."""
    try:
        with socket.create_connection(("127.0.0.1", 3493), timeout=3) as sock:
            sock.sendall(f"GET VAR {name} ups.status\n".encode())
            return sock.recv(256).startswith(b"VAR ")
    except OSError:
        return False


class Driver:
    def __init__(self, name: str, section: str):
        self.name, self.section = name, section
        self.process: subprocess.Popen | None = None
        self.delay = RETRY_MIN
        self.next_start = 0.0
        self.started = 0.0
        self.last_fresh = 0.0
        self.next_check = 0.0

    def tick(self) -> None:
        now = time.monotonic()
        if self.process:
            code = self.process.poll()
            if code is None:
                self.check_data(now)
                return
            if now - self.started > 120:
                self.delay = RETRY_MIN
            log(f"pilote {self.name} arrêté (code {code}), nouvel essai dans {self.delay} s")
            self.process = None
            self.next_start = now + self.delay
            self.delay = min(self.delay * 2, RETRY_MAX)
        elif now >= self.next_start:
            self.process = subprocess.Popen([DRIVER, "-a", self.name, "-F"])
            self.started = self.last_fresh = now
            self.next_check = now + CHECK_EVERY

    def check_data(self, now: float) -> None:
        if now < self.next_check:
            return
        self.next_check = now + CHECK_EVERY
        if is_fresh(self.name):
            self.last_fresh = now
        elif now - self.last_fresh > STALE_LIMIT:
            log(f"pilote {self.name} sans donnée fraîche, relance")
            self.stop()
            self.next_start = now

    def stop(self) -> None:
        terminate(self.process)
        self.process = None


def terminate(process: subprocess.Popen | None) -> None:
    if process is None or process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def main() -> None:
    running = True

    def stop(*_):
        nonlocal running
        running = False

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)

    drivers: dict[str, Driver] = {}
    upsd: subprocess.Popen | None = None
    waiting = False
    while running:
        sections = read_sections()
        if sections is None:
            if not waiting:
                log("en attente de la configuration d'OverNUT")
                waiting = True
        else:
            waiting = False
            changed = False
            for name in [n for n, d in drivers.items() if sections.get(n) != d.section]:
                drivers.pop(name).stop()
                changed = True
            for name, section in sections.items():
                if name not in drivers:
                    log(f"onduleur {name} chargé")
                    drivers[name] = Driver(name, section)
                    changed = True
            if upsd is None or upsd.poll() is not None:
                if upsd is not None:
                    log(f"upsd arrêté (code {upsd.returncode}), nouvel essai")
                    time.sleep(2)
                upsd = subprocess.Popen([UPSD, "-F"])
            elif changed:
                upsd.send_signal(signal.SIGHUP)
        for driver in drivers.values():
            driver.tick()
        time.sleep(1)

    for driver in drivers.values():
        driver.stop()
    terminate(upsd)


if __name__ == "__main__":
    main()
