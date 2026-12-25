"""Connector Spec v1 and v2 (SPEC §5.4, §5.6, §17.7; ``contracts/connector_spec.v1.json`` and ``.v2.json``; ADR-0116,
ADR-0152).

What a connector's ``spec()`` returns. S-03 (S-04 for a database) draws its form from ``auth`` and ``config_schema``,
the acquire worker reads the streams, the rate limit and the webhooks, and the connector contract suite checks it. A
document is checked against the version its ``connector_spec_version`` names (any other: the latest). v2 is v1 with
database connectors: a ``database`` block (engine, namespace, transport, networks, the read-only user's snippet), a key
pair DCS generates (``generated_key_pair``) and host names (format ``hostname``) as settings. ``spec_errors`` checks
a spec against its schema and then what a schema cannot say:

- an API's stream names are unique, at least one is chosen by default, and each webhook stream is one of them;
- a database's streams are the tables discovery finds, so it lists none and takes no webhooks; a database read only
  on the machine (``transport`` ``file``) is reached only through the Bridge, and ``https`` and ``file`` take no SSH
  tunnel;
- a way to sign in, and the snippet that makes DCS's read-only user, are left out only by a database that nothing but
  the Bridge reaches (``on_the_machine``): its owner signs in there (ADR-0180);
- an auth type appears once, and field names are unique within it;
- no name is both an auth field and a setting: a secret never travels as a setting, and a setting is never written
  only (P4-Q7);
- ``config_schema.required`` names its properties, and a default fits its property;
- each host is a string setting with format ``uri`` (or, in v2, ``hostname``): the egress guard checks what the owner
  types.

Errors name the JSON path and the rule, never the value. ``settings_errors`` and ``credential_errors`` check what an
owner sends for a source (control-api when it arrives, the acquire worker again before it stores it): the same rules
in both places, and the same words.
"""

from __future__ import annotations

import json
import re
import sys
from collections.abc import Mapping, Sequence
from typing import Any, Literal, NotRequired, TypedDict

from dcs_contracts._contract import ContractError, finish, load, schema_errors

VERSIONS = {"1.0": "connector_spec.v1.json", "2.0": "connector_spec.v2.json"}  # the latest last
LATEST = "2.0"
SCHEMA_FILE = VERSIONS[LATEST]
SCHEMA_ID = "urn:dcs-pis:contract:connector_spec:v2"
SPEC_VERSION = LATEST
KEY_AUTH = ("api_key", "api_key_pair", "basic", "bearer_token")
ENGINES = (
    *("postgres", "mysql", "mariadb", "mssql", "oracle", "mongodb", "sqlite", "bigquery", "snowflake"),
    "odbc",  # whatever a driver on the machine reads (ADR-0180)
)
WAREHOUSES = ("bigquery", "snowflake")  # engines asked over their vendor's HTTPS address (``is_warehouse``)
CREDENTIAL_HOSTS = (
    "@hosts"  # sealed beside a credential's fields (``credential_hosts``); no field has such a name
)
THROUGH = "@ssh"  # among those hosts, the SSH server in between; no setting has such a name
MAX_FIELD = 4096  # a key field's length when its spec names none (the schema's maximum)


class ConnectorSpecError(ContractError):
    pass


class OAuth(TypedDict):
    type: Literal["oauth2"]
    provider: str


class AuthField(TypedDict):
    name: str
    title: str
    secret: bool
    pattern: NotRequired[str]
    max_length: NotRequired[int]


class KeyAuth(TypedDict):
    type: Literal["api_key", "api_key_pair", "basic", "bearer_token"]
    fields: list[AuthField]
    help: NotRequired[str]


class GeneratedKeyAuth(TypedDict):
    """A key pair DCS generates (v2): the acquire worker keeps the private half (P4-Q7)."""

    type: Literal["generated_key_pair"]
    algorithm: Literal["rsa_2048", "ed25519"]
    help: NotRequired[str]


