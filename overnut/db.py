"""Stockage SQLite : configuration, état, historique et journal."""

import json
import sqlite3
import threading
import time
from dataclasses import asdict
from pathlib import Path

from .crypto import Vault
from .engine import State
from .infra.models import Cluster
from .infra.planner import DatacoreInfo, Inventory, Vm
from .models import AlertSettings, ThresholdSettings, Ups
from .rules import DEFAULT_RULES, AlertRule, host_key

SCHEMA = """
CREATE TABLE IF NOT EXISTS ups (
  id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, config TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS ups_state (
  ups_id INTEGER PRIMARY KEY REFERENCES ups(id) ON DELETE CASCADE,
  saved_at REAL NOT NULL, state TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS samples (
  ups_id INTEGER NOT NULL REFERENCES ups(id) ON DELETE CASCADE,
  ts INTEGER NOT NULL, status TEXT NOT NULL,
  charge REAL, runtime_s REAL, load REAL, input_voltage REAL,
  PRIMARY KEY (ups_id, ts)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY, ts REAL NOT NULL, source TEXT NOT NULL,
  kind TEXT NOT NULL, severity TEXT NOT NULL, message TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS events_ts ON events(ts);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS users (
  id INTEGER PRIMARY KEY, username TEXT NOT NULL UNIQUE COLLATE NOCASE,
  role TEXT NOT NULL CHECK (role IN ('lecture', 'administration')), password TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
  token TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  expires REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS clusters (
  id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, config TEXT NOT NULL, inventory TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS runs (
  id INTEGER PRIMARY KEY, cluster_id INTEGER NOT NULL REFERENCES clusters(id) ON DELETE CASCADE,
  started REAL NOT NULL, finished REAL, status TEXT NOT NULL, reason TEXT NOT NULL, stages TEXT NOT NULL,
  real INTEGER NOT NULL DEFAULT 0
);
"""
UPS_SECRETS = ("community", "auth_password", "priv_password")
HOST_SECRETS = ("password", "dc_password")
RETENTION_DAYS = 90


