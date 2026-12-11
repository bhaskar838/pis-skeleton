"""Masking and the prompt scanner (D6, ADR-0055): tokens, what each PII class sends, values found inside other
values, cutting, and the gateway that masks samples and refuses a prompt the scanner stops."""

from __future__ import annotations

import json
import logging
import re
import uuid
from decimal import Decimal

import pytest
import yaml

from dcs_model_gateway import (
    Ask,
    ModelGateway,
    PromptError,
    PromptLeakError,
    PromptRegistry,
    Samples,
)
from dcs_model_gateway.masking import (
    MAX_LENGTH,
    MAX_VALUES,
    SAMPLES,
    STAND_IN_DOMAIN,
    WITHHELD,
    Masker,
    mask,
    scan,
    verhoeff_valid,
)
from dcs_model_gateway.providers import FakeProvider
from dcs_model_gateway.registry import builtin, parse
from dcs_model_gateway.testing import FixedPolicy, ListMeter
from dcs_model_gateway.types import Price, Route

KEY = bytes(range(32))
OTHER = bytes(range(1, 33))
ORG = uuid.UUID("00000000-0000-4000-8000-000000000001")
ROUTE = Route("zai.glm-5", "ap-south-1", Price(Decimal("1.20"), Decimal("3.84")))


def aadhaar(prefix: str = "23412341234") -> str:
    """A twelve-digit number with a valid Verhoeff check digit."""
    return next(prefix + d for d in "0123456789" if verhoeff_valid(prefix + d))


# ------------------------------------------------------------------------------------------------ tokens
def test_tokens_are_the_tenants_own() -> None:
    masker = Masker(KEY)
    token = masker.token("email", " asha.patel@gmail.com ")
    assert re.fullmatch(rf"email_[0-9a-f]{{4}}@{re.escape(STAND_IN_DOMAIN)}", token)
    assert masker.token("email", "asha.patel@gmail.com") == token  # the same value, the same token
    assert Masker(OTHER).token("email", "asha.patel@gmail.com") != token  # another tenant's key, another
    assert masker.token("person_name", "Asha Patel").startswith("name_")
    # a party's name (ADR-0079) is a person's token: one name, one token, in a "Name" or a "Customer" column
    assert masker.token("party_name", "Asha Patel") == masker.token("person_name", "Asha Patel")
    assert masker.token("address", "12 MG Road").startswith("address_")
    assert masker.token("gstin", "27ABCPD1234E1Z5").startswith("gstin_")
    assert masker.token("ip_address", "10.0.0.12").startswith("ip_")
    assert masker.token("free_text", "anything").startswith("text_")
    assert masker.token(None, "anything").startswith("text_")
    with pytest.raises(ValueError, match="16 bytes"):
        Masker(b"short")


def test_phone_numbers_keep_their_layout_not_their_digits() -> None:
    masker = Masker(KEY)
    token = masker.phone("+91 98765 43210")
    assert re.fullmatch(r"\+91 XXXXX X[0-9]{4}", token) and not token.endswith("3210")
    assert re.fullmatch(r"XXXXXX[0-9]{4}", masker.phone("9876543210"))
    assert masker.phone("12") == "XX"  # too short for the key's digits
    assert masker.token("phone", "+91 98765 43210") == token
    assert masker.token("phone", "call Ravi").startswith("text_")  # letters: not a layout to keep


def test_dates_of_birth_keep_their_layout() -> None:
    masker = Masker(KEY)
    assert masker.token("date_of_birth", "1987-03-14") == "9999-99-99"
    assert masker.token("date_of_birth", "14 March 1987").startswith("text_")


