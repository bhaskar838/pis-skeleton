"""OAuth providers as data (ADR-0122): the shipped files load and keep to their schema and rules, a source's scopes,
PKCE (RFC 7636's own example), the vendor's sign-in address, and token answers kept as a ``TokenSet``."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from dcs_connector_sdk.oauth import (
    Provider,
    ProviderError,
    TokenAnswerError,
    TokenSet,
    authorize_url,
    challenge_of,
    load_providers,
    new_verifier,
    parse_provider,
    provider_errors,
    scopes_for,
    token_set,
)

NOW = datetime(2026, 12, 20, 9, 0, tzinfo=UTC)
DOC: dict[str, Any] = {
    "provider": "ledgerly",
    "title": "Ledgerly",
    "reference": "https://example.com/oauth",
    "authorize_url": "https://login.ledgerly.test/authorize",
    "token_url": "https://api.ledgerly.test/oauth/token",
    "pkce": True,
    "client_auth": "basic",
    "refresh": "rotating",
    "scopes": {
        "base": ["offline_access"],
        "connectors": {
            "ledgerly": {"invoices": ["invoices.read"], "payments": ["payments.read", "invoices.read"]}
        },
    },
    "authorize_params": {"prompt": "consent"},
}


def provider(**over: Any) -> Provider:
    return parse_provider(DOC | over, "ledgerly")


def test_the_shipped_providers_load() -> None:
    shipped = load_providers()
    assert "hubspot" in shipped
    hubspot = shipped["hubspot"]
    assert hubspot.token_url.startswith("https://api.hubapi.com/")
    assert hubspot.client_auth == "body" and hubspot.token_auth_method == "client_secret_post"
    assert hubspot.refresh == "static" and not hubspot.pkce and hubspot.access_lifetime_s == 1800
    assert hubspot.token_host == "api.hubapi.com"
    assert scopes_for(hubspot, "hubspot", ["contacts", "deals", "pipelines"]) == [
        "crm.objects.contacts.read",
        "crm.objects.deals.read",
        "oauth",
    ]
    assert load_providers() == shipped  # loaded once


def test_a_directory_of_providers(tmp_path: Path) -> None:
    import yaml

    (tmp_path / "ledgerly.yaml").write_text(yaml.safe_dump(DOC), encoding="utf-8")
    (tmp_path / "notes.txt").write_text("not a provider", encoding="utf-8")
    assert list(load_providers(tmp_path)) == ["ledgerly"]
    (tmp_path / "other.yaml").write_text(yaml.safe_dump(DOC), encoding="utf-8")
    with pytest.raises(ProviderError) as exc:
        load_providers(tmp_path)
    assert exc.value.errors == ["/provider: the file's name"]


@pytest.mark.parametrize(
    ("over", "error"),
    [
        ({"token_url": "http://api.ledgerly.test/token"}, "/token_url: https"),
        ({"revoke_url": "http://api.ledgerly.test/revoke"}, "/revoke_url: https"),
        ({"scope_separator": ","}, None),
        ({"scope_separator": ",", "scopes": {"base": ["a,b"]}}, "/scopes: a scope holds the separator"),
        ({"refresh": "none"}, "/tokens/access_lifetime_s: required when there is no refresh token"),
        ({"refresh": "none", "tokens": {"access_lifetime_s": 3600}}, None),
        (
            {"scopes": {"connectors": {"ledgerly": {"invoices": []}}}},
            "/scopes/connectors/ledgerly/invoices: at least one scope",
        ),
        ({"surprise": True}, "/: additionalProperties"),
        ({"authorize_params": {"redirect_uri": "https://evil.test"}}, "/authorize_params: not"),
        ({"client_auth": "jwt"}, "/client_auth: enum"),
    ],
)
def test_rules_a_provider_keeps(over: dict[str, Any], error: str | None) -> None:
    errors = provider_errors(DOC | over, "ledgerly")
    assert errors == ([] if error is None else [error])
    if error is not None:
        with pytest.raises(ProviderError):
            parse_provider(DOC | over, "ledgerly")


def test_errors_never_hold_a_value() -> None:
    errors = provider_errors(DOC | {"token_url": "http://secret-host.test/x"}, "ledgerly")
    assert errors and not any("secret-host" in e for e in errors)


def test_scopes_follow_the_chosen_streams() -> None:
    p = provider()
    assert scopes_for(p, "ledgerly", ["payments"]) == ["invoices.read", "offline_access", "payments.read"]
    assert scopes_for(p, "ledgerly", []) == ["offline_access"]
    assert scopes_for(p, "other", ["payments"]) == ["offline_access"]  # another connector's streams
    assert scopes_for(p, "ledgerly", ["journals"]) == ["offline_access"]  # a stream that needs nothing more


def test_pkce_is_s256_as_rfc_7636_shows() -> None:
    # RFC 7636, Appendix B
    assert (
        challenge_of("dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk")
        == "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"
    )
    verifiers = {new_verifier() for _ in range(20)}
    assert len(verifiers) == 20
    for v in verifiers:
        assert 43 <= len(v) <= 128 and set(v) <= set(
            "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
        )


def test_the_sign_in_address() -> None:
    p = provider()
    url = authorize_url(
        p,
        client_id="app-1",
        redirect_uri="https://web.test/oauth/callback",
        state="v1.abc.def",
        scopes=scopes_for(p, "ledgerly", ["invoices"]),
        challenge=challenge_of("v" * 64),
    )
    parts = urlsplit(url)
    assert (parts.scheme, parts.netloc, parts.path) == ("https", "login.ledgerly.test", "/authorize")
    query = {k: v[0] for k, v in parse_qs(parts.query).items()}
    assert query == {
        "response_type": "code",
        "client_id": "app-1",
        "redirect_uri": "https://web.test/oauth/callback",
        "scope": "invoices.read offline_access",
        "state": "v1.abc.def",
        "code_challenge": challenge_of("v" * 64),
        "code_challenge_method": "S256",
        "prompt": "consent",
    }
    with pytest.raises(ValueError, match="challenge"):
        authorize_url(p, client_id="a", redirect_uri="https://w.test/cb", state="s", scopes=[])
    sim = authorize_url(
        provider(pkce=False, scopes={}),
        client_id="a",
        redirect_uri="https://w.test/cb",
        state="s",
        scopes=[],
        endpoint="http://vendor-sim:8090/oauth/ledgerly/authorize",
    )
    sim_query = parse_qs(urlsplit(sim).query)
    assert sim.startswith("http://vendor-sim:8090/oauth/ledgerly/authorize?")
    assert "scope" not in sim_query and "code_challenge" not in sim_query


def test_a_token_answer_kept() -> None:
    p = provider()
    tokens = token_set(
        {
            "access_token": "at-1",
            "refresh_token": "rt-1",
            "token_type": "Bearer",
            "expires_in": 3600,
            "scope": "a b",
        },
        provider=p,
        now=NOW,
    )
    assert tokens == TokenSet("at-1", "rt-1", NOW + timedelta(hours=1), "a b")
    fields = tokens.fields()
    assert fields == {
        "access_token": "at-1",
        "token_type": "bearer",
        "refresh_token": "rt-1",
        "expires_at": "2026-12-20T10:00:00+00:00",
        "scope": "a b",
    }
    assert TokenSet.from_fields(fields) == tokens
    assert "at-1" not in repr(tokens) and "rt-1" not in repr(tokens)
    assert "rt-1" not in tokens.fingerprint() and len(tokens.fingerprint()) == 12


def test_refresh_answers() -> None:
    earlier = TokenSet("at-1", "rt-1", NOW, "a b")
    static = provider(refresh="static")
    kept = token_set({"access_token": "at-2", "expires_in": "60"}, provider=static, now=NOW, earlier=earlier)
    assert kept == TokenSet(
        "at-2", "rt-1", NOW + timedelta(seconds=60), "a b"
    )  # the same refresh token and scope
    with pytest.raises(TokenAnswerError, match="rotating"):
        token_set({"access_token": "at-2"}, provider=provider(), now=NOW, earlier=earlier)
    rotated = token_set(
        {"access_token": "at-2", "refresh_token": "rt-2"}, provider=provider(), now=NOW, earlier=earlier
    )
    assert rotated.refresh_token == "rt-2" and rotated.expires_at is None


def test_lifetimes_and_scopes() -> None:
    lasting = provider(refresh="none", tokens={"access_lifetime_s": 600})
    tokens = token_set({"access_token": "at", "scope": ["x", "y"]}, provider=lasting, now=NOW)
    assert tokens.expires_at == NOW + timedelta(minutes=10) and tokens.scope == "x y"
    assert token_set({"access_token": "at", "expires_in": 0}, provider=provider(), now=NOW).expires_at is None
    assert TokenSet.from_fields({"access_token": "at"}) == TokenSet("at")


@pytest.mark.parametrize(
    ("answer", "words"),
    [
        ({}, "no access token"),
        ({"access_token": ""}, "no access token"),
        ({"access_token": "x" * 9000}, "no access token"),
        ({"access_token": "at", "token_type": "mac"}, "not a bearer token"),
        ({"access_token": "at", "refresh_token": 7}, "refresh token is not text"),
        ({"access_token": "at", "expires_in": "soon"}, "expires_in is not a number"),
    ],
)
def test_answers_that_are_not_tokens(answer: dict[str, Any], words: str) -> None:
    with pytest.raises(TokenAnswerError, match=words):
        token_set(answer, provider=provider(), now=NOW)


def test_a_credential_without_an_access_token() -> None:
    with pytest.raises(TokenAnswerError):
        TokenSet.from_fields({"refresh_token": "rt"})


# -- an account's own addresses (ADR-0130) ----------------------------------------------------------------------------
BASE = {"pattern": r"^https://[a-z]+\.ledgerly\.test$", "example": "https://eu.ledgerly.test"}
REGIONAL = {"param": "server", "servers": ["https://api.ledgerly.test", "https://api.ledgerly.eu/"]}


def test_the_shipped_providers_that_keep_an_accounts_address() -> None:
    shipped = load_providers()
    salesforce, zoho, pipedrive = shipped["salesforce"], shipped["zoho"], shipped["pipedrive"]
    assert salesforce.pkce and salesforce.access_lifetime_s == 7200
    assert salesforce.keep["instance_url"].fits("https://acme.my.salesforce.com")
    assert salesforce.keep["instance_url"].fits("https://acme--uat.sandbox.my.salesforce.com")
    for wrong in (
        "https://salesforce.com.evil.test",
        "http://acme.my.salesforce.com",
        "https://evil.test/x.salesforce.com",
    ):
        assert not salesforce.keep["instance_url"].fits(wrong)
    assert zoho.scope_separator == "," and zoho.authorize_params == {"access_type": "offline"}
    assert zoho.keep["api_domain"].fits("https://www.zohoapis.eu")
    assert not zoho.keep["api_domain"].fits("https://www.zohoapis.evil.test")
    assert zoho.token_url_for("https://accounts.zoho.in") == "https://accounts.zoho.in/oauth/v2/token"
    assert zoho.token_url_for(None) == zoho.token_url
    assert pipedrive.client_auth == "basic" and pipedrive.base_scopes == ()
    assert pipedrive.keep["api_domain"].fits("https://northwind.pipedrive.com")
    assert not pipedrive.keep["api_domain"].fits("https://northwind.pipedrive.com.evil.test")
    assert not pipedrive.keep["api_domain"].fits("https://a.b.pipedrive.com")
    for p in (salesforce, zoho, pipedrive):  # what the simulator answers keeps to the rule
        assert all(rule.fits(rule.example) for rule in p.keep.values())


@pytest.mark.parametrize(
    ("over", "error"),
    [
        ({"keep": {"base": BASE}}, None),
        ({"keep": {"scope": BASE}}, "/keep: not"),  # a token field is never a kept one
        (
            {"keep": {"base": {"pattern": "^http://x$", "example": "http://x"}}},
            "/keep/base/pattern: an https address",
        ),
        (
            {"keep": {"base": {"pattern": "https://x", "example": "https://x"}}},
            "/keep/base/pattern: pattern",
        ),  # not anchored
        ({"keep": {"realmId": {"pattern": "^[0-9]{1,20}$", "example": "123", "from": "callback"}}}, None),
        (
            {"keep": {"realmId": {"pattern": "^[0-9]+$", "example": "x", "from": "callback"}}},
            "/keep/realmId/example: fits the pattern",
        ),
        (
            {"keep": {"base": {"pattern": "^https://($", "example": "x"}}},
            "/keep/base/pattern: a regular expression",
        ),
        ({"keep": {"base": BASE | {"example": "https://evil.test"}}}, "/keep/base/example: fits the pattern"),
        ({"regional": REGIONAL}, None),
        (
            {"regional": {"param": "server", "servers": ["https://api.ledgerly.eu"]}},
            "/regional/servers: the token endpoint's own server",
        ),
    ],
)
def test_rules_for_kept_fields_and_regional_servers(over: dict[str, Any], error: str | None) -> None:
    assert provider_errors(DOC | over, "ledgerly") == ([] if error is None else [error])


def test_a_regional_server_is_one_of_the_providers() -> None:
    p = provider(regional=REGIONAL)
    assert p.server(" https://API.ledgerly.eu/ ") == "https://api.ledgerly.eu"
    assert p.server(None) is None
    with pytest.raises(ValueError, match="regional"):
        p.server("https://evil.test")
    assert p.token_url_for("https://api.ledgerly.eu") == "https://api.ledgerly.eu/oauth/token"
    assert provider().server("https://evil.test") is None  # a provider without regions ignores one


def test_a_kept_field_and_the_server_stay_with_the_tokens() -> None:
    p = provider(keep={"base": BASE}, regional=REGIONAL, refresh="static")
    answer = {"access_token": "at-1", "refresh_token": "rt-1", "base": "https://eu.ledgerly.test"}
    tokens = token_set(answer, provider=p, now=NOW, server="https://api.ledgerly.eu/")
    assert (
        tokens.kept == {"base": "https://eu.ledgerly.test"}
        and tokens.token_server == "https://api.ledgerly.eu"
    )
    fields = tokens.fields()
    assert (
        fields["base"] == "https://eu.ledgerly.test" and fields["token_server"] == "https://api.ledgerly.eu"
    )
    assert TokenSet.from_fields(fields, p) == tokens
    assert TokenSet.from_fields(fields).kept == {}  # only the provider says which fields were kept
    refreshed = token_set({"access_token": "at-2"}, provider=p, now=NOW, earlier=tokens)
    assert refreshed.kept == tokens.kept and refreshed.token_server == tokens.token_server
    moved = token_set(
        {"access_token": "at-3", "base": "https://in.ledgerly.test"}, provider=p, now=NOW, earlier=tokens
    )
    assert moved.kept == {"base": "https://in.ledgerly.test"}
    with pytest.raises(ValueError):
        token_set(answer, provider=p, now=NOW, server="https://evil.test")


@pytest.mark.parametrize(
    ("value", "words"),
    [
        (None, "holds no base"),
        ("https://evil.test", "not an address DCS reaches"),
        ("https://eu.ledgerly.test/../x", "not an address DCS reaches"),
        (7, "not an address DCS reaches"),
        ("https://" + "e" * 300 + ".ledgerly.test", "not an address DCS reaches"),
    ],
)
def test_a_kept_field_that_does_not_fit_is_refused(value: Any, words: str) -> None:
    answer: dict[str, Any] = {"access_token": "at", "refresh_token": "rt"}
    if value is not None:
        answer["base"] = value
    with pytest.raises(TokenAnswerError, match=words) as exc:
        token_set(answer, provider=provider(keep={"base": BASE}), now=NOW)
    assert "evil" not in str(exc.value)  # the answer's value never shows


def test_a_value_the_callback_names_is_kept_and_a_refresh_keeps_it() -> None:
    """ADR-0133: QuickBooks names the company in the callback (``realmId``), not in the token answer."""
    realm = {"pattern": r"^[0-9]{1,32}$", "example": "4620816365175201", "from": "callback"}
    p = provider(keep={"realmId": realm}, refresh="static")
    assert set(p.from_callback) == {"realmId"}
    answer = {
        "access_token": "at-1",
        "refresh_token": "rt-1",
        "realmId": "999",
    }  # never taken from the answer
    tokens = token_set(answer, provider=p, now=NOW, callback={"realmId": "123456"})
    assert tokens.kept == {"realmId": "123456"} and tokens.fields()["realmId"] == "123456"
    assert TokenSet.from_fields(tokens.fields(), p) == tokens
    refreshed = token_set({"access_token": "at-2"}, provider=p, now=NOW, earlier=tokens)
    assert refreshed.kept == {"realmId": "123456"}
    with pytest.raises(TokenAnswerError, match="holds no realmId"):
        token_set(answer, provider=p, now=NOW)
    with pytest.raises(TokenAnswerError, match="not an address DCS reaches"):
        token_set(answer, provider=p, now=NOW, callback={"realmId": "12/../34"})


# --------------------------------------------------------------------------------- account hosts (ADR-0136)
HOST = {
    "setting": "shop",
    "param": "shop",
    "pattern": r"^[a-z0-9][a-z0-9-]*\.ledgerly\.test$",
    "example": "x.ledgerly.test",
}
AT_HOST = {
    "authorize_url": "https://x.ledgerly.test/admin/authorize",
    "token_url": "https://x.ledgerly.test/admin/token",
}


def test_shopify_signs_in_at_the_shop_and_asks_for_a_token_that_lapses() -> None:
    shopify = load_providers()["shopify"]
    assert shopify.account_host is not None and shopify.account_host.setting == "shop"
    assert shopify.token_params == {"expiring": "1"} and shopify.refresh == "rotating" and not shopify.pkce
    assert shopify.server("Kesari-Naturals.myshopify.com") == "https://kesari-naturals.myshopify.com"
    assert shopify.server("https://kesari-naturals.myshopify.com/") == "https://kesari-naturals.myshopify.com"
    for wrong in ("kesari.myshopify.com.evil.test", "evil.test", "-x.myshopify.com", "a.b.myshopify.com", ""):
        with pytest.raises(ValueError, match="account host"):
            shopify.server(wrong)
    shop = "https://kesari-naturals.myshopify.com"
    assert shopify.authorize_url_for(shop) == f"{shop}/admin/oauth/authorize"
    assert shopify.token_url_for(shop) == f"{shop}/admin/oauth/access_token"
    assert (
        shopify.authorize_url_for(None) == shopify.authorize_url
    )  # the simulator's, or a start without a shop
    assert scopes_for(shopify, "shopify", ["orders", "customers"]) == ["read_customers", "read_orders"]


def test_an_account_hosts_tokens_keep_their_server_for_every_refresh() -> None:
    p = provider(account_host=HOST, **AT_HOST, refresh="rotating", token_params={"expiring": "1"})
    first = token_set({"access_token": "at", "refresh_token": "rt", "expires_in": 3600}, provider=p, now=NOW,
                      server="shop-1.ledgerly.test")  # fmt: skip
    assert first.token_server == "https://shop-1.ledgerly.test"
    again = token_set({"access_token": "at2", "refresh_token": "rt2"}, provider=p, now=NOW, earlier=first)
    assert again.token_server == "https://shop-1.ledgerly.test"
    assert p.token_url_for(again.token_server) == "https://shop-1.ledgerly.test/admin/token"
    assert (
        provider().authorize_url_for("https://shop-1.ledgerly.test") == DOC["authorize_url"]
    )  # not per account


@pytest.mark.parametrize(
    ("over", "error"),
    [
        ({"account_host": HOST, **AT_HOST}, None),
        ({"account_host": HOST}, "/authorize_url: written at the account host's example"),
        (
            {"account_host": HOST | {"example": "evil.test"}, **AT_HOST},
            "/account_host/example: fits the pattern",
        ),
        (
            {"account_host": HOST | {"pattern": "^($"}, **AT_HOST},
            "/account_host/pattern: a regular expression",
        ),
        (
            {"account_host": HOST | {"pattern": "x"}, **AT_HOST},
            "/account_host/pattern: pattern",
        ),  # not anchored
        (
            {
                "account_host": HOST,
                **AT_HOST,
                "regional": {"param": "server", "servers": ["https://x.ledgerly.test"]},
            },
            "/account_host: a provider is regional or per account, not both",
        ),
        ({"token_params": {"expiring": "1"}}, None),
        ({"token_params": {"client_secret": "x"}}, "/token_params: not"),  # never a field the exchange sends
    ],
)
def test_rules_for_account_hosts_and_token_params(over: dict[str, Any], error: str | None) -> None:
    errors = provider_errors(DOC | over, "ledgerly")
    assert (errors == []) if error is None else (error in errors), errors


# ------------------------------------------------------------------------------- app IDs and approval (ADR-0137)
def query_of(url: str) -> dict[str, str]:
    return {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}


def test_amazons_page_takes_dcss_app_id_and_no_oauth_parameters() -> None:
    amazon = load_providers()["amazon"]
    assert amazon.app_id_param == "application_id" and amazon.vendor_approval and not amazon.pkce
    url = authorize_url(
        amazon, client_id="lwa-client", redirect_uri="https://dcs.example/oauth/callback", state="s1", scopes=[],
        app_id="amzn1.sp.solution.cassette",
    )  # fmt: skip
    assert url.startswith("https://sellercentral.amazon.in/apps/authorize/consent?")
    assert query_of(url) == {
        "application_id": "amzn1.sp.solution.cassette",
        "state": "s1",
        "redirect_uri": "https://dcs.example/oauth/callback",
    }
    with pytest.raises(ValueError, match="app ID"):
        authorize_url(amazon, client_id="x", redirect_uri="https://dcs.example/cb", state="s", scopes=[])
    assert amazon.from_callback["selling_partner_id"].fits("A3CASSETTESELLER")
    assert not provider().vendor_approval and provider().app_id_param is None


def test_a_page_that_takes_an_app_id_takes_no_pkce() -> None:
    assert "/app_id_param: a sign-in page that takes an app ID takes no PKCE challenge" in provider_errors(
        DOC | {"app_id_param": "application_id"}, "ledgerly"
    )
    assert (
        provider_errors(
            DOC | {"app_id_param": "application_id", "pkce": False, "vendor_approval": True}, "ledgerly"
        )
        == []
    )


def test_a_second_grant_is_only_for_a_provider_without_refresh_tokens() -> None:
    """ADR-0139: Meta trades the code's short-lived token for a long-lived one; it has no refresh tokens."""
    meta = load_providers()["meta"]
    assert (
        meta.exchange_grant == "fb_exchange_token" and meta.refresh == "none" and meta.scope_separator == ","
    )
    over = {"exchange_grant": "fb_exchange_token"}
    assert "/exchange_grant: only for a provider without refresh tokens" in provider_errors(
        DOC | over, "ledgerly"
    )
    lived = DOC | over | {"refresh": "none", "tokens": {"access_lifetime_s": 5184000}}
    assert provider_errors(lived, "ledgerly") == []
