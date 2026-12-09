"""Party domain (SPEC §6.3): who the business deals with, the people at them, their identifiers and addresses."""

from __future__ import annotations

import datetime as dt
import decimal as dec
from typing import Annotated, Literal
from uuid import UUID

from dcs_cbm import model as m
from dcs_cbm.model import CoreEntity, Domain, EntityKind, Pii

DIM = EntityKind.DIMENSION


@m.entity(
    "party",
    domain=Domain.PARTY,
    kind=DIM,
    label="Party",
    description="A customer, vendor or other counterparty: a company, or the account of an individual customer.",
    synonyms=(
        "customer",
        "client",
        "account",
        "vendor",
        "supplier",
        "party",
        "debtor",
        "creditor",
        "grahak",
        "ledger",
    ),
)
class Party(CoreEntity):
    name: Annotated[
        str | None,
        m.text(
            "The name the business uses for the party.",
            synonyms=(
                "customer name",
                "client name",
                "party name",
                "party_name",
                "account name",
                "company name",
                "vendor name",
                "supplier name",
                "ledger name",
                "firm name",
                "business name",
                "grahak ka naam",
            ),
            pii=Pii.PII,
            needed=True,
            semantic="org_name",
        ),
    ] = None
    legal_name: Annotated[
        str | None,
        m.text(
            "The registered legal name, when it differs from the name.",
            synonyms=("legal name", "registered name", "legal entity", "trade name"),
            pii=Pii.PII,
            semantic="org_name",
        ),
    ] = None
    code: Annotated[
        str | None,
        m.text(
            "The party's code or number in the source system.",
            synonyms=(
                "customer id",
                "customer code",
                "party code",
                "account code",
                "cust code",
                "vendor code",
            ),
        ),
    ] = None
    type: Annotated[
        Literal["b2b", "b2c", "vendor", "both", "other"] | None,
        m.enum(
            "Business customer, individual customer, vendor, or both customer and vendor.",
            synonyms=("customer type", "party type", "account type", "category"),
            needed=True,
        ),
    ] = None
    segment: Annotated[
        str | None,
        m.text(
            "The business's own grouping of the party.",
            synonyms=("segment", "tier", "customer group", "class"),
        ),
    ] = None
    industry: Annotated[
        str | None,
        m.text("The party's industry or line of business.", synonyms=("industry", "sector", "vertical")),
    ] = None
    lifecycle_stage: Annotated[
        Literal["prospect", "active", "inactive", "churned", "other"] | None,
        m.enum(
            "Where the relationship stands.",
            synonyms=("status", "stage", "lifecycle", "customer status"),
            needed=True,
        ),
    ] = None
    first_seen_at: Annotated[
        dt.datetime | None,
        m.timestamp(
            "When the party first appeared in the business's records.",
            synonyms=("customer since", "created on", "registration date", "first order date", "since"),
            needed=True,
        ),
    ] = None
    email: Annotated[
        str | None,
        m.text(
            "Main e-mail address.",
            synonyms=("email", "e-mail", "email id", "mail id", "email address"),
            pii=Pii.PII,
            semantic="email",
        ),
    ] = None
    phone_e164: Annotated[
        str | None,
        m.text(
            "Main phone number in E.164 form: + and the country code, then the number, digits only.",
            synonyms=("phone", "mobile", "mobile no", "contact no", "phone number", "whatsapp", "mob"),
            pii=Pii.PII,
            semantic="phone",
        ),
    ] = None
    website: Annotated[
        str | None,
        m.text("Website address.", synonyms=("website", "url", "web", "site"), semantic="url"),
    ] = None
    country_code: Annotated[
        str | None,
        m.country("Country of the party.", synonyms=("country",)),
    ] = None
    owner_employee_id: Annotated[
        UUID | None,
        m.ref(
            "employee",
            "The employee who looks after the party.",
            synonyms=("account manager", "owner", "relationship manager", "sales rep", "assigned to"),
            needed=True,
        ),
    ] = None


