"""What a carried version needs and holds (ADR-0120); ``test_replay`` carries them in a real tenant DB."""

from __future__ import annotations

import copy
import uuid
from typing import Any

from dcs_cbm.entities import CBM
from dcs_transform import carry

ENTITIES = {e.table: e for e in CBM.entities}


ORDER: dict[str, Any] = {  # the parts of a spec ``needs`` reads
    "target_entity": "order",
    "source_pk": 'trim(col("Order No"))',
    "fields": {
        "ordered_at": {"expr": 'parse_datetime(col("Created"), "%Y-%m-%d")'},  # required
        "notes": {"expr": 'col("Notes")'},
    },
    "child_mappings": {
        "invoice": {
            "fields": {
                "issued_on": {"expr": 'local_date(from_unix(col("Billed")), "Asia/Kolkata")'},  # required
                "total_minor": {"expr": 'to_minor(parse_amount(col("Total"), "en_IN"), "INR")'},
            }
        }
    },
}


def test_a_version_needs_its_key_and_the_columns_of_its_required_fields() -> None:
    required = {t: {f.name for f in ENTITIES[t].fields if f.spec.required} for t in ("order", "invoice")}
    assert required == {"order": {"ordered_at"}, "invoice": {"issued_on"}}  # what ORDER is written against
    # The key, the target's required field and a child's; never an optional one.
    assert carry.needs(ORDER, ENTITIES) == {"Order No", "Created", "Billed"}


def test_an_unpivot_needs_its_wide_columns_and_never_the_ones_it_makes() -> None:
    doc = copy.deepcopy(ORDER) | {
        "unpivot": {"columns": ["Jan", "Feb"], "name": "Created", "value": "Amount"}
    }
    assert carry.needs(doc, ENTITIES) == {"Order No", "Billed", "Jan", "Feb"}


def test_an_expression_that_does_not_parse_needs_nothing() -> None:
    doc = copy.deepcopy(ORDER)
    doc["fields"]["ordered_at"]["expr"] = 'parse_datetime(col("Created"'
    assert carry.needs(doc, ENTITIES) == {"Order No", "Billed"}
    doc["target_entity"] = "no_such_entity"  # nothing is required of an entity the CBM does not have
    assert carry.needs(doc, ENTITIES) == {"Order No", "Billed"}


def test_a_carried_document_is_the_roots_for_another_dataset(members_spec: dict[str, Any]) -> None:
    root = members_spec | {"provenance": {"proposer": "template:members@1", "reviewed_by": "user:x"}}
    dataset = uuid.uuid4()
    doc = carry.document(root, dataset, 3, "DRAFT")
    assert doc == members_spec | {
        "dataset_id": str(dataset),
        "version": 3,
        "status": "DRAFT",
        "provenance": {"proposer": "template:members@1"},
    }
    assert root["provenance"]["reviewed_by"] == "user:x"  # the root's document is left as it was
