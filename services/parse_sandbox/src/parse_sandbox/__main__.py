"""``python -m parse_sandbox``: listen on the Unix socket and run parse jobs (P1-T3b); one job, then exit, in
one-job mode (ADR-0034)."""

from __future__ import annotations

import asyncio
import logging
import os
import sys
from pathlib import Path

from dcs_common.logging import configure_logging
from parse_sandbox import selfcheck
from parse_sandbox.server import SandboxServer
from parse_sandbox.settings import SandboxSettings
from parse_worker.sandbox_protocol import CHUNK

log = logging.getLogger("parse_sandbox")


async def serve(server: SandboxServer, path: Path) -> None:
    if sys.platform == "win32":
        raise SystemExit("the parse sandbox runs on Linux")
    else:
        listener = await asyncio.start_unix_server(server.handle, path=str(path), limit=CHUNK)
        os.chmod(path, 0o660)  # parse-worker reaches it through the shared group (compose group_add)
        facts = await asyncio.to_thread(selfcheck.facts, server.scratch)
        level = logging.INFO if facts["isolated"] else logging.ERROR
        extra = {"isolated": facts["isolated"], "parsers": sorted(server.parsers)}
        log.log(level, "parse sandbox listening", extra=extra)
        async with listener:
            if server.settings.one_job:
                await server.finished.wait()  # then exit: the container restarts with nothing a job started
                log.info("parse sandbox ran its one job; exiting for a clean restart")
            else:
                await listener.serve_forever()


def run() -> None:
    settings = SandboxSettings()
    configure_logging("parse-sandbox", settings.log_level)
    server = SandboxServer(settings)
    server.clean_scratch()
    path = Path(settings.socket)
    path.unlink(missing_ok=True)
    asyncio.run(serve(server, path))


if __name__ == "__main__":
    run()