class Database:
    def __init__(self, path: Path | str, vault: Vault):
        self.vault = vault
        self._lock = threading.RLock()
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA foreign_keys=ON")
        self._db.executescript(SCHEMA)
        if "real" not in {r["name"] for r in self.all("PRAGMA table_info(runs)")}:  # base de la version 0.2
            self.run("ALTER TABLE runs ADD COLUMN real INTEGER NOT NULL DEFAULT 0")
        self._check_key()

    def _check_key(self) -> None:
        """Refuse de démarrer avec une clé différente de celle des données."""
        row = self.one("SELECT value FROM settings WHERE key='key_check'")
        if row:
            self.vault.decrypt(row["value"])
        else:
            self.run("INSERT INTO settings VALUES ('key_check', ?)", self.vault.encrypt("overnut"))

    def close(self) -> None:
        self._db.close()

    def run(self, sql: str, *args) -> sqlite3.Cursor:
        with self._lock:
            return self._db.execute(sql, args)

    def all(self, sql: str, *args) -> list[sqlite3.Row]:
        with self._lock:
            return self._db.execute(sql, args).fetchall()

    def one(self, sql: str, *args) -> sqlite3.Row | None:
        with self._lock:
            return self._db.execute(sql, args).fetchone()

    # Onduleurs

    def _ups(self, row: sqlite3.Row) -> Ups:
        config = json.loads(row["config"])
        for field in UPS_SECRETS:
            config[field] = self.vault.decrypt(config[field])
        return Ups(id=row["id"], name=row["name"], **config)

    def list_ups(self) -> list[Ups]:
        return [self._ups(r) for r in self.all("SELECT * FROM ups ORDER BY name")]

    def get_ups(self, ups_id: int) -> Ups | None:
        row = self.one("SELECT * FROM ups WHERE id=?", ups_id)
        return self._ups(row) if row else None

    def save_ups(self, ups: Ups) -> int:
        config = ups.model_dump(exclude={"id", "name"})
        for field in UPS_SECRETS:
            config[field] = self.vault.encrypt(config[field])
        if ups.id is None:
            return self.run("INSERT INTO ups(name, config) VALUES (?, ?)", ups.name, json.dumps(config)).lastrowid
        self.run("UPDATE ups SET name=?, config=? WHERE id=?", ups.name, json.dumps(config), ups.id)
        return ups.id

    def delete_ups(self, ups_id: int) -> None:
        self.run("DELETE FROM ups WHERE id=?", ups_id)
        # SQLite peut redonner ce numéro au prochain onduleur : les règles ne doivent pas le suivre.
        rules = self.alert_rules()
        for rule in rules:
            rule.ups_ids = [i for i in rule.ups_ids if i != ups_id]
        self.save_alert_rules(rules)

    # Infrastructures

    def _cluster(self, row: sqlite3.Row) -> Cluster:
        config = json.loads(row["config"])
        for host in config["hosts"]:
            for field in HOST_SECRETS:
                host[field] = self.vault.decrypt(host[field])
        return Cluster(id=row["id"], name=row["name"], **config)

    def list_clusters(self) -> list[Cluster]:
        return [self._cluster(r) for r in self.all("SELECT * FROM clusters ORDER BY name")]

    def get_cluster(self, cluster_id: int) -> Cluster | None:
        row = self.one("SELECT * FROM clusters WHERE id=?", cluster_id)
        return self._cluster(row) if row else None

    def save_cluster(self, cluster: Cluster) -> int:
        config = cluster.model_dump(exclude={"id", "name"})
        for host in config["hosts"]:
            for field in HOST_SECRETS:
                host[field] = self.vault.encrypt(host[field])
        if cluster.id is None:
            sql = "INSERT INTO clusters(name, config) VALUES (?, ?)"
            return self.run(sql, cluster.name, json.dumps(config)).lastrowid
        self.run("UPDATE clusters SET name=?, config=? WHERE id=?", cluster.name, json.dumps(config), cluster.id)
        return cluster.id

    def delete_cluster(self, cluster_id: int) -> None:
        self.run("DELETE FROM clusters WHERE id=?", cluster_id)
        rules = self.alert_rules()
        for rule in rules:
            rule.cluster_ids = [i for i in rule.cluster_ids if i != cluster_id]
            rule.hosts = [h for h in rule.hosts if not h.startswith(host_key(cluster_id, ""))]
        self.save_alert_rules(rules)

    def load_inventory(self, cluster_id: int) -> Inventory:
        row = self.one("SELECT inventory FROM clusters WHERE id=?", cluster_id)
        data = json.loads(row["inventory"]) if row else {}
        if not data:
            return Inventory()
        data["vms"] = [Vm(**vm) for vm in data["vms"]]
        data["datacore"] = {host: DatacoreInfo(**info) for host, info in data["datacore"].items()}
        return Inventory(**data)

    def save_inventory(self, cluster_id: int, inventory: Inventory) -> None:
        self.run("UPDATE clusters SET inventory=? WHERE id=?", json.dumps(asdict(inventory)), cluster_id)

    def save_run(self, run_id: int | None, cluster_id: int, started: float, finished: float | None, status: str,
                 reason: str, stages: list[dict], real: bool = False) -> int:
        values = (cluster_id, started, finished, status, reason, json.dumps(stages), real)
        if run_id is None:
            sql = ("INSERT INTO runs(cluster_id, started, finished, status, reason, stages, real) "
                   "VALUES (?, ?, ?, ?, ?, ?, ?)")
            return self.run(sql, *values).lastrowid
        self.run("UPDATE runs SET cluster_id=?, started=?, finished=?, status=?, reason=?, stages=?, real=? WHERE id=?",
                 *values, run_id)
        return run_id

    def runs(self, cluster_id: int, limit: int = 20) -> list[dict]:
        rows = self.all("SELECT * FROM runs WHERE cluster_id=? ORDER BY id DESC LIMIT ?", cluster_id, limit)
        return [dict(r) | {"stages": json.loads(r["stages"])} for r in rows]

    def get_run(self, run_id: int) -> dict | None:
        row = self.one("SELECT * FROM runs WHERE id=?", run_id)
        return dict(row) | {"stages": json.loads(row["stages"])} if row else None

    # État et historique

    def load_state(self, ups_id: int) -> tuple[State, float] | None:
        row = self.one("SELECT * FROM ups_state WHERE ups_id=?", ups_id)
        return (State.from_dict(json.loads(row["state"])), row["saved_at"]) if row else None

    def save_state(self, ups_id: int, state: State) -> None:
        self.run(
            "INSERT OR REPLACE INTO ups_state VALUES (?, ?, ?)", ups_id, time.time(), json.dumps(state.to_dict())
        )

    def add_sample(self, ups_id: int, ts: float, status: str, charge, runtime_s, load, voltage) -> None:
        self.run(
            "INSERT OR REPLACE INTO samples VALUES (?, ?, ?, ?, ?, ?, ?)",
            ups_id, int(ts), status, charge, runtime_s, load, voltage,
        )

    def history(self, ups_id: int, since: float, points: int = 300) -> list[dict]:
        """Historique résumé en « points » intervalles. Garde la valeur la plus défavorable."""
        bucket = max(1, int((time.time() - since) / points))
        rows = self.all(
            """SELECT ts / ? * ? AS t, MIN(charge) AS charge, MIN(runtime_s) AS runtime_s, MAX(load) AS load,
                      MAX(status = 'batterie') AS battery, MAX(status = 'injoignable') AS lost
               FROM samples WHERE ups_id = ? AND ts >= ? GROUP BY t ORDER BY t""",
            bucket, bucket, ups_id, int(since),
        )
        return [dict(r) for r in rows]

    def purge(self) -> None:
        limit = time.time() - RETENTION_DAYS * 86400
        self.run("DELETE FROM samples WHERE ts < ?", int(limit))
        self.run("DELETE FROM sessions WHERE expires < ?", time.time())

    # Journal

    def add_event(self, source: str, kind: str, severity: str, message: str, ts: float | None = None) -> None:
        self.run(
            "INSERT INTO events(ts, source, kind, severity, message) VALUES (?, ?, ?, ?, ?)",
            ts or time.time(), source, kind, severity, message,
        )

    def events(self, limit: int = 100, before: int | None = None) -> list[dict]:
        rows = self.all(
            "SELECT * FROM events WHERE ? IS NULL OR id < ? ORDER BY id DESC LIMIT ?", before, before, limit
        )
        return [dict(r) for r in rows]

    # Réglages

    def _setting(self, key: str) -> dict:
        row = self.one("SELECT value FROM settings WHERE key=?", key)
        return json.loads(row["value"]) if row else {}

    def _save_setting(self, key: str, value: dict) -> None:
        self.run("INSERT OR REPLACE INTO settings VALUES (?, ?)", key, json.dumps(value))

    def thresholds(self) -> ThresholdSettings:
        return ThresholdSettings(**self._setting("thresholds"))

    def save_thresholds(self, value: ThresholdSettings) -> None:
        self._save_setting("thresholds", value.model_dump())

    def alerts(self) -> AlertSettings:
        data = self._setting("alerts")
        for field in ("smtp_password", "webhook_url"):
            data[field] = self.vault.decrypt(data.get(field, ""))
        return AlertSettings(**data)

    def save_alerts(self, value: AlertSettings) -> None:
        data = value.model_dump()
        for field in ("smtp_password", "webhook_url"):
            data[field] = self.vault.encrypt(data[field])
        self._save_setting("alerts", data)

    def alert_rules(self) -> list[AlertRule]:
        data = self._setting("alert_rules")
        return [AlertRule(**r) for r in data["rules"]] if data else [r.model_copy() for r in DEFAULT_RULES]

    def save_alert_rules(self, rules: list[AlertRule]) -> None:
        self._save_setting("alert_rules", {"rules": [r.model_dump() for r in rules]})

    def move_host_in_rules(self, cluster_id: int, old: str, new: str | None) -> None:
        """Suit un hôte renommé dans les règles d'alerte, ou l'en retire (new=None)."""
        before, after = host_key(cluster_id, old), host_key(cluster_id, new) if new else None
        rules = self.alert_rules()
        for rule in rules:
            rule.hosts = [h for h in (after if h == before else h for h in rule.hosts) if h]
        self.save_alert_rules(rules)
