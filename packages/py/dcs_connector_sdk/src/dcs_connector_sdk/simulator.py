"""The vendor simulator (plan D10, P4-T5b2, ADR-0122): a mock OAuth authorisation server and the connectors' cassettes
served as an API, for ``make dev``, CI and the demo. Never in staging or production: control-api and the acquire worker
point at it only when the deployment names it (``vendor_simulator_url``, refused there), and a tenant can never choose
it.

* ``GET /oauth/<provider>/authorize``: the sign-in page. It checks what a vendor checks (the provider, ``code``, the
  simulator's client ID, a callback address, a state, PKCE's S256 challenge where the provider takes PKCE) and shows
  Allow and Deny. Allow sends the browser back with a code (single use, five minutes, bound to the client, callback
  address, scope and challenge); Deny with ``error=access_denied``.
* ``POST /oauth/<provider>/token``: ``authorization_code`` (the code's bindings and the PKCE verifier checked) and
  ``refresh_token`` (the provider's refresh semantics: a static refresh token stays, a rotating one is replaced and the
  old one refused). The app's secret in the form or as HTTP Basic; a wrong one is ``invalid_client``.
* ``POST /oauth/<provider>/revoke`` (RFC 7009) and ``POST /_sim/revoke?provider=``: revoke one token, or every token
  of a provider ("revoked at the vendor", P4-T5c's demo).
* ``/api/<connector>/<path>``: the connector's cassettes (``<dir>/*/cassettes/*.json``, by their ``connector``). A
  request is answered by the first interaction with the same method, path and query whose non-sign-in headers it has;
  every interaction answers any number of times, so a source syncs again. A token the simulator issued and revoked, or
  that expired, is 401 ``invalid_token`` in whichever sign-in header it comes (a bearer, Shopify's
  ``X-Shopify-Access-Token``). Nothing answers: 501.
* ``GET /_sim/health``.

It logs a request's method and path, never its query or body: those carry codes and tokens. Standard library only, as
the sandbox's sidecar is, so it runs from any image that has the SDK:
``python -m dcs_connector_sdk.simulator --port 8090 --cassettes /connectors``.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import html
import json
import logging
import re
import secrets
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from dcs_connector_sdk.cassette import (
    AUTH_HEADERS,
    Cassette,
    CassetteError,
    Interaction,
    load,
    request_body,
)
from dcs_connector_sdk.oauth import Provider, load_providers

log = logging.getLogger(__name__)

CLIENT_ID = "dcs-sim-client"
CLIENT_SECRET = "dcs-sim-secret"  # noqa: S105 - the simulator's own fake app, dev and CI only
CODE_TTL_S = 300
DEFAULT_LIFETIME_S = 3600
MAX_BODY = 64 * 1024
# A drive's picker, standing in for Google Picker (ADR-0148): ``/picker/<connector>?origin=...&channel=...`` lists the
# files its cassettes describe and posts the picks to the opener at ``origin`` only.
PICKER_PATH = "/picker/"
ORIGIN = re.compile(r"https?://[A-Za-z0-9.\-]+(:[0-9]{1,5})?")
CHANNEL = re.compile(r"[A-Za-z0-9_\-]{8,64}")


# ------------------------------------------------------------------------------------- pointing at the simulator
def simulated(provider: Provider, services_url: str, browser_url: str | None = None) -> Provider:
    """The provider with the simulator's addresses: the sign-in page where a browser reaches it, the token and
    revocation endpoints where the services do. A regional provider's servers, and a provider's account hosts
    (ADR-0136), are dropped: the simulator is its one server, and a callback's server is ignored. Its sign-in page is
    OAuth's own, so a provider's app ID parameter is dropped too (ADR-0137)."""
    services = services_url.rstrip("/")
    browser = (browser_url or services_url).rstrip("/")
    return replace(
        provider,
        authorize_url=f"{browser}/oauth/{provider.id}/authorize",
        token_url=f"{services}/oauth/{provider.id}/token",
        revoke_url=f"{services}/oauth/{provider.id}/revoke",
        regional=None,
        account_host=None,
        app_id_param=None,
    )


def simulated_base_url(connector_id: str, base_url: str, services_url: str) -> str:
    """A connector's address at the simulator: ``/api/<connector>`` and the vendor address's own path, so the paths a
    connector asks for are the paths its cassettes hold."""
    path = urlsplit(base_url).path.rstrip("/")
    return f"{services_url.rstrip('/')}/api/{connector_id}{path}"


# ------------------------------------------------------------------------------------------------ state
@dataclass
class _Grant:
    provider: str
    client_id: str
    redirect_uri: str
    scope: str
    challenge: str | None
    expires: float


@dataclass
class _Token:
    provider: str
    scope: str
    expires: float
    family: str  # the sign-in it descends from: revoking one token revokes its refresh line
    revoked: bool = False


@dataclass
class Simulator:
    """What the simulator holds: the providers, the cassettes by connector, the codes and tokens it issued."""

    providers: Mapping[str, Provider] = field(default_factory=load_providers)
    cassettes: Mapping[str, tuple[Cassette, ...]] = field(default_factory=dict)
    client_id: str = CLIENT_ID
    client_secret: str = CLIENT_SECRET
    clock: Callable[[], float] = time.time
    codes: dict[str, _Grant] = field(default_factory=dict)
    access: dict[str, _Token] = field(default_factory=dict)
    refresh: dict[str, _Token] = field(default_factory=dict)
    lock: threading.Lock = field(default_factory=threading.Lock)

    # ------------------------------------------------------------------ sign-in
    def grant(
        self, provider: Provider, client_id: str, redirect_uri: str, scope: str, challenge: str | None
    ) -> str:
        code = "sim_code_" + secrets.token_urlsafe(24)
        with self.lock:
            self.codes[code] = _Grant(
                provider.id, client_id, redirect_uri, scope, challenge, self.clock() + CODE_TTL_S
            )
        return code

    def _issue(self, provider: Provider, scope: str, family: str, refresh: str | None) -> dict[str, Any]:
        lifetime = provider.access_lifetime_s or DEFAULT_LIFETIME_S
        access = "sim_at_" + secrets.token_urlsafe(24)
        token = _Token(provider.id, scope, self.clock() + lifetime, family)
        self.access[access] = token
        answer: dict[str, Any] = {"access_token": access, "token_type": "bearer", "expires_in": lifetime}
        answer.update(
            {name: rule.example for name, rule in provider.keep.items()}
        )  # an account's API address
        if scope:
            answer["scope"] = scope
        if provider.refresh != "none":
            if refresh is None:
                refresh = "sim_rt_" + secrets.token_urlsafe(24)
            self.refresh[refresh] = replace(token, expires=float("inf"))
            answer["refresh_token"] = refresh
        return answer

    def exchange(self, provider: Provider, form: Mapping[str, str]) -> tuple[int, dict[str, Any]]:
        """The token endpoint's answer for an authorised client: status and JSON."""
        grant_type = form.get("grant_type")
        with self.lock:
            if grant_type == "authorization_code":
                grant = self.codes.pop(form.get("code", ""), None)  # used once, whatever follows
                if (
                    grant is None
                    or grant.provider != provider.id
                    or grant.expires < self.clock()
                    or grant.client_id != form.get("client_id", grant.client_id)
                    or grant.redirect_uri != form.get("redirect_uri")
                    or not _verifier_fits(grant.challenge, form.get("code_verifier"))
                ):
                    return 400, {"error": "invalid_grant"}
                return 200, self._issue(provider, grant.scope, secrets.token_hex(8), None)
            if grant_type == "refresh_token":
                old = form.get("refresh_token", "")
                token = self.refresh.get(old)
                if token is None or token.revoked or token.provider != provider.id:
                    return 400, {"error": "invalid_grant"}
                if provider.refresh == "rotating":
                    del self.refresh[old]
                    return 200, self._issue(provider, token.scope, token.family, None)
                return 200, self._issue(provider, token.scope, token.family, old)
        return 400, {"error": "unsupported_grant_type"}

    def revoke(self, provider: str, token: str | None = None) -> int:
        """Revoke one token's sign-in, or every sign-in of the provider; how many tokens it ended."""
        with self.lock:
            families = {
                t.family
                for t in (*self.access.values(), *self.refresh.values())
                if t.provider == provider and token is None
            }
            if token is not None:
                found = self.access.get(token) or self.refresh.get(token)
                if found is not None and found.provider == provider:
                    families.add(found.family)
            ended = 0
            for t in (*self.access.values(), *self.refresh.values()):
                if t.family in families and not t.revoked:
                    t.revoked = True
                    ended += 1
            return ended

    def signed_in(self, headers: Mapping[str, str]) -> bool:
        """False when a sign-in header (a bearer, Shopify's ``X-Shopify-Access-Token`` ...) holds a token the simulator
        issued that is revoked or expired; any other sign-in passes (a cassette's fake key)."""
        values = [v.strip() for k, v in headers.items() if k.lower() in AUTH_HEADERS]
        with self.lock:
            for value in values:
                token = self.access.get(value[7:].strip() if value.lower().startswith("bearer ") else value)
                if token is not None and (token.revoked or token.expires < self.clock()):
                    return False
        return True

    # ------------------------------------------------------------------ the API
    def pickable(self, connector: str) -> list[dict[str, str]]:
        """The files a connector's cassettes describe (an answer with an ``id``, a ``name`` and a media type), once
        each: what the simulated picker offers."""
        found: dict[str, dict[str, str]] = {}
        for cassette in self.cassettes.get(connector, ()):
            for item in cassette.interactions:
                try:
                    doc = json.loads(item.body) if item.status == 200 and item.body else None
                except ValueError:
                    continue
                if isinstance(doc, dict) and all(
                    isinstance(doc.get(k), str) for k in ("id", "name", "mimeType")
                ):
                    found.setdefault(doc["id"], {"id": doc["id"], "name": doc["name"]})
        return list(found.values())

    def answer(
        self,
        connector: str,
        method: str,
        path: str,
        query: Mapping[str, str],
        headers: Mapping[str, str],
        body: str | None = None,
    ) -> Interaction | None:
        lowered = {k.lower(): v for k, v in headers.items()}
        for cassette in self.cassettes.get(connector, ()):
            for item in cassette.interactions:
                if item.method != method or item.path != path or dict(item.query) != dict(query):
                    continue
                if item.request_json is not None and item.request_json != body:
                    continue
                wanted = {k.lower(): v for k, v in item.headers.items() if k.lower() not in AUTH_HEADERS}
                if all(lowered.get(k) == v for k, v in wanted.items()):
                    return item
        return None


