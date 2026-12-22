"""OAuth providers (SPEC §5.5, plan D5, ADR-0004, ADR-0122): how DCS's app signs in at a vendor, as data.

A provider is one YAML file in ``oauth_providers/`` beside this module (SPEC §5.5's ``oauth_providers/*.yaml``, kept in
the SDK so that control-api and the acquire worker ship the same files), checked against ``oauth_providers/schema.json``
and the rules below when it is loaded. A connector's spec names its provider (``{"type": "oauth2", "provider": …}``);
one provider may serve several connectors (Google's), so scopes are per connector and stream.

* control-api builds the vendor's sign-in address (``authorize_url``): the app's client ID, DCS's callback, the state,
  the scopes the source's streams need (``scopes_for``) and, where the provider takes it, a PKCE challenge
  (``challenge_of``, S256 only).
* the acquire worker exchanges the code and later refreshes (Authlib's client, behind the egress guard), and keeps the
  answer as a :class:`TokenSet` (``token_set``): the access token, the refresh token, when the access token expires.
* a vendor that gives each account its own API address in the token answer (Salesforce's ``instance_url``, Zoho's and
  Pipedrive's ``api_domain``) names that field under ``keep``, with the pattern every value must fit; the value is
  kept with the tokens and a connector reads its API there (``RestConnector.BASE_FROM``, ADR-0130). A vendor that
  signs each account in at its own region's server (Zoho's ``accounts-server``) lists those servers under
  ``regional``; the callback's server, when it is one of them, is where the code is exchanged and every refresh goes.
* a vendor where each account is its own host, sign-in included (Shopify's shop, ADR-0136), says so under
  ``account_host``: a source's setting names the host before the sign-in, which happens there; the callback names it
  again, and the code is exchanged and every refresh sent there. ``token_params`` go with the code's exchange
  (Shopify's ``expiring=1``, which asks for an access token that lapses and a refresh token).
* a vendor whose sign-in page names DCS's app by an ID of its own, not the OAuth client ID (Amazon's
  ``application_id``, ADR-0137), says the parameter in ``app_id_param``: the page gets that ID (a third panel value)
  and the state and callback address, and the code is exchanged with the client ID and secret as usual. A vendor that
  must approve DCS's app before any call says ``vendor_approval``: until the app is set up, its sources wait.
* a vendor whose code buys a short-lived token that a second grant trades for a long-lived one (Meta's
  ``fb_exchange_token``, ADR-0139) names that grant in ``exchange_grant``: the acquire worker sends it, with the first
  token under the grant's own name, right after the code's exchange, and keeps the long-lived answer.

Rules a schema cannot say: the file is named after its ``provider``; every URL is https; a scope never holds the
separator; a provider without refresh tokens says how long its access tokens last (when to ask the owner again); a
kept field's pattern compiles and its simulator example fits it; the token endpoint's own server is a regional one;
an account host's pattern compiles, its example fits it, and the sign-in and token addresses are written at the
example's host; a provider is regional or per account, never both; a page that takes an app ID uses no PKCE.
Errors name the path and the rule, never a value. Nothing here performs I/O beyond reading the files.
"""

from __future__ import annotations

import hashlib
import importlib.resources
import json
import re
import secrets
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from functools import cache
from importlib.resources.abc import Traversable
from typing import Any, Literal
from urllib.parse import urlencode, urlsplit

import yaml
from authlib.oauth2.rfc6749.parameters import prepare_grant_uri
from authlib.oauth2.rfc7636 import create_s256_code_challenge

PROVIDERS_DIR = "oauth_providers"
SCHEMA_FILE = "schema.json"
VERIFIER_BYTES = 48  # 64 characters of base64url: within RFC 7636's 43 to 128
MAX_TOKEN = 8192  # an access or refresh token longer than this is not one


class ProviderError(ValueError):
    """A provider file breaks the schema or a rule; ``errors`` name each path and rule."""

    def __init__(self, provider: str, errors: list[str]) -> None:
        super().__init__(f"oauth provider {provider}: " + "; ".join(errors))
        self.errors = errors


class TokenAnswerError(ValueError):
    """A token endpoint's answer is not a bearer token DCS can keep. The message names what is missing, never a
    value."""


ClientAuth = Literal["body", "basic"]
Refresh = Literal["none", "static", "rotating"]


