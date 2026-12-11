"""What a column holds and whether it is personal data (P2-T1b1, ADR-0053): semantic detectors and the PII class.

**Value detectors** are SQL predicates over a trimmed value (``{v}``), counted in the profile's second pass. A column
gets the first detector, in ``DETECTORS`` order, that at least ``SEMANTIC_SHARE`` of its values pass. Most are
patterns (RE2) with checksums where the identifier has one (GSTIN, Aadhaar's Verhoeff digit). Shapes that many
other columns share (six digits, nine to eighteen digits, codes) count only when the header names them too.

**Header hints** come from the column's name as the file had it: words such as *name*, *address*, *date of birth*,
*Aadhaar* or *diagnosis* mark personal or sensitive data whatever the values look like. Names are metadata: they are
matched as whole words, never as parts of words (*pan* is not in *company*). A text column named by a party alone
(*Customer*, *Client*, *Employee*, *Payee* ...) holds that party's name, a person's as often as a business's, so it
is personal too (ADR-0079); a party's attribute (*Customer ID*, *Client Type*) is not. Headers in other scripts
(*名前*, *नाम*) are read by ``hint_words``. Notes (*Narration*, *Memo*, *Remarks* ...) may name people however short
they are, so they are free text unless the profile finds a few fixed values.

**The PII class** (``dcs_cbm.model.Pii``) is the strictest of what the semantic type, the header and the text say.
It decides masking before any prompt (plan D6, P2-T3b): ``pii`` values are sent as format-preserving tokens,
``sensitive_pii`` values not at all. When unsure the class is the stricter one: free text may name people, so it is
``pii``.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import Any

from dcs_cbm.model import Pii
from dcs_dsl.sql import EMAIL

SEMANTIC_SHARE = 0.9  # of a column's values, for a value detector to name it (dirty rows aside)
CONTAINS_SHARE = 0.01  # of a text column's values holding an e-mail address or a phone number: personal data
ENUM_MAX_VALUES = 20  # at most this many distinct values (the top values cover them all)
ENUM_MIN_REPEATS = 2  # each value on average at least twice
FREE_TEXT_AVG_LENGTH = 30
FREE_TEXT_DISTINCT_SHARE = 0.5
_ORDER = {Pii.NONE: 0, Pii.PII: 1, Pii.SENSITIVE: 2}


# ------------------------------------------------------------------------------------------------ checksums
_ALNUM36 = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"


def _gstin_valid(u: str) -> str:
    """GSTIN's check character (the 15th): a weighted sum of the first fourteen in base 36."""
    code = f"(strpos('{_ALNUM36}', {u}[i + 1]) - 1) * (1 + i % 2)"
    total = f"list_sum(list_transform(range(14), lambda i: ({code}) // 36 + ({code}) % 36))"
    return f"{u}[15] = '{_ALNUM36}'[CAST((36 - {total} % 36) % 36 + 1 AS BIGINT)]"


# Verhoeff's tables (dihedral group D5 and its permutations): Aadhaar's last digit checks the other eleven.
VERHOEFF_D = (
    (0, 1, 2, 3, 4, 5, 6, 7, 8, 9),
    (1, 2, 3, 4, 0, 6, 7, 8, 9, 5),
    (2, 3, 4, 0, 1, 7, 8, 9, 5, 6),
    (3, 4, 0, 1, 2, 8, 9, 5, 6, 7),
    (4, 0, 1, 2, 3, 9, 5, 6, 7, 8),
    (5, 9, 8, 7, 6, 0, 4, 3, 2, 1),
    (6, 5, 9, 8, 7, 1, 0, 4, 3, 2),
    (7, 6, 5, 9, 8, 2, 1, 0, 4, 3),
    (8, 7, 6, 5, 9, 3, 2, 1, 0, 4),
    (9, 8, 7, 6, 5, 4, 3, 2, 1, 0),
)
VERHOEFF_P = (
    (0, 1, 2, 3, 4, 5, 6, 7, 8, 9),
    (1, 5, 7, 6, 2, 8, 3, 0, 9, 4),
    (5, 8, 0, 3, 7, 9, 6, 1, 4, 2),
    (8, 9, 1, 6, 0, 4, 3, 5, 2, 7),
    (9, 4, 5, 3, 1, 2, 6, 8, 7, 0),
    (4, 2, 8, 6, 5, 7, 3, 9, 0, 1),
    (2, 7, 9, 3, 8, 0, 6, 4, 1, 5),
    (7, 0, 4, 2, 1, 5, 3, 9, 6, 8),
)


