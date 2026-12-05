"""Reading received text files that are not tables (P1-T6c): the bank-statement formats share it.

* **Encoding:** the sniffed one (a byte-order mark), else UTF-8 or the most likely code page, detected as for
  delimited text over the start of the file.
* **Undecodable bytes** become U+FFFD and are counted; the parser reports the count as a warning.
* **Lines** come with their 1-based number, without the line break (CR, LF or CRLF); a byte-order mark the codec
  kept is not part of the first line; a line longer than ``MAX_LINE`` characters is ``CORRUPT_FILE``.
"""

from __future__ import annotations

import codecs
import io
import threading
from collections.abc import Iterator
from pathlib import Path

from parse_worker.contracts import CORRUPT_FILE
from parse_worker.formats.base import ParseError
from parse_worker.formats.delimited import detect_encoding

MAX_LINE = 1024 * 1024  # characters in one line
SAMPLE_BYTES = 64 * 1024  # start of the file that decides an undeclared code page
ERRORS = "dcs-text-replace"
_undecodable = threading.local()


def _replace_and_count(exc: UnicodeError) -> tuple[str, int]:
    if not isinstance(exc, UnicodeDecodeError):
        raise exc
    _undecodable.count = getattr(_undecodable, "count", 0) + (exc.end - exc.start)
    return "�", exc.end


codecs.register_error(ERRORS, _replace_and_count)


def reset_undecodable() -> None:
    _undecodable.count = 0


def undecodable_warning(what: str = "the file's code page") -> str | None:
    """The warning for the bytes replaced since ``reset_undecodable()``, or None."""
    count = getattr(_undecodable, "count", 0)
    if not count:
        return None
    return f"{count:,} bytes could not be read as text in {what} and were replaced"


def file_encoding(path: Path, hint: str | None) -> str:
    if hint:
        return hint
    with path.open("rb") as fh:
        head = fh.read(SAMPLE_BYTES)
    return detect_encoding(head, complete=len(head) < SAMPLE_BYTES)


def open_text(raw: io.BufferedReader, encoding: str) -> io.TextIOWrapper:
    """Text over ``raw``: undecodable bytes replaced and counted, line breaks kept as written."""
    return io.TextIOWrapper(raw, encoding=encoding, errors=ERRORS, newline="")


def numbered_lines(text: io.TextIOBase, what: str) -> Iterator[tuple[int, str]]:
    """``(number, line)`` for every line; ``what`` names the file in the too-long error (``the QIF file``)."""
    number = 0
    while True:
        line = text.readline(MAX_LINE + 2)  # room for the line break
        if not line:
            return
        number += 1
        line = line.rstrip("\r\n")
        if number == 1:
            line = line.removeprefix("﻿")
        if len(line) > MAX_LINE:
            raise ParseError(CORRUPT_FILE, f"a line of {what} is longer than {MAX_LINE:,} characters")
        yield number, line


__all__ = [
    "ERRORS",
    "MAX_LINE",
    "file_encoding",
    "numbered_lines",
    "open_text",
    "reset_undecodable",
    "undecodable_warning",
]
