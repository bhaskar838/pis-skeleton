"""The generator: committed outputs match the models, migrations only ever add, and breaking changes are refused."""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
from typing import Annotated, Any, Literal
from uuid import UUID

import pytest

from dcs_cbm import codegen as cg
from dcs_cbm import model as m
from dcs_cbm.entities import CBM
from dcs_cbm.model import Cbm, CbmError, CoreEntity, Domain, EntityKind, Pii, build
from dcs_contracts.cbm_field_dictionary import dictionary_errors

ROOT = Path(__file__).resolve().parents[4]
DIM = EntityKind.DIMENSION
TODAY = dt.date(2026, 12, 8)


def widget(
    *,
    kind: EntityKind = DIM,
    code_pii: Pii = Pii.NONE,
    name_pii: Pii = Pii.PII,
    code_as_int: bool = False,
    levels: tuple[str, ...] = ("low", "high"),
    extra: bool = False,
    drop_code: bool = False,
) -> Cbm:
    """One test entity, ``widget``, in the variant a test needs."""
    annotations: dict[str, Any] = {
        "name": Annotated[str | None, m.text("Name.", pii=name_pii)],
        "code": Annotated[int | None, m.integer("Code.")]
        if code_as_int
        else Annotated[str | None, m.text("Code.", pii=code_pii)],
        "level": Annotated[Literal[levels] | None, m.enum("Level.")],
    }
    if drop_code:
        del annotations["code"]
    if extra:
        annotations["size"] = Annotated[int | None, m.integer("Size.")]
        annotations["note"] = Annotated[str | None, m.text("Note.", pii=Pii.PII)]
        annotations["parent_id"] = Annotated[UUID | None, m.ref("widget", "Parent.")]
    namespace = {"__annotations__": annotations, **dict.fromkeys(annotations)}
    cls = type("Widget", (CoreEntity,), namespace)
    m.entity("widget", domain=Domain.GENERIC, kind=kind, label="Widget", description="A widget.")(cls)
    return build([cls])


def lock_for(cbm: Cbm, revision: str = "0001", base: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"lock_version": cg.LOCK_VERSION, "revision": revision, **cg.desired_state(cbm, base)}


def plan(cbm: Cbm, lock: dict[str, Any] | None) -> cg.Plan:
    return cg.diff(cbm, lock, cg.desired_state(cbm, lock))


def breaking(cbm: Cbm, lock: dict[str, Any]) -> list[str]:
    with pytest.raises(CbmError) as err:
        plan(cbm, lock)
    assert err.value.problems[-1] == "breaking changes need core_v2 and an ADR (SPEC §6.3)"
    return err.value.problems[:-1]


# ------------------------------------------------------------------------------------------------ committed files


def test_the_committed_files_match_the_models() -> None:
    assert cg.run(CBM, ROOT, check=True) == ["CBM generated files are up to date"]
    lock = cg.read_lock()
    assert lock is not None and lock["revision"] == "0018"
    assert cg.lock_matches(lock, cg.desired_state(CBM, lock))
    assert plan(CBM, lock).empty


def test_the_dictionary_follows_its_contract() -> None:
    doc = cg.field_dictionary(CBM, "0018")
    assert dictionary_errors(doc) == []
    assert doc["schema_revision"] == "0018" and doc["cbm_version"] == "1.0"
    assert len(doc["entities"]) == 73 and {e["domain"] for e in doc["entities"]} == {d.value for d in Domain}
    assert [f["name"] for f in doc["common_fields"]] == ["src_created_at", "src_updated_at", "is_deleted"]
    membership = next(e for e in doc["entities"] if e["name"] == "membership")
    fee = next(f for f in membership["fields"] if f["name"] == "fee_minor")
    assert fee["type"] == "money" and fee["columns"] == ["fee_minor", "fee_base_minor"] and fee["needed"]
    person_id = next(f for f in membership["fields"] if f["name"] == "person_id")
    assert person_id["ref"] == "person"
    identifier = next(e for e in doc["entities"] if e["name"] == "identifier")
    secret = next(f for f in identifier["fields"] if f["name"] == "secret_value")
    assert secret["pii"] == "sensitive_pii" and secret["columns"] == [
        "secret_value_enc",
        "secret_value_hmac",
        "secret_value_hint",
    ]
    address = next(e for e in doc["entities"] if e["name"] == "address")
    latitude = next(f for f in address["fields"] if f["name"] == "latitude")
    assert (latitude["precision"], latitude["scale"]) == (9, 6)