def _q(text: str) -> str:
    """A SQL string literal."""
    return "'" + text.replace("'", "''") + "'"


def _table(rows: tuple[tuple[int, ...], ...]) -> str:
    return "[" + ", ".join("[" + ", ".join(map(str, r)) + "]" for r in rows) + "]"


def _verhoeff_valid(digits: str, n: int) -> str:
    """The Verhoeff check over ``n`` digits, from the right."""
    digit = f"CAST({digits}[{n} - i] AS INTEGER)"
    steps = f"list_transform(range({n}), lambda i: {_table(VERHOEFF_P)}[i % 8 + 1][{digit} + 1])"
    return f"list_reduce({steps}, lambda c, x: {_table(VERHOEFF_D)}[c + 1][x + 1], 0) = 0"


# ------------------------------------------------------------------------------------------------ headers
def header_words(*names: str | None) -> tuple[str, ...]:
    """A header's words, lower case: camelCase and every non-alphanumeric character split them."""
    words: list[str] = []
    for name in names:
        if name:
            spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", name)
            words += re.findall(r"[a-z0-9]+", spaced.lower())
    return tuple(words)


def hint_words(*names: str | None) -> tuple[str, ...]:
    """``header_words``, then each run of letters with a letter outside ASCII (*名前*, *नाम*, *prénom*), lower case:
    what the header hints read. ``header_words`` alone stays ASCII, as the stored column signatures have it."""
    extra: list[str] = []
    for name in names:
        if name:  # letters and their marks (Devanagari's vowel signs are marks): anything else splits words
            word = "".join(c if unicodedata.category(c)[0] in "LM" else " " for c in name.lower())
            extra += [w for w in word.split() if not w.isascii()]
    return header_words(*names) + tuple(extra)


def has(words: Sequence[str], hints: Iterable[str]) -> bool:
    """A hint of one or more words is there as consecutive whole words."""
    for hint in hints:
        parts = hint.split()
        n = len(parts)
        if any(tuple(words[i : i + n]) == tuple(parts) for i in range(len(words) - n + 1)):
            return True
    return False


