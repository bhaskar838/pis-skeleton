"""The connector catalog's seeds (P4-T2a, ADR-0128), without a database: the release's own keep to the schema and to
the code they name, the coverage document is what they make, and a seed that breaks a rule is refused by file and
pointer, every problem at once."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from control_api.catalog import CatalogError, Entry, normalise, read, render_coverage
from dcs_cbm.templates import TEMPLATES

ROOT = Path(__file__).resolve().parents[3]
CATALOG = ROOT / "catalog"
COVERAGE_DOC = ROOT / "docs" / "research" / "connector_coverage.md"

GOOD = """\
id: ledgerly
display_name: Ledgerly Books
vendor_url: https://ledgerly.example
aliases: [Ledgerly]
categories: [accounting]
deployment: cloud
channels:
  api:
    connector: null
    auth: [oauth2]
    coverage: PARTIAL
    objects: [invoices, bills]
verified_source: https://ledgerly.example/docs/api
verified_at: 2026-12-20
"""


def catalog_with(tmp_path: Path, **seeds: str) -> Path:
    """A catalog directory with the release's schema and ``seeds`` (file stem → YAML)."""
    (tmp_path / "seed").mkdir(parents=True)
    shutil.copy(CATALOG / "schema.json", tmp_path / "schema.json")
    for stem, body in seeds.items():
        (tmp_path / "seed" / f"{stem}.yaml").write_text(body, encoding="utf-8")
    return tmp_path


def refused(directory: Path) -> list[str]:
    with pytest.raises(CatalogError) as caught:
        read(directory)
    return caught.value.problems


def test_the_releases_seeds_keep_to_the_schema_and_name_what_ships() -> None:
    entries = read(CATALOG)
    assert {"razorpay", "hubspot"} <= {e.id for e in entries}
    connectors = {p.name for p in (ROOT / "connectors").iterdir() if (p / "pyproject.toml").exists()}
    families = {t.parser for t in TEMPLATES if t.parser}
    for entry in entries:
        assert entry.connector is None or entry.connector in connectors, entry.id
        template = entry.doc.get("cbm_template")
        assert template is None or template in families, entry.id


def test_the_coverage_document_is_what_the_seeds_make() -> None:
    """Run ``python scripts/catalog_coverage.py`` after changing a seed."""
    assert COVERAGE_DOC.read_text(encoding="utf-8") == render_coverage(read(CATALOG))


def test_a_good_seed_reads_with_its_evidence_and_names(tmp_path: Path) -> None:
    (entry,) = read(catalog_with(tmp_path, ledgerly=GOOD))
    assert entry.verified and entry.verified_at is not None and entry.verified_at.isoformat() == "2026-12-20"
    assert entry.doc["verified_at"] == "2026-12-20"  # a bare YAML date is read as its text
    assert entry.names() == ["ledgerly books", "ledgerly"]
    assert entry.words() == "ledgerly books ledgerly accounting invoices bills"
    assert entry.coverage == "PARTIAL" and entry.connector is None and len(entry.sha256) == 64
    same = read(
        catalog_with(
            tmp_path / "again", ledgerly=GOOD.replace("aliases: [Ledgerly]", "aliases: [ Ledgerly ]")
        )
    )
    assert same[0].sha256 == entry.sha256  # the hash is of the document, not of how it was written


