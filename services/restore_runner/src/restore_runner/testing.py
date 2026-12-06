"""Scripts the restore images' integration tests run inside a worker container beside a restore sandbox (P1-T5a,
P1-T5b): plain strings, so the tests of both images share them."""

from __future__ import annotations

# Waits until the (restarting) sandbox answers: listening, its scratch volume emptied.
READY = """
import asyncio, time
from parse_worker.sandbox_client import SandboxClient, SandboxError, unix_socket

async def main():
    client = SandboxClient(unix_socket("/run/dcs-parse/sandbox.sock"))
    deadline = time.monotonic() + 240
    while True:
        try:
            return await client.selfcheck()
        except SandboxError:
            if time.monotonic() > deadline:
                raise
            await asyncio.sleep(0.5)

asyncio.run(main())
"""

# The restore worker's side: wait for the (restarting) sandbox, send one dump, report what came back.
CLIENT = """
import asyncio, json, pathlib, sys, tempfile, time
import pyarrow.parquet as pq
from parse_worker.formats.registry import default_registry
from parse_worker.sandbox_client import SandboxClient, SandboxError, unix_socket
from parse_worker.sniff import FileSource, extension_of, sniff

async def chunks(data):
    yield data

async def main():
    client = SandboxClient(unix_socket("/run/dcs-parse/sandbox.sock"), timeout=900)
    deadline = time.monotonic() + 240
    while True:
        try:
            facts = await client.selfcheck()
            break
        except SandboxError:
            if time.monotonic() > deadline:
                raise
            await asyncio.sleep(0.5)
    name = sys.argv[1]
    path = pathlib.Path("/corpus", name)
    data = path.read_bytes()
    sniffed = sniff(FileSource(path), extension_of(name))
    parser = default_registry().choose(sniffed).name
    with tempfile.TemporaryDirectory() as tmp:
        result = await client.parse(parser, sniffed, len(data), chunks(data), pathlib.Path(tmp))
        tables = []
        for ds in result.datasets:
            table = pq.read_table(pathlib.Path(tmp, ds.dataset))
            types = json.loads((table.schema.metadata or {}).get(b"dcs.source_types", b"null"))
            tables.append({"name": ds.name, "locator": ds.locator, "columns": ds.columns, "types": types,
                           "warnings": ds.warnings, "rows": table.to_pylist()})
    print(json.dumps({"selfcheck": facts, "parser": parser, "ok": result.ok, "reason": result.reason,
                      "detail": result.detail, "tables": tables}, ensure_ascii=False))

asyncio.run(main())
"""