NAME_HINTS = (
    "name", "surname", "fullname", "firstname", "lastname", "middlename", "customername", "membername",
    "clientname", "partyname", "studentname", "patientname", "employeename", "contactname", "fathername",
    "mothername", "contact person", "nm", "naam", "nombre", "nom", "prenom", "prénom", "vorname", "nachname",
    "名前", "氏名", "姓名", "名字", "이름", "नाम", "имя", "фамилия", "اسم", "الاسم",
)  # fmt: skip
# a vCard's formatted and structured names, as the whole header ("n" in "Y/N" is not one)
EXACT_NAME_HEADERS = (frozenset({"fn"}), frozenset({"n"}))
# "name" with one of these words names a thing, not a person.
NOT_A_PERSON = (
    "company", "firm", "business", "shop", "store", "product", "item", "plan", "package", "branch", "bank",
    "file", "sheet", "city", "state", "country", "district", "course", "batch", "category", "brand", "scheme",
    "project", "event", "campaign", "org", "organisation", "organization", "group", "school", "college",
    "hospital", "hotel", "venue", "tag", "model", "variant", "style", "colour", "color", "size", "unit", "tax",
    "service", "field", "column", "table", "host", "domain", "team", "department", "dept", "designation", "role",
    "title", "trade", "entity", "stock", "warehouse", "location", "route", "zone",
    "region", "area", "street", "building", "society", "village", "town", "lineitem", "line item",
)  # fmt: skip
# A party alone names it (ADR-0079): its name, a person's as often as a business's.
PARTY_HINTS = (
    "customer", "customers", "client", "clients", "party", "member", "employee", "staff", "payee", "payer",
    "supplier", "vendor", "contact", "owner", "guest", "student", "patient", "buyer", "seller", "consignee",
    "consignor", "debtor", "creditor", "dbtr", "cdtr", "beneficiary", "agent", "salesperson", "sales person",
    "salesman", "sales rep", "bill to", "ship to", "sold to", "particulars", "partyledgername", "ledgername",
    "trdnm", "kunde", "kunden", "cliente", "顧客", "客户", "ग्राहक",
    # people by their role
    "assignee", "reporter", "assigned to", "created by", "updated by", "modified by", "approved by", "prepared by",
    "entered by", "handled by", "attended by", "trainer", "coach", "instructor", "doctor", "teacher", "manager",
    "watcher", "watchers", "influencer",
)  # fmt: skip
# Notes may name people ("owner: Ramesh ji", a bank memo's payer) unless they are a few fixed values (ADR-0079).
NOTE_HINTS = (
    "narration", "memo", "note", "notes", "remark", "remarks", "comment", "comments", "description", "desc",
    "details", "summary", "subject", "message", "ustrd", "remittance", "feedback", "review", "instructions",
    "observation", "observations", "टिप्पणी", "bemerkung", "notiz", "commentaire", "nota", "notas", "comentario",
)  # fmt: skip
NOT_NOTES = ("id", "code", "no", "number", "type", "category", "status", "date", "time", "count", "length")
# ... unless the header names one of the party's attributes, or a business.
NOT_A_PARTY_NAME = (
    *NOT_A_PERSON,
    "id", "code", "no", "number", "num", "nr", "ref", "key", "uuid", "type", "class", "segment", "tier", "status",
    "stage", "level", "since", "date", "time", "year", "month", "day", "count", "total", "amount", "balance",
    "value", "price", "rate", "qty", "quantity", "share", "score", "rating", "phone", "mobile", "tel", "email",
    "mail", "gstin", "gst", "pan", "vat", "address", "pin", "pincode", "zip", "postcode", "age", "gender", "sex",
    "dob", "note", "notes", "remark", "remarks", "comment", "comments", "feedback", "source", "channel",
    "currency", "terms", "limit", "discount", "percent", "pct", "flag", "active", "url", "web", "website",
    "account", "acct", "a", "c", "ni",
)  # fmt: skip
ADDRESS_HINTS = ("address", "addr", "street", "locality", "landmark", "house no", "flat no", "door no")
NOT_POSTAL = ("email", "mail", "ip", "web", "url", "mac", "wallet")  # "e-mail address", "IP address"
DOB_HINTS = ("dob", "date of birth", "birth date", "birthdate", "birthday", "d o b")
SENSITIVE_ID_HINTS = (
    "aadhaar", "aadhar", "adhaar", "aadhaar no", "uidai", "passport", "voter id", "epic no", "driving licence",
    "driving license", "pan", "pan no", "pan number", "pan card", "ssn", "national insurance", "nino", "ni",
)  # fmt: skip
BANK_ACCOUNT_HINTS = (
    "account number", "account no", "acc no", "acct no", "acno", "accno", "accountno", "a c no", "a c number",
    "bank account", "iban",
)  # fmt: skip
HEALTH_HINTS = (
    "diagnosis", "disease", "medical", "health", "blood group", "allergy", "allergies", "prescription", "symptom",
    "symptoms", "illness", "ailment", "medication", "medicine", "hiv", "pregnancy", "pregnant", "disability",
)  # fmt: skip
PIN_HINTS = ("pin", "pincode", "pin code", "postal", "postcode", "post code", "zip", "zipcode")
INVOICE_HINTS = (
    "invoice", "invoiceno", "inv", "invno", "bill no", "bill number", "billno", "voucher", "vch", "receipt", "challan",
    "order no", "order number", "order id", "orderno", "orderid",
)  # fmt: skip
SKU_HINTS = (
    "sku", "item code", "product code", "item no", "part no", "part number", "article", "style code", "model no",
    "barcode", "ean", "upc",
)  # fmt: skip


