"""A run's sidecar (ADR-0086): holds the run's volumes open, and with arguments ``<host:port> <listen port>`` relays
that one TCP port to that one database for the tool, a few connections at a time.

The launcher runs this file's source with ``python3 -I -c`` in a plain Python image, so it imports the standard
library only and nothing from this repository. Its one line of output, ``ready``, says it listens (or holds); the
launcher waits for it before it starts the tool. It prints nothing a tool sends or a database answers.
"""

import asyncio
import sys

MAX_CONNECTIONS = 4
ANY = "0.0.0.0"  # noqa: S104 - in the sidecar, whose only networks are the run's and the database's
CHUNK = 65536
READY = "ready\n"


def _ready() -> None:
    sys.stdout.write(READY)
    sys.stdout.flush()  # stdout is a pipe to the daemon's log: block-buffered


async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while data := await reader.read(CHUNK):
            writer.write(data)
            await writer.drain()
    except (ConnectionError, OSError):
        pass
    finally:
        writer.close()


async def relay(
    target: str, listen_port: int, *, host: str = ANY, ready: asyncio.Event | None = None
) -> None:
    """Serves ``listen_port`` and relays each connection to ``target`` until cancelled."""
    upstream_host, _, upstream_port = target.rpartition(":")
    slots = asyncio.Semaphore(MAX_CONNECTIONS)

    async def handle(client_r: asyncio.StreamReader, client_w: asyncio.StreamWriter) -> None:
        if slots.locked():
            client_w.close()
            return
        async with slots:
            try:
                db_r, db_w = await asyncio.open_connection(upstream_host, int(upstream_port))
            except OSError:
                client_w.close()
                return
            await asyncio.gather(_pipe(client_r, db_w), _pipe(db_r, client_w))

    server = await asyncio.start_server(handle, host, listen_port)
    async with server:
        _ready()
        if ready is not None:
            ready.set()
        await server.serve_forever()


async def hold() -> None:
    """No database for this run: only keep the volumes mounted until the launcher removes the container."""
    _ready()
    await asyncio.Event().wait()


def main(argv: list[str]) -> None:
    if len(argv) == 2:
        asyncio.run(relay(argv[0], int(argv[1])))
    else:
        asyncio.run(hold())


if __name__ == "__main__":
    main(sys.argv[1:])