@dataclass(frozen=True)
class Kept:
    """A value DCS keeps with the tokens: a field of the token answer (an account's API address), or of the sign-in's
    callback (``source="callback"``: QuickBooks' company, ``realmId``, ADR-0133). Every value must fit ``pattern``
    (whole); the vendor simulator answers ``example``."""

    pattern: re.Pattern[str]
    example: str
    source: Literal["answer", "callback"] = "answer"

    def fits(self, value: object) -> bool:
        return isinstance(value, str) and len(value) <= 300 and self.pattern.fullmatch(value) is not None


@dataclass(frozen=True)
class Regional:
    """Servers that each sign in their own region's accounts: the callback names one in ``param``."""

    param: str
    servers: tuple[str, ...]


@dataclass(frozen=True)
class AccountHost:
    """Each account at its own host, its sign-in included (Shopify's shop, ADR-0136): the source's ``setting`` names
    it before the sign-in, and the callback's ``param`` names it again. Every host must fit ``pattern`` (whole); the
    provider's addresses are written at ``example``'s."""

    setting: str
    param: str
    pattern: re.Pattern[str]
    example: str

    def fits(self, value: object) -> bool:
        return isinstance(value, str) and len(value) <= 255 and self.pattern.fullmatch(value) is not None


@dataclass(frozen=True)
class Provider:
    id: str
    title: str
    reference: str
    authorize_url: str
    token_url: str
    pkce: bool
    client_auth: ClientAuth  # client_secret_post ("body") or client_secret_basic ("basic")
    refresh: (
        Refresh  # none: no refresh token; static: the same one each time; rotating: a new one each refresh
    )
    scope_separator: str = " "
    base_scopes: tuple[str, ...] = ()
    connector_scopes: Mapping[str, Mapping[str, tuple[str, ...]]] = field(default_factory=dict)
    authorize_params: Mapping[str, str] = field(default_factory=dict)
    access_lifetime_s: int | None = None  # when the token answer has no expires_in
    revoke_url: str | None = None
    keep: Mapping[str, Kept] = field(default_factory=dict)
    regional: Regional | None = None
    account_host: AccountHost | None = None
    token_params: Mapping[str, str] = field(default_factory=dict)  # sent with the code's exchange
    app_id_param: str | None = None  # the sign-in page's name for DCS's app ID, in place of client_id
    vendor_approval: bool = False  # the vendor approves DCS's app before any call (Amazon, LinkedIn)
    exchange_grant: str | None = None  # a second grant for a long-lived token, after the code's (Meta)

    @property
    def from_callback(self) -> dict[str, Kept]:
        """The kept values the sign-in's callback names, by its parameter's name."""
        return {name: rule for name, rule in self.keep.items() if rule.source == "callback"}

    @property
    def token_host(self) -> str:
        return (urlsplit(self.token_url).hostname or "").lower()

    def server(self, value: str | None) -> str | None:
        """The account's own server: a callback's regional server as one of the provider's, or an account host (bare
        or as an https origin) that fits the provider's pattern, as an https origin. ``None``: none named, or the
        provider has neither. Raises ``ValueError`` for a server the provider does not take."""
        if value is None:
            return None
        server = value.strip().rstrip("/").lower()
        if self.account_host is not None:
            host = server.removeprefix("https://")
            if not self.account_host.fits(host):
                raise ValueError("not an account host the provider takes")
            return "https://" + host
        if self.regional is None:
            return None
        if server not in self.regional.servers:
            raise ValueError("not one of the provider's regional servers")
        return server

    def token_url_for(self, server: str | None) -> str:
        """Where a code is exchanged and a token refreshed: the token endpoint's path on the account's own server,
        else the token endpoint itself."""
        chosen = self.server(server)
        return self.token_url if chosen is None else chosen + urlsplit(self.token_url).path

    def authorize_url_for(self, server: str | None) -> str:
        """The sign-in page: at the account's host for a provider whose accounts each have one (``server``, from the
        source's setting), else the provider's."""
        if self.account_host is None or server is None:
            return self.authorize_url
        return f"{self.server(server)}{urlsplit(self.authorize_url).path}"

    @property
    def token_auth_method(self) -> str:
        """Authlib's name for how the app's secret goes to the token endpoint."""
        return "client_secret_basic" if self.client_auth == "basic" else "client_secret_post"