def test_the_typescript_types() -> None:
    ts = cg.typescript(CBM, "0018")
    assert 'export const CBM_SCHEMA_REVISION = "0018";' in ts
    assert (
        'export type CbmEntityName = "party" | "person" | "identifier" | "address" | "location" | "membership" |'
        in ts
    )
    assert (
        '| "custom_entity_def" | "custom_entity_row" | "document" | "search_performance_daily" | "cost_centre";'
        in ts
    )
    assert "export interface MembershipRow {" in ts
    assert "  fee_minor: number | null;" in ts
    assert "  source_refs: SourceRef[];" in ts
    assert "  attributes: Record<string, unknown>;" in ts
    assert "  is_current: boolean;" in ts
    assert '  type: "b2b" | "b2c" | "vendor" | "both" | "other" | null;' in ts
    assert "secret_value_enc" not in ts and "secret_value_hmac" not in ts
    assert "  secret_value_hint: string | null;" in ts
    assert 'ref: "person"' in ts


def test_views_never_carry_personal_data() -> None:
    lock = cg.read_lock()
    assert lock is not None
    for entity in CBM.entities:
        view = lock["entities"][entity.table]["view"]
        assert view[:4] == ["id", "src_created_at", "src_updated_at", "dq_score"]
        for name in view[4:]:
            col = entity.column(name)
            assert col.pii is Pii.NONE and col.origin != "common", name
    assert "name" not in lock["entities"]["party"]["view"]
    assert "value" not in lock["entities"]["identifier"]["view"]


# ------------------------------------------------------------------------------------------------ diffs


def test_a_new_entity_creates_its_table_quarantine_and_view() -> None:
    p = plan(widget(), None)
    assert p.summary == ["new entities: widget"]
    assert p.upgrade[0].startswith("CREATE TABLE core.widget (")
    assert "    PRIMARY KEY (id, valid_from)" in p.upgrade[0]
    assert "CREATE UNIQUE INDEX widget_current_uq ON core.widget (id) WHERE is_current" in p.upgrade
    assert any(s.startswith("CREATE TABLE core_quarantine.widget (") for s in p.upgrade)
    assert p.upgrade[-1].startswith("CREATE OR REPLACE VIEW engine_api_v1.widget AS")
    assert "WHERE is_current AND NOT is_deleted" in p.upgrade[-1]
    assert p.downgrade == [
        "DROP VIEW IF EXISTS engine_api_v1.widget",
        "DROP TABLE IF EXISTS core_quarantine.widget",
        "DROP TABLE IF EXISTS core.widget",
    ]


def test_a_fact_has_a_plain_key_and_no_current_filter() -> None:
    p = plan(widget(kind=EntityKind.FACT), None)
    assert "    PRIMARY KEY (id)" in p.upgrade[0]
    assert not any("current_uq" in s for s in p.upgrade)
    assert p.upgrade[-1].endswith("WHERE NOT is_deleted")


def test_new_fields_are_added_and_appended_to_the_view() -> None:
    lock = lock_for(widget())
    p = plan(widget(extra=True, levels=("low", "high", "mid")), lock)
    assert p.upgrade[:2] == [
        "ALTER TABLE core.widget DROP CONSTRAINT widget_level_check",
        "ALTER TABLE core.widget ADD CONSTRAINT widget_level_check CHECK (level IN ('low', 'high', 'mid'))",
    ]
    assert "ALTER TABLE core.widget ADD COLUMN size bigint" in p.upgrade
    assert "ALTER TABLE core.widget ADD COLUMN note text" in p.upgrade
    assert "ALTER TABLE core.widget ADD COLUMN parent_id uuid" in p.upgrade
    assert "CREATE INDEX widget_parent_id_idx ON core.widget (parent_id)" in p.upgrade
    view = p.upgrade[-1]
    assert view.startswith("CREATE OR REPLACE VIEW engine_api_v1.widget AS")
    assert view.index("level") < view.index("size") < view.index("parent_id") and "note" not in view
    assert p.summary == [
        "widget.level: new values mid",
        "widget.size: new column",
        "widget.note: new column",
        "widget.parent_id: new column",
    ]
    assert p.downgrade[0] == "DROP VIEW IF EXISTS engine_api_v1.widget"
    assert p.downgrade[1:3] == [
        "ALTER TABLE core.widget DROP CONSTRAINT widget_level_check",
        "ALTER TABLE core.widget ADD CONSTRAINT widget_level_check CHECK (level IN ('low', 'high'))",
    ]
    assert p.downgrade[3:6] == [
        "ALTER TABLE core.widget DROP COLUMN IF EXISTS parent_id",
        "ALTER TABLE core.widget DROP COLUMN IF EXISTS note",
        "ALTER TABLE core.widget DROP COLUMN IF EXISTS size",
    ]
    assert (
        p.downgrade[6].startswith("CREATE OR REPLACE VIEW engine_api_v1.widget AS")
        and "size" not in p.downgrade[6]
    )