@pytest.mark.parametrize(
    ("change", "problem"),
    [
        (("coverage: PARTIAL", "coverage: FULL"), None),  # FULL with evidence is fine
        (("verified_at: 2026-12-20", "verified_at: null"), "/verified_at"),  # evidence comes whole
        (
            (
                "verified_source: https://ledgerly.example/docs/api\nverified_at: 2026-12-20",
                "verified_source: null\nverified_at: null",
            ),
            None,
        ),
        (("categories: [accounting]", "categories: [ledgers]"), "/categories/0"),
        (("deployment: cloud", "deployment: mainframe"), "/deployment"),
        (("vendor_url: https://ledgerly.example", "vendor_url: http://ledgerly.example"), "/vendor_url"),
        (("objects: [invoices, bills]", "objects: [Invoices]"), "/channels/api/objects/0"),
        (("    coverage: PARTIAL\n", ""), "/channels/api"),
        (("aliases: [Ledgerly]", "aliases: [Ledgerly]\nowner: someone"), "/: Additional properties"),
        (("verified_at: 2026-12-20", "verified_at: 2026-12-20T10:00:00Z"), "/verified_at"),
    ],
)
def test_a_seed_that_breaks_the_schema_is_refused_by_pointer(
    tmp_path: Path, change: tuple[str, str], problem: str | None
) -> None:
    body = GOOD.replace(*change)
    assert body != GOOD
    directory = catalog_with(tmp_path, ledgerly=body)
    if problem is None:
        assert read(directory)
        return
    problems = refused(directory)
    assert any(p.startswith(f"ledgerly.yaml: {problem}") for p in problems), problems


def test_full_coverage_needs_evidence(tmp_path: Path) -> None:
    body = GOOD.replace("coverage: PARTIAL", "coverage: FULL").replace(
        "verified_source: https://ledgerly.example/docs/api\nverified_at: 2026-12-20",
        "verified_source: null\nverified_at: null",
    )
    assert refused(catalog_with(tmp_path, ledgerly=body))  # never FULL without evidence (plan D11)


def test_every_problem_is_named_at_once(tmp_path: Path) -> None:
    directory = catalog_with(
        tmp_path,
        ledgerly=GOOD,
        other=GOOD,  # an ID that is not its file's name
        books=GOOD.replace("id: ledgerly", "id: books").replace(
            "display_name: Ledgerly Books", "display_name: Books"
        ),
        broken="id: [unclosed\n",
    )
    (directory / "seed" / "notes.txt").write_text("not a seed", encoding="utf-8")
    problems = refused(directory)
    assert "other.yaml: /id: is 'ledgerly', not the file's name" in problems
    assert "broken.yaml: not YAML (ParserError)" in problems
    assert "notes.txt: a seed is a .yaml file" in problems
    # seeds are read in file order: the later of two that share a name is the one refused
    assert "ledgerly.yaml: the name 'ledgerly' is also books's" in problems
    assert len(problems) == 4, problems


@pytest.mark.parametrize(
    ("typed", "compared"),
    [
        ("HubSpot", "hubspot"),
        ("  Zoho   CRM ", "zoho crm"),
        ("QuickBooks-Online", "quickbooks online"),
        ("tally_prime", "tally prime"),
        ("Ｓｈｏｐｉｆｙ", "shopify"),  # full width
        ("Café POS!", "café pos"),
        ("", ""),
    ],
)
def test_names_are_compared_folded(typed: str, compared: str) -> None:
    assert normalise(typed) == compared


def test_the_coverage_document_counts_only_verified_entries(tmp_path: Path) -> None:
    hypothesis = (
        GOOD.replace("id: ledgerly", "id: guessed")
        .replace("Ledgerly", "Guessed")
        .replace(
            "verified_source: https://ledgerly.example/docs/api\nverified_at: 2026-12-20",
            "verified_source: null\nverified_at: null",
        )
    )
    entries = read(catalog_with(tmp_path, ledgerly=GOOD, guessed=hypothesis))
    doc = render_coverage(entries)
    assert "2 systems: 1 verified, 1 hypotheses; 0 with a DCS connector." in doc
    assert "| PARTIAL | 1 | 1 |" in doc
    assert (
        "| Guessed Books (`guessed`) | accounting | cloud | PARTIAL | none | oauth2 | unknown | hypothesis |"
        in doc
    )
    assert "[2026-12-20](https://ledgerly.example/docs/api)" in doc
    assert isinstance(entries[0], Entry)