class ConfigSchema(TypedDict):
    type: Literal["object"]
    properties: dict[str, dict[str, Any]]
    required: NotRequired[list[str]]
    additionalProperties: Literal[False]


class Stream(TypedDict):
    name: str
    title: str
    primary_key: list[str]
    cursor_field: str | None
    default: bool
    description: NotRequired[str]
    history: NotRequired[str | dict[str, int]]


class RateLimit(TypedDict):
    strategy: Literal["header_retry_after", "fixed"]
    default_rps: float
    burst: NotRequired[int]
    scope: NotRequired[Literal["credential", "app"]]


class Signature(TypedDict):
    scheme: str
    header: str
    secret: Literal["app", "source"]
    encoding: NotRequired[Literal["hex", "base64"]]


class Webhooks(TypedDict):
    streams: list[str]
    signature: Signature


class Snippet(TypedDict):
    language: Literal["sql", "javascript", "shell"]
    text: str
    help: NotRequired[str]


class Database(TypedDict):
    engine: str
    namespace: Literal["schema", "database", "dataset"]
    transport: Literal["tls", "https", "file"]
    networks: list[Literal["direct", "ssh", "bridge"]]
    snippet: NotRequired[Snippet]
    default_namespaces: NotRequired[list[str]]


class ConnectorSpec(TypedDict):
    connector_spec_version: Literal["1.0", "2.0"]
    connector: str
    version: str
    auth: list[OAuth | KeyAuth | GeneratedKeyAuth]
    config_schema: ConfigSchema
    streams: list[Stream]
    rate_limit: RateLimit
    hosts: NotRequired[list[str]]
    webhooks: NotRequired[Webhooks]
    database: NotRequired[Database]


def schema(version: str = LATEST) -> dict[str, Any]:
    """The schema of ``version`` (``"1.0"`` or ``"2.0"``)."""
    return load(VERSIONS[version])


def version_of(doc: Any) -> str:
    """The version a document is checked against: the one it names, else the latest."""
    named = doc.get("connector_spec_version") if isinstance(doc, dict) else None
    return named if isinstance(named, str) and named in VERSIONS else LATEST


def _default_errors(name: str, prop: dict[str, Any]) -> list[str]:
    if "default" not in prop:
        return []
    at, default = f"/config_schema/properties/{name}/default", prop["default"]
    if "enum" in prop and default not in prop["enum"]:
        return [f"{at}: not one of the property's values"]
    if prop["type"] == "array" and any(v not in prop["items"]["enum"] for v in default):
        return [f"{at}: not one of the property's values"]
    if prop["type"] not in ("integer", "number"):
        return []
    if prop["type"] == "integer" and default != int(default):
        return [f"{at}: not a whole number"]
    if "minimum" in prop and default < prop["minimum"]:
        return [f"{at}: below the minimum"]
    if "maximum" in prop and default > prop["maximum"]:
        return [f"{at}: above the maximum"]
    return []