def _person_name(words: Sequence[str]) -> bool:
    return (has(words, NAME_HINTS) and not has(words, NOT_A_PERSON)) or frozenset(words) in EXACT_NAME_HEADERS


def _party_name(words: Sequence[str]) -> bool:
    return has(words, PARTY_HINTS) and not has(words, NOT_A_PARTY_NAME)


def _postal_address(words: Sequence[str]) -> bool:
    return has(words, ADDRESS_HINTS) and not has(words, NOT_POSTAL)


@dataclass(frozen=True)
class HeaderHint:
    semantic: str
    pii: Pii
    matches: Callable[[Sequence[str]], bool]
    types: frozenset[str] | None = None  # the profile types it names; None: any


TEXT = frozenset({"text"})


HEADER_HINTS: tuple[HeaderHint, ...] = (
    HeaderHint("health", Pii.SENSITIVE, lambda w: has(w, HEALTH_HINTS)),
    HeaderHint("bank_account", Pii.SENSITIVE, lambda w: has(w, BANK_ACCOUNT_HINTS)),
    HeaderHint("sensitive_identifier", Pii.SENSITIVE, lambda w: has(w, SENSITIVE_ID_HINTS)),
    HeaderHint("date_of_birth", Pii.PII, lambda w: has(w, DOB_HINTS)),
    HeaderHint("address", Pii.PII, _postal_address),
    HeaderHint("person_name", Pii.PII, _person_name),
    HeaderHint("party_name", Pii.PII, _party_name, TEXT),  # a "Customer" of numbers holds the customers' IDs
)


def header_hint(words: Sequence[str], inferred_type: str = "text") -> HeaderHint | None:
    return next(
        (h for h in HEADER_HINTS if (h.types is None or inferred_type in h.types) and h.matches(words)), None
    )


# ------------------------------------------------------------------------------------------------ values
@dataclass(frozen=True)
class Detector:
    semantic: str  # the CBM's semantic vocabulary where it has the word (email, phone, pin_code, url)
    pii: Pii
    sql: str  # over {v}, the trimmed value
    header: tuple[str, ...] = ()  # when set, the header must name it too

    def predicate(self, v: str) -> str:
        return self.sql.replace("{v}", v)


