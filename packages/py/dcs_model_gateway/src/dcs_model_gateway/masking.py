"""Masking and the prompt scanner (plan D6, §6.4, §8.6, ADR-0055): the only way a cell value reaches a prompt.

A caller gives the gateway a column's values as :class:`~dcs_model_gateway.types.Samples`, never inside the prompt
inputs. The gateway masks them by the column's PII class (the profile's, ADR-0053):

- ``sensitive_pii`` (PAN, Aadhaar, bank accounts, health): no values at all, only :data:`WITHHELD`;
- ``pii``: every value becomes a token made with the tenant's key, in the shape of its semantic type:
  ``email_7f3a@example.invalid``, ``+91 XXXXX X4821`` (two digits after a "+" stay; the last four are the key's,
  not the number's), ``name_7f3a``, ``address_7f3a``, ``gstin_7f3a``, ``ip_7f3a``, a date of birth as
  ``9999-99-99``, anything else (and a phone number or date of birth with letters in it) ``text_7f3a``;
- ``none``: the value as it is, except that e-mail addresses, phone numbers, GSTINs, PANs, Aadhaar numbers and IPv4
  addresses inside it are replaced (PANs and Aadhaar numbers by ``[pan]`` and ``[aadhaar]``), and so is any value
  of a personal or sensitive column that turns up in it.

A token is ``HMAC-SHA256(key, semantic type, value)``, its first four hex digits: the same value gives the same
token for one tenant (so the model sees repeats, and the response cache can hit), another tenant's key gives
another. Values are cut to :data:`MAX_LENGTH` characters after masking, never inside a token.

**The scanner** (:func:`scan`) reads the whole rendered prompt, masked values included, for the same patterns and
for the raw values of personal and sensitive columns. The gateway refuses to send a prompt with a finding
(:class:`~dcs_model_gateway.errors.PromptLeakError`); a finding names its kind, never the value.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field

from dcs_model_gateway.types import Samples

SAMPLES = "samples"  # the prompt input the gateway fills with masked values
MAX_VALUES = 20  # per column (D6)
MAX_LENGTH = 80  # characters per value, after masking
RAW_LENGTH = (
    512  # a value is read this far; an e-mail address is at most 254 characters, so nothing that starts
)
# within MAX_LENGTH is cut before it is masked
MIN_KNOWN = 3  # values of personal columns this long are also replaced in other columns
MIN_SCANNED = 4  # and this long are looked for in the whole prompt
WITHHELD = "withheld: sensitive personal data"
STAND_IN_DOMAIN = "example.invalid"  # RFC 2606: never a real address
# A party's name (a "Customer" column, ADR-0079) is tokenised as a person's, so one name is one token in both
SAME_AS = {"party_name": "person_name"}
KEY_BYTES = 16

# ------------------------------------------------------------------------------------------------ patterns
_EMAIL = r"[A-Za-z0-9._%+'-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}"
_GSTIN = r"(?<![A-Za-z0-9])[0-9]{2}[A-Za-z]{5}[0-9]{4}[A-Za-z][1-9A-Za-z][Zz][0-9A-Za-z](?![A-Za-z0-9])"
_PAN = r"(?<![A-Za-z0-9])[A-Za-z]{3}[ABCFGHJLPTabcfghjlpt][A-Za-z][0-9]{4}[A-Za-z](?![A-Za-z0-9])"
# E.164 written with "+", or an Indian mobile (with 91 or 0 before it), standing on its own
_PHONE = r"(?<![0-9])(?:\+[1-9][0-9 ()-]{7,18}[0-9]|(?:91|0)?[6-9][0-9]{4}[ -]?[0-9]{5})(?![0-9])"
_AADHAAR = r"(?<![0-9])[2-9][0-9]{3}[ -]?[0-9]{4}[ -]?[0-9]{4}(?![0-9])"
_OCTET = r"(?:25[0-5]|2[0-4][0-9]|1[0-9]{2}|[1-9]?[0-9])"
_IPV4 = rf"(?<![0-9])(?<![0-9]\.){_OCTET}(?:\.{_OCTET}){{3}}(?![0-9])(?!\.[0-9])"

# Verhoeff (Aadhaar's check digit)
_D = (
    (0, 1, 2, 3, 4, 5, 6, 7, 8, 9),
    (1, 2, 3, 4, 0, 6, 7, 8, 9, 5),
    (2, 3, 4, 0, 1, 7, 8, 9, 5, 6),
    (3, 4, 0, 1, 2, 8, 9, 5, 6, 7),
    (4, 0, 1, 2, 3, 9, 5, 6, 7, 8),
    (5, 9, 8, 7, 6, 0, 4, 3, 2, 1),
    (6, 5, 9, 8, 7, 1, 0, 4, 3, 2),
    (7, 6, 5, 9, 8, 2, 1, 0, 4, 3),
    (8, 7, 6, 5, 9, 3, 2, 1, 0, 4),
    (9, 8, 7, 6, 5, 4, 3, 2, 1, 0),
)
_P = (
    (0, 1, 2, 3, 4, 5, 6, 7, 8, 9),
    (1, 5, 7, 6, 2, 8, 3, 0, 9, 4),
    (5, 8, 0, 3, 7, 9, 6, 1, 4, 2),
    (8, 9, 1, 6, 0, 4, 3, 5, 2, 7),
    (9, 4, 5, 3, 1, 2, 6, 8, 7, 0),
    (4, 2, 8, 6, 5, 7, 3, 9, 0, 1),
    (2, 7, 9, 3, 8, 0, 6, 4, 1, 5),
    (7, 0, 4, 6, 9, 1, 3, 2, 5, 8),
)


def verhoeff_valid(digits: str) -> bool:
    check = 0
    for i, d in enumerate(reversed(digits)):
        check = _D[check][_P[i % 8][int(d)]]
    return check == 0


def _digits(text: str) -> str:
    return re.sub(r"[^0-9]", "", text)


@dataclass(frozen=True)
class Pattern:
    kind: str  # what a finding is called
    regex: re.Pattern[str]
    check: Callable[[str], bool] = lambda _: True  # the match is one only if this holds


PATTERNS: tuple[Pattern, ...] = (  # in this order: an e-mail address may hold digits, a GSTIN holds a PAN
    Pattern("email", re.compile(_EMAIL), lambda m: not m.lower().endswith("@" + STAND_IN_DOMAIN)),
    Pattern("gstin", re.compile(_GSTIN)),
    Pattern("pan", re.compile(_PAN)),
    Pattern("phone", re.compile(_PHONE)),
    Pattern("aadhaar", re.compile(_AADHAAR), lambda m: verhoeff_valid(_digits(m))),
    Pattern("ip_address", re.compile(_IPV4)),
)
_TOKEN = re.compile(
    rf"\b(?:email|name|address|gstin|ip|text)_[0-9a-f]{{4}}(?:@{re.escape(STAND_IN_DOMAIN)})?"
)


# ------------------------------------------------------------------------------------------------ masking
class Masker:
    """Tokens for one tenant's values, from its masking key."""

    def __init__(self, key: bytes) -> None:
        if len(key) < KEY_BYTES:
            raise ValueError(f"a masking key has at least {KEY_BYTES} bytes")
        self._key = key

    def tag(self, kind: str, value: str) -> str:
        """Four hex digits of the key's HMAC of the value (with its kind, so an e-mail and a name differ)."""
        return hmac.new(self._key, f"{kind}\0{value}".encode(), hashlib.sha256).hexdigest()[:4]

    def token(self, semantic: str | None, value: str) -> str:
        """A whole value of a personal column."""
        value = value.strip()
        kind = SAME_AS.get(semantic or "text", semantic or "text")
        if kind == "email":
            return f"email_{self.tag(kind, value)}@{STAND_IN_DOMAIN}"
        if kind in ("phone", "date_of_birth") and not re.search(r"[^\W\d_]", value):  # digits and marks only
            return self.phone(value) if kind == "phone" else re.sub(r"[0-9]", "9", value)
        short = {"person_name": "name", "address": "address", "gstin": "gstin", "ip_address": "ip"}
        return f"{short.get(kind, 'text')}_{self.tag(kind, value)}"

    def phone(self, value: str) -> str:
        """The number's layout with its digits hidden: a country code after "+" stays, the last four digits come
        from the key."""
        kept = 2 if value.lstrip().startswith("+") else 0
        n = sum(c.isdigit() for c in value)
        fake = f"{int(self.tag('phone', _digits(value)), 16) % 10_000:04d}" if n - kept >= 4 else ""
        out, seen = [], 0
        for c in value:
            if not c.isdigit():
                out.append(c)
                continue
            if seen < kept:
                out.append(c)
            elif fake and seen >= n - 4:
                out.append(fake[seen - (n - 4)])
            else:
                out.append("X")
            seen += 1
        return "".join(out)

    def inside(self, text: str) -> str:
        """``text`` with every pattern match replaced."""
        for p in PATTERNS:

            def swap(m: re.Match[str], p: Pattern = p) -> str:
                found = m.group(0)
                if not p.check(found):
                    return found
                if p.kind in ("pan", "aadhaar"):
                    return f"[{p.kind}]"  # sensitive: nothing derived from it
                return self.token(p.kind, found)

            text = p.regex.sub(swap, text)
        return text


