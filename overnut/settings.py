"""Réglages de démarrage, lus dans l'environnement."""

import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    nut_conf_dir: Path
    nut_host: str
    nut_port: int
    secret_key: str
    port: int
    poll_interval: float
    allow_shutdown: bool = False  # premier verrou des arrêts réels

    @classmethod
    def from_env(cls) -> "Settings":
        env = os.environ
        key = env.get("OVERNUT_SECRET_KEY", "")
        if key_file := env.get("OVERNUT_SECRET_KEY_FILE"):
            key = Path(key_file).read_text().strip()
        return cls(
            data_dir=Path(env.get("OVERNUT_DATA_DIR", "/data")),
            nut_conf_dir=Path(env.get("OVERNUT_NUT_CONF_DIR", "/etc/overnut-nut")),
            nut_host=env.get("OVERNUT_NUT_HOST", "nut"),
            nut_port=int(env.get("OVERNUT_NUT_PORT", "3493")),
            secret_key=key,
            port=int(env.get("OVERNUT_PORT", "8443")),
            poll_interval=float(env.get("OVERNUT_POLL_INTERVAL", "5")),
            allow_shutdown=env.get("OVERNUT_ALLOW_SHUTDOWN", "").strip().lower() == "oui",
        )