def test_a_personal_field_does_not_touch_the_view() -> None:
    old = widget()
    lock = lock_for(old)
    cls = old.entities[0].model
    annotations = dict(cls.__annotations__) | {"note": Annotated[str | None, m.text("Note.", pii=Pii.PII)]}
    new_cls = type("Widget", (CoreEntity,), {"__annotations__": annotations, **dict.fromkeys(annotations)})
    m.entity("widget", domain=Domain.GENERIC, kind=DIM, label="Widget", description="A widget.")(new_cls)
    p = plan(build([new_cls]), lock)
    assert p.upgrade == ["ALTER TABLE core.widget ADD COLUMN note text"]
    assert p.downgrade == ["ALTER TABLE core.widget DROP COLUMN IF EXISTS note"]


def test_a_field_that_stops_being_personal_joins_the_end_of_the_view() -> None:
    lock = lock_for(widget())
    p = plan(widget(name_pii=Pii.NONE), lock)
    assert p.upgrade == [p.upgrade[0]]
    assert p.upgrade[0].rstrip().split("\n")[-3:] == [
        "    name",
        "FROM core.widget",
        "WHERE is_current AND NOT is_deleted",
    ]


@pytest.mark.parametrize(
    ("cbm", "problem"),
    [
        (widget(drop_code=True), "widget.code: removed or renamed"),
        (widget(code_as_int=True), "widget.code: type changes from 'text' to 'bigint'"),
        (widget(levels=("low",)), "widget.level: the check changes and does not only add enum values"),
        (widget(kind=EntityKind.FACT), "widget: kind changes from dimension to fact"),
    ],
)
def test_breaking_changes_are_refused(cbm: Cbm, problem: str) -> None:
    assert problem in breaking(cbm, lock_for(widget()))


def test_a_view_column_cannot_become_personal() -> None:
    lock = lock_for(widget())
    assert breaking(widget(code_pii=Pii.PII), lock) == ["widget.code: would leave engine_api_v1"]
    assert not cg.lock_matches(lock, cg.desired_state(widget(code_pii=Pii.PII), lock))


def test_lock_edits_that_only_a_hand_migration_can_follow() -> None:
    lock = lock_for(widget())
    lock["quarantine"] = lock["quarantine"][:-1]
    cols = lock["entities"]["widget"]["columns"]
    lock["entities"]["widget"]["columns"] = [c for c in cols if c["name"] != "tps_version"]
    code = next(c for c in cols if c["name"] == "code")
    code["default"] = "''"
    country = {"name": "batch_id", "type": "uuid", "not_null": True, "check": "true"}
    lock["entities"]["widget"]["columns"] = [
        c if c["name"] != "batch_id" else country for c in lock["entities"]["widget"]["columns"]
    ]
    lock["entities"]["gadget"] = lock["entities"]["widget"]
    found = breaking(widget(), lock)
    assert "the core_quarantine layout changed: write that migration by hand and update the lock" in found
    assert "gadget: removed or renamed" in found
    assert "widget.code: default changes from \"''\" to None" in found
    assert "widget.batch_id: the check changes and does not only add enum values" in found
    assert "widget.tps_version: a new column must allow empty values or have a default" in found


# ------------------------------------------------------------------------------------------------ migrations and runs


