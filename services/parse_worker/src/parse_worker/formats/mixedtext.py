"""Text that mixes UTF-8 with a single-byte code page (P1-T14): lines appended by two programs, one writing UTF-8 and
one Windows-1252, as exports merged by hand or logs written by an old and a new tool are.

Read with one code page, half of such a file is garbled: UTF-8 ``São`` read as ISO-8859-2 is ``SĂŁo``, which no
plausibility score catches. Read as UTF-8, the other half fails. So each such file gets a codec of its own,
``utf-8-or-<code page>`` (``utf-8-or-cp1252``): UTF-8, and every byte sequence that is not UTF-8 decoded with the
code page. Bytes read that way are counted (``reset_fallback`` / ``fallback_count``) and the parser warns; a byte the
code page lacks too follows the caller's error handler (U+FFFD, counted as undecodable).

The codecs are ordinary Python codecs (``codecs.register``), so every parser that takes ``detect_encoding``'s answer
reads such files without knowing about them.
"""

from __future__ import annotations

import codecs
import threading
from typing import Any

PREFIX = "utf-8-or-"
_LOOKUP_PREFIX = "utf_8_or_"  # codecs.lookup hands search functions lower case names with "-" turned into "_"
_fallback = threading.local()


def mixed_name(code_page: str) -> str:
    """The codec name for UTF-8 with ``code_page`` for the rest (``utf-8-or-cp1252``)."""
    return PREFIX + codecs.lookup(code_page).name


def reset_fallback() -> None:
    _fallback.count = 0


def fallback_count() -> int:
    """Bytes read with the code page (not as UTF-8) since ``reset_fallback()``, in this thread."""
    return int(getattr(_fallback, "count", 0))


def fallback_warning(encoding: str) -> str | None:
    """The warning for a file read with a mixed codec, or None (another codec, or no byte needed the code page)."""
    count = fallback_count()
    if not encoding.startswith(PREFIX) or not count:
        return None
    return (
        f"the file mixes encodings: {count:,} {'byte' if count == 1 else 'bytes'} that are not UTF-8 were read as "
        f"{encoding.removeprefix(PREFIX)}"
    )


def _handler_name(code_page: str, errors: str) -> str:
    """An error handler for the UTF-8 decoder that decodes the failing bytes with ``code_page`` (and ``errors``)."""
    name = f"dcs-or-{code_page}-then-{errors}"
    try:
        codecs.lookup_error(name)
    except LookupError:

        def handler(exc: UnicodeError) -> tuple[str, int]:
            if not isinstance(exc, UnicodeDecodeError):
                raise exc
            chunk = exc.object[exc.start : exc.end]
            _fallback.count = fallback_count() + len(chunk)
            return bytes(chunk).decode(code_page, errors), exc.end

        codecs.register_error(name, handler)
    return name


def _incremental(code_page: str) -> type[codecs.IncrementalDecoder]:
    class Decoder(codecs.IncrementalDecoder):
        def __init__(self, errors: str = "strict") -> None:
            super().__init__(errors)
            self._utf8 = codecs.getincrementaldecoder("utf-8")(_handler_name(code_page, errors))

        def decode(self, input: Any, final: bool = False) -> str:
            return self._utf8.decode(input, final)

        def reset(self) -> None:
            self._utf8.reset()

        def getstate(self) -> tuple[bytes, int]:
            return self._utf8.getstate()

        def setstate(self, state: tuple[bytes, int]) -> None:
            self._utf8.setstate(state)

    return Decoder


def _search(name: str) -> codecs.CodecInfo | None:
    if not name.startswith(_LOOKUP_PREFIX):
        return None
    try:
        code_page = codecs.lookup(name.removeprefix(_LOOKUP_PREFIX)).name
    except LookupError:
        return None
    decoder = _incremental(code_page)
    utf8 = codecs.lookup("utf-8")

    def decode(data: Any, errors: str = "strict") -> tuple[str, int]:
        return decoder(errors).decode(data, final=True), len(data)

    return codecs.CodecInfo(
        name=PREFIX + code_page,
        encode=utf8.encode,
        decode=decode,
        incrementalencoder=utf8.incrementalencoder,
        incrementaldecoder=decoder,
        streamreader=utf8.streamreader,
        streamwriter=utf8.streamwriter,
    )


codecs.register(_search)


def utf8_shape(sample: bytes) -> tuple[int, int]:
    """``(valid multi-byte UTF-8 sequences, bytes that are not UTF-8)`` in ``sample``."""
    valid = invalid = 0
    for char in sample.decode(
        "utf-8", "surrogateescape"
    ):  # each byte that is not UTF-8 becomes U+DC80..U+DCFF
        code = ord(char)
        if 0xDC80 <= code <= 0xDCFF:
            invalid += 1
        elif code >= 0x80:
            valid += 1
    return valid, invalid


def utf8_characters(sample: bytes) -> list[str]:
    """The non-ASCII characters ``sample``'s valid UTF-8 sequences encode."""
    return [
        c
        for c in sample.decode("utf-8", "surrogateescape")
        if ord(c) >= 0x80 and not 0xDC80 <= ord(c) <= 0xDCFF
    ]


def without_utf8(sample: bytes) -> bytes:
    """``sample`` with its valid multi-byte UTF-8 sequences replaced by ``?``: the part another code page wrote."""
    text = sample.decode("utf-8", "surrogateescape")
    kept = "".join(c if ord(c) < 0x80 or 0xDC80 <= ord(c) <= 0xDCFF else "?" for c in text)
    return kept.encode("utf-8", "surrogateescape")