@pytest.mark.parametrize(
    ("text", "kind", "masked"),
    [
        ("mail asha@gmail.com today", "email", re.compile(r"mail email_[0-9a-f]{4}@example\.invalid today")),
        ("GSTIN 27ABCPD1234E1Z5.", "gstin", re.compile(r"GSTIN gstin_[0-9a-f]{4}\.")),
        ("PAN abcpd1234e ok", "pan", re.compile(r"PAN \[pan\] ok")),
        ("call 98765 43210", "phone", re.compile(r"call XXXXX X[0-9]{4}")),
        ("call 09876543210", "phone", re.compile(r"call XXXXXXX[0-9]{4}")),
        ("whatsapp +44 20 7946 0958", "phone", re.compile(r"whatsapp \+44 XX XXXX [0-9]{4}")),
        (f"uid {aadhaar()}", "aadhaar", re.compile(r"uid \[aadhaar\]")),
        ("from 192.168.1.20.", "ip_address", re.compile(r"from ip_[0-9a-f]{4}\.")),
    ],
)
def test_personal_data_inside_a_value_is_replaced(text: str, kind: str, masked: re.Pattern[str]) -> None:
    assert scan(text) == (kind,)
    out = Masker(KEY).inside(text)
    assert masked.fullmatch(out), out
    assert scan(out) == ()


@pytest.mark.parametrize(
    "text",
    [
        "INV/2024-25/0012",
        "1,00,000.50",
        "version 1.2.3",
        "12/03/2024",
        "order 123456789",  # nine digits: not a mobile number
        "23412341234 9",
        aadhaar()[:-1] + str((int(aadhaar()[-1]) + 1) % 10),  # the check digit is wrong
        f"email_1a2b@{STAND_IN_DOMAIN}",
        "+91 XXXXX X4821",
    ],
)
def test_what_is_not_personal_data(text: str) -> None:
    assert scan(text) == ()
    assert Masker(KEY).inside(text) == text


# ------------------------------------------------------------------------------------------------ samples
def shown(samples: dict[str, Samples], key: bytes = KEY) -> dict[str, list[str] | str]:
    out: dict[str, list[str] | str] = json.loads(mask(samples, key).text)
    return out


def test_each_class_sends_what_it_may() -> None:
    masker = Masker(KEY)
    samples = {
        "pan_no": Samples("sensitive_pii", "pan", ("ABCPD1234E", "BCDPE2345F")),
        "name": Samples("pii", "person_name", ("Asha Patel", "Ravi Kumar")),
        "dob": Samples("pii", "date_of_birth", ("1987-03-14", "1990-11-02")),
        "plan": Samples("none", "enum", ("Gold", "Silver")),
        "note": Samples("none", None, ("Paid by asha patel, PAN ABCPD1234E", "no PAN: bcdpe2345f")),
    }
    out = shown(samples)
    assert out["pan_no"] == WITHHELD
    assert out["name"] == [
        masker.token("person_name", "Asha Patel"),
        masker.token("person_name", "Ravi Kumar"),
    ]
    assert out["dob"] == ["9999-99-99"]  # one shape, once
    assert out["plan"] == ["Gold", "Silver"]
    name = masker.token("person_name", "Asha Patel")
    assert out["note"] == [
        f"Paid by {name}, PAN [withheld]",
        "no PAN: [withheld]",
    ]  # found by value, any case
    masked = mask(samples, KEY)
    assert scan(masked.text, masked.known) == ()
    assert "Asha Patel" not in repr(masked) and "ABCPD1234E" not in repr(samples)


def test_known_values_skip_short_ones_and_repeated_headers() -> None:
    samples = {
        "name": Samples("pii", "person_name", ("Li", "Name", "Asha Patel")),
        "note": Samples("none", None, ("Li and Name and Asha Patel",)),
    }
    masked = mask(samples, KEY)
    assert masked.known == ("Asha Patel",)  # "Li" is too short, "Name" is the column's own header
    assert json.loads(masked.text)["note"] == [
        f"Li and Name and {Masker(KEY).token('person_name', 'Asha Patel')}"
    ]


def test_values_are_capped_cut_and_escaped() -> None:
    many = tuple(f"v{i}" for i in range(MAX_VALUES + 5))
    long = "x" * (MAX_LENGTH - 10) + " asha@gmail.com and more"
    out = shown({"many": Samples("none", values=many), "long": Samples("none", values=(long, "<draft>"))})
    assert out["many"] == list(many[:MAX_VALUES])
    cut, tag = out["long"]
    assert cut == "x" * (MAX_LENGTH - 10) + "…"  # the e-mail token would be cut: it is left out whole
    assert tag == "<draft>"
    assert "<" not in mask({"long": Samples("none", values=("<draft>",))}, KEY).text


