"""The sandbox's socket server (P1-T3b): one connection per job, at most ``max_jobs`` jobs at once.

For a ``parse`` or ``expand`` request the server checks the request, answers ``ready``, receives the file into a
fresh job directory on the scratch volume (named by the server, never by the client), runs ``parse_sandbox.job`` in a
child process under a wall-clock timeout, checks that what the job wrote matches its description and streams the
output back: Bronze parts for ``parse``, an archive's members for ``expand`` (ADR-0024). The job directory is
removed afterwards, whatever happened. ``selfcheck`` reports what this process can reach.

In one-job mode (``DCS_SANDBOX_ONE_JOB``, the restore sandbox, ADR-0034) the first ``parse`` or ``expand`` claims
the server: every later connection is closed unanswered, and ``finished`` is set once the job is over, when
``python -m parse_sandbox`` exits so the container restarts clean.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import os
import re
import shutil
import sys
import uuid
from dataclasses import asdict
from pathlib import Path
from typing import Any

from parse_sandbox import selfcheck
from parse_sandbox.job import load_registry
from parse_sandbox.settings import SandboxSettings
from parse_worker.formats.archive import CONTAINER_FORMATS, InvalidExpansionError, Limits, expansion_from_dict
from parse_worker.formats.bronze import BronzeDataset, InvalidDescriptionError, dataset_from_dict
from parse_worker.sandbox_protocol import (
    BAD_REQUEST,
    CHUNK,
    MEMO_KINDS,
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
# Tesseract language codes (``eng``, ``chi_sim``): the shape only; the parse-docs image decides which exist.
_OCR_CODE = re.compile(r"^[a-z]{3}(_[a-z]{3,4})?$")
_OCR_MAX = 8
# The job process gets nothing from this environment but what Python needs to start.
_ENV_KEEP = ("PATH", "SYSTEMROOT", "LANG", "LC_ALL", "TZ")


class SandboxServer:
    def __init__(self, settings: SandboxSettings) -> None:
        self.settings = settings
        self.scratch = Path(settings.scratch)
        self.parsers = set(load_registry(settings.registry).names)
        self._slots = asyncio.Semaphore(settings.max_jobs)
        self.jobs_started = 0
        self.claimed = False  # one-job mode: the job has been taken
        self.finished = asyncio.Event()  # one-job mode: the job is over

    def clean_scratch(self) -> None:
        """Remove everything on the scratch volume: what jobs interrupted by a restart left behind, and anything a
        job's programs put beside their job directory."""
        for entry in self.scratch.iterdir() if self.scratch.is_dir() else []:
            if entry.is_dir() and not entry.is_symlink():
                shutil.rmtree(entry, ignore_errors=True)
            else:
                with contextlib.suppress(OSError):
                    entry.unlink()

    def _claim(self) -> bool:
        """One-job mode: the first job claims the sandbox; every later one is refused."""
        if self.claimed:
            return False
        self.claimed = True
        return True

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            if self.claimed:
                return  # one-job mode: this sandbox is going away; the worker asks the restarted one
            header = await asyncio.wait_for(read_frame(reader), 60)
            op = header.get("op")
            if op == "selfcheck":
                await write_frame(writer, await asyncio.to_thread(selfcheck.facts, self.scratch))
            elif op in ("parse", "expand"):
                if self.settings.one_job and not self._claim():
                    return  # another connection took the job while this one was sending its request
                try:
                    async with self._slots:
                        await self._job(header, reader, writer)
                finally:
                    if self.settings.one_job:
                        self.finished.set()
            else:
                await write_frame(writer, failure(BAD_REQUEST, "unknown op"))
        except (ProtocolError, OSError, TimeoutError) as exc:
            log.warning("sandbox connection ended early", extra={"error": type(exc).__name__})
        finally:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()

    def _check(self, header: dict[str, Any]) -> dict[str, Any] | str:
        """The job's specification, or why the request is refused."""
        op, sniff, size = header.get("op"), header.get("sniff"), header.get("size")
        spec: dict[str, Any] = {"op": op, "sniff": sniff}
        if op == "parse":
            parser = header.get("parser")
            if not isinstance(parser, str) or parser not in self.parsers:
                return "unknown parser"
            spec["parser"] = parser
            spec["file_mb"] = self.settings.max_output_file_mb
            memo = header.get("memo")
            if memo is not None:
                if (
                    not isinstance(memo, dict)
                    or set(memo) != {"kind", "size"}
                    or memo["kind"] not in MEMO_KINDS
                ):
                    return "malformed memo"
                if not self._valid_size(memo["size"]):
                    return "invalid memo size"
                spec["memo"], spec["memo_size"] = f"memo.{memo['kind']}", memo["size"]
            ocr = header.get("ocr")
            if ocr is not None:
                if (
                    not isinstance(ocr, list)
                    or not 1 <= len(ocr) <= _OCR_MAX
                    or not all(isinstance(code, str) and _OCR_CODE.match(code) for code in ocr)
                ):
                    return "malformed ocr languages"
                spec["ocr"] = list(dict.fromkeys(ocr))
        else:
            limits = header.get("limits")
            if not isinstance(sniff, dict) or sniff.get("format") not in CONTAINER_FORMATS:
                return "not an archive"
            if not isinstance(limits, dict) or set(limits) != {"entries", "bytes"}:
                return "malformed limits"
            if not all(isinstance(v, int) and not isinstance(v, bool) and v >= 0 for v in limits.values()):
                return "malformed limits"
            spec["limits"] = limits
            # One member may take the whole byte budget; the job's own metering stops it before this limit.
            spec["file_mb"] = min(self.settings.max_input_mb, math.ceil(limits["bytes"] / MIB) + 1)
        if not isinstance(sniff, dict) or set(sniff) != _SNIFF_KEYS or sniff.get("format") not in MIME:
            return "malformed sniff result"
        if not isinstance(sniff.get("flags"), list) or not all(isinstance(f, str) for f in sniff["flags"]):
            return "malformed sniff flags"
        if not self._valid_size(size):
            return "invalid size"
        spec["size"] = size
        return spec

    def _valid_size(self, size: Any) -> bool:
        return (
            isinstance(size, int)
            and not isinstance(size, bool)
            and 0 <= size <= self.settings.max_input_mb * MIB
        )

    async def _job(
        self, header: dict[str, Any], reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        spec = self._check(header)
        if isinstance(spec, str):
            await write_frame(writer, failure(BAD_REQUEST, spec))
            return
        size = spec.pop("size")
        memo_size = spec.pop("memo_size", None)
        job = self.scratch / uuid.uuid4().hex
        job.mkdir(mode=0o700)
        self.jobs_started += 1
        try:
            await write_frame(writer, {"ready": True})
            await _receive(reader, job / "input", size)
            if memo_size is not None:
                await _receive(reader, job / spec["memo"], memo_size)
            spec.update(
                registry=self.settings.registry,
                memory_mb=self.settings.job_memory_mb,
                cpu_s=self.settings.job_timeout_s,
                open_files=self.settings.job_open_files,
            )
            (job / "job.json").write_text(json.dumps(spec), encoding="utf-8")
            result = await self._run(job)
            if result.get("ok") is not True:
                await write_frame(
                    writer, result if result.get("ok") is False else failure(PARSE_FAILED, "bad output")
                )
                return
            if spec["op"] == "parse":
                await self._send_parts(writer, job, result)
            else:
                await self._send_members(writer, job, result, Limits(**spec["limits"]))
        finally:
            await asyncio.to_thread(shutil.rmtree, job, True)

    @staticmethod
    async def _send_parts(writer: asyncio.StreamWriter, job: Path, result: dict[str, Any]) -> None:
        datasets = _verify(job / "out", result)
        if datasets is None:
            await write_frame(writer, failure(PARSE_FAILED, "bad output"))
            return
        await write_frame(writer, {"ok": True, "datasets": [asdict(ds) for ds in datasets]})
        for ds in datasets:
            for part in ds.parts:
                await _send(writer, job / "out" / ds.dataset / part.file)

    @staticmethod
    async def _send_members(
        writer: asyncio.StreamWriter, job: Path, result: dict[str, Any], limits: Limits
    ) -> None:
        """The job's description must match the member files it wrote, or nothing is sent."""
        try:
            expansion = expansion_from_dict(result.get("expansion"), limits)
        except InvalidExpansionError:
            await write_frame(writer, failure(PARSE_FAILED, "bad output"))
            return
        files = [(job / "members" / m.file, m.size) for m in expansion.members if m.file is not None]
        if any(not path.is_file() or path.stat().st_size != size for path, size in files):
            await write_frame(writer, failure(PARSE_FAILED, "bad output"))
            return
        await write_frame(writer, {"ok": True, "expansion": expansion.as_dict()})
        for path, _ in files:
            await _send(writer, path)

    async def _run(self, job: Path) -> dict[str, Any]:
        keep = {*_ENV_KEEP, *(name.strip() for name in self.settings.job_env.split(",") if name.strip())}
        env = {k: os.environ[k] for k in sorted(keep) if k in os.environ}
        # Temporary files (LibreOffice, Docling, parsers' spill files) stay in the job directory on the scratch
        # volume, and go when the job does; the container's /tmp is a small tmpfs.
        tmp = job / "tmp"
        tmp.mkdir(mode=0o700)
        env.update(TMPDIR=str(tmp), HOME=str(tmp))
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
