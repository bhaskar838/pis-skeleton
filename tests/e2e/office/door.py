"""The web shop's SSH server (compose.yml), and what its owner does there by hand, over HTTP for the journey:

* ``PUT /authorized_keys``: puts the line DCS gives in the file of the user ``dcs``;
* ``POST /sql``: runs lines at the shop's database as its owner, such as those that make DCS's read-only user;
* ``GET /fingerprint``: what ``ssh-keygen -lf`` prints of the server's host key.

It lets a key do what its line in ``authorized_keys`` says, and nothing else. Port 8022 is published on 127.0.0.1 only.
"""

from __future__ import annotations

import asyncio
import os
from http import HTTPStatus

import asyncssh
import psycopg

HOST_KEY = asyncssh.generate_private_key("ssh-ed25519")
authorized = ""


class Door(asyncssh.SSHServer):
    def connection_made(self, conn: asyncssh.SSHServerConnection) -> None:
        self.conn = conn

    def begin_auth(self, username: str) -> bool:
        if username == "dcs" and authorized:
            self.conn.set_authorized_keys(asyncssh.import_authorized_keys(authorized))
        return True

    def connection_requested(self, dest_host: str, dest_port: int, orig_host: str, orig_port: int) -> bool:
        return True  # asked only for what the key's line lets through (``permitopen``)


def by_hand(method: str, path: str, body: str) -> tuple[HTTPStatus, str]:
    global authorized
    match method, path:
        case "PUT", "/authorized_keys":
            asyncssh.import_authorized_keys(body)
            authorized = body
        case "POST", "/sql":
            with psycopg.connect(os.environ["SHOP_DATABASE"], autocommit=True) as conn:
                conn.execute(body.encode())
        case "GET", "/fingerprint":
            return HTTPStatus.OK, HOST_KEY.get_fingerprint()
        case _:
            return HTTPStatus.NOT_FOUND, ""
    return HTTPStatus.OK, "done"


async def answer(reads: asyncio.StreamReader, writes: asyncio.StreamWriter) -> None:
    """One HTTP request a connection."""
    try:
        head = (await reads.readuntil(b"\r\n\r\n")).decode()
        method, path, _ = head.split(" ", 2)
        length = next(
            (
                int(v)
                for k, _, v in (h.partition(":") for h in head.splitlines())
                if k.lower() == "content-length"
            ),
            0,
        )
        status, said = await asyncio.to_thread(
            by_hand, method, path, (await reads.readexactly(length)).decode()
        )
    except (ValueError, psycopg.Error) as exc:
        status, said = HTTPStatus.BAD_REQUEST, str(exc)
    except asyncio.IncompleteReadError:  # the health check hangs up
        writes.close()
        return
    data = said.encode()
    writes.write(
        f"HTTP/1.1 {status.value} {status.phrase}\r\nContent-Length: {len(data)}\r\nConnection: close\r\n\r\n".encode()
        + data
    )
    await writes.drain()
    writes.close()


async def main() -> None:
    everywhere = "0.0.0.0"  # noqa: S104 - its container's networks: only 8022 is published, on 127.0.0.1
    door = await asyncssh.listen(
        everywhere, 2222, server_factory=Door, server_host_keys=[HOST_KEY], gss_host=None
    )
    owner = await asyncio.start_server(answer, everywhere, 8022)
    async with door, owner:
        await asyncio.gather(door.wait_closed(), owner.serve_forever())


if __name__ == "__main__":
    asyncio.run(main())
