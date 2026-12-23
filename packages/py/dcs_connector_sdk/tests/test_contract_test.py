"""The connector contract suite finds what breaks it (P4-T11, ADR-0149): each case, on a connector made to fail it."""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, ClassVar

import pytest
import requests

from dcs_connector_sdk import contract_test
from dcs_connector_sdk.contract_test import Finding, run
from dcs_connector_sdk.drive import DriveConnector, Pick, RemoteFile
from dcs_connector_sdk.rest import RestConnector, RestStream
from dcs_connector_sdk.state import StreamState
from dcs_connector_sdk.testing import replay_session
from dcs_connector_sdk.types import CheckResult, Event, ResolvedConfig, StreamDescriptor, StreamSelection

NOW = datetime(2026, 3, 10, tzinfo=UTC)
CFG = ResolvedConfig({}, "api_key", {"api_key": "cassette-key"})
HEADERS = {"Authorization": "Bearer cassette-key"}
SPEC: dict[str, Any] = {
    "connector_spec_version": "1.0",
    "connector": "fake",
    "version": "1.0.0",
    "auth": [{"type": "api_key", "fields": [{"name": "api_key", "title": "Key", "secret": True}]}],
    "config_schema": {"type": "object", "properties": {}, "required": [], "additionalProperties": False},
    "streams": [
        {"name": "items", "title": "Items", "primary_key": ["id"], "cursor_field": None, "default": True}
    ],
    "rate_limit": {"strategy": "header_retry_after", "default_rps": 5, "burst": 10, "scope": "credential"},
}


class Fake(RestConnector):
    id = "fake"
    version = "1.0.0"
    BASE_URL = "https://api.fake.test"
    START_SETTING = None
    CHECK: ClassVar[tuple[str, Mapping[str, str]]] = ("/me", {})
    SPEC_DOC = SPEC
    STREAMS: ClassVar[Mapping[str, RestStream]] = {"items": RestStream("/items", "items", "single_page")}

    def auth(self, cfg: ResolvedConfig) -> None:
        return None

    def headers(self, cfg: ResolvedConfig) -> dict[str, str]:
        return {"Authorization": f"Bearer {cfg.credentials.get('api_key', '')}"}


def tape(*interactions: dict[str, Any], connector: str = "fake") -> dict[str, Any]:
    return {
        "cassette_version": 1,
        "connector": connector,
        "synthetic": True,
        "reference": "https://example.com/api",
        "interactions": list(interactions),
    }


def get(path: str, status: int = 200, **answer: Any) -> dict[str, Any]:
    response = {"status": status, **(answer or {"json": {}})}
    return {"request": {"method": "GET", "path": path, "headers": HEADERS}, "response": response}


CHECK = tape(get("/me", json={"id": "me"}))
ITEMS = tape(get("/items", json={"items": [{"id": "a", "name": "A"}, {"id": "b", "name": "B"}]}))


def tapes(tmp_path: Path, **files: dict[str, Any]) -> Path:
    tmp_path.mkdir(parents=True, exist_ok=True)
    for name, doc in files.items():
        (tmp_path / f"{name}.json").write_text(json.dumps(doc), encoding="utf-8")
    return tmp_path


def cases(found: list[Finding]) -> list[tuple[str, str | None]]:
    return [(f.case, f.stream) for f in found]


def test_a_connector_that_keeps_the_contract_has_no_finding(tmp_path: Path) -> None:
    assert run(Fake, CFG, tapes(tmp_path, check=CHECK, items=ITEMS), now=NOW) == []
    assert contract_test.CASES[0] == "spec" and "manifest" in contract_test.CASES


def test_a_spec_that_does_not_keep_to_v1_stops_the_suite(tmp_path: Path) -> None:
    class Broken(Fake):
        SPEC_DOC: ClassVar[dict[str, Any]] = {**SPEC, "streams": []}

    assert cases(run(Broken, CFG, tmp_path, now=NOW)) == [("spec", None)]


