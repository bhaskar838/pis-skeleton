"""The vendor simulator (P4-T5b2, ADR-0122 §8): the mock authorisation server checks what a vendor checks and keeps
codes single use; refresh follows the provider's semantics; a revoked token is refused by the API; the cassettes
answer any number of times, whatever sign-in a request carries; nothing it logs holds a code or a token."""

from __future__ import annotations

import base64
import json
import logging
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
import requests

from dcs_connector_sdk.oauth import Provider, Regional, challenge_of, load_providers, new_verifier
from dcs_connector_sdk.simulator import (
    CLIENT_ID,
    CLIENT_SECRET,
    Simulator,
    load_cassettes,
    serve,
    simulated,
    simulated_base_url,
)
from dcs_connector_sdk.testing import cassette, interaction

ACME = Provider(
    id="acme",
    title="Acme",
    reference="https://example.com/oauth",
    authorize_url="https://app.acme.example/oauth/authorize",
    token_url="https://api.acme.example/oauth/token",
    pkce=True,
    client_auth="body",
    refresh="rotating",
    access_lifetime_s=60,
)
STATIC = replace(ACME, id="steady", title="Steady", pkce=False, refresh="static")
CALLBACK = "http://web.test/oauth/callback?from=sim"
SHOP = cassette(
    "shop",
    interaction("/v1/me", json={"id": "acct_1"}, request_headers={"Authorization": "Bearer cassette-key"}),
    interaction("/v1/orders", {"page": "1"}, json={"data": [{"id": "o1"}]}, headers={"X-Total": "1"}),
    # a search's pages differ only in their body
    interaction("/v1/search", method="POST", request_json={"q": "a"}, json={"results": [1], "after": "1"}),
    interaction("/v1/search", method="POST", request_json={"q": "a", "after": "1"}, json={"results": [2]}),
)


@pytest.fixture
def sim() -> Iterator[tuple[Simulator, str]]:
    now = [1_000_000.0]
    state = Simulator(
        providers={"acme": ACME, "steady": STATIC}, cassettes={"shop": (SHOP,)}, clock=lambda: now[0]
    )
    state.now = now  # type: ignore[attr-defined]
    server = serve(state)
    host, port = server.server_address[:2]
    yield state, f"http://{host!s}:{port}"
    server.shutdown()
    server.server_close()


def authorize(base: str, provider: str = "acme", **over: str) -> requests.Response:
    verifier = over.pop("verifier", "v" * 64)
    params = {
        "response_type": "code",
        "client_id": CLIENT_ID,
        "redirect_uri": CALLBACK,
        "scope": "contacts deals",
        "state": "st-1",
        "code_challenge": challenge_of(verifier),
        "code_challenge_method": "S256",
    } | over
    params = {k: v for k, v in params.items() if v != ""}
    return requests.get(f"{base}/oauth/{provider}/authorize", params=params, allow_redirects=False, timeout=5)


def code_from(response: requests.Response) -> tuple[str, dict[str, list[str]]]:
    assert response.status_code == 302, response.text
    location = response.headers["Location"]
    assert location.startswith("http://web.test/oauth/callback?")
    q = parse_qs(urlsplit(location).query)
    return q["code"][0], q


def token(
    base: str, provider: str = "acme", auth: tuple[str, str] | None = None, **form: str
) -> requests.Response:
    body = ({"client_id": CLIENT_ID, "client_secret": CLIENT_SECRET} if auth is None else {}) | form
    return requests.post(f"{base}/oauth/{provider}/token", data=body, auth=auth, timeout=5)


