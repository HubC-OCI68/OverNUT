"""Client minimal du protocole réseau de NUT (lecture seule)."""

import asyncio
import re

_VAR = re.compile(r'VAR (\S+) (\S+) "((?:[^"\\]|\\.)*)"')


class NutError(Exception):
    """Erreur renvoyée par upsd, par exemple DATA-STALE ou DRIVER-NOT-CONNECTED."""


def parse_var(line: str) -> tuple[str, str]:
    match = _VAR.fullmatch(line)
    if not match:
        raise NutError(f"réponse inattendue : {line[:80]!r}")
    return match.group(2), re.sub(r"\\(.)", r"\1", match.group(3))


class NutClient:
    """Une connexion à upsd, à utiliser avec « async with »."""

    def __init__(self, host: str, port: int, timeout: float = 5):
        self.host, self.port, self.timeout = host, port, timeout

    async def __aenter__(self) -> "NutClient":
        async with asyncio.timeout(self.timeout):
            self._reader, self._writer = await asyncio.open_connection(self.host, self.port)
        return self

    async def __aexit__(self, *_) -> None:
        self._writer.close()

    async def _line(self) -> str:
        raw = await self._reader.readline()
        if not raw:
            raise ConnectionError("connexion fermée par upsd")
        return raw.decode(errors="replace").strip()

    async def variables(self, ups: str) -> dict[str, str]:
        async with asyncio.timeout(self.timeout):
            self._writer.write(f"LIST VAR {ups}\n".encode())
            await self._writer.drain()
            line = await self._line()
            if line.startswith("ERR "):
                raise NutError(line[4:])
            if not line.startswith("BEGIN LIST VAR"):
                raise NutError(f"réponse inattendue : {line[:80]!r}")
            result = {}
            while not (line := await self._line()).startswith("END LIST VAR"):
                name, value = parse_var(line)
                result[name] = value
            return result
