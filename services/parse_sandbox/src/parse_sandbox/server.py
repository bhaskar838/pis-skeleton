"""The sandbox's socket server (P1-T3b): one connection per job, at most ``max_jobs`` jobs at once.

For a ``parse`` request the server checks the request, answers ``ready``, receives the file into a fresh job
directory on the scratch volume (named by the server, never by the client), runs ``parse_sandbox.job`` in a child
process under a wall-clock timeout, checks that what the job wrote matches its description and streams the parts
back. The job directory is removed afterwards, whatever happened. ``selfcheck`` reports what this process can reach.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import shutil
import sys
import uuid
from dataclasses import asdict
from pathlib import Path
from typing import Any

from parse_sandbox import selfcheck
from parse_sandbox.job import load_registry
from parse_sandbox.settings import SandboxSettings
from parse_worker.formats.bronze import BronzeDataset, InvalidDescriptionError, dataset_from_dict
from parse_worker.sandbox_protocol import (
    BAD_REQUEST,
    CHUNK,
    PARSE_FAILED,
    PARSE_TIMEOUT,
    ProtocolError,
    failure,
    read_frame,
    write_frame,
)
from parse_worker.sniff import MIME

log = logging.getLogger(__name__)
MIB = 1024 * 1024
_SNIFF_KEYS = {"format", "mime", "extension", "encoding", "flags"}
# The job process gets nothing from this environment but what Python needs to start.
_ENV_KEEP = ("PATH", "SYSTEMROOT", "LANG", "LC_ALL", "TZ")


class SandboxServer:
    def __init__(self, settings: SandboxSettings) -> None:
        self.settings = settings
        self.scratch = Path(settings.scratch)
        self.parsers = set(load_registry(settings.registry).names)
        self._slots = asyncio.Semaphore(settings.max_jobs)
        self.jobs_started = 0

    def clean_scratch(self) -> None:
        """Remove what jobs interrupted by a restart left behind."""
        for entry in self.scratch.iterdir() if self.scratch.is_dir() else []:
            if entry.is_dir():
                shutil.rmtree(entry, ignore_errors=True)

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            header = await asyncio.wait_for(read_frame(reader), 60)
            op = header.get("op")
            if op == "selfcheck":
                await write_frame(writer, await asyncio.to_thread(selfcheck.facts, self.scratch))
            elif op == "parse":
                async with self._slots:
                    await self._parse(header, reader, writer)
            else:
                await write_frame(writer, failure(BAD_REQUEST, "unknown op"))
        except (ProtocolError, OSError, TimeoutError) as exc:
            log.warning("sandbox connection ended early", extra={"error": type(exc).__name__})
        finally:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()

    def _check(self, header: dict[str, Any]) -> tuple[str, dict[str, Any], int] | str:
        parser, sniff, size = header.get("parser"), header.get("sniff"), header.get("size")
        if not isinstance(parser, str) or parser not in self.parsers:
            return "unknown parser"
        if not isinstance(sniff, dict) or set(sniff) != _SNIFF_KEYS or sniff.get("format") not in MIME:
            return "malformed sniff result"
        if not isinstance(sniff.get("flags"), list) or not all(isinstance(f, str) for f in sniff["flags"]):
            return "malformed sniff flags"
        if (
            not isinstance(size, int)
            or isinstance(size, bool)
            or not 0 <= size <= self.settings.max_input_mb * MIB
        ):
            return "invalid size"
        return parser, sniff, size

    async def _parse(
        self, header: dict[str, Any], reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        checked = self._check(header)
        if isinstance(checked, str):
            await write_frame(writer, failure(BAD_REQUEST, checked))
            return
        parser, sniff, size = checked
        job = self.scratch / uuid.uuid4().hex
        job.mkdir(mode=0o700)
        self.jobs_started += 1
        try:
            await write_frame(writer, {"ready": True})
            await _receive(reader, job / "input", size)
            spec = {
                "parser": parser,
                "sniff": sniff,
                "registry": self.settings.registry,
                "memory_mb": self.settings.job_memory_mb,
                "cpu_s": self.settings.job_timeout_s,
                "file_mb": self.settings.max_output_file_mb,
            }
            (job / "job.json").write_text(json.dumps(spec), encoding="utf-8")
            result = await self._run(job)
            datasets = _verify(job / "out", result) if result.get("ok") is True else None
            if datasets is None:
                await write_frame(
                    writer, result if result.get("ok") is False else failure(PARSE_FAILED, "bad output")
                )
                return
            await write_frame(writer, {"ok": True, "datasets": [asdict(ds) for ds in datasets]})
            for ds in datasets:
                for part in ds.parts:
                    await _send(writer, job / "out" / ds.dataset / part.file)
        finally:
            await asyncio.to_thread(shutil.rmtree, job, True)

    async def _run(self, job: Path) -> dict[str, Any]:
        env = {k: os.environ[k] for k in _ENV_KEEP if k in os.environ}
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "parse_sandbox.job",
            str(job),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            env=env,
        )
        try:
            code = await asyncio.wait_for(proc.wait(), self.settings.job_timeout_s)
        except TimeoutError:
            proc.kill()
            await proc.wait()
            return failure(PARSE_TIMEOUT, f"parsing took longer than {self.settings.job_timeout_s} s")
        result_file = job / "result.json"
        if code != 0 or not result_file.is_file():
            how = f"signal {-code}" if code < 0 else f"code {code}"
            log.warning("parse job process failed", extra={"exit": how})
            return failure(PARSE_FAILED, f"the parser process ended with {how}")
        try:
            result = json.loads(result_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return failure(PARSE_FAILED, "unreadable job result")
        return result if isinstance(result, dict) else failure(PARSE_FAILED, "unreadable job result")


def _verify(out: Path, result: dict[str, Any]) -> list[BronzeDataset] | None:
    """The job's description must match the files it wrote, or nothing is sent."""
    try:
        datasets = [dataset_from_dict(item) for item in result.get("datasets", [])]
    except (InvalidDescriptionError, TypeError):
        return None
    for ds in datasets:
        for part in ds.parts:
            path = out / ds.dataset / part.file
            if not path.is_file() or path.stat().st_size != part.bytes:
                return None
    return datasets


async def _receive(reader: asyncio.StreamReader, path: Path, size: int) -> None:
    remaining = size
    with path.open("wb") as fh:
        while remaining:
            try:
                block = await reader.readexactly(min(CHUNK, remaining))
            except asyncio.IncompleteReadError as exc:
                raise ProtocolError("connection closed while receiving the file") from exc
            fh.write(block)
            remaining -= len(block)


async def _send(writer: asyncio.StreamWriter, path: Path) -> None:
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(CHUNK), b""):
            writer.write(block)
            await writer.drain()
