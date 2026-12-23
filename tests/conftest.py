import asyncio

import pytest


class FakeUpsd:
    """upsd factice : self.ups contient les variables, ou un texte d'erreur."""

    def __init__(self):
        self.ups: dict[str, dict | str] = {}

    async def handle(self, reader, writer):
        while line := await reader.readline():
            name = line.decode().split()[-1]
            entry = self.ups.get(name, "UNKNOWN-UPS")
            if isinstance(entry, str):
                writer.write(f"ERR {entry}\n".encode())
            else:
                writer.write(f"BEGIN LIST VAR {name}\n".encode())
                for key, value in entry.items():
                    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
                    writer.write(f'VAR {name} {key} "{escaped}"\n'.encode())
                writer.write(f"END LIST VAR {name}\n".encode())
            await writer.drain()
        writer.close()


@pytest.fixture
async def upsd():
    fake = FakeUpsd()
    server = await asyncio.start_server(fake.handle, "127.0.0.1", 0)
    fake.port = server.sockets[0].getsockname()[1]
    yield fake
    server.close()
