"""The two header facts control-api needs: the ``From`` mailboxes and the subject. Nothing else is read here.

Only the header block is parsed (at most 256 KiB): the body and attachments stay unread bytes until the ingest
workflow has scanned them and the sandbox expands them (ADR-0032). ``email.utils.getaddresses`` runs in strict
mode (Python 3.12), so a malformed ``From`` gives no mailbox rather than a guessed one.
"""

from __future__ import annotations

import email.policy
import re
from dataclasses import dataclass
from email.header import decode_header, make_header
from email.parser import BytesHeaderParser
from email.utils import getaddresses

MAX_HEADER_BYTES = 256 * 1024
_END = re.compile(rb"\r?\n\r?\n")
_SPACE = re.compile(r"\s+")
_FOLD = re.compile(r"\r?\n")


@dataclass(frozen=True)
class Summary:
    from_: tuple[str, ...]
    subject: str | None


def header_block(raw: bytes) -> bytes:
    """The bytes up to the first blank line, capped."""
    head = raw[:MAX_HEADER_BYTES]
    end = _END.search(head)
    return head if end is None else head[: end.end()]


def mailboxes(values: list[str]) -> tuple[str, ...]:
    """The addresses in ``From``-style values (display names dropped; anything without an ``@`` left out)."""
    return tuple(addr for _, addr in getaddresses(values) if "@" in addr)


def _subject(raw: str | None) -> str | None:
    if raw is None:
        return None
    # Unfold first (RFC 5322 §2.2.3): decoding a folded value loses the space after an encoded word.
    raw = _FOLD.sub("", raw)
    try:
        text = str(make_header(decode_header(raw)))
    except (LookupError, UnicodeError, ValueError):
        text = raw
    text = _SPACE.sub(" ", text).strip()
    return text or None


def summarize(raw: bytes) -> Summary:
    # compat32 keeps header values as written; encoded words are decoded explicitly, failures fall back to the
    # raw text. The modern policy may raise on hostile headers when a value is accessed.
    msg = BytesHeaderParser(policy=email.policy.compat32).parsebytes(header_block(raw))
    from_values = [str(v) for v in msg.get_all("from", [])]
    subject = msg.get("subject")
    return Summary(from_=mailboxes(from_values), subject=_subject(None if subject is None else str(subject)))
