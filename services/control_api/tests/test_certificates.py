"""What an owner's certificate may be, and what DCS keeps and shows of it (P5-T2c, ADR-0166)."""

from __future__ import annotations

import hashlib
import ssl
from datetime import UTC, datetime, timedelta

import pytest

from control_api.certificates import MAX_BYTES, CertificateError, as_pem, from_der, from_pem, trusted
from control_api.certificates_testing import authority, issue
from control_api.config.catalog import SETTINGS_BY_KEY, SettingValueError, egress_addresses_key
from control_api.world import REGIONS

CA = authority()
SERVER = CA.server("db.shop.example", "203.0.113.9")
ALONE = issue("stone-01", "db.shop.example")  # signed itself, with no word on being a CA


def test_a_certificate_is_shown_by_its_names_dates_and_fingerprint() -> None:
    shown = from_der(SERVER.der)
    assert (shown.subject, shown.issuer) == ("db.internal", "Shop floor CA")
    assert shown.names == ("db.shop.example", "203.0.113.9")
    assert shown.sha256 == hashlib.sha256(SERVER.der).hexdigest() == SERVER.sha256
    assert not shown.self_signed and not shown.signs
    assert not shown.expired(datetime.now(UTC)) and shown.expired(datetime.now(UTC) + timedelta(days=91))
    ca = from_der(CA.der)
    assert ca.self_signed and ca.signs and ca.names == ()
    assert from_der(ALONE.der).self_signed


def test_a_name_alone_does_not_make_a_certificate_its_own_issuer() -> None:
    posing = issue("Shop floor CA", signer=CA)  # the CA's name, the CA's signature, another key
    shown = from_der(posing.der)
    assert shown.subject == shown.issuer and not shown.self_signed and not shown.signs


def test_words_that_would_disturb_the_page_are_left_out() -> None:
    assert from_der(issue("shop\u202emoc.elpmaxe\x07").der).subject == "shopmoc.elpmaxe"


def test_only_what_was_read_is_kept() -> None:
    pasted = f"Bag Attributes\n    friendlyName: head office\n{CA.pem}\nmy notes: the password is hunter2\n"
    found = trusted("ca", pasted.replace("\n", "\r\n"))
    assert as_pem(found) == CA.pem
    assert ssl.PEM_cert_to_DER_cert(as_pem(found)) == CA.der


def test_a_bundle_keeps_its_order() -> None:
    second = authority("Second CA")
    found = trusted("ca", second.pem + CA.pem)
    assert [c.subject for c in found] == ["Second CA", "Shop floor CA"]
    assert as_pem(found) == second.pem + CA.pem


@pytest.mark.parametrize(
    ("mode", "text", "check_name", "words"),
    [
        ("ca", "", True, "PEM form"),
        ("ca", "a word", True, "PEM form"),
        ("ca", "-----BEGIN CERTIFICATE-----\nbm90IG9uZQ==\n-----END CERTIFICATE-----\n", True, "can read"),
        ("ca", "-----BEGIN CERTIFICATE-----\nno end", True, "can read"),
        ("ca", CA.pem + CA.key_pem, True, "private key"),
        ("pinned", SERVER.key_pem, True, "private key"),
        ("ca", SERVER.pem, True, "not a CA's certificate"),
        ("ca", CA.pem + SERVER.pem, True, "not a CA's certificate"),  # one of them is enough
        ("ca", CA.pem + authority("Another CA").pem, False, "signs that server alone"),
        ("ca", authority(days=-1).pem, True, "expired"),
        ("pinned", CA.server("db", days=-1).pem, True, "expired"),
        ("pinned", SERVER.pem + CA.pem, True, "one certificate"),
        ("ca", CA.pem + "x" * MAX_BYTES, True, "larger than 64 KiB"),
        ("ca", CA.pem * 41, True, "more than 40"),
    ],
)
def test_what_a_server_cannot_be_trusted_by_is_refused_in_words(
    mode: str, text: str, check_name: bool, words: str
) -> None:
    with pytest.raises(CertificateError, match=words) as refused:
        trusted(mode, text, check_name=check_name)  # type: ignore[arg-type]
    assert "hunter2" not in str(refused.value) and "BEGIN" not in str(refused.value).replace(
        "-----BEGIN CERTIFICATE-----", ""
    )


def test_what_a_server_can_be_trusted_by() -> None:
    assert [c.subject for c in trusted("ca", CA.pem, check_name=False)] == ["Shop floor CA"]
    assert [c.subject for c in trusted("ca", ALONE.pem)] == ["stone-01"]  # its own CA
    assert [c.subject for c in trusted("pinned", SERVER.pem)] == ["db.internal"]
    old = authority("Old CA", days=-1)
    assert len(trusted("ca", old.pem + CA.pem)) == 2  # a bundle holds the CA before beside the one in use


def test_a_servers_bytes_that_are_no_certificate_are_refused() -> None:
    with pytest.raises(CertificateError):
        from_der(b"\x30\x03\x02\x01\x01")
    with pytest.raises(CertificateError):
        from_pem("-----BEGIN CERTIFICATE-----\n-----END CERTIFICATE-----")


# ------------------------------------------------------------------------------- the addresses DCS connects from
def test_each_region_lists_its_own_addresses_and_a_staff_admin_does() -> None:
    for code, name, _status, _sort in REGIONS:
        setting = SETTINGS_BY_KEY[egress_addresses_key(code)]
        assert name in setting.label and setting.guarded and list(setting.default) == []


def test_addresses_are_public_small_ranges_written_one_way() -> None:
    setting = SETTINGS_BY_KEY[egress_addresses_key("ap-south-1")]
    typed = [" 13.232.10.20 ", "13.232.10.32/28", "13.232.10.20/32", "2406:da1a:10::1", "2406:DA1A:0010::1"]
    assert setting.validate(typed) == ["13.232.10.20", "13.232.10.32/28", "2406:da1a:10::1"]
    assert setting.validate([]) == []


@pytest.mark.parametrize(
    ("typed", "words"),
    [
        ("13.232.10.20", "a list of addresses"),
        ([13], "a list of addresses"),
        (["dcs.example.com"], "line 1: not an IP address"),
        (["13.232.10.20", "13.232.10.20/28"], "line 2: not an IP address"),  # not where a range starts
        (["10.0.0.4"], "line 1: not a public address"),
        (["169.254.169.254"], "not a public address"),
        (["224.0.0.1"], "not a public address"),
        (["0.0.0.0/0"], "not a public address|a range of at most"),
        (["13.232.0.0/16"], "a range of at most /24"),
        (["2406:da1a::/32"], "a range of at most /64"),
        ([f"13.232.10.{n}" for n in range(21)], "at most 20"),
    ],
)
def test_an_address_owners_should_not_let_in_is_refused(typed: object, words: str) -> None:
    with pytest.raises(SettingValueError, match=words):
        SETTINGS_BY_KEY[egress_addresses_key("ap-south-1")].validate(typed)
