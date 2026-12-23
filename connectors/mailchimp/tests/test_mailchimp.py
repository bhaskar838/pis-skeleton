"""The Mailchimp connector against its synthetic cassettes (P4-T7l, ADR-0142), replayed on dlt's retrying session."""

from __future__ import annotations

import base64
from datetime import UTC, datetime
from importlib.metadata import entry_points
from pathlib import Path
from typing import Any

import pytest

from dcs_connector_mailchimp import Mailchimp, data_centre
from dcs_connector_mailchimp.connector import MEMBER_FIELDS
from dcs_connector_sdk import contract_test
from dcs_connector_sdk.cassette import Cassette, load, scrub_errors
from dcs_connector_sdk.rest import ConnectorError
from dcs_connector_sdk.state import StreamState
from dcs_connector_sdk.testing import Collected, cassette, collect, interaction, replay_session
from dcs_connector_sdk.types import ResolvedConfig, StreamSelection

CASSETTES = Path(__file__).resolve().parents[1] / "cassettes"
NOW = datetime(2026, 3, 10, tzinfo=UTC)
KEY = "00cassette" + "0" * 22 + "-us21"
HEADERS = {"Authorization": "Basic " + base64.b64encode(f"dcs:{KEY}".encode()).decode()}
LISTS = {"fields": "lists.id,total_items", "count": "2"}


def config(key: str | None = KEY, audience: str | None = None) -> ResolvedConfig:
    return ResolvedConfig(settings={"audience_id": audience} if audience else {}, auth_type="api_key",
                          credentials={"api_key": key} if key else {})  # fmt: skip


def read(*tapes: Cassette, stream: str, state: dict[str, StreamState] | None = None,
         cfg: ResolvedConfig | None = None) -> tuple[Collected, list[int]]:  # fmt: skip
    session, replay = replay_session(*tapes, attempts=1)
    out = collect(
        Mailchimp(session, clock=lambda: NOW).read(cfg or config(), [StreamSelection(stream)], state or {})
    )
    return out, replay.unplayed()


def members(audience: str, answer: dict[str, Any], **over: str) -> dict[str, Any]:
    query = {"sort_field": "last_changed", "sort_dir": "ASC", "fields": MEMBER_FIELDS, "count": "1000",
             "offset": "0", **over}  # fmt: skip
    return interaction(f"/3.0/lists/{audience}/members", query, request_headers=HEADERS, json=answer)


# ------------------------------------------------------------------------------------------------- the package
def test_the_spec_reads_members_and_campaigns_with_an_api_key() -> None:
    spec = Mailchimp().spec()
    assert [s["name"] for s in spec["streams"]] == ["members", "campaigns"]
    assert [a["type"] for a in spec["auth"]] == ["api_key"]


def test_the_package_names_the_connector_under_the_acquire_workers_entry_points() -> None:
    (found,) = [ep for ep in entry_points(group="dcs.connectors") if ep.name == "mailchimp"]
    assert found.load() is Mailchimp


@pytest.mark.parametrize("path", sorted(CASSETTES.glob("*.json")), ids=lambda p: p.stem)
def test_every_cassette_is_synthetic_and_holds_only_a_fake_key(path: Path) -> None:
    tape = load(path)
    assert tape.connector == "mailchimp" and tape.synthetic and scrub_errors(tape) == []


def test_there_is_a_cassette_for_every_stream_and_the_check() -> None:
    assert {p.stem for p in CASSETTES.glob("*.json")} == {"members", "campaigns", "check"}


def test_the_key_names_its_data_centre_which_is_the_api_address() -> None:
    assert data_centre(KEY) == "us21" and data_centre("0" * 32 + "-us7") == "us7"
    assert data_centre("abc") is None and data_centre(None) is None
    assert Mailchimp.base_for(Mailchimp().spec(), config()) == "https://us21.api.mailchimp.com"
    simulated = ResolvedConfig({}, "api_key", {"api_key": KEY}, base_url="http://sim/api/mailchimp")
    assert Mailchimp.base_for(Mailchimp().spec(), simulated) == "http://sim/api/mailchimp"
    assert "/credentials/api_key: a Mailchimp API key (its data centre at the end: -us21)" in Mailchimp(
    ).settings_errors(config("not-a-key"))  # fmt: skip
    with pytest.raises(ConnectorError) as caught:
        Mailchimp.base_for(Mailchimp().spec(), config(None))
    assert caught.value.reason == "invalid_settings"


# ------------------------------------------------------------------------------------------------- reading
def test_the_only_audiences_members_and_the_sent_campaigns() -> None:
    out, unplayed = read(load(CASSETTES / "members.json"), stream="members")
    assert unplayed == [] and len(out.records["members"]) == 3
    assert out.states["members"].cursor == "2026-03-02T07:45:00+00:00"
    assert out.records["members"][0]["merge_fields"] == {
        "FNAME": "Priya",
        "LNAME": "Sharma",
        "PHONE": "+919876543210",
    }
    out, unplayed = read(load(CASSETTES / "campaigns.json"), stream="campaigns")
    assert unplayed == [] and len(out.records["campaigns"]) == 2
    assert out.states["campaigns"].cursor == "2026-02-14T04:30:00+00:00"


def test_the_audience_the_settings_name_and_changes_since_the_cursor() -> None:
    since = "2026-03-02T07:45:00Z"
    tape = cassette(
        "mailchimp", members("ffffffffff", {"members": [], "total_items": 0}, since_last_changed=since)
    )
    out, unplayed = read(tape, stream="members", cfg=config(audience="ffffffffff"),
                         state={"members": StreamState(since)})  # fmt: skip
    assert unplayed == [] and out.records.get("members", []) == []


@pytest.mark.parametrize(
    ("lists", "reason"),
    [
        ({"lists": [], "total_items": 0}, "not_found"),
        ({"lists": [{"id": "a1b2c3d4e5"}, {"id": "b1b2c3d4e5"}], "total_items": 2}, "invalid_settings"),
        ({"lists": [{"id": "not-an-id"}], "total_items": 1}, "invalid_settings"),
    ],
)
def test_without_an_audience_named_the_account_must_have_exactly_one(
    lists: dict[str, Any], reason: str
) -> None:
    tape = cassette("mailchimp", interaction("/3.0/lists", LISTS, request_headers=HEADERS, json=lists))
    with pytest.raises(ConnectorError) as caught:
        read(tape, stream="members")
    assert (caught.value.reason, caught.value.stream) == (reason, "members")


def test_a_refused_key_ends_the_stream() -> None:
    problem = {"type": "/marketing/api-concepts/errors", "title": "API Key Invalid", "status": 401}
    tape = cassette(
        "mailchimp", interaction("/3.0/lists", LISTS, request_headers=HEADERS, status=401, json=problem)
    )
    with pytest.raises(ConnectorError) as caught:
        read(tape, stream="members")
    assert caught.value.reason == "unauthorized"


# ------------------------------------------------------------------------------------------------- the check
def test_a_check_pings_the_api() -> None:
    session, replay = replay_session(load(CASSETTES / "check.json"))
    assert Mailchimp(session).check(config()).ok and replay.unplayed() == []


def test_the_connector_keeps_the_contract_suite() -> None:
    """SPEC §14.4 (P4-T11, ADR-0149): check, discover, every stream to its last page, retries, refusals and the
    manifest, the same cases for every connector."""
    assert contract_test.run(Mailchimp, config(), CASSETTES, now=NOW) == []