def spec_errors(doc: Any) -> list[str]:
    """Every rule ``doc`` breaks, at most 20."""
    errors = schema_errors(VERSIONS[version_of(doc)], doc)
    if errors:
        return errors
    names = [s["name"] for s in doc["streams"]]
    errors += [f"/streams/{i}/name: unique" for i, n in enumerate(names) if n in names[:i]]
    database = doc.get("database")
    if database is not None:
        errors += _database_errors(doc, database)
    elif not any(s["default"] for s in doc["streams"]):
        errors.append("/streams: at least one chosen by default")
    for i, stream in enumerate(doc["streams"]):
        if stream.get("history") == "from_connection" and stream["cursor_field"] is None:
            errors.append(f"/streams/{i}/cursor_field: a stream served from connection reads changes")
    if not doc["auth"] and (database is None or database["networks"] != ["bridge"]):
        errors.append("/auth: minItems")
    types = [a["type"] for a in doc["auth"]]
    errors += [f"/auth/{i}/type: unique" for i, t in enumerate(types) if t in types[:i]]
    settings = doc["config_schema"]["properties"]
    for i, auth in enumerate(doc["auth"]):
        if auth["type"] not in KEY_AUTH:
            continue
        fields = [f["name"] for f in auth["fields"]]
        errors += [f"/auth/{i}/fields/{j}/name: unique" for j, n in enumerate(fields) if n in fields[:j]]
        errors += [
            f"/auth/{i}/fields/{j}/name: also a setting" for j, n in enumerate(fields) if n in settings
        ]
        if not any(f["secret"] for f in auth["fields"]):
            errors.append(f"/auth/{i}/fields: at least one secret")
    for j, name in enumerate(doc["config_schema"].get("required", [])):
        if name not in settings:
            errors.append(f"/config_schema/required/{j}: not a property")
    for name, prop in settings.items():
        errors += _default_errors(name, prop)
    for j, host in enumerate(doc.get("hosts", [])):
        prop = settings.get(host)
        if prop is None or prop["type"] != "string" or prop.get("format") not in ("uri", "hostname"):
            errors.append(f"/hosts/{j}: a string setting with format uri or hostname")
    for j, stream in enumerate(doc.get("webhooks", {}).get("streams", [])):
        if stream not in names:
            errors.append(f"/webhooks/streams/{j}: not a stream")
    return finish(errors)