def _cut(text: str) -> str:
    """At most ``MAX_LENGTH`` characters, never ending inside a token."""
    if len(text) <= MAX_LENGTH:
        return text
    end = MAX_LENGTH - 1
    for m in _TOKEN.finditer(text, 0, MAX_LENGTH + 64):
        if m.start() < end < m.end():
            end = m.start()
    return text[:end].rstrip() + "…"


def _plain(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text.lower())


@dataclass(frozen=True)
class Masked:
    text: str  # the ``samples`` input: JSON, column → masked values, or WITHHELD
    known: tuple[str, ...] = field(
        repr=False
    )  # raw values of personal and sensitive columns, for the scanner


def mask(samples: Mapping[str, Samples], key: bytes) -> Masked:
    """The ``samples`` input for a prompt, and what the scanner must not find in it."""
    masker = Masker(key)
    headers = {_plain(name) for name in samples}
    replace: dict[str, str] = {}  # a personal column's value (lower case) → what stands for it elsewhere
    known: list[str] = []
    for s in samples.values():
        if s.pii == "none":
            continue
        for raw in s.values[:MAX_VALUES]:
            value = raw.strip()[:RAW_LENGTH]
            if len(value) < MIN_KNOWN or _plain(value) in headers:  # a header row repeated in the data
                continue
            known.append(value)
            stand_in = "[withheld]" if s.pii == "sensitive_pii" else masker.token(s.semantic, value)
            replace.setdefault(value.lower(), stand_in)
    elsewhere = (
        re.compile(
            r"(?<!\w)(?:"
            + "|".join(re.escape(v) for v in sorted(replace, key=len, reverse=True))
            + r")(?!\w)",
            re.IGNORECASE,
        )
        if replace
        else None
    )

    shown: dict[str, list[str] | str] = {}
    for column, s in samples.items():
        if s.pii == "sensitive_pii":
            shown[column] = WITHHELD
            continue
        out: list[str] = []
        for raw in s.values[:MAX_VALUES]:
            value = raw[:RAW_LENGTH]
            if s.pii == "pii":
                value = masker.token(s.semantic, value)
            else:
                if elsewhere is not None:
                    value = elsewhere.sub(lambda m: replace.get(m.group(0).lower(), "[withheld]"), value)
                value = masker.inside(value)
            value = _cut(value)
            if value not in out:
                out.append(value)
        shown[column] = out
    text = json.dumps(shown, ensure_ascii=False, separators=(",", ":"))
    # no value can open or close a tag of the prompt (the draft's, say)
    text = text.replace("<", "\\u003c").replace(">", "\\u003e")
    return Masked(text, tuple(v for v in known if len(v) >= MIN_SCANNED))


# ------------------------------------------------------------------------------------------------ the scanner
def scan(text: str, known: Iterable[str] = ()) -> tuple[str, ...]:
    """The kinds of personal data found in ``text`` (sorted, each once): pattern kinds, and ``known_value`` for a raw
    value of a personal or sensitive column (as written, standing on its own)."""
    found = {p.kind for p in PATTERNS if any(p.check(m.group(0)) for m in p.regex.finditer(text))}
    values = sorted({v for v in known if len(v) >= MIN_SCANNED}, key=len, reverse=True)
    if values:
        pattern = r"(?<!\w)(?:" + "|".join(re.escape(v) for v in values) + r")(?!\w)"
        if re.search(pattern, text):
            found.add("known_value")
    return tuple(sorted(found))
