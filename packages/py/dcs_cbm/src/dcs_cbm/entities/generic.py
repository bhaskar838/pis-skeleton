"""Generic domain (SPEC §6.3): what fits no other entity is still kept and queryable.

A custom entity's row keeps its values in ``attributes`` (every core table has it), so a custom entity needs no new
columns; a document keeps the text and metadata read from a PDF or office file.
"""

from __future__ import annotations

import datetime as dt
from typing import Annotated, Literal
from uuid import UUID

from dcs_cbm import model as m
from dcs_cbm.model import CoreEntity, Domain, EntityKind, Pii


@m.entity(
    "custom_entity_def",
    domain=Domain.GENERIC,
    kind=EntityKind.DIMENSION,
    label="Custom entity",
    description="A kind of record the business keeps that no CBM entity describes: its name and what it holds.",
    synonyms=("custom entity", "custom object", "other"),
)
class CustomEntityDef(CoreEntity):
    name: Annotated[
        str | None, m.text("The kind's name.", synonyms=("name", "entity", "object"), required=True)
    ] = None
    description: Annotated[
        str | None, m.text("What a record of this kind is.", synonyms=("description",))
    ] = None


@m.entity(
    "custom_entity_row",
    domain=Domain.GENERIC,
    kind=EntityKind.DIMENSION,
    label="Custom entity row",
    description="One record of a custom entity; its values are kept in attributes.",
    synonyms=("custom record", "record", "row"),
)
class CustomEntityRow(CoreEntity):
    custom_entity_def_id: Annotated[
        UUID | None,
        m.ref("custom_entity_def", "The custom entity it belongs to.", needed=True, required=True),
    ] = None
    label: Annotated[
        str | None, m.text("A name for the record.", synonyms=("name", "title", "label"), pii=Pii.PII)
    ] = None


@m.entity(
    "document",
    domain=Domain.GENERIC,
    kind=EntityKind.DIMENSION,
    label="Document",
    description="A document's text and metadata, read from a PDF, scan or office file: a contract, a letter, a report.",
    synonyms=("document", "documents", "file", "pdf", "contract", "letter"),
)
class Document(CoreEntity):
    title: Annotated[
        str | None, m.text("Its title or file name.", synonyms=("title", "file name", "name"), pii=Pii.PII)
    ] = None
    kind: Annotated[
        Literal["invoice", "receipt", "contract", "statement", "letter", "report", "form", "other"] | None,
        m.enum("What kind of document.", synonyms=("type", "document type", "kind")),
    ] = None
    issued_on: Annotated[dt.date | None, m.date("Its date.", synonyms=("date", "document date"))] = None
    party_id: Annotated[UUID | None, m.ref("party", "The party it concerns.")] = None
    language: Annotated[str | None, m.text("Language (BCP 47 tag).", synonyms=("language", "lang"))] = None
    pages: Annotated[int | None, m.integer("Pages.", synonyms=("pages", "page count"))] = None
    text: Annotated[
        str | None, m.text("The text read from it.", synonyms=("text", "content", "body"), pii=Pii.PII)
    ] = None
