#!/usr/bin/python3
"""Faux onduleur RFC 1628.

ups-sim agent                           utilisé par snmpd (pass_persist)
ups-sim panne [charge] [%/min]          coupure de courant (100 % et 10 %/min par défaut)
ups-sim retour                          retour du courant
ups-sim etat                            état actuel
"""

import json
import os
import sys
import time

STATE = "/var/tmp/ups-sim.json"
BASE = (1, 3, 6, 1, 2, 1, 33, 1)
DEFAULT = {"battery": False, "since": 0.0, "charge": 100.0, "drain": 10.0}
RECHARGE = 5.0  # % par minute


def load():
    try:
        with open(STATE) as f:
            return json.load(f)
    except FileNotFoundError:
        return dict(DEFAULT)


def save(state):
    with open(STATE + ".tmp", "w") as f:
        json.dump(state, f)
    os.replace(STATE + ".tmp", STATE)


def current(state):
    minutes = (time.time() - state["since"]) / 60 if state["since"] else 0
    rate = -state["drain"] if state["battery"] else RECHARGE
    charge = max(0.0, min(100.0, state["charge"] + rate * minutes))
    return charge, charge / state["drain"], minutes * 60 if state["battery"] else 0


def table():
    state = load()
    charge, runtime, seconds = current(state)
    battery = state["battery"]
    status = 3 if battery and charge < 20 else 2
    values = {
        "1.1": ("string", "OverNUT"), "1.2": ("string", "Simulateur 3000"),
        "1.3": ("string", "1.0"), "1.4": ("string", "1.0"), "1.5": ("string", "simulateur"),
        "2.1": ("integer", status), "2.2": ("integer", int(seconds)),
        "2.3": ("integer", int(runtime)), "2.4": ("integer", round(charge)),
        "2.5": ("integer", 540), "2.7": ("integer", 25),
        "3.2": ("integer", 1),
        "4.1": ("integer", 5 if battery else 3), "4.2": ("integer", 500), "4.3": ("integer", 1),
    }
    scalars = {tuple(map(int, k.split("."))) + (0,): v for k, v in values.items()}
    rows = {
        (3, 3, 1, 2, 1): ("integer", 0 if battery else 500),
        (3, 3, 1, 3, 1): ("integer", 0 if battery else 230),
        (4, 4, 1, 2, 1): ("integer", 230), (4, 4, 1, 3, 1): ("integer", 42),
        (4, 4, 1, 4, 1): ("integer", 950), (4, 4, 1, 5, 1): ("integer", 35),
    }
    return {BASE + k: v for k, v in {**scalars, **rows}.items()}


def agent():
    def answer(oid, entry):
        print("." + ".".join(map(str, oid)), entry[0], entry[1], sep="\n", flush=True)

    while line := sys.stdin.readline():
        command = line.strip()
        if command == "PING":
            print("PONG", flush=True)
            continue
        oid = tuple(int(x) for x in sys.stdin.readline().strip().strip(".").split(".") if x)
        if command == "set":
            sys.stdin.readline()
            print("not-writable", flush=True)
            continue
        values = table()
        if command == "getnext":
            oid = min((k for k in values if k > oid), default=None)
        if oid in values:
            answer(oid, values[oid])
        else:
            print("NONE", flush=True)


def main():
    command = sys.argv[1] if len(sys.argv) > 1 else "etat"
    state = load()
    if command == "agent":
        return agent()
    if command == "panne":
        charge = float(sys.argv[2]) if len(sys.argv) > 2 else current(state)[0]
        drain = float(sys.argv[3]) if len(sys.argv) > 3 else 10.0
        save({"battery": True, "since": time.time(), "charge": charge, "drain": drain})
    elif command == "retour":
        save({**state, "battery": False, "since": time.time(), "charge": current(state)[0]})
    elif command != "etat":
        sys.exit(__doc__)
    state = load()
    charge, runtime, _ = current(state)
    print(f"{'sur batterie' if state['battery'] else 'sur secteur'}, {charge:.0f} %, {runtime:.1f} min")


if __name__ == "__main__":
    main()
