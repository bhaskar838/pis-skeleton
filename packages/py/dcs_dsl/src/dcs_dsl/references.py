"""References: what a CBM field that refers to another record is written as (ADR-0045, ADR-0193).

They are not functions of the DSL. A field's whole expression is a reference or none of it is, and the Mapping Spec's
compiler (``dcs_transform.compiler``) makes the record's ID from it.

* ``ref(entity)``: the record that the same source row creates in ``entity``.
* ``ref_of(entity, "stream", key)``: the record that a row of ``stream``, another stream of the same source or this
  one, creates in ``entity``: the row whose source key is ``key``. The key is an ordinary expression over this
  dataset's columns, of the same shape as the ``source_pk`` of that stream's mapping (``key_shape``): a core ID is
  made from the source key's text, so another way to write it would name nobody.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Final

from dcs_dsl.syntax import Call, DslError, Expr, Literal, Map, Name, unparse

SAME_ROW: Final = "ref"
OTHER_ROW: Final = "ref_of"
USAGE: Final = (
    'write ref_of(entity, "stream", key): the key as the stream\'s own mapping writes its source key'
)
MAX_STREAM: Final = 128  # the Ingestion Manifest's limit and pattern for a stream
_STREAM = re.compile(r"[a-z0-9]+([_-][a-z0-9]+)*")


@dataclass(frozen=True)
class Reference:
    entity: str
    stream: str | None = None  # None: the record is made by the same row
    key: Expr | None = None  # with a stream, the source key of the row that makes it


def reference(node: Expr) -> Reference | None:
    """What ``node`` refers to; None when it is no reference. ``DslError`` for a ``ref_of`` that is not written as
    one."""
    if not isinstance(node, Call):
        return None
    args = node.args
    if node.name == SAME_ROW and len(args) == 1 and isinstance(args[0], Name):
        return Reference(args[0].name)
    if node.name != OTHER_ROW:
        return None
    if len(args) != 3 or not isinstance(args[0], Name):
        raise DslError(USAGE, node.line, node.column)
    stream = args[1].value if isinstance(args[1], Literal) else None
    if not isinstance(stream, str) or len(stream) > MAX_STREAM or _STREAM.fullmatch(stream) is None:
        raise DslError(f"the second argument is not a stream's name: {USAGE}", args[1].line, args[1].column)
    return Reference(args[0].name, stream, args[2])


def ref_of(entity: str, stream: str, key: Expr) -> Call:
    return Call(OTHER_ROW, (Name(entity), Literal(stream), key))


def _columns(node: Expr, renamed: Callable[[str], str]) -> Expr:
    """``node`` with each column it reads named as ``renamed`` says, in the order it reads them."""
    if isinstance(node, Map):
        return Map(tuple((k, _columns(v, renamed)) for k, v in node.pairs))
    if not isinstance(node, Call):
        return node
    first = node.args[0] if len(node.args) == 1 else None
    if node.name == "col" and isinstance(first, Literal) and isinstance(first.value, str):
        return Call("col", (Literal(renamed(first.value)),))
    return Call(node.name, tuple(_columns(a, renamed) for a in node.args))


def key_shape(key: Expr) -> str:
    """How a source key is made, whatever its columns are called: two keys of one shape write the same text from the
    same values. ``trim(col("id"))`` and ``trim(col("order_id"))`` are of one shape."""
    seen: dict[str, str] = {}
    return unparse(_columns(key, lambda name: seen.setdefault(name, str(len(seen)))))


def over(key: Expr, columns: Mapping[str, str]) -> Expr | None:
    """``key`` read from other columns, each named by the one it stands for; None when it reads one that is not
    among them."""
    missing = False

    def named(name: str) -> str:
        nonlocal missing
        missing = missing or name not in columns
        return columns.get(name, name)

    found = _columns(key, named)
    return None if missing else found