@m.entity(
    "person",
    domain=Domain.PARTY,
    kind=DIM,
    label="Person",
    description="An individual: a contact at a company, a customer, a member, a student or a patient.",
    synonyms=("contact", "member", "individual", "student", "patient", "lead contact"),
)
class Person(CoreEntity):
    party_id: Annotated[
        UUID | None,
        m.ref("party", "The party the person belongs to, or the account that represents them as a customer."),
    ] = None
    full_name: Annotated[
        str | None,
        m.text(
            "The person's full name.",
            synonyms=(
                "name",
                "full name",
                "member name",
                "contact name",
                "customer name",
                "student name",
                "naam",
            ),
            pii=Pii.PII,
            needed=True,
            semantic="person_name",
        ),
    ] = None
    first_name: Annotated[
        str | None,
        m.text(
            "Given name.", synonyms=("first name", "given name", "fname"), pii=Pii.PII, semantic="person_name"
        ),
    ] = None
    last_name: Annotated[
        str | None,
        m.text(
            "Family name.",
            synonyms=("last name", "surname", "family name", "lname"),
            pii=Pii.PII,
            semantic="person_name",
        ),
    ] = None
    email: Annotated[
        str | None,
        m.text(
            "E-mail address.",
            synonyms=("email", "e-mail", "email id", "mail id"),
            pii=Pii.PII,
            needed=True,
            semantic="email",
        ),
    ] = None
    phone_e164: Annotated[
        str | None,
        m.text(
            "Phone number in E.164 form: + and the country code, then the number, digits only.",
            synonyms=("phone", "mobile", "mobile no", "contact no", "whatsapp", "mob", "cell"),
            pii=Pii.PII,
            needed=True,
            semantic="phone",
        ),
    ] = None
    gender: Annotated[
        Literal["female", "male", "other", "undisclosed"] | None,
        m.enum("Gender as recorded by the business.", synonyms=("gender", "sex"), pii=Pii.PII),
    ] = None
    date_of_birth: Annotated[
        dt.date | None,
        m.date(
            "Date of birth.",
            synonyms=("dob", "date of birth", "birth date", "birthday", "janam tithi"),
            pii=Pii.PII,
            semantic="date_of_birth",
        ),
    ] = None
    job_title: Annotated[
        str | None,
        m.text(
            "Job title or role at their organisation.", synonyms=("designation", "title", "job title", "role")
        ),
    ] = None
    code: Annotated[
        str | None,
        m.text(
            "The person's number in the source system.",
            synonyms=("contact id", "member id", "student id", "patient id", "customer id"),
        ),
    ] = None
    marketing_opt_in: Annotated[
        bool | None,
        m.boolean(
            "Agreed to receive marketing messages.",
            synonyms=("opt in", "marketing consent", "subscribed", "dnd"),
        ),
    ] = None


@m.entity(
    "identifier",
    domain=Domain.PARTY,
    kind=DIM,
    label="Identifier",
    description=(
        "A registration number or external ID of a party or person: GSTIN, PAN, VAT, CIN, bank account, "
        "or another system's ID."
    ),
    synonyms=("gstin", "pan", "vat number", "tax id", "registration number", "external id"),
)
class Identifier(CoreEntity):
    party_id: Annotated[UUID | None, m.ref("party", "The party the identifier belongs to.")] = None
    person_id: Annotated[UUID | None, m.ref("person", "The person the identifier belongs to.")] = None
    scheme: Annotated[
        Literal["gstin", "pan", "tan", "cin", "vat", "aadhaar", "bank_account", "external", "other"] | None,
        m.enum(
            "What kind of identifier it is.",
            synonyms=("id type", "document type", "identifier type"),
            required=True,
        ),
    ] = None
    value: Annotated[
        str | None,
        m.text(
            "The identifier as written, for schemes that are not sensitive (GSTIN, TAN, CIN, VAT, external IDs).",
            synonyms=("gstin", "gst no", "gst number", "vat no", "cin", "tan", "external id", "number"),
            pii=Pii.PII,
            semantic="identifier",
        ),
    ] = None
    secret_value: Annotated[
        str | None,
        m.secret(
            "A sensitive identifier: PAN, Aadhaar-like numbers and bank account numbers.",
            synonyms=("pan", "pan no", "aadhaar", "aadhar no", "account number", "bank account no", "a/c no"),
            semantic="sensitive_identifier",
        ),
    ] = None
    issuer: Annotated[
        str | None,
        m.text(
            "Who issued it: the bank's IFSC for a bank account, or the system an external ID comes from.",
            synonyms=("ifsc", "ifsc code", "bank", "issued by", "system"),
        ),
    ] = None
    country_code: Annotated[str | None, m.country("Country that issued the identifier.")] = None
    is_primary: Annotated[
        bool | None,
        m.boolean("The main identifier of its scheme for its owner.", synonyms=("primary", "default")),
    ] = None