_U = "upper({v})"
_DIGITS = "regexp_replace({v}, '[ -]', '', 'g')"
_PHONE = "regexp_replace(replace({v}, '(0)', ''), '[ ()./-]', '', 'g')"
# A code: letters and digits in groups, with at least one digit (INV/2023-24/0012, TSH-RED-42).
_CODE = (
    "(length({v}) <= 40 AND regexp_full_match(upper({v}), '[A-Z0-9]+([-/_. ][A-Z0-9]+)*') "
    "AND regexp_matches({v}, '[0-9]'))"
)
GSTIN_RE = "[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]"
PAN_RE = "[A-Z]{3}[ABCFGHJLPT][A-Z][0-9]{4}[A-Z]"  # the fourth letter: the holder (P person, C company ...)
IFSC_RE = "[A-Z]{4}0[A-Z0-9]{6}"
UUID_RE = "[{]?[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}[}]?"
URL_RE = "(https?://|www[.])[^[:space:]]+"
_OCTET = "(25[0-5]|2[0-4][0-9]|1[0-9]{2}|[1-9]?[0-9])"
_HEX4 = "[0-9a-f]{1,4}"
IP_RE = (
    f"({_OCTET}[.]){{3}}{_OCTET}"  # IPv4
    f"|({_HEX4}:){{7}}{_HEX4}"  # IPv6, full
    f"|({_HEX4}(:{_HEX4})*)?::({_HEX4}(:{_HEX4})*)?"  # IPv6 with "::"
)
# ISO 4217 (2025), as written: upper case only, so "top" and "all" stay words.
_CURRENCY_CODES = (
    "AED AFN ALL AMD AOA ARS AUD AWG AZN BAM BBD BDT BGN BHD BIF BMD BND BOB BRL BSD BTN BWP BYN BZD CAD CDF CHF "
    "CLP CNY COP CRC CUP CVE CZK DJF DKK DOP DZD EGP ERN ETB EUR FJD FKP GBP GEL GHS GIP GMD GNF GTQ GYD HKD HNL "
    "HTG HUF IDR ILS INR IQD IRR ISK JMD JOD JPY KES KGS KHR KMF KPW KRW KWD KYD KZT LAK LBP LKR LRD LSL LYD MAD "
    "MDL MGA MKD MMK MNT MOP MRU MUR MVR MWK MXN MYR MZN NAD NGN NIO NOK NPR NZD OMR PAB PEN PGK PHP PKR PLN PYG "
    "QAR RON RSD RUB RWF SAR SBD SCR SDG SEK SGD SHP SLE SOS SRD SSP STN SVC SYP SZL THB TJS TMT TND TOP TRY TTD "
    "TWD TZS UAH UGX USD UYU UZS VES VND VUV WST XAF XCD XCG XOF XPF YER ZAR ZMW ZWG"
)
CURRENCY_CODE_RE = _CURRENCY_CODES.replace(" ", "|")
AADHAAR_RE = "[2-9][0-9]{3}[ -]?[0-9]{4}[ -]?[0-9]{4}"
# E.164 or 00-international; an Indian mobile (+91, 91 or 0 before it); a national number after a trunk 0.
PHONE_RE = "([+]|00)[1-9][0-9]{7,14}|(91|0)?[6-9][0-9]{9}|0[1-9][0-9]{8,11}"
INVOICE_PREFIX_RE = "(INV|INVOICE|BILL|RCPT|VCH)[-/_. ]?[0-9A-Z/_. -]*[0-9]"
# Inside free text: an e-mail address, or a phone number standing on its own.
EMAIL_INSIDE = "[a-z0-9._%+'-]+@[a-z0-9-]+([.][a-z0-9-]+)*[.][a-z]{2,}"
PHONE_INSIDE = "(^|[^0-9])([+][1-9][0-9 ]{7,16}[0-9]|[6-9][0-9]{9})([^0-9]|$)"

DETECTORS: tuple[Detector, ...] = (
    Detector(
        "gstin",
        Pii.PII,  # a proprietor's GSTIN carries their PAN
        f"CASE WHEN regexp_full_match({_U}, {_q(GSTIN_RE)}) THEN {_gstin_valid(_U)} ELSE false END",
    ),
    Detector("pan", Pii.SENSITIVE, f"regexp_full_match({_U}, {_q(PAN_RE)})"),
    Detector("ifsc", Pii.NONE, f"regexp_full_match({_U}, {_q(IFSC_RE)})"),
    Detector("uuid", Pii.NONE, f"regexp_full_match(lower({{v}}), {_q(UUID_RE)})"),
    Detector("email", Pii.PII, f"regexp_full_match(lower({{v}}), {_q(EMAIL)})"),
    Detector("url", Pii.NONE, f"regexp_full_match(lower({{v}}), {_q(URL_RE)})"),
    Detector("ip_address", Pii.PII, f"regexp_full_match(lower({{v}}), {_q(IP_RE)})"),  # an online identifier
    Detector("currency_code", Pii.NONE, f"regexp_full_match({{v}}, {_q(CURRENCY_CODE_RE)})"),
    Detector(
        "aadhaar",
        Pii.SENSITIVE,
        f"CASE WHEN regexp_full_match({{v}}, {_q(AADHAAR_RE)}) THEN {_verhoeff_valid(_DIGITS, 12)} ELSE false END",
    ),
    Detector("bank_account", Pii.SENSITIVE, "regexp_full_match({v}, '[0-9]{9,18}')", BANK_ACCOUNT_HINTS),
    Detector("pin_code", Pii.NONE, "regexp_full_match({v}, '[1-9][0-9]{2} ?[0-9]{3}')", PIN_HINTS),
    Detector("phone", Pii.PII, f"regexp_full_match({_PHONE}, {_q(PHONE_RE)})"),
    Detector("invoice_no", Pii.NONE, f"regexp_full_match({_U}, {_q(INVOICE_PREFIX_RE)})"),
    Detector("invoice_no", Pii.NONE, _CODE, INVOICE_HINTS),
    Detector("sku", Pii.NONE, _CODE, SKU_HINTS),
)
CONTAINS = f"(regexp_matches(lower({{v}}), {_q(EMAIL_INSIDE)}) OR regexp_matches({{v}}, {_q(PHONE_INSIDE)}))"
SEMANTIC_TYPES = frozenset({"integer", "text"})  # the profile types the value detectors look at