def test_a_check_without_its_cassette_or_failing_on_it_is_found(tmp_path: Path) -> None:
    found = run(Fake, CFG, tapes(tmp_path, items=ITEMS), now=NOW)
    assert ("check", None) in cases(found) and "no check.json" in found[0].detail
    refused = tape(get("/me", 401))
    found = run(Fake, CFG, tapes(tmp_path, check=refused), now=NOW)
    assert found[0].detail == "the check failed on its cassette (unauthorized)"


def test_a_refused_check_must_fail_with_a_reason_never_raise(tmp_path: Path) -> None:
    class Raising(Fake):
        def check(self, cfg: ResolvedConfig) -> CheckResult:
            if isinstance(self.session.get_adapter("https://x"), contract_test._Answer):
                raise RuntimeError
            return super().check(cfg)

    class Pleased(Fake):
        def check(self, cfg: ResolvedConfig) -> CheckResult:
            return CheckResult(True)

    folder = tapes(tmp_path, check=CHECK, items=ITEMS)
    assert [f.detail for f in run(Raising, CFG, folder, now=NOW)] == ["a refused check raised RuntimeError"]
    assert [f.detail for f in run(Pleased, CFG, folder, now=NOW)] == [
        "a refused check answered ok=True, reason=None"
    ]


def test_discover_must_be_the_specs_streams(tmp_path: Path) -> None:
    class Wandering(Fake):
        def discover(self, cfg: ResolvedConfig) -> list[StreamDescriptor]:
            return [StreamDescriptor("other", "Other", ("id",), None, False)]

    assert cases(run(Wandering, CFG, tapes(tmp_path, check=CHECK, items=ITEMS), now=NOW)) == [
        ("discover", None)
    ]


def test_a_stream_without_its_cassette_failing_or_stopping_early_is_found(tmp_path: Path) -> None:
    assert ("read", "items") in cases(run(Fake, CFG, tapes(tmp_path, check=CHECK), now=NOW))
    failing = tape(get("/items", 500))
    found = run(Fake, CFG, tapes(tmp_path, check=CHECK, items=failing), now=NOW)
    assert found[0] == Finding("read", "items", "the read failed (vendor_error)")
    extra = tape(*ITEMS["interactions"], get("/items/more"))
    found = run(Fake, CFG, tapes(tmp_path, check=CHECK, items=extra), now=NOW)
    assert Finding("read", "items", "the read stopped before its last page (1 not asked)") in found


def test_no_record_or_a_missing_primary_key_is_found(tmp_path: Path) -> None:
    empty = tape(get("/items", json={"items": []}))
    found = run(Fake, CFG, tapes(tmp_path, check=CHECK, items=empty), now=NOW)
    assert Finding("read", "items", "the read kept no record") in found
    keyless = tape(get("/items", json={"items": [{"name": "A"}, {"id": None}, {"id": "c"}]}))
    found = run(Fake, CFG, tapes(tmp_path, check=CHECK, items=keyless), now=NOW)
    assert Finding("read", "items", "2 primary key values missing") in found


def test_a_cursor_moving_back_is_found() -> None:
    back = [StreamState("2026-03-02"), StreamState("2026-03-01")]
    assert contract_test._backwards(back)
    assert not contract_test._backwards(
        [StreamState("2026-03-01"), StreamState(None), StreamState("2026-03-02")]
    )
    assert not contract_test._backwards(
        [StreamState(5), StreamState("2026-03-01")]
    )  # not comparable: not judged
    assert contract_test._value({"a": {"b": 1}}, "a.b") == 1 and contract_test._value({"a": 1}, "a.b") is None


def test_a_checkpoint_moving_the_cursor_back_fails_the_read(tmp_path: Path) -> None:
    from dcs_connector_sdk.types import RecordBatch, StateCheckpoint

    class Rewinding(Fake):
        def read(self, cfg: ResolvedConfig, streams: Any, state: Any) -> Iterator[Event]:
            self.session.get(f"{self.BASE_URL}/items", headers=self.headers(cfg)).raise_for_status()
            yield RecordBatch("items", ({"id": "a"},), None)
            yield StateCheckpoint("items", StreamState("2026-03-02"))
            yield StateCheckpoint("items", StreamState("2026-03-01"))

    found = run(Rewinding, CFG, tapes(tmp_path, check=CHECK, items=ITEMS), now=NOW)
    assert Finding("read", "items", "a checkpoint moved the cursor back") in found


