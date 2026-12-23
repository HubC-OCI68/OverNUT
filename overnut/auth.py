"""Comptes, sessions et protection contre les essais répétés."""

import asyncio
import hashlib
import secrets
import sqlite3
import time
from dataclasses import dataclass

from .crypto import DUMMY_HASH, check_password, hash_password
from .db import Database

ROLES = ("lecture", "administration")
SESSION_S = 12 * 3600
MIN_PASSWORD = 12
MAX_FAILURES, LOCK_S = 5, 60


class AuthError(ValueError):
    pass


@dataclass(frozen=True)
class User:
    id: int
    username: str
    role: str

    @property
    def is_admin(self) -> bool:
        return self.role == "administration"


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class Auth:
    def __init__(self, db: Database):
        self.db = db
        self._failures: dict[str, tuple[int, float]] = {}
        # Demandé pour créer le premier compte. Affiché dans les journaux du conteneur.
        self.setup_code = secrets.token_urlsafe(12) if self.needs_setup() else None

    def needs_setup(self) -> bool:
        return self.db.one("SELECT 1 FROM users LIMIT 1") is None

    def users(self) -> list[User]:
        rows = self.db.all("SELECT id, username, role FROM users ORDER BY username")
        return [User(**dict(r)) for r in rows]

    async def create_user(self, username: str, password: str, role: str) -> None:
        username = username.strip()
        if not 1 <= len(username) <= 64:
            raise AuthError("Le nom d'utilisateur est obligatoire (64 caractères au plus).")
        if role not in ROLES:
            raise AuthError("Rôle inconnu.")
        if len(password) < MIN_PASSWORD:
            raise AuthError(f"Le mot de passe doit avoir au moins {MIN_PASSWORD} caractères.")
        hashed = await asyncio.to_thread(hash_password, password)
        try:
            self.db.run("INSERT INTO users(username, role, password) VALUES (?, ?, ?)", username, role, hashed)
        except sqlite3.IntegrityError:
            raise AuthError("Ce nom d'utilisateur existe déjà.") from None

    async def setup(self, code: str, username: str, password: str) -> None:
        if not self.setup_code or not secrets.compare_digest(code.strip().encode(), self.setup_code.encode()):
            raise AuthError("Code d'installation incorrect.")
        await self.create_user(username, password, "administration")
        self.setup_code = None

    def delete_user(self, user_id: int, current: User) -> None:
        if user_id == current.id:
            raise AuthError("Vous ne pouvez pas supprimer votre propre compte.")
        self.db.run("DELETE FROM users WHERE id=?", user_id)

    async def login(self, username: str, password: str, address: str) -> str:
        """Renvoie un jeton de session."""
        now = time.monotonic()
        count, last = self._failures.get(address, (0, 0.0))
        if now - last > LOCK_S:
            count = 0
        if count >= MAX_FAILURES:
            raise AuthError("Trop d'essais. Réessayez dans une minute.")
        # Compté avant la vérification : des essais simultanés ne contournent pas la limite.
        self._failures[address] = (count + 1, now)
        row = self.db.one("SELECT * FROM users WHERE username=?", username.strip())
        valid = await asyncio.to_thread(check_password, password, row["password"] if row else DUMMY_HASH)
        if not (row and valid):
            raise AuthError("Identifiants incorrects.")
        self._failures.pop(address, None)
        token = secrets.token_urlsafe(32)
        self.db.run("INSERT INTO sessions VALUES (?, ?, ?)", _digest(token), row["id"], time.time() + SESSION_S)
        return token

    def user_for(self, token: str | None) -> User | None:
        if not token:
            return None
        row = self.db.one(
            """SELECT u.id, u.username, u.role FROM sessions s JOIN users u ON u.id = s.user_id
               WHERE s.token = ? AND s.expires > ?""",
            _digest(token), time.time(),
        )
        return User(**dict(row)) if row else None

    def logout(self, token: str | None) -> None:
        if token:
            self.db.run("DELETE FROM sessions WHERE token=?", _digest(token))
