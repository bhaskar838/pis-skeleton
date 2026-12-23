"""A table's stream name (ADR-0152 §4): stable, safe in object keys, and never shared by two tables.

A table in a default namespace (``public``, ``dbo``) whose name is already a valid stream name keeps it: ``orders``.
Any other gets its namespace and name made safe, and an 8-character hash of the exact identifiers, so ``Orders`` and
``orders``, or ``sales.order_lines`` and ``sales_order.lines``, never meet::

    ("public", "orders")          -> orders
    ("public", "Orders")          -> orders_eff3f5f2
    ("sales", "order_lines")      -> sales_order_lines_d10856ad
    ("sales_order", "lines")      -> sales_order_lines_34492263

The name depends on the table's own identifiers only, so it never changes while the table keeps its name, whatever
else the database holds: it names the table's dataset, from which core IDs are made (ADR-0119).
"""

from __future__ import annotations

import hashlib
import re
from collections import Counter
from collections.abc import Iterable, Sequence

MAX_STREAM = 64  # sync_state's and Connector Spec's limit
HASH_CHARS = 8
_VALID = re.compile(r"^[a-z0-9]+(_[a-z0-9]+)*$")
_UNSAFE = re.compile(r"[^a-z0-9]+")


def _safe(text: str) -> str:
    return _UNSAFE.sub("_", text.lower()).strip("_")


def stream_name(namespace: str | None, table: str, default_namespaces: Iterable[str] = ()) -> str:
    """The stream name of ``table`` in ``namespace`` (None: an engine with one namespace per source)."""
    bare = namespace is None or namespace in set(default_namespaces)
    if bare and len(table) <= MAX_STREAM and _VALID.fullmatch(table):
        return table
    identity = table if namespace is None else f"{namespace}\x00{table}"
    digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:HASH_CHARS]
    words = _safe(table) if bare else "_".join(w for w in (_safe(namespace or ""), _safe(table)) if w)
    words = words[: MAX_STREAM - HASH_CHARS - 1].rstrip("_")
    return f"{words}_{digest}" if words else f"t_{digest}"


def clashing(names: Sequence[str]) -> set[str]:
    """The names that appear more than once: those tables are left out of discovery (ADR-0152 §4)."""
    return {name for name, count in Counter(names).items() if count > 1}
