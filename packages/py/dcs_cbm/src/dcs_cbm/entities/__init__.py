"""CBM v1 entities (SPEC §6.3). Milestone A of Phase 2 ships the party and operations entities the members.xlsx slice
needs; P2-T2b adds the rest of the eleven domains.

Fields are append-only: add new fields at the end of a class, never rename or remove one, and never narrow an enum
(SPEC §6.3 governance; ``dcs_cbm.codegen`` refuses a breaking change).
"""

from __future__ import annotations

from dcs_cbm.entities.operations import Location, Membership
from dcs_cbm.entities.party import Address, Identifier, Party, Person
from dcs_cbm.model import Cbm, CoreEntity, build

ENTITIES: tuple[type[CoreEntity], ...] = (Party, Person, Identifier, Address, Location, Membership)

CBM: Cbm = build(ENTITIES)

__all__ = ["CBM", "ENTITIES", "Address", "Identifier", "Location", "Membership", "Party", "Person"]