def test_statements_render_as_ruff_stable_python() -> None:
    assert cg._statement("DROP VIEW x") == '    op.execute("DROP VIEW x")'
    assert cg._statement('DROP TABLE core."order"').startswith(
        '    op.execute(\n        """\n        DROP TABLE'
    )
    long = "CREATE INDEX " + "x" * 120
    assert cg._statement(long).endswith('\n        """\n    )')
    assert (
        cg._statement("A\n\nB") == '    op.execute(\n        """\n        A\n\n        B\n        """\n    )'
    )
    with pytest.raises(ValueError, match="backslashes"):
        cg._statement("SELECT '\\d'")


def test_latest_revision(tmp_path: Path) -> None:
    assert cg.latest_revision(tmp_path) == 0
    (tmp_path / "0007_x.py").write_text("")
    (tmp_path / "notes.py").write_text("")
    assert cg.latest_revision(tmp_path) == 7
    assert cg.latest_revision() >= 4


def _files(tmp_path: Path) -> dict[str, Path]:
    versions = tmp_path / "versions"
    versions.mkdir()
    (versions / "0003_documents.py").write_text("")
    return {
        "lock_file": tmp_path / "lock.json",
        "dictionary_file": tmp_path / "dictionary.json",
        "versions": versions,
    }


def test_a_full_run_in_a_scratch_tree(tmp_path: Path) -> None:
    files = _files(tmp_path)
    root = tmp_path / "repo"
    with pytest.raises(SystemExit, match="the CBM models changed"):
        cg.run(widget(), root, **files)  # type: ignore[arg-type]

    report = cg.run(widget(), root, migration="widget_v1", today=TODAY, **files)  # type: ignore[arg-type]
    assert report[0].startswith("wrote 0004_widget_v1.py and the lock (")
    text = (files["versions"] / "0004_widget_v1.py").read_text(encoding="utf-8")
    compile(text, "0004_widget_v1.py", "exec")
    assert 'revision = "0004"\ndown_revision = "0003"' in text
    assert "Create Date: 2026-12-08" in text
    assert "* new entities: widget" in text
    lock = json.loads(files["lock_file"].read_text(encoding="utf-8"))
    assert lock["revision"] == "0004"
    assert json.loads(files["dictionary_file"].read_text(encoding="utf-8"))["schema_revision"] == "0004"
    assert (root / cg.TS_FILE).read_text(encoding="utf-8").startswith("// Generated by")

    assert cg.run(widget(), root, check=True, **files) == ["CBM generated files are up to date"]  # type: ignore[arg-type]
    again = cg.run(widget(), root, migration="again", **files)  # type: ignore[arg-type]
    assert again == [
        "the model matches the lock: no migration needed",
        "unchanged dictionary.json",
        "unchanged cbm.ts",
    ]

    (root / cg.TS_FILE).write_text("// edited\n", encoding="utf-8")
    with pytest.raises(SystemExit, match="generated CBM files are stale"):
        cg.run(widget(), root, check=True, **files)  # type: ignore[arg-type]
    assert cg.run(widget(), root, **files) == ["unchanged dictionary.json", "wrote cbm.ts"]  # type: ignore[arg-type]

    report = cg.run(widget(extra=True), root, migration="widget_more", today=TODAY, **files)  # type: ignore[arg-type]
    assert report[0].startswith("wrote 0005_widget_more.py")
    text = (files["versions"] / "0005_widget_more.py").read_text(encoding="utf-8")
    compile(text, "0005_widget_more.py", "exec")
    assert "* widget.size: new column" in text and 'down_revision = "0004"' in text


def test_an_empty_model_without_a_lock(tmp_path: Path) -> None:
    files = _files(tmp_path)
    with pytest.raises(SystemExit, match="no schema lock"):
        cg.run(Cbm(()), tmp_path, migration="nothing", **files)  # type: ignore[arg-type]


def test_the_command_line(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    assert cg.main(["--check", "--root", str(ROOT)]) == 0
    assert capsys.readouterr().out == "CBM generated files are up to date\n"
    with pytest.raises(SystemExit):
        cg.main(["--migration", "Bad-Slug"])
    assert "the slug is lower snake case" in capsys.readouterr().err

    def broken(*_: object, **__: object) -> list[str]:
        raise CbmError(["party.x: broken"])

    monkeypatch.setattr(cg, "run", broken)
    assert cg.main([]) == 1
    assert capsys.readouterr().err == "party.x: broken\n"
