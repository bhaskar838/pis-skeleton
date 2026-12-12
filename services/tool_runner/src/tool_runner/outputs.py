"""A finished run's ``/dcs/out``, from the launcher's tar (P3-T7b2, ADR-0088). Everything in it is the tool's.

Only regular files count, named ``out/result.json`` or ``out/artifacts/<file>`` with the InsightResult's file rule;
anything else (links, devices, directories, deeper paths, other names) is ignored, never extracted, and nothing is
written to disk. The tar may be at most the run's ``/dcs/out`` cap plus a little for headers (the launcher's tmpfs
caps it already; this does not rely on that), and the result file at most ``MAX_RESULT_BYTES``. Artifacts are read
for their size and SHA-256 here; P3-T7c sends them to the tenant's S3 prefix.

``result``: the parsed result file and what is wrong with it (``no_result``, ``invalid_result`` or
``output_unreadable``), checked against the contract, the run, the tool, the manifest's outputs and the files.
"""

from __future__ import annotations

import hashlib
import json
import re
import tarfile
from collections.abc import Collection
from dataclasses import dataclass, field
from typing import IO, Any, Final

from dcs_contracts.insight_result import ARTIFACTS_DIR, result_errors

MAX_RESULT_BYTES: Final = 8 * 1024 * 1024
CHUNK: Final = 1024 * 1024
TAR_SLACK: Final = 1024 * 1024  # tar headers and padding around the files
FILE: Final = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$")
RESULT_NAME: Final = "out/result.json"


class Unreadable(Exception):  # noqa: N818 - the reason code is output_unreadable
    pass


@dataclass(frozen=True)
class FileFact:
    bytes: int
    sha256: str


@dataclass
class Out:
    result: bytes | None = None
    artifacts: dict[str, FileFact] = field(default_factory=dict)


def read_out(tar_file: IO[bytes]) -> Out:
    """The result file and the artifacts' facts; ``Unreadable`` when the tar is not one."""
    out = Out()
    try:
        with tarfile.open(fileobj=tar_file, mode="r:") as tar:
            for member in tar:
                if not member.isreg():
                    continue
                name = member.name.removeprefix("./")
                if name == RESULT_NAME:
                    if member.size > MAX_RESULT_BYTES:
                        raise Unreadable("result file too large")
                    out.result = _open(tar, member).read()
                    continue
                folder, _, file = name.removeprefix("out/").rpartition("/")
                if (
                    name.startswith("out/")
                    and folder == ARTIFACTS_DIR
                    and FILE.fullmatch(file)
                    and ".." not in file
                ):
                    out.artifacts[file] = _fact(_open(tar, member))
    except (tarfile.TarError, EOFError) as e:
        raise Unreadable(type(e).__name__) from None
    return out


def _open(tar: tarfile.TarFile, member: tarfile.TarInfo) -> IO[bytes]:
    handle = tar.extractfile(member)
    if handle is None:  # pragma: no cover - a regular file always has one
        raise Unreadable("no file data")
    return handle


def _fact(handle: IO[bytes]) -> FileFact:
    digest, size = hashlib.sha256(), 0
    while chunk := handle.read(CHUNK):
        digest.update(chunk)
        size += len(chunk)
    return FileFact(size, digest.hexdigest())


def result(
    out: Out, *, run_id: str, tool_id: str, outputs: Collection[str]
) -> tuple[dict[str, Any] | None, str | None]:
    """The result document and ``None``, or ``None`` and what is wrong with it."""
    if out.result is None:
        return None, "no_result"
    try:
        doc = json.loads(out.result)
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
        return None, "invalid_result"
    if result_errors(doc, run_id=run_id, tool_id=tool_id, outputs=outputs):
        return None, "invalid_result"
    if any(a["file"] not in out.artifacts for a in doc.get("artifacts", [])):
        return None, "invalid_result"  # an artifact it named but did not write
    return doc, None