def _schema() -> dict[str, Any]:
    text = _files().joinpath(SCHEMA_FILE).read_text(encoding="utf-8")
    schema: dict[str, Any] = json.loads(text)
    return schema


def _files() -> Traversable:
    return importlib.resources.files("dcs_connector_sdk").joinpath(PROVIDERS_DIR)


def provider_errors(doc: Any, name: str | None = None) -> list[str]:
    """Every rule a provider document breaks (``name``: the file's stem, which must be its ``provider``)."""
    from jsonschema import Draft202012Validator

    validator = Draft202012Validator(_schema())
    errors = sorted(
        {f"/{'/'.join(map(str, e.absolute_path))}: {e.validator}" for e in validator.iter_errors(doc)}
    )
    if errors:
        return errors[:20]
    if name is not None and doc["provider"] != name:
        errors.append("/provider: the file's name")
    for key in ("authorize_url", "token_url", "revoke_url"):
        if key in doc and urlsplit(doc[key]).scheme != "https":
            errors.append(f"/{key}: https")
    sep = doc.get("scope_separator", " ")
    scopes = list(doc.get("scopes", {}).get("base", []))
    for connector, streams in doc.get("scopes", {}).get("connectors", {}).items():
        for stream, names in streams.items():
            scopes += names
            if not names:
                errors.append(f"/scopes/connectors/{connector}/{stream}: at least one scope")
    if any(sep in s for s in scopes):
        errors.append("/scopes: a scope holds the separator")
    if doc["refresh"] == "none" and "access_lifetime_s" not in doc.get("tokens", {}):
        errors.append("/tokens/access_lifetime_s: required when there is no refresh token")
    for field_name, kept in doc.get("keep", {}).items():
        try:
            pattern = re.compile(kept["pattern"])
        except re.error:
            errors.append(f"/keep/{field_name}/pattern: a regular expression")
            continue
        if pattern.fullmatch(kept["example"]) is None:
            errors.append(f"/keep/{field_name}/example: fits the pattern")
        if kept.get("from", "answer") == "answer" and not kept["pattern"].startswith("^https://"):
            errors.append(f"/keep/{field_name}/pattern: an https address")
    if "account_host" in doc:
        if "regional" in doc:
            errors.append("/account_host: a provider is regional or per account, not both")
        rule = doc["account_host"]
        try:
            pattern = re.compile(rule["pattern"])
        except re.error:
            errors.append("/account_host/pattern: a regular expression")
        else:
            if pattern.fullmatch(rule["example"]) is None:
                errors.append("/account_host/example: fits the pattern")
            for key in ("authorize_url", "token_url"):
                if (urlsplit(doc[key]).hostname or "") != rule["example"]:
                    errors.append(f"/{key}: written at the account host's example")
    if doc.get("exchange_grant") and doc["refresh"] != "none":
        errors.append("/exchange_grant: only for a provider without refresh tokens")
    if doc.get("app_id_param") and doc["pkce"]:
        errors.append("/app_id_param: a sign-in page that takes an app ID takes no PKCE challenge")
    if "regional" in doc:
        servers = doc["regional"]["servers"]
        if any(urlsplit(s).scheme != "https" or urlsplit(s).path not in ("", "/") for s in servers):
            errors.append("/regional/servers: https origins")
        origin = urlsplit(doc["token_url"])
        if f"{origin.scheme}://{origin.netloc}".lower() not in [s.rstrip("/").lower() for s in servers]:
            errors.append("/regional/servers: the token endpoint's own server")
    return errors


def parse_provider(doc: Any, name: str | None = None) -> Provider:
    errors = provider_errors(doc, name)
    if errors:
        raise ProviderError(name or str(doc.get("provider", "?")), errors)
    scopes = doc.get("scopes", {})
    return Provider(
        id=doc["provider"],
        title=doc["title"],
        reference=doc["reference"],
        authorize_url=doc["authorize_url"],
        token_url=doc["token_url"],
        pkce=bool(doc["pkce"]),
        client_auth=doc["client_auth"],
        refresh=doc["refresh"],
        scope_separator=doc.get("scope_separator", " "),
        base_scopes=tuple(scopes.get("base", [])),
        connector_scopes={
            c: {s: tuple(names) for s, names in streams.items()}
            for c, streams in scopes.get("connectors", {}).items()
        },
        authorize_params=dict(doc.get("authorize_params", {})),
        access_lifetime_s=doc.get("tokens", {}).get("access_lifetime_s"),
        revoke_url=doc.get("revoke_url"),
        keep={
            name: Kept(re.compile(kept["pattern"]), kept["example"], kept.get("from", "answer"))
            for name, kept in doc.get("keep", {}).items()
        },
        regional=(
            Regional(
                doc["regional"]["param"], tuple(s.rstrip("/").lower() for s in doc["regional"]["servers"])
            )
            if "regional" in doc
            else None
        ),
        account_host=(
            AccountHost(
                doc["account_host"]["setting"],
                doc["account_host"]["param"],
                re.compile(doc["account_host"]["pattern"]),
                doc["account_host"]["example"],
            )
            if "account_host" in doc
            else None
        ),
        token_params=dict(doc.get("token_params", {})),
        app_id_param=doc.get("app_id_param"),
        vendor_approval=bool(doc.get("vendor_approval", False)),
        exchange_grant=doc.get("exchange_grant"),
    )