# ------------------------------------------------------------------------------------------------ the scanner
def test_the_scanner_names_kinds_never_values() -> None:
    text = f"asha@gmail.com, 98765 43210, {aadhaar()} and Asha Patel"
    assert scan(text, ["Asha Patel"]) == ("aadhaar", "email", "known_value", "phone")
    assert scan("asha patel", ["Asha Patel"]) == ()  # as written
    assert scan("Asha Patelson", ["Asha Patel"]) == ()  # standing on its own
    assert scan("Ram", ["Ram"]) == ()  # too short to look for


# ------------------------------------------------------------------------------------------------ the gateway
PEEK = {
    "task": "peek",
    "version": 1,
    "description": "Name the table.",
    "max_output_tokens": 64,
    "temperature": 0,
    "inputs": ["table", SAMPLES],
    "system": "You name tables.",
    "user": "Table: ${table}\nValues: ${samples}",
    "schema": {"type": "object", "required": ["kind"], "properties": {"kind": {"type": "string"}}},
}


def peek_gateway(fake: FakeProvider, meter: ListMeter) -> ModelGateway:
    prompts = PromptRegistry([parse("peek@v1.yaml", yaml.safe_dump(PEEK)), builtin().get("ping")])
    return ModelGateway(fake, FixedPolicy(), meter, prompts)


async def test_the_gateway_masks_samples(meter: ListMeter) -> None:
    fake = FakeProvider.answering({"kind": "members"})
    samples = {
        "email": Samples("pii", "email", ("asha.patel@gmail.com",)),
        "plan": Samples("none", "enum", ("Gold",)),
    }
    await peek_gateway(fake, meter).ask(
        Ask(ORG, "peek", {"table": "members"}, ROUTE, samples=samples, mask_key=KEY)
    )
    [request] = fake.requests
    assert "asha.patel" not in request.user and '"plan":["Gold"]' in request.user
    assert Masker(KEY).token("email", "asha.patel@gmail.com") in request.user
    assert "asha" not in repr(Ask(ORG, "peek", {}, ROUTE, samples=samples, mask_key=KEY))
    assert "mask_key" not in repr(Ask(ORG, "peek", {}, ROUTE, samples=samples, mask_key=KEY))


@pytest.mark.parametrize(
    ("task", "inputs", "extra", "message"),
    [
        ("peek", {"table": "t"}, {"mask_key": KEY}, "give Ask.samples and the tenant's mask key"),
        ("peek", {"table": "t"}, {"samples": {}}, "give Ask.samples and the tenant's mask key"),
        ("peek", {"table": "t", SAMPLES: "raw"}, {"samples": {}, "mask_key": KEY}, "go in Ask.samples"),
        (
            "ping",
            {"word": "kiwi"},
            {"samples": {"c": Samples("none", values=("x",))}},
            "shows no sample values",
        ),
    ],
)
async def test_samples_only_where_the_prompt_shows_them(
    meter: ListMeter, task: str, inputs: dict[str, str], extra: dict[str, object], message: str
) -> None:
    fake = FakeProvider.answering({"kind": "x"})
    with pytest.raises(PromptError, match=message):
        await peek_gateway(fake, meter).ask(Ask(ORG, task, inputs, ROUTE, **extra))  # type: ignore[arg-type]
    assert fake.requests == []


async def test_a_prompt_with_personal_data_is_not_sent(
    meter: ListMeter, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger="dcs_model_gateway")
    fake = FakeProvider.answering({"status": "ok", "echo": "x"})
    with pytest.raises(PromptLeakError) as caught:
        await peek_gateway(fake, meter).ask(Ask(ORG, "ping", {"word": "asha.patel@gmail.com"}, ROUTE))
    assert caught.value.kinds == ("email",) and "asha" not in str(caught.value)
    assert fake.requests == [] and meter.calls == []  # nothing sent, nothing to meter
    assert [r.getMessage() for r in caplog.records] == ["prompt withheld"]
    assert all("asha" not in str(r.__dict__) for r in caplog.records)

    samples = {"name": Samples("pii", "person_name", ("Asha Patel",))}
    with pytest.raises(PromptLeakError, match="known_value"):  # a header that is a customer's name
        await peek_gateway(fake, meter).ask(Ask(ORG, "peek", {"table": "Asha Patel"}, ROUTE, samples=samples,
                                                mask_key=KEY))  # fmt: skip
