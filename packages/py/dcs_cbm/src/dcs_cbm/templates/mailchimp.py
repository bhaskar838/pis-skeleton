"""Mailchimp's streams (P4-T7l, ADR-0142): a template per stream, so a Mailchimp sync maps with no model (plan D9).

Bound to the connector (parser ``mailchimp``), each reads the columns Bronze writes from the Marketing API's objects.
What the templates rely on:

* **Members** are people: the e-mail, the merge fields ``FNAME``, ``LNAME`` and ``PHONE`` (empty text when unknown),
  and whether they agreed to marketing (``status`` ``subscribed``; unsubscribed, cleaned and the rest did not). A
  member's ID is the hash of the lowercase e-mail, the same in every audience.
* **Campaigns** are sent e-mails: the campaign's title as its name, the subject line, the send time (RFC 3339 with an
  offset) and the e-mails sent. Opens and clicks stay in ``attributes`` (the report summary).
"""

from __future__ import annotations

from dcs_cbm.templates.format import Dsl, Role, Template, normalise

PARSER = "mailchimp"


def _role(name: str, *, required: bool = False) -> Role:
    """A Mailchimp field, by its Bronze column's name."""
    return Role(name, (normalise(name),), required)


def _text(role: str) -> Dsl:
    return Dsl(f'nullif(trim(col("{role}")), "")')


MEMBERS = Template(
    name="mailchimp_members",
    version=1,
    description="Mailchimp audience members: one row per person",
    target="person",
    parser=PARSER,
    stream="members",
    roles=(
        _role("id", required=True),
        _role("email_address", required=True),
        _role("status", required=True),
        _role("merge_fields.FNAME"),
        _role("merge_fields.LNAME"),
        _role("merge_fields.PHONE"),
    ),
    fields={
        "person": {
            "code": "id",
            "first_name": _text("merge_fields.FNAME"),
            "last_name": _text("merge_fields.LNAME"),
            "full_name": Dsl(
                'nullif(trim(concat(coalesce(col("merge_fields.FNAME"), ""), " ", '
                'coalesce(col("merge_fields.LNAME"), ""))), "")'
            ),
            "email": "email_address",
            "phone_e164": _text("merge_fields.PHONE"),
            "marketing_opt_in": Dsl('regex_match(col("status"), "^subscribed$")'),
        },
    },
    key=("id",),
    min_roles=3,
)

CAMPAIGNS = Template(
    name="mailchimp_campaigns",
    version=1,
    description="Mailchimp campaigns: one row per sent e-mail",
    target="email_campaign",
    parser=PARSER,
    stream="campaigns",
    roles=(
        _role("id", required=True),
        _role("send_time", required=True),
        _role("settings.title"),
        _role("settings.subject_line"),
        _role("emails_sent"),
    ),
    fields={
        "email_campaign": {
            "code": "id",
            "name": Dsl(
                'coalesce(nullif(trim(col("settings.title")), ""), col("settings.subject_line"), col("id"))'
            ),
            "subject": "settings.subject_line",
            "sent_at": Dsl('parse_datetime(col("send_time"), "ISO 8601")'),
            "recipients": Dsl('cast(col("emails_sent"), int)'),
        },
    },
    key=("id",),
    min_roles=2,
)

TEMPLATES = (MEMBERS, CAMPAIGNS)
STREAMS = frozenset(t.stream for t in TEMPLATES)