def test_a_first_429_or_503_must_be_tried_again(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def no_retry(cassettes: Any, status: int) -> requests.Session:
        session, replay = replay_session(*cassettes, attempts=1)
        for prefix in ("https://", "http://"):
            session.mount(prefix, contract_test._FirstAnswered(replay, status))
        return session

    monkeypatch.setattr(contract_test, "_flaky", no_retry)
    found = run(Fake, CFG, tapes(tmp_path, check=CHECK, items=ITEMS), now=NOW)
    assert cases(found) == [("retry_429", "items"), ("retry_5xx", "items")]

    one = tapes(tmp_path / "one", items=tape(get("/items", json={"items": [{"id": "a"}]})))

    def fewer(cassettes: Any, status: int) -> requests.Session:
        return replay_session(contract_test.load(one / "items.json"), attempts=1)[0]

    monkeypatch.setattr(contract_test, "_flaky", fewer)
    found = run(Fake, CFG, tapes(tmp_path, check=CHECK, items=ITEMS), now=NOW)
    assert [f.detail for f in found] == [
        "after a first answer of 429 the read kept 1 records",
        "after a first answer of 503 the read kept 1 records",
    ]

    def missing(cassettes: Any, status: int) -> requests.Session:
        return replay_session(contract_test.load(tmp_path / "check.json"), attempts=1)[0]

    monkeypatch.setattr(contract_test, "_flaky", missing)
    found = run(Fake, CFG, tapes(tmp_path, check=CHECK, items=ITEMS), now=NOW)
    assert [f.detail for f in found] == [
        "after a first answer of 429 the read raised CassetteMissError",
        "after a first answer of 503 the read raised CassetteMissError",
    ]


def test_a_read_that_asks_what_its_cassette_lacks_is_a_finding(tmp_path: Path) -> None:
    elsewhere = tape(get("/other", json={"items": []}))
    found = run(Fake, CFG, tapes(tmp_path, check=CHECK, items=elsewhere), now=NOW)
    assert Finding("read", "items", "the read raised CassetteMissError") in found


def test_a_401_must_fail_the_read_as_unauthorized(tmp_path: Path) -> None:
    class Forbidding(Fake):
        def reason_for(self, response: requests.Response) -> Any:
            return "forbidden" if response.status_code == 401 else super().reason_for(response)

    class Crashing(Fake):
        def read(self, cfg: ResolvedConfig, streams: Any, state: Any) -> Iterator[Event]:
            if isinstance(self.session.get_adapter("https://x"), contract_test._Answer):
                raise RuntimeError
            yield from super().read(cfg, streams, state)

    class Ignoring(Fake):
        def read(self, cfg: ResolvedConfig, streams: Any, state: Any) -> Iterator[Event]:
            if isinstance(self.session.get_adapter("https://x"), contract_test._Answer):
                return
            yield from super().read(cfg, streams, state)

    folder = tapes(tmp_path, check=CHECK, items=ITEMS)
    assert [f.detail for f in run(Forbidding, CFG, folder, now=NOW) if f.case == "unauthorized"] == [
        "a 401 was read as forbidden"
    ]
    assert [f.detail for f in run(Crashing, CFG, folder, now=NOW)] == ["a 401 raised RuntimeError"]
    assert [f.detail for f in run(Ignoring, CFG, folder, now=NOW)] == ["a 401 did not fail the read"]


def test_a_manifest_that_does_not_keep_to_its_contract_is_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dcs_contracts.manifest import ManifestError

    def refuse(**kwargs: Any) -> None:
        raise ManifestError(["/streams: broken"])

    monkeypatch.setattr(contract_test, "api_manifest", refuse)
    found = run(Fake, CFG, tapes(tmp_path, check=CHECK, items=ITEMS), now=NOW)
    assert found == [
        Finding("manifest", None, "the batch's manifest does not keep to its contract (ManifestError)")
    ]


class FakeDrive(DriveConnector):
    id = "fake_drive"
    version = "1.0.0"
    BASE_URL = "https://drive.fake.test"
    CHECK: ClassVar[tuple[str, Mapping[str, str]]] = ("/me", {})
    SPEC_DOC: ClassVar[dict[str, Any]] = {
        **SPEC,
        "connector": "fake_drive",
        "auth": [{"type": "oauth2", "provider": "google"}],
        "streams": [{**SPEC["streams"][0], "name": "files", "title": "Picked files"}],
    }

    def stat(self, cfg: ResolvedConfig, pick: Pick) -> RemoteFile:
        body = self.call(cfg, "GET", f"/files/{pick.id}").json()
        return RemoteFile(pick.id, pick.name, str(body.get("version", "")), None, None)

    def download_request(self, cfg: ResolvedConfig, file: RemoteFile) -> tuple[str, str, Mapping[str, Any]]:
        return "GET", f"/files/{file.id}/content", {}


DRIVE_CFG = ResolvedConfig(
    {"files": [{"id": "a", "name": "a.csv"}]}, "oauth2", {"access_token": "cassette-key"}
)
DRIVE_FILES = tape(
    get("/files/a", json={"version": "7"}), get("/files/a/content", body="x,y\n1,2\n"), connector="fake_drive"
)
DRIVE_CHECK = tape(get("/me", json={"id": "me"}), connector="fake_drive")


def test_a_drive_is_judged_by_its_picks(tmp_path: Path) -> None:
    folder = tapes(tmp_path, check=DRIVE_CHECK, files=DRIVE_FILES)
    assert run(FakeDrive, DRIVE_CFG, folder, now=NOW) == []
    assert cases(
        run(
            FakeDrive,
            DRIVE_CFG,
            tapes(tmp_path / "x" if (tmp_path / "x").mkdir() is None else tmp_path, check=DRIVE_CHECK),
            now=NOW,
        )
    ) == [("read", "files")]


def test_a_drive_that_cannot_fetch_or_misreads_a_refusal_is_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gone = tape(get("/files/a", 404), connector="fake_drive")
    found = run(FakeDrive, DRIVE_CFG, tapes(tmp_path, check=DRIVE_CHECK, files=gone), now=NOW)
    assert Finding("read", "files", "a pick could not be fetched (not_found)") in found
    blank = tape(get("/files/a", json={}), get("/files/a/content", body=""), connector="fake_drive")
    found = run(FakeDrive, DRIVE_CFG, tapes(tmp_path, check=DRIVE_CHECK, files=blank), now=NOW)
    assert Finding("read", "files", "a pick has no version or no bytes") in found

    class Lenient(FakeDrive):
        def stat(self, cfg: ResolvedConfig, pick: Pick) -> RemoteFile:
            if isinstance(self.session.get_adapter("https://x"), contract_test._Answer):
                return RemoteFile(pick.id, pick.name, "v", None, None)
            return super().stat(cfg, pick)

    class Forbidding(FakeDrive):
        def reason_for(self, response: requests.Response) -> Any:
            return "forbidden"

    folder = tapes(tmp_path, check=DRIVE_CHECK, files=DRIVE_FILES)
    assert [f.detail for f in run(Lenient, DRIVE_CFG, folder, now=NOW)] == ["a 401 did not fail the stat"]
    assert "a 401 was read as forbidden" in [f.detail for f in run(Forbidding, DRIVE_CFG, folder, now=NOW)]

    def no_retry(cassettes: Any, status: int) -> requests.Session:
        session, replay = replay_session(*cassettes, attempts=1)
        for prefix in ("https://", "http://"):
            session.mount(prefix, contract_test._FirstAnswered(replay, status))
        return session

    monkeypatch.setattr(contract_test, "_flaky", no_retry)
    assert cases(run(FakeDrive, DRIVE_CFG, folder, now=NOW)) == [
        ("retry_429", "files"),
        ("retry_5xx", "files"),
    ]


def test_the_stand_in_adapters_answer_as_a_vendor_would() -> None:
    answer = contract_test._Answer(401)
    request = requests.Request("GET", "https://api.fake.test/x").prepare()
    response = answer.send(request)
    assert (response.status_code, response.json(), response.headers["Retry-After"]) == (401, {}, "0")
    answer.close()
    wrapped = contract_test._FirstAnswered(contract_test._Answer(200), 429)
    assert [wrapped.send(request).status_code, wrapped.send(request).status_code] == [429, 200]
    wrapped.close()
    selection = StreamSelection("items")
    assert selection.name == "items"


def test_a_hostile_address_that_becomes_the_apis_is_found(tmp_path: Path) -> None:
    class Typed(Fake):
        SPEC_DOC: ClassVar[dict[str, Any]] = {
            **SPEC,
            "config_schema": {
                "type": "object",
                "properties": {
                    "url": {"type": "string", "title": "URL"},
                    "days": {"type": "integer", "title": "D"},
                },
                "required": [],
                "additionalProperties": False,
            },
        }

        @classmethod
        def base_for(cls, spec: Any, cfg: ResolvedConfig) -> str:
            if cfg.base_url:
                return cfg.base_url
            url = cfg.settings.get("url")
            return str(url) if url else cls.BASE_URL

    found = run(Typed, CFG, tapes(tmp_path, check=CHECK, items=ITEMS), now=NOW)
    assert found == [Finding("hostile_hosts", None, "settings.url: a hostile value became the API's address")]

    class Raising(Typed):
        @classmethod
        def base_for(cls, spec: Any, cfg: ResolvedConfig) -> str:
            if cfg.settings.get("url"):
                raise RuntimeError
            return cls.BASE_URL

    found = run(Raising, CFG, tapes(tmp_path, check=CHECK, items=ITEMS), now=NOW)
    assert Finding("hostile_hosts", None, "settings.url: the address raised RuntimeError") in found


def test_an_account_address_from_the_sign_in_is_judged_too(tmp_path: Path) -> None:
    class Kept(Fake):
        BASE_FROM = "instance_url"

        @classmethod
        def base_for(cls, spec: Any, cfg: ResolvedConfig) -> str:
            return str(cfg.credentials.get("instance_url") or cls.BASE_URL)

    found = run(Kept, CFG, tapes(tmp_path, check=CHECK, items=ITEMS), now=NOW)
    assert found == [
        Finding("hostile_hosts", None, "credentials.instance_url: a hostile value became the API's address")
    ]


def test_a_credential_in_a_log_line_is_found(tmp_path: Path) -> None:
    import logging

    class Chatty(Fake):
        def headers(self, cfg: ResolvedConfig) -> dict[str, str]:
            logging.getLogger("fake").info("signing with %s", cfg.credentials["api_key"])
            return super().headers(cfg)

    found = run(Chatty, CFG, tapes(tmp_path, check=CHECK, items=ITEMS), now=NOW)
    leak = next(f for f in found if f.case == "no_secret_logged")
    assert leak.detail.endswith("log lines hold a credential's value")
    logging.getLogger("fake").debug("below the production level: %s", "cassette-key")  # not captured


def test_webhooks_that_verify_a_forgery_or_not_the_real_one_are_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Hooked(Fake):
        SPEC_DOC: ClassVar[dict[str, Any]] = {
            **SPEC,
            "webhooks": {
                "streams": ["items"],
                "signature": {
                    "scheme": "hmac_sha256_body",
                    "header": "X-Sig",
                    "encoding": "hex",
                    "secret": "source",
                },
            },
        }

    folder = tapes(tmp_path, check=CHECK, items=ITEMS)
    assert run(Hooked, CFG, folder, now=NOW) == []
    monkeypatch.setattr(contract_test, "verify", lambda *args: True)
    assert [f.detail for f in run(Hooked, CFG, folder, now=NOW)] == [
        "a webhook with another secret verifies",
        "a webhook with a changed body verifies",
        "a webhook with no signature verifies",
    ]
    monkeypatch.setattr(contract_test, "verify", lambda *args: False)
    assert [f.detail for f in run(Hooked, CFG, folder, now=NOW)] == [
        "a body signed with the secret does not verify"
    ]