def test_providers_and_connectors_point_at_the_simulator() -> None:
    moved = simulated(ACME, "http://vendor-sim:8090/", "http://localhost:8090")
    assert moved.authorize_url == "http://localhost:8090/oauth/acme/authorize"
    assert moved.token_url == "http://vendor-sim:8090/oauth/acme/token"
    assert moved.revoke_url == "http://vendor-sim:8090/oauth/acme/revoke"
    assert simulated(ACME, "http://sim").authorize_url == "http://sim/oauth/acme/authorize"
    assert moved.pkce and moved.refresh == "rotating"  # nothing else changes
    regional = replace(ACME, regional=Regional("server", ("https://api.acme.example",)))
    assert simulated(regional, "http://sim").regional is None  # the simulator is the one server
    shop = simulated(
        load_providers()["shopify"], "http://sim"
    )  # every shop signs in at the simulator (ADR-0136)
    assert shop.account_host is None and shop.authorize_url_for(None) == "http://sim/oauth/shopify/authorize"
    assert shop.token_params == {"expiring": "1"} and shop.server("kesari.myshopify.com") is None
    assert (
        simulated(load_providers()["amazon"], "http://sim").app_id_param is None
    )  # OAuth's own page (ADR-0137)
    assert (
        simulated_base_url("hubspot", "https://api.hubapi.com/crm/v3/", "http://sim/")
        == "http://sim/api/hubspot/crm/v3"
    )
    assert (
        simulated_base_url("razorpay", "https://api.razorpay.com", "http://sim") == "http://sim/api/razorpay"
    )


def test_the_sign_in_page_checks_what_a_vendor_checks(sim: tuple[Simulator, str]) -> None:
    _, base = sim
    page = authorize(base)
    assert page.status_code == 200 and "Acme (simulated)" in page.text and "<code>deals</code>" in page.text
    assert "decision=allow" in page.text and "decision=deny" in page.text
    for over, why in (
        ({"client_id": "someone-else"}, "client ID"),
        ({"response_type": "token"}, "response_type"),
        ({"redirect_uri": "javascript:alert(1)"}, "callback address"),
        ({"state": ""}, "no state"),
        ({"code_challenge": ""}, "PKCE"),
        ({"code_challenge_method": "plain"}, "PKCE"),
    ):
        refused = authorize(base, **over)
        assert refused.status_code == 400 and why in refused.text, over
    assert authorize(base, provider="steady").status_code == 400  # a challenge where none is taken
    assert authorize(base, provider="nobody").status_code == 404


def test_allow_and_deny_send_the_browser_back(sim: tuple[Simulator, str]) -> None:
    _, base = sim
    code, q = code_from(authorize(base, decision="allow"))
    assert code.startswith("sim_code_") and q["state"] == ["st-1"] and q["from"] == ["sim"]
    denied = authorize(base, decision="deny")
    assert denied.status_code == 302
    assert parse_qs(urlsplit(denied.headers["Location"]).query) == {
        "from": ["sim"],
        "error": ["access_denied"],
        "state": ["st-1"],
    }


def test_a_code_is_exchanged_once_with_its_bindings(sim: tuple[Simulator, str]) -> None:
    _, base = sim
    verifier = new_verifier()
    code, _ = code_from(authorize(base, decision="allow", verifier=verifier))
    for form in (
        {"code_verifier": "x" * 64},  # another verifier
        {"code_verifier": ""},
        {"redirect_uri": "http://elsewhere.test/cb"},
    ):
        again, _ = code_from(authorize(base, decision="allow", verifier=verifier))
        body = {
            "grant_type": "authorization_code",
            "code": again,
            "redirect_uri": CALLBACK,
            "code_verifier": verifier,
        }
        r = token(base, **(body | form))
        assert r.status_code == 400 and r.json() == {"error": "invalid_grant"}, form
    wrong = token(
        base, client_secret="guess", grant_type="authorization_code", code=code, redirect_uri=CALLBACK
    )
    assert wrong.status_code == 401 and wrong.json() == {
        "error": "invalid_client"
    }  # refused before the code is read
    ok = token(
        base, grant_type="authorization_code", code=code, redirect_uri=CALLBACK, code_verifier=verifier
    )
    assert ok.status_code == 200, ok.text
    answer = ok.json()
    assert (
        answer["token_type"] == "bearer"
        and answer["expires_in"] == 60
        and answer["scope"] == "contacts deals"
    )
    assert answer["access_token"].startswith("sim_at_") and answer["refresh_token"].startswith("sim_rt_")
    replayed = token(
        base, grant_type="authorization_code", code=code, redirect_uri=CALLBACK, code_verifier=verifier
    )
    assert replayed.status_code == 400 and replayed.json() == {"error": "invalid_grant"}


