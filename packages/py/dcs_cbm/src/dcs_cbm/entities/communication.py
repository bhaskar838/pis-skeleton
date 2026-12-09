"""Communication domain (SPEC §6.3): conversations and the metadata of their messages. A message's body is opt-in
(P1-Q7) and not a field of v1."""

from __future__ import annotations

import datetime as dt
from typing import Annotated, Literal
from uuid import UUID

from dcs_cbm import model as m
from dcs_cbm.model import CoreEntity, Domain, EntityKind, Pii

CHANNELS = Literal["email", "phone", "chat", "whatsapp", "sms", "social", "web_form", "in_person", "other"]


@m.entity(
    "conversation",
    domain=Domain.COMMUNICATION,
    kind=EntityKind.DIMENSION,
    label="Conversation",
    description="A thread with a customer or within the team: a WhatsApp chat, an e-mail thread, a chat session.",
    synonyms=("conversation", "conversations", "chat", "thread", "chats"),
)
class Conversation(CoreEntity):
    code: Annotated[
        str | None, m.text("Its ID in the source.", synonyms=("conversation id", "thread id", "chat id"))
    ] = None
    channel: Annotated[
        CHANNELS | None, m.enum("Where it happens.", synonyms=("channel", "platform", "source"), needed=True)
    ] = None
    subject: Annotated[
        str | None, m.text("Subject or group name.", synonyms=("subject", "group", "title"), pii=Pii.PII)
    ] = None
    party_id: Annotated[UUID | None, m.ref("party", "The customer.")] = None
    person_id: Annotated[UUID | None, m.ref("person", "The person.")] = None
    status: Annotated[
        Literal["open", "closed", "other"] | None, m.enum("Open or closed.", synonyms=("status",))
    ] = None
    started_at: Annotated[
        dt.datetime | None, m.timestamp("First message.", synonyms=("started", "created at"), needed=True)
    ] = None
    last_message_at: Annotated[
        dt.datetime | None, m.timestamp("Latest message.", synonyms=("last message", "updated at"))
    ] = None
    messages: Annotated[int | None, m.integer("Messages in it.", synonyms=("messages", "message count"))] = (
        None
    )


@m.entity(
    "message",
    domain=Domain.COMMUNICATION,
    kind=EntityKind.FACT,
    label="Message",
    description="One message in a conversation: who sent it, when, through which channel. Metadata only.",
    synonyms=("message", "messages", "email", "emails", "sms"),
)
class Message(CoreEntity):
    conversation_id: Annotated[UUID | None, m.ref("conversation", "The conversation.", needed=True)] = None
    sent_at: Annotated[
        dt.datetime | None,
        m.timestamp(
            "When it was sent.", synonyms=("date", "sent", "timestamp", "time"), needed=True, required=True
        ),
    ] = None
    direction: Annotated[
        Literal["inbound", "outbound", "internal"] | None,
        m.enum("In, out or internal.", synonyms=("direction", "type"), needed=True),
    ] = None
    channel: Annotated[CHANNELS | None, m.enum("Channel.", synonyms=("channel",))] = None
    sender_kind: Annotated[
        Literal["customer", "staff", "bot", "system", "other"] | None,
        m.enum("Who sent it.", synonyms=("sender type", "from type")),
    ] = None
    person_id: Annotated[UUID | None, m.ref("person", "The person who sent or received it.")] = None
    employee_id: Annotated[UUID | None, m.ref("employee", "The staff member.")] = None
    attachments: Annotated[
        int | None, m.integer("Attachments.", synonyms=("attachments", "attachment count"))
    ] = None
    length: Annotated[
        int | None, m.integer("Length of the text in characters.", synonyms=("length", "characters"))
    ] = None