def load_providers(directory: Traversable | None = None) -> dict[str, Provider]:
    """Every provider in ``directory`` (default: the SDK's own files), by ID. A broken file raises
    :class:`ProviderError`: a release never ships one."""
    if directory is None:
        return dict(_shipped())
    return _load(directory)


@cache
def _shipped() -> Mapping[str, Provider]:
    return _load(_files())


def _load(directory: Traversable) -> dict[str, Provider]:
    found: dict[str, Provider] = {}
    for entry in sorted(directory.iterdir(), key=lambda e: e.name):
        if not entry.name.endswith(".yaml"):
            continue
        name = entry.name.removesuffix(".yaml")
        doc = yaml.safe_load(entry.read_text(encoding="utf-8"))
        found[name] = parse_provider(doc, name)
    return found


def scopes_for(provider: Provider, connector: str, streams: Iterable[str]) -> list[str]:
    """The scopes a source asks for: the provider's base scopes and each chosen stream's, sorted, once each."""
    by_stream = provider.connector_scopes.get(connector, {})
    wanted = set(provider.base_scopes)
    for stream in streams:
        wanted.update(by_stream.get(stream, ()))
    return sorted(wanted)


def new_verifier() -> str:
    """A PKCE code verifier (RFC 7636 §4.1): 64 characters of base64url from the system's random source."""
    return secrets.token_urlsafe(VERIFIER_BYTES)


def challenge_of(verifier: str) -> str:
    """The verifier's S256 challenge (RFC 7636 §4.2); ``plain`` is never sent."""
    challenge: str = create_s256_code_challenge(verifier)
    return challenge


def authorize_url(
    provider: Provider,
    *,
    client_id: str,
    redirect_uri: str,
    state: str,
    scopes: Iterable[str],
    challenge: str | None = None,
    endpoint: str | None = None,
    app_id: str | None = None,
) -> str:
    """The vendor's sign-in address for one source (``endpoint``: the vendor simulator's, in dev and CI only). A
    provider with an ``app_id_param`` gets ``app_id`` under that name, the state, the callback address and its fixed
    parameters: its page takes no client ID, response type or scope (Amazon's)."""
    if provider.app_id_param is not None:
        if not app_id:
            raise ValueError("the provider's sign-in page needs DCS's app ID")
        query = {provider.app_id_param: app_id, "state": state, "redirect_uri": redirect_uri}
        return f"{endpoint or provider.authorize_url}?{urlencode({**query, **provider.authorize_params})}"
    extra: dict[str, str] = dict(provider.authorize_params)
    if provider.pkce:
        if challenge is None:
            raise ValueError("the provider takes PKCE: a challenge is needed")
        extra |= {"code_challenge": challenge, "code_challenge_method": "S256"}
    scope = provider.scope_separator.join(scopes)
    url: str = prepare_grant_uri(
        endpoint or provider.authorize_url,
        client_id,
        "code",
        redirect_uri=redirect_uri,
        scope=scope or None,
        state=state,
        **extra,
    )
    return url