def test_a_token_answer_names_the_accounts_address_as_the_vendor_would() -> None:
    salesforce = load_providers()["salesforce"]
    answer = Simulator(providers={"salesforce": salesforce}, cassettes={})._issue(
        salesforce, "api", "f", None
    )
    assert answer["instance_url"] == "https://northwind-fitness.my.salesforce.com"
    assert salesforce.keep["instance_url"].fits(answer["instance_url"])


def test_codes_expire(sim: tuple[Simulator, str]) -> None:
    state, base = sim
    code, _ = code_from(
        authorize(base, provider="steady", decision="allow", code_challenge="", code_challenge_method="")
    )
    state.now[0] += 301  # type: ignore[attr-defined]
    r = token(base, provider="steady", grant_type="authorization_code", code=code, redirect_uri=CALLBACK)
    assert r.status_code == 400 and r.json() == {"error": "invalid_grant"}


def test_refresh_follows_the_providers_semantics_and_basic_auth_works(sim: tuple[Simulator, str]) -> None:
    _, base = sim
    code, _ = code_from(
        authorize(base, provider="steady", decision="allow", code_challenge="", code_challenge_method="")
    )
    first = token(
        base,
        "steady",
        (CLIENT_ID, CLIENT_SECRET),
        grant_type="authorization_code",
        code=code,
        redirect_uri=CALLBACK,
    ).json()
    steady = token(base, "steady", grant_type="refresh_token", refresh_token=first["refresh_token"]).json()
    assert (
        steady["refresh_token"] == first["refresh_token"] and steady["access_token"] != first["access_token"]
    )

    verifier = new_verifier()
    code, _ = code_from(authorize(base, decision="allow", verifier=verifier))
    rotating = token(
        base, grant_type="authorization_code", code=code, redirect_uri=CALLBACK, code_verifier=verifier
    )
    old = rotating.json()["refresh_token"]
    new = token(base, grant_type="refresh_token", refresh_token=old).json()["refresh_token"]
    assert new != old
    assert token(base, grant_type="refresh_token", refresh_token=old).json() == {"error": "invalid_grant"}
    assert token(base, grant_type="password").json() == {"error": "unsupported_grant_type"}


def test_a_revoked_token_is_refused_by_the_api_and_its_refresh(sim: tuple[Simulator, str]) -> None:
    state, base = sim
    code, _ = code_from(
        authorize(base, provider="steady", decision="allow", code_challenge="", code_challenge_method="")
    )
    tokens = token(base, "steady", grant_type="authorization_code", code=code, redirect_uri=CALLBACK).json()
    bearer = {"Authorization": f"Bearer {tokens['access_token']}"}
    assert requests.get(f"{base}/api/shop/v1/me", headers=bearer, timeout=5).status_code == 200
    revoked = requests.post(f"{base}/_sim/revoke", params={"provider": "steady"}, timeout=5)
    assert revoked.json() == {"revoked": 2}  # the access token and its refresh token
    r = requests.get(f"{base}/api/shop/v1/me", headers=bearer, timeout=5)
    assert r.status_code == 401 and r.json() == {"error": "invalid_token"}
    assert token(
        base, "steady", grant_type="refresh_token", refresh_token=tokens["refresh_token"]
    ).json() == {"error": "invalid_grant"}
    # RFC 7009 for one sign-in; an expired token is refused too.
    code, _ = code_from(
        authorize(base, provider="steady", decision="allow", code_challenge="", code_challenge_method="")
    )
    other = token(base, "steady", grant_type="authorization_code", code=code, redirect_uri=CALLBACK).json()
    requests.post(f"{base}/oauth/steady/revoke", data={"token": other["refresh_token"]}, timeout=5)
    gone = requests.get(
        f"{base}/api/shop/v1/me", headers={"Authorization": f"Bearer {other['access_token']}"}, timeout=5
    )
    assert gone.status_code == 401
    code, _ = code_from(
        authorize(base, provider="steady", decision="allow", code_challenge="", code_challenge_method="")
    )
    late = token(base, "steady", grant_type="authorization_code", code=code, redirect_uri=CALLBACK).json()
    state.now[0] += 61  # type: ignore[attr-defined]
    expired = requests.get(
        f"{base}/api/shop/v1/me", headers={"Authorization": f"Bearer {late['access_token']}"}, timeout=5
    )
    assert expired.status_code == 401


