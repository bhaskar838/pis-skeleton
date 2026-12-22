"""Klaviyo's stream (P4-T7l, ADR-0142): its profiles map with no model (plan D9).

Bound to the connector (parser ``klaviyo``) and the ``profiles`` stream, the template reads the columns Bronze writes
from the profiles' attributes, which the connector writes beside each profile's ID. A profile is a person: e-mail,
phone (E.164 as Klaviyo keeps it), first and last names; any of them may be empty. Consent lives in Klaviyo's
subscriptions, which this stream does not read: it stays unknown here.
"""

from __future__ import annotations

from dcs_cbm.templates.format import Dsl, Role, Template, normalise

PARSER = "klaviyo"


def _role(name: str, *, required: bool = False) -> Role:
    """A profile's attribute, by its Bronze column's name."""
    return Role(name, (normalise(name),), required)


PROFILES = Template(
    name="klaviyo_profiles",
    version=1,
    description="Klaviyo profiles: one row per person",
    target="person",
    parser=PARSER,
    stream="profiles",
    roles=(
        _role("id", required=True),
        _role("updated", required=True),
        _role("email"),
        _role("phone_number"),
        _role("first_name"),
        _role("last_name"),
    ),
    fields={
        "person": {
            "code": "id",
            "first_name": "first_name",
            "last_name": "last_name",
            "full_name": Dsl(
                'nullif(trim(concat(coalesce(col("first_name"), ""), " ", coalesce(col("last_name"), ""))), "")'
            ),
            "email": "email",
            "phone_e164": "phone_number",
        },
    },
    key=("id",),
    min_roles=3,
)

TEMPLATES = (PROFILES,)
STREAMS = frozenset(t.stream for t in TEMPLATES)
