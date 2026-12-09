"""How well a column header names a CBM field, from the field's name and synonyms alone.

Headers and synonyms are compared as lower-case words: ``MemberID``, ``member_id`` and ``Member-ID`` are all
``member id``. Scores:

* 1.0: the same words (``Mobile No.`` is ``mobile no``);
* 0.95: the same letters once spaces are dropped (``E-mail`` and ``email``, ``Emailid`` and ``email id``);
* 0.7: a synonym of two or more words appears whole inside a longer header (``Member Mobile No`` holds
  ``mobile no``). One-word synonyms never match inside a header: ``Name`` is in too many of them.

A header under a group (``Contact / Phone`` from a merged header row, ``Amt/@Ccy`` from XML, ``geo.country`` from
JSON) is also compared by its last part, at 0.9 of that score: the group says where the field sits, not what it is.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

EXACT, COMPACT, CONTAINED = 1.0, 0.95, 0.7
GROUPED = 0.9  # the share of a score a header's last part gets

_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_NOT_WORD = re.compile(r"[^0-9a-z]+")
# "Contact / Phone", "Amt/@Ccy", "geo.country"; not "Mobile No." or "Avg. CPC" (a dot then a space is an abbreviation)
_GROUP = re.compile(r"/|\.(?=[A-Za-z@_])")


def words(text: str) -> str:
    """``"MemberID (Primary)"`` -> ``"member id primary"``."""
    spaced = _CAMEL.sub(" ", text.strip())
    return " ".join(_NOT_WORD.split(spaced.lower())).strip()


def _forms(headers: Iterable[str]) -> list[tuple[str, float]]:
    """Each header's words at full weight, and its last part under a group at ``GROUPED``."""
    forms: list[tuple[str, float]] = []
    for header in headers:
        whole = words(header)
        if whole:
            forms.append((whole, 1.0))
        parts = [p for p in _GROUP.split(header) if words(p)]
        if len(parts) > 1 and (last := words(parts[-1])) != whole:
            forms.append((last, GROUPED))
    return forms


def score(headers: Iterable[str], names: Iterable[str]) -> float:
    """The best score of any header against any of the field's names."""
    best = 0.0
    forms = _forms(headers)
    for name in names:
        target = words(name)
        if not target:
            continue
        for header, weight in forms:
            if header == target:
                if weight == 1.0:
                    return EXACT
                best = max(best, EXACT * weight)
            elif header.replace(" ", "") == target.replace(" ", ""):
                best = max(best, COMPACT * weight)
            elif " " in target and f" {target} " in f" {header} ":
                best = max(best, CONTAINED * weight)
    return best


def singular(word: str) -> str:
    """Enough for dataset names: ``members`` -> ``member``, ``branches`` -> ``branch``, ``status`` stays."""
    if word.endswith("ches") or word.endswith("shes") or word.endswith("sses"):
        return word[:-2]
    if word.endswith("s") and not word.endswith("ss") and not word.endswith("us") and len(word) > 3:
        return word[:-1]
    return word