def test_a_revoked_token_is_refused_in_any_sign_in_header(sim: tuple[Simulator, str]) -> None:
    """Shopify sends its token as ``X-Shopify-Access-Token``, not a bearer: revoked there, it is refused there too."""
    _, base = sim
    code, _ = code_from(
        authorize(base, provider="steady", decision="allow", code_challenge="", code_challenge_method="")
    )
    tokens = token(base, "steady", grant_type="authorization_code", code=code, redirect_uri=CALLBACK).json()
    shopify = {"X-Shopify-Access-Token": tokens["access_token"]}
    assert requests.get(f"{base}/api/shop/v1/me", headers=shopify, timeout=5).status_code == 200
    requests.post(f"{base}/_sim/revoke", params={"provider": "steady"}, timeout=5)
    r = requests.get(f"{base}/api/shop/v1/me", headers=shopify, timeout=5)
    assert r.status_code == 401 and r.json() == {"error": "invalid_token"}


def test_the_cassettes_answer_again_and_again_whatever_the_sign_in(sim: tuple[Simulator, str]) -> None:
    _, base = sim
    for auth in (
        "Bearer cassette-key",
        "Bearer sim_at_unknown",
        "Basic " + base64.b64encode(b"k:s").decode(),
    ):
        r = requests.get(f"{base}/api/shop/v1/orders?page=1", headers={"Authorization": auth}, timeout=5)
        assert r.status_code == 200 and r.json() == {"data": [{"id": "o1"}]} and r.headers["X-Total"] == "1"
    miss = requests.get(f"{base}/api/shop/v1/orders?page=2", timeout=5)
    assert miss.status_code == 501 and miss.json()["path"] == "/v1/orders"
    assert requests.get(f"{base}/api/nobody/v1/me", timeout=5).status_code == 501
    assert requests.post(f"{base}/api/shop/v1/orders?page=1", data="{}", timeout=5).status_code == 501
    assert requests.get(f"{base}/_sim/health", timeout=5).json() == {"ok": True}
    assert requests.get(f"{base}/elsewhere", timeout=5).status_code == 404


def test_cassettes_are_read_from_the_connectors_directory(tmp_path: Path) -> None:
    good = tmp_path / "shop" / "cassettes"
    good.mkdir(parents=True)
    doc = {
        "cassette_version": 1,
        "connector": "shop",
        "synthetic": True,
        "reference": "https://example.com",
        "interactions": [interaction("/v1/me")],
    }
    (good / "check.json").write_text(json.dumps(doc), encoding="utf-8")
    (good / "broken.json").write_text("{", encoding="utf-8")
    (tmp_path / "shop" / "notes.json").write_text("{}", encoding="utf-8")  # not under cassettes/
    found = load_cassettes(tmp_path)
    assert list(found) == ["shop"] and len(found["shop"]) == 1