@dataclass(frozen=True)
class TokenSet:
    """What DCS keeps of a token answer, sealed as the source's ``oauth_token`` credential. ``scope`` is what the
    vendor granted when it says so; ``kept`` the answer's fields the provider keeps (an account's API address);
    ``token_server`` the regional server the account signs in at, which every refresh goes to."""

    access_token: str = field(repr=False)
    refresh_token: str | None = field(default=None, repr=False)
    expires_at: datetime | None = None
    scope: str | None = None
    kept: Mapping[str, str] = field(default_factory=dict)
    token_server: str | None = None

    def fields(self) -> dict[str, str]:
        """The credential's fields: text only, as a source's credential always is. Kept fields go under their own
        names, which a connector reads (``BASE_FROM``)."""
        out = {**self.kept, "access_token": self.access_token, "token_type": "bearer"}
        if self.refresh_token:
            out["refresh_token"] = self.refresh_token
        if self.expires_at is not None:
            out["expires_at"] = self.expires_at.astimezone(UTC).isoformat()
        if self.scope:
            out["scope"] = self.scope
        if self.token_server:
            out["token_server"] = self.token_server
        return out

    @classmethod
    def from_fields(cls, fields: Mapping[str, str], provider: Provider | None = None) -> TokenSet:
        """The stored credential as a token set; ``provider`` says which fields were kept."""
        access = fields.get("access_token")
        if not access:
            raise TokenAnswerError("the credential holds no access token")
        expires = fields.get("expires_at")
        names = provider.keep if provider is not None else {}
        return cls(
            access,
            fields.get("refresh_token") or None,
            datetime.fromisoformat(expires) if expires else None,
            fields.get("scope") or None,
            {name: fields[name] for name in names if fields.get(name)},
            fields.get("token_server") or None,
        )

    def fingerprint(self) -> str:
        """A short hash of the refresh token, to tell two token sets apart in a log without either token."""
        return hashlib.sha256((self.refresh_token or self.access_token).encode()).hexdigest()[:12]


def token_set(
    answer: Mapping[str, Any],
    *,
    provider: Provider,
    now: datetime,
    earlier: TokenSet | None = None,
    server: str | None = None,
    callback: Mapping[str, str] | None = None,
) -> TokenSet:
    """A token endpoint's answer as a :class:`TokenSet`. A bearer access token is required; ``expires_in`` (or the
    provider's lifetime) gives ``expires_at``; a refresh answer without a refresh token keeps the earlier one
    (``static``), while a ``rotating`` provider must send a new one. Each field the provider keeps must fit its
    pattern; a code's answer must hold it, a refresh's may leave it out and the earlier value stays. ``server``: the
    regional server the code was exchanged at (a refresh keeps the earlier one). ``callback``: the values the sign-in's
    callback named that the provider keeps (a code's exchange; a refresh keeps the earlier ones)."""
    access = answer.get("access_token")
    if not isinstance(access, str) or not access or len(access) > MAX_TOKEN:
        raise TokenAnswerError("the answer holds no access token")
    kind = answer.get("token_type", "bearer")
    if not isinstance(kind, str) or kind.lower() != "bearer":
        raise TokenAnswerError("the answer's token is not a bearer token")
    refresh = answer.get("refresh_token")
    if refresh is not None and (not isinstance(refresh, str) or len(refresh) > MAX_TOKEN):
        raise TokenAnswerError("the answer's refresh token is not text")
    if not refresh:
        if earlier is not None and provider.refresh == "rotating":
            raise TokenAnswerError("a rotating refresh answered without a new refresh token")
        refresh = earlier.refresh_token if earlier is not None else None
    lifetime = answer.get("expires_in", provider.access_lifetime_s)
    try:
        seconds = int(lifetime) if lifetime is not None else None
    except (TypeError, ValueError):
        raise TokenAnswerError("the answer's expires_in is not a number") from None
    expires = now + timedelta(seconds=seconds) if seconds is not None and seconds > 0 else None
    scope = answer.get("scope")
    if isinstance(scope, list):
        scope = provider.scope_separator.join(str(s) for s in scope)
    kept: dict[str, str] = {}
    for name, rule in provider.keep.items():
        value = (callback or {}).get(name) if rule.source == "callback" else answer.get(name)
        if value is None and earlier is not None and name in earlier.kept:
            value = earlier.kept[name]
        if value is None:
            raise TokenAnswerError(f"the answer holds no {name}")
        if not rule.fits(value):
            raise TokenAnswerError(f"the answer's {name} is not an address DCS reaches")
        kept[name] = str(value)
    return TokenSet(
        access,
        refresh or None,
        expires,
        scope if isinstance(scope, str) and scope else (earlier.scope if earlier else None),
        kept,
        provider.server(server) if server is not None else (earlier.token_server if earlier else None),
    )
