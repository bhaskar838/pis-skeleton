"""Lists inside a row (ADR-0172 §4). In Bronze a list's items become rows of a table of their own, which name their
owner by its place in the batch: another in every sync. ``keyed`` writes into each item what tells it apart in every
read, as the parse worker does for Tally's (ADR-0163):

* ``_key``: its owner's key, the list and its place in it (``65f0…/items/2``). Where every item of a list has an
  ``_id`` of its own (Mongoose gives them one), that stands for the place: the others keep their keys when one goes;
* ``_parent_key``: its owner's key.

An item that is one value is its ``value``, and one that is a list has the columns ``1``, ``2``, …, as in Bronze.
A key is never long, however long the names and values it is made of are.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from typing import Any, Final

from dcs_connector_sdk.bronze import VALUE

KEY: Final = "_key"
PARENT_KEY: Final = "_parent_key"
OWN: Final = "_id"
LONGEST: Final = 200  # characters of a key before an item's place; a longer one is hashed
LONGEST_OWN: Final = 64  # an item's own ``_id``, longer than any ObjectId or UUID


def _text(value: Any) -> str:
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


def _short(key: str) -> str:
    if len(key) <= LONGEST:
        return key
    return "sha256:" + hashlib.sha256(key.encode("utf-8", "surrogatepass")).hexdigest()


def _own(items: Sequence[Any]) -> list[str] | None:
    """Each item's own ``_id``, if every one has one and no two are the same."""
    found: list[str] = []
    for item in items:
        own = item.get(OWN) if isinstance(item, Mapping) else None
        if not isinstance(own, str | int) or isinstance(own, bool) or not 0 < len(str(own)) <= LONGEST_OWN:
            return None
        found.append(str(own))
    return found if len(set(found)) == len(found) else None


def _inside(value: Any, owner: str, path: str) -> Any:
    if isinstance(value, Mapping):
        return {k: _inside(v, owner, f"{path}.{k}") for k, v in value.items()}
    if not isinstance(value, list):
        return value
    base, own = _short(f"{owner}/{path}"), _own(value)
    out: list[dict[str, Any]] = []
    for n, item in enumerate(value):
        key = f"{base}/{own[n] if own else n + 1}"
        if isinstance(item, list):
            item = {str(i): v for i, v in enumerate(item, start=1)}
        elif not isinstance(item, Mapping):
            item = {VALUE: item}
        fields = {f"{k}_2" if k in (KEY, PARENT_KEY) else k: _inside(v, key, str(k)) for k, v in item.items()}
        out.append({KEY: key, PARENT_KEY: owner, **fields})
    return out


def keyed(record: Mapping[str, Any], key: Sequence[str]) -> dict[str, Any]:
    """``record`` with every item of its lists, and of the lists in those, keyed; ``key``: the record's own columns."""
    values = [record.get(name) for name in key]
    owner = _short(_text(values[0] if len(values) == 1 else values))
    return {name: _inside(value, owner, name) for name, value in record.items()}


__all__ = ["KEY", "PARENT_KEY", "keyed"]