def test_nothing_logged_holds_a_code_or_a_token(
    sim: tuple[Simulator, str], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    _, base = sim
    verifier = new_verifier()
    code, _ = code_from(authorize(base, decision="allow", verifier=verifier))
    tokens = token(
        base, grant_type="authorization_code", code=code, redirect_uri=CALLBACK, code_verifier=verifier
    ).json()
    requests.get(f"{base}/api/shop/v1/orders?{urlencode({'page': '1'})}", timeout=5)
    logged = " ".join(r.getMessage() for r in caplog.records if r.name == "dcs_connector_sdk.simulator")
    assert "/oauth/acme/token" in logged
    for value in (code, verifier, tokens["access_token"], tokens["refresh_token"], CLIENT_SECRET, "st-1"):
        assert value not in logged


def test_a_search_is_answered_by_its_body(sim: tuple[Simulator, str]) -> None:
    _, base = sim
    url = f"{base}/api/shop/v1/search"
    assert requests.post(url, json={"q": "a"}, timeout=5).json() == {"results": [1], "after": "1"}
    assert requests.post(url, data='{"after": "1", "q": "a"}', timeout=5).json() == {"results": [2]}
    assert requests.post(url, json={"q": "a"}, timeout=5).json()["after"] == "1"  # again and again
    assert requests.post(url, json={"q": "b"}, timeout=5).status_code == 501


def test_a_provider_that_names_a_value_in_its_callback_gets_the_example() -> None:
    """QuickBooks' realmId (ADR-0133): the simulator's sign-in sends it back with the code."""
    intuit = load_providers()["intuit"]
    state = Simulator(providers={"intuit": intuit}, cassettes={})
    server = serve(state)
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        no_pkce = {"code_challenge": "", "code_challenge_method": ""}
        _, q = code_from(authorize(base, "intuit", decision="allow", **no_pkce))
        assert q["realmId"] == [intuit.keep["realmId"].example]
    finally:
        server.shutdown()
        server.server_close()


def test_the_simulated_picker_offers_a_drives_described_files_and_posts_to_its_origin_only() -> None:
    """ADR-0148: Google Picker's stand-in lists the files the connector's cassettes describe, once each, and its page
    posts the picks to the opener at the origin it was given; a page without an origin and channel refuses."""
    from dcs_connector_sdk.cassette import load
    from dcs_connector_sdk.simulator import PICKER_PATH

    tapes = Path(__file__).resolve().parents[4] / "connectors" / "google_drive" / "cassettes"
    state = Simulator(
        providers={}, cassettes={"google_drive": tuple(load(p) for p in sorted(tapes.glob("*.json")))}
    )
    assert state.pickable("google_drive") == [
        {"id": "1XyZordersCsv", "name": "orders.csv"},
        {"id": "1AbCsalesSheet", "name": "Sales 2026"},
    ]
    server = serve(state)
    host, port = server.server_address[:2]
    base = f"http://{host!s}:{port}"
    try:
        page = requests.get(
            f"{base}{PICKER_PATH}google_drive",
            params={"origin": "http://localhost:3000", "channel": "chan-12345678"},
            timeout=5,
        )
        assert page.status_code == 200 and "orders.csv" in page.text
        assert "postMessage({channel:d.channel,picks},d.origin)" in page.text
        assert "&quot;origin&quot;: &quot;http://localhost:3000&quot;" in page.text
        for bad in (
            {"origin": "javascript:alert(1)", "channel": "chan-12345678"},
            {"origin": "http://x.test"},
        ):
            assert requests.get(f"{base}{PICKER_PATH}google_drive", params=bad, timeout=5).status_code == 400
        empty = requests.get(
            f"{base}{PICKER_PATH}nothing",
            params={"origin": "http://x.test", "channel": "chan-12345678"},
            timeout=5,
        )
        assert "No files." in empty.text
    finally:
        server.shutdown()
        server.server_close()