@m.entity(
    "address",
    domain=Domain.PARTY,
    kind=DIM,
    label="Address",
    description="A postal address of a party, a person or a location.",
    synonyms=("address", "billing address", "shipping address", "pata"),
)
class Address(CoreEntity):
    party_id: Annotated[UUID | None, m.ref("party", "The party at this address.")] = None
    person_id: Annotated[UUID | None, m.ref("person", "The person at this address.")] = None
    location_id: Annotated[UUID | None, m.ref("location", "The business location at this address.")] = None
    kind: Annotated[
        Literal["billing", "shipping", "registered", "home", "work", "site", "other"] | None,
        m.enum("What the address is used for.", synonyms=("address type", "type")),
    ] = None
    full_address: Annotated[
        str | None,
        m.text(
            "The whole address in one piece, as the source wrote it.",
            synonyms=("address", "full address", "pata", "postal address"),
            pii=Pii.PII,
            semantic="address",
        ),
    ] = None
    line1: Annotated[
        str | None,
        m.text("First address line.", synonyms=("address line 1", "street", "house no"), pii=Pii.PII),
    ] = None
    line2: Annotated[
        str | None,
        m.text(
            "Second address line.", synonyms=("address line 2", "area", "locality", "landmark"), pii=Pii.PII
        ),
    ] = None
    city: Annotated[
        str | None,
        m.text("City or town.", synonyms=("city", "town", "shahar"), needed=True, semantic="city"),
    ] = None
    district: Annotated[str | None, m.text("District.", synonyms=("district", "zila"))] = None
    state: Annotated[
        str | None,
        m.text("State or province.", synonyms=("state", "province", "region"), needed=True, semantic="state"),
    ] = None
    state_code: Annotated[
        str | None,
        m.text(
            "State code (the two-digit GST state code in India).", synonyms=("state code", "gst state code")
        ),
    ] = None
    postal_code: Annotated[
        str | None,
        m.text(
            "PIN or postal code.",
            synonyms=("pin", "pincode", "pin code", "zip", "postcode"),
            semantic="pin_code",
        ),
    ] = None
    country_code: Annotated[str | None, m.country("Country.", synonyms=("country",))] = None
    latitude: Annotated[
        dec.Decimal | None,
        m.decimal("Latitude in degrees.", precision=9, scale=6, synonyms=("lat", "latitude"), pii=Pii.PII),
    ] = None
    longitude: Annotated[
        dec.Decimal | None,
        m.decimal(
            "Longitude in degrees.", precision=9, scale=6, synonyms=("lng", "lon", "longitude"), pii=Pii.PII
        ),
    ] = None
    is_primary: Annotated[
        bool | None,
        m.boolean("The main address of its kind for its owner.", synonyms=("primary", "default")),
    ] = None


@m.entity(
    "party_person_role",
    domain=Domain.PARTY,
    kind=DIM,
    label="Party contact role",
    description="A person's role at a party: owner, buyer, accountant, the contact for billing or delivery.",
    synonyms=("contact role", "contacts", "key contact", "relationship"),
)
class PartyPersonRole(CoreEntity):
    party_id: Annotated[UUID | None, m.ref("party", "The party.", needed=True, required=True)] = None
    person_id: Annotated[UUID | None, m.ref("person", "The person.", needed=True, required=True)] = None
    role: Annotated[
        str | None,
        m.text(
            "The person's role at the party.",
            synonyms=("role", "designation", "contact type", "relation", "position"),
            needed=True,
        ),
    ] = None
    is_primary: Annotated[
        bool | None,
        m.boolean("The party's main contact.", synonyms=("primary", "main contact", "primary contact")),
    ] = None
    started_on: Annotated[dt.date | None, m.date("When the role began.", synonyms=("since", "from"))] = None
    ended_on: Annotated[dt.date | None, m.date("When the role ended.", synonyms=("until", "to"))] = None