def _verifier_fits(challenge: str | None, verifier: str | None) -> bool:
    if challenge is None:
        return verifier is None
    if not verifier:
        return False
    digest = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return hmac.compare_digest(digest, challenge)


def load_cassettes(directory: Path) -> dict[str, tuple[Cassette, ...]]:
    """Every ``*/cassettes/*.json`` under ``directory`` (the repository's ``connectors/``), by connector."""
    found: dict[str, list[Cassette]] = {}
    for path in sorted(directory.glob("*/cassettes/*.json")):
        try:
            cassette = load(path)
        except (CassetteError, ValueError, OSError):  # a malformed file, or not JSON at all
            log.warning("a cassette the simulator cannot read", extra={"file": path.name})
            continue
        found.setdefault(cassette.connector, []).append(cassette)
    return {k: tuple(v) for k, v in found.items()}


# ------------------------------------------------------------------------------------------------ HTTP
def _with_query(url: str, params: Mapping[str, str]) -> str:
    parts = urlsplit(url)
    query = parse_qsl(parts.query, keep_blank_values=True) + list(params.items())
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), ""))


_PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8"><title>{title}</title>
<style>body{{font-family:system-ui,sans-serif;max-width:32rem;margin:4rem auto;padding:0 1rem;color:#1f2937}}
a{{display:inline-block;margin-right:1rem;padding:.5rem 1rem;border-radius:.375rem;text-decoration:none}}
.allow{{background:#2563eb;color:#fff}}.deny{{border:1px solid #9ca3af;color:#1f2937}}
.note{{color:#6b7280;font-size:.875rem}}</style></head><body>{body}</body></html>"""


class _Handler(BaseHTTPRequestHandler):
    server: _Server
    protocol_version = "HTTP/1.1"

    # ---- plumbing
    def log_message(self, format: str, *args: Any) -> None:
        log.info(
            "simulator %s %s", self.command, urlsplit(self.path).path
        )  # never the query: codes and tokens

    def _send(
        self, status: int, body: bytes, content_type: str, headers: Mapping[str, str] | None = None
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status: int, doc: Any) -> None:
        self._send(status, json.dumps(doc).encode(), "application/json")

    def _page(self, status: int, title: str, body: str) -> None:
        page = _PAGE.format(title=html.escape(title), body=body)
        self._send(status, page.encode(), "text/html; charset=utf-8")

    def _redirect(self, location: str) -> None:
        self._send(HTTPStatus.FOUND, b"", "text/plain", {"Location": location})

    def _raw(self) -> str:
        size = int(self.headers.get("Content-Length") or 0)
        if size > MAX_BODY:
            return ""
        return self.rfile.read(size).decode("utf-8", "replace") if size else ""

    def _form(self) -> dict[str, str]:
        return dict(parse_qsl(self._raw(), keep_blank_values=True))

    # ---- routing
    def do_GET(self) -> None:
        self._route("GET")

    def do_POST(self) -> None:
        self._route("POST")

    def do_PUT(self) -> None:
        self._route("PUT")

    def do_PATCH(self) -> None:
        self._route("PATCH")

    def do_DELETE(self) -> None:
        self._route("DELETE")

    def _route(self, method: str) -> None:
        parts = urlsplit(self.path)
        query = dict(parse_qsl(parts.query, keep_blank_values=True))
        segments = parts.path.split("/")
        sim = self.server.sim
        if parts.path == "/_sim/health":
            self._json(200, {"ok": True})
        elif parts.path == "/_sim/revoke" and method == "POST":
            self._json(200, {"revoked": sim.revoke(query.get("provider", ""))})
        elif len(segments) == 4 and segments[1] == "oauth":
            provider = sim.providers.get(segments[2])
            if provider is None:
                self._json(404, {"error": "unknown_provider"})
            elif segments[3] == "authorize" and method == "GET":
                self._authorize(provider, query)
            elif segments[3] == "token" and method == "POST":
                self._token(provider)
            elif segments[3] == "revoke" and method == "POST":
                sim.revoke(provider.id, self._form().get("token", ""))
                self._send(200, b"", "text/plain")
            else:
                self._json(405, {"error": "method_not_allowed"})
        elif len(segments) == 3 and segments[1] == "picker" and method == "GET":
            self._picker(segments[2], query)
        elif len(segments) >= 3 and segments[1] == "api" and segments[2]:
            self._api(method, segments[2], "/" + "/".join(segments[3:]), query)
        else:
            self._json(404, {"error": "not_found"})

    # ---- a drive's picker
    def _picker(self, connector: str, q: dict[str, str]) -> None:
        origin, channel = q.get("origin", ""), q.get("channel", "")
        if ORIGIN.fullmatch(origin) is None or CHANNEL.fullmatch(channel) is None:
            self._page(400, "Picker", "<p>The picker needs the page's origin and a channel.</p>")
            return
        files = self.server.sim.pickable(connector)
        rows = "".join(
            f'<li><label><input type="checkbox" value="{i}"> {html.escape(f["name"])}</label></li>'
            for i, f in enumerate(files)
        )
        data = html.escape(json.dumps({"origin": origin, "channel": channel, "files": files}))
        script = (
            "const d=JSON.parse(document.getElementById('d').textContent);"
            "function send(picks){if(window.opener){window.opener.postMessage({channel:d.channel,picks},d.origin)}"
            "window.close()}"
            "document.getElementById('ok').onclick=()=>send([...document.querySelectorAll('input:checked')]"
            ".map(c=>d.files[Number(c.value)]));"
            "document.getElementById('no').onclick=()=>send([]);"
        )
        self._page(
            200,
            "Pick files (simulated)",
            f"<h1>Pick files (simulated)</h1><ul>{rows or '<li>No files.</li>'}</ul>"
            f'<button id="ok">Select</button> <button id="no">Cancel</button>'
            f'<script type="application/json" id="d">{data}</script><script>{script}</script>',
        )

    # ---- OAuth
    def _authorize(self, provider: Provider, q: dict[str, str]) -> None:
        sim = self.server.sim
        redirect = q.get("redirect_uri", "")
        problems = []
        if q.get("response_type") != "code":
            problems.append("response_type must be code")
        if q.get("client_id") != sim.client_id:
            problems.append("the client ID is not the simulator's app")
        if urlsplit(redirect).scheme not in ("http", "https") or not urlsplit(redirect).netloc:
            problems.append("no callback address")
        if not q.get("state"):
            problems.append("no state")
        if provider.pkce and (not q.get("code_challenge") or q.get("code_challenge_method") != "S256"):
            problems.append("the provider takes PKCE with S256")
        if not provider.pkce and q.get("code_challenge"):
            problems.append("the provider takes no PKCE")
        if problems:
            items = "".join(f"<li>{html.escape(p)}</li>" for p in problems)
            self._page(400, "Sign-in refused", f"<h1>The sign-in request is not valid</h1><ul>{items}</ul>")
            return
        decision = q.get("decision")
        if decision == "allow":
            code = sim.grant(provider, q["client_id"], redirect, q.get("scope", ""), q.get("code_challenge"))
            # a provider that names a value in its callback (QuickBooks' realmId) gets the example's
            back = {name: rule.example for name, rule in provider.from_callback.items()}
            self._redirect(_with_query(redirect, {"code": code, "state": q["state"], **back}))
        elif decision == "deny":
            self._redirect(_with_query(redirect, {"error": "access_denied", "state": q["state"]}))
        else:
            here = {k: v for k, v in q.items() if k != "decision"}
            allow = html.escape("?" + urlencode({**here, "decision": "allow"}))
            deny = html.escape("?" + urlencode({**here, "decision": "deny"}))
            scopes = "".join(
                f"<li><code>{html.escape(s)}</code></li>" for s in q.get("scope", "").split() if s
            )
            self._page(
                200,
                f"{provider.title} (simulated)",
                f"<h1>{html.escape(provider.title)} (simulated)</h1>"
                f"<p>DCS asks to read your {html.escape(provider.title)} data with these permissions:</p>"
                f"<ul>{scopes or '<li>none</li>'}</ul>"
                f'<p><a class="allow" href="{allow}">Allow</a><a class="deny" href="{deny}">Deny</a></p>'
                '<p class="note">The DCS vendor simulator: development and CI only. No real account is used.</p>',
            )

    def _client_ok(self, form: dict[str, str]) -> bool:
        sim = self.server.sim
        client_id, secret = form.get("client_id"), form.get("client_secret")
        header = self.headers.get("Authorization") or ""
        if header.lower().startswith("basic "):
            try:
                client_id, _, secret = base64.b64decode(header[6:]).decode().partition(":")
            except ValueError:
                return False
            form.setdefault("client_id", client_id)
        return hmac.compare_digest(client_id or "", sim.client_id) and hmac.compare_digest(
            secret or "", sim.client_secret
        )

    def _token(self, provider: Provider) -> None:
        form = self._form()
        if not self._client_ok(form):
            self._json(401, {"error": "invalid_client"})
            return
        status, doc = self.server.sim.exchange(provider, form)
        self._json(status, doc)

    # ---- the API
    def _api(self, method: str, connector: str, path: str, query: dict[str, str]) -> None:
        sim = self.server.sim
        if not sim.signed_in(dict(self.headers.items())):
            self._json(401, {"error": "invalid_token"})
            return
        body = request_body(self._raw()) if method != "GET" else None  # read, so the connection stays usable
        headers = dict(self.headers.items())
        item = sim.answer(connector, method, path, query, headers, body)
        if item is None:
            self._json(501, {"error": "not_in_cassette", "method": method, "path": path})
            return
        content_type = next(
            (v for k, v in item.response_headers.items() if k.lower() == "content-type"), None
        )
        extra = {
            k: v
            for k, v in item.response_headers.items()
            if k.lower() not in ("content-type", "content-length")
        }
        self._send(item.status, item.body, content_type or "application/json", extra)


class _Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address: tuple[str, int], sim: Simulator) -> None:
        super().__init__(address, _Handler)
        self.sim = sim


def serve(sim: Simulator, host: str = "127.0.0.1", port: int = 0) -> _Server:
    """A running simulator in a background thread (``server.server_address`` has its port); ``shutdown()`` ends it."""
    server = _Server((host, port), sim)
    threading.Thread(target=server.serve_forever, name="vendor-simulator", daemon=True).start()
    return server


def main(argv: Iterable[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="python -m dcs_connector_sdk.simulator", description=__doc__.split("\n")[0]
    )
    parser.add_argument("--host", default="0.0.0.0")  # noqa: S104 - a container's port, dev and CI only
    parser.add_argument("--port", type=int, default=8090)
    parser.add_argument("--cassettes", type=Path, default=Path("/connectors"))
    args = parser.parse_args(list(argv) if argv is not None else None)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    sim = Simulator(cassettes=load_cassettes(args.cassettes))
    log.info(
        "vendor simulator: %d providers, cassettes for %s",
        len(sim.providers),
        sorted(sim.cassettes) or "none",
    )
    server = _Server((args.host, args.port), sim)
    try:
        server.serve_forever()
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