def _database_errors(doc: dict[str, Any], database: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    if doc["streams"]:
        errors.append("/streams: a database's streams are the tables discovery finds")
    if "webhooks" in doc:
        errors.append("/webhooks: a database takes none")
    networks = database["networks"]
    if database["transport"] == "file" and networks != ["bridge"]:
        errors.append("/database/networks: a file is read only through the Bridge")
    if database["transport"] != "tls" and "ssh" in networks:
        errors.append("/database/networks: an SSH tunnel carries the engine's own protocol only")
    if database["transport"] == "tls" and "direct" in networks and not doc.get("hosts"):
        errors.append("/hosts: a database reached directly names its host setting")
    if "snippet" not in database and networks != ["bridge"]:
        errors.append("/database/snippet: required")
    return errors


def takes_ssh(spec: ConnectorSpec) -> bool:
    """Whether the engine can be reached through an SSH server of its owner's (ADR-0175)."""
    return is_database(spec) and "ssh" in spec["database"]["networks"]


def on_the_machine(spec: ConnectorSpec) -> bool:
    """Whether its owner's machine signs in, and nothing else can (no ``auth``): DCS has no address, user or password of
    it, and a source of channel ``database`` cannot be made of it (ADR-0180)."""
    return is_database(spec) and not spec["auth"]


def is_warehouse(spec: ConnectorSpec) -> bool:
    """Whether the engine is asked over the vendor's own HTTPS address (ADR-0173): it shows the vendor's certificate and
    charges its owner for what it is asked."""
    return is_database(spec) and spec["database"]["transport"] == "https"


def is_database(spec: ConnectorSpec) -> bool:
    """Whether the spec is a database connector's (v2's ``database`` block)."""
    return "database" in spec


def validate_spec(doc: Any) -> ConnectorSpec:
    errors = spec_errors(doc)
    if errors:
        raise ConnectorSpecError(errors)
    spec: ConnectorSpec = doc
    return spec


def secret_fields(spec: ConnectorSpec, auth_type: str) -> frozenset[str]:
    """The write-only fields of one of the spec's key auths (empty for OAuth, whose tokens are all secret)."""
    auth = key_auth(spec, auth_type)
    return frozenset() if auth is None else frozenset(f["name"] for f in auth["fields"] if f["secret"])


def key_auth(spec: ConnectorSpec, auth_type: str) -> KeyAuth | None:
    """One of the spec's key auths by type; ``None`` for OAuth (P4-T5b), a generated key pair and a type the spec does
    not have."""
    for auth in spec["auth"]:
        if auth["type"] in KEY_AUTH and auth["type"] == auth_type:
            return auth  # type: ignore[return-value]
    return None


def generated_auth(spec: ConnectorSpec) -> GeneratedKeyAuth | None:
    """The spec's generated key pair (v2), if it offers one."""
    for auth in spec["auth"]:
        if auth["type"] == "generated_key_pair":
            return auth
    return None


def oauth_auth(spec: ConnectorSpec) -> OAuth | None:
    """The spec's OAuth sign-in (P4-T5b, ADR-0122), naming its provider; ``None`` when it offers none."""
    for auth in spec["auth"]:
        if auth["type"] == "oauth2":
            return auth
    return None


def settings_errors(spec: ConnectorSpec, settings: Any) -> list[str]:
    """What a source's ``settings`` break in the spec's ``config_schema``, formats included (path and rule, never a
    value)."""
    from jsonschema import Draft202012Validator, FormatChecker

    from dcs_contracts._contract import pointer

    validator = Draft202012Validator(dict(spec["config_schema"]), format_checker=FormatChecker())
    found = {(pointer(list(e.absolute_path)), str(e.validator)) for e in validator.iter_errors(settings)}
    return finish([f"{path}: {rule}" for path, rule in found])


def typed_host(value: Any) -> str:
    """A host setting as its owner typed it, written one way: spaces, case and a last dot or slash say nothing."""
    return str(value or "").strip().rstrip("./").lower()


def credential_hosts(
    spec: ConnectorSpec, settings: Mapping[str, Any], through: str | None = None
) -> str | None:
    """The hosts a source's credential is sent to by its ``settings`` (the spec's ``hosts``), as text to compare;
    ``None`` when the vendor's own addresses are the only ones. control-api seals it with a credential and the acquire
    worker uses the credential for nothing else (ADR-0166). ``through``: the SSH server they are reached through
    (ADR-0175), which says which machine a host's name means."""
    names = spec.get("hosts", [])
    if not names:
        return None
    hosts = {n: typed_host(settings.get(n)) for n in names}
    if through is not None:
        hosts[THROUGH] = typed_host(through)
    return json.dumps(hosts, sort_keys=True)


def credential_errors(spec: ConnectorSpec, auth_type: str, fields: Any) -> list[str]:
    """What the fields an owner sends for a key auth break: every field the auth lists, each a non-empty string
    within its length that matches its pattern, and nothing else. Never a value, nor a name the owner made up."""
    auth = key_auth(spec, auth_type)
    if auth is None:
        return ["/auth_type: not one of the connector's key auths"]
    if not isinstance(fields, dict):
        return ["/credentials: an object"]
    errors: list[str] = []
    for field in auth["fields"]:
        at, value = f"/credentials/{field['name']}", fields.get(field["name"])
        if value is None:
            errors.append(f"{at}: required")
        elif not isinstance(value, str) or not value:
            errors.append(f"{at}: a string")
        elif len(value) > field.get("max_length", MAX_FIELD):
            errors.append(f"{at}: maxLength")
        elif "pattern" in field and re.search(field["pattern"], value) is None:
            errors.append(f"{at}: pattern")
    if set(fields) - {f["name"] for f in auth["fields"]}:
        errors.append("/credentials: only the auth type's fields")
    return finish(errors)


def main(argv: Sequence[str] | None = None) -> int:
    """``python -m dcs_contracts.connector_spec spec.json``: prints the errors, exits 1 when there are any."""
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 1:
        print("usage: python -m dcs_contracts.connector_spec <spec.json>", file=sys.stderr)
        return 2
    with open(args[0], encoding="utf-8") as handle:
        errors = spec_errors(json.load(handle))
    for error in errors:
        print(error)
    return 1 if errors else 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