def detectors_for(inferred_type: str, words: Sequence[str]) -> list[Detector]:
    """The detectors that may name a column of this type and header."""
    if inferred_type not in SEMANTIC_TYPES:
        return []
    return [d for d in DETECTORS if not d.header or has(words, d.header)]


# ------------------------------------------------------------------------------------------------ decisions
def stricter(a: Pii, b: Pii) -> Pii:
    return a if _ORDER[a] >= _ORDER[b] else b


@dataclass(frozen=True)
class Semantics:
    semantic: dict[str, Any] | None  # {"type", "by", "share"?}
    pii: dict[str, Any]  # {"class", "because"}


def decide(
    inferred_type: str,
    words: Sequence[str],
    stats: dict[str, Any],
    present: int,
    distinct: int,
    shares: dict[str, float],
    contains: float,
) -> Semantics:
    """A column's semantic type and PII class from its profile, its header and the detectors' shares (by
    semantic: the best share among detectors of that type)."""
    semantic: dict[str, Any] | None = None
    pii, because = Pii.NONE, "no personal data found"
    found = next(
        (d for d in detectors_for(inferred_type, words) if shares.get(d.semantic, 0) >= SEMANTIC_SHARE), None
    )
    if found is not None:
        semantic = {"type": found.semantic, "by": "values", "share": round(shares[found.semantic], 4)}
        pii, because = found.pii, f"values: {found.semantic}"
    hint = header_hint(words, inferred_type)
    if hint is not None:
        if semantic is None:
            semantic = {"type": hint.semantic, "by": "header"}
        if _ORDER[hint.pii] > _ORDER[pii]:
            pii, because = hint.pii, f"header: {hint.semantic}"
    if semantic is None and inferred_type == "text" and present:
        semantic = _enum_or_free_text(stats, present, distinct)
        if semantic is None and has(words, NOTE_HINTS) and not has(words, NOT_NOTES):
            semantic = {
                "type": "free_text",
                "by": "header",
            }  # notes, short or long, unless a few fixed values
        if semantic is not None and semantic["type"] == "free_text" and _ORDER[pii] < _ORDER[Pii.PII]:
            pii, because = Pii.PII, "free text may name people"
    if inferred_type == "text" and present and contains >= CONTAINS_SHARE and _ORDER[pii] < _ORDER[Pii.PII]:
        pii, because = Pii.PII, "values contain e-mail addresses or phone numbers"
    return Semantics(semantic, {"class": pii.value, "because": because})


def from_header(inferred_type: str, words: Sequence[str], semantic: str | None) -> tuple[str, Pii] | None:
    """What a header alone says about a profiled column whose semantic type is ``semantic``: a hint's semantic type
    and class, or free text for notes that are not a few fixed values. The mapping worker reads every stored profile
    through it (ADR-0079), so a header rule added after a profile was made applies to that profile too."""
    hint = header_hint(words, inferred_type)
    if hint is not None:
        return hint.semantic, hint.pii
    if inferred_type == "text" and semantic is None and has(words, NOTE_HINTS) and not has(words, NOT_NOTES):
        return "free_text", Pii.PII
    return None


def _enum_or_free_text(stats: dict[str, Any], present: int, distinct: int) -> dict[str, Any] | None:
    top = stats.get("top_values") or []
    covered = sum(int(t["count"]) for t in top)
    if covered == present and len(top) <= ENUM_MAX_VALUES and present >= ENUM_MIN_REPEATS * len(top):
        return {"type": "enum", "by": "values"}
    avg = float(stats.get("avg_length") or 0)
    if avg >= FREE_TEXT_AVG_LENGTH and distinct >= FREE_TEXT_DISTINCT_SHARE * present:
        return {"type": "free_text", "by": "values"}
    return None
