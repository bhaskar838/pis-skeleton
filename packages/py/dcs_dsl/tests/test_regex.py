"""The regex subset (ADR-0064): what it accepts, the canonical form both engines read alike, and every refusal."""

from __future__ import annotations

import re

import pytest

from dcs_dsl.regex import MAX_GROUPS, MAX_NESTING, MAX_PATTERN, NBSP, PatternError, pattern, replacement


@pytest.mark.parametrize(
    ("source", "body", "groups"),
    [
        ("abc", "abc", 0),
        ("^inv-(\\d+)$", "^inv-([0-9]+)$", 1),
        ("a.b", "a[^\\n]b", 0),
        ("\\w+", "[0-9A-Z_a-z]+", 0),
        ("\\s", f"[\\t\\n\\r {NBSP}]", 0),
        ("\\D\\W\\S", f"[^0-9][^0-9A-Z_a-z][^\\t\\n\\r {NBSP}]", 0),
        ("[^,]+", "[^,]+", 0),
        ("[c-a\\d_]".replace("c-a", "a-c"), "[0-9_a-c]", 0),
        ("[ba]", "[ab]", 0),
        ("[]a]", "[\\]a]", 0),
        ("[^]a]", "[^\\]a]", 0),
        ("[a-]", "[\\-a]", 0),
        ("[-a]", "[\\-a]", 0),
        ("[a\\-z]", "[\\-az]", 0),
        ("[\\^x\\[]", "[\\[\\^x]", 0),
        ("[\\t\\s]", f"[\\t\\n\\r {NBSP}]", 0),
        ("[\\d-z]", "[\\-0-9z]", 0),
        ("\\.\\(x\\)", "\\.\\(x\\)", 0),
        ("a\\-b\\ c\\/d", "a-b c/d", 0),
        ("}", "\\}", 0),
        ("]", "\\]", 0),
        ("a\tb", "a\\tb", 0),
        ("a\\tb\\n\\r", "a\\tb\\n\\r", 0),
        ("(?:ab|cd){2,3}", "(?:ab|cd){2,3}", 0),
        ("x{2}", "x{2}", 0),
        ("x{2,2}", "x{2}", 0),
        ("x{1,}", "x{1,}", 0),
        ("x{0,3}y", "x{0,3}y", 0),
        ("(a)(b)", "(a)(b)", 2),
        ("((a)|b)c", "((a)|b)c", 2),
        ("(a|b)+", "(a|b)+", 1),
        ("a|b", "a|b", 0),
        ("नमस्ते (\\d+)", "नमस्ते ([0-9]+)", 1),
        ("a?b", "a?b", 0),
    ],
)
def test_canonical_forms(source: str, body: str, groups: int) -> None:
    p = pattern(source)
    assert (p.flags, p.body, p.groups) == ("", body, groups)
    assert pattern(p.sql).sql == p.sql  # the canonical form is its own canonical form


def test_case_insensitive_patterns_and_the_wrapped_form() -> None:
    p = pattern("(?i)^gst(in)?: *(\\w{15})$")
    assert (p.flags, p.body, p.groups) == ("(?i)", "^gst(in)?: *([0-9A-Z_a-z]{15})$", 2)
    assert p.sql == "(?i)^gst(in)?: *([0-9A-Z_a-z]{15})$"
    assert p.wrapped == "(?i)(^gst(in)?: *([0-9A-Z_a-z]{15})$)"
    assert p.source == "(?i)^gst(in)?: *(\\w{15})$"


def test_canonical_patterns_mean_the_same_to_python() -> None:
    """The canonical form changes how a pattern is written, never what it matches."""
    cases = {
        "^inv-(\\d+)$": ["inv-12", "inv-", "INV-12", "inv-12x"],
        "[a\\-z]+": ["a-z", "b", "-", "az-"],
        "a.b": ["a b", "a\nb", "ab"],
        "\\s+x": [" x", " x", "\tx", "x"],
        "(?i)ab": ["AB", "aB", "b"],
    }
    for source, texts in cases.items():
        p = pattern(source)
        for text in texts:
            assert bool(re.search(source, text)) == bool(re.search(p.sql, text)), (source, text)


@pytest.mark.parametrize(
    ("source", "message", "offset"),
    [
        ("", "the pattern is empty", 0),
        ("x" * (MAX_PATTERN + 1), f"a pattern has at most {MAX_PATTERN} characters", MAX_PATTERN),
        ("a?", "the pattern matches empty text: say what it must find", 0),
        ("^$", "the pattern matches empty text: say what it must find", 0),
        ("(a|)", "the pattern matches empty text: say what it must find", 0),
        ("a|b*", "the pattern matches empty text: say what it must find", 0),
        ("|a", "the pattern matches empty text: say what it must find", 0),
        ("(?i)", "the pattern matches empty text: say what it must find", 0),
        ("a^", "^ only at the start of the pattern", 1),
        ("(^a)", "^ only at the start of the pattern", 1),
        ("a$b", "$ only at the end of the pattern", 1),
        ("(a$)", "$ only at the end of the pattern", 2),
        ("*a", "* has nothing to repeat", 0),
        ("a|+", "+ has nothing to repeat", 2),
        ("(?:{2})", "{ has nothing to repeat", 3),
        ("a**", "one quantifier per item: no lazy (*?) or possessive (*+) forms", 2),
        ("a+?", "one quantifier per item: no lazy (*?) or possessive (*+) forms", 2),
        ("a{2}{3}", "one quantifier per item: no lazy (*?) or possessive (*+) forms", 4),
        ("(a+)+", "a repeated group cannot itself contain a repetition", 4),
        ("(?:a|b*c){2}", "a repeated group cannot itself contain a repetition", 9),
        ("((ab)+c)*", "a repeated group cannot itself contain a repetition", 8),
        ("(?=a)", "only (?:...) groups and (?i) at the start: no look-around or named groups", 1),
        ("(?P<n>a)", "only (?:...) groups and (?i) at the start: no look-around or named groups", 1),
        ("a(?i)b", "only (?:...) groups and (?i) at the start: no look-around or named groups", 2),
        ("(a", "a ( is not closed", 0),
        ("x(a(b)", "a ( is not closed", 1),
        ("a)", "a ) without its (", 1),
        ("[ab", "a [ is not closed", 0),
        ("[[:alpha:]]", "named classes such as [:alpha:] are not supported: write the characters", 1),
        ("[z-a]", "the range z-a runs backwards", 2),
        ("[a-\\d]", "a range ends with a class such as \\d", 2),
        ("[à-é]", "a range runs between ASCII characters", 2),
        ("\\\\", "a pattern cannot match a backslash", 0),
        ("[\\\\]", "a pattern cannot match a backslash", 1),
        ("a\\", "the pattern ends with a \\", 1),
        ("[a\\", "the pattern ends with a \\", 2),
        ("\\b", "unsupported escape \\b: use \\d, \\w, \\s, \\D, \\W, \\S or \\ before punctuation", 0),
        ("\\1", "unsupported escape \\1: use \\d", 0),
        ("[\\b]", "\\b is not allowed in a class: use \\d, \\w, \\s or \\ before punctuation", 1),
        ("[\\D]", "\\D is not allowed in a class", 1),
        ("a{x}", "a count is written {n}, {n,} or {n,m}", 1),
        ("a{2", "a count is written {n}, {n,} or {n,m}", 1),
        ("a{,2}", "a count is written {n}, {n,} or {n,m}", 1),
        ("a{1,x}", "a count is written {n}, {n,} or {n,m}", 1),
        ("a{101}", "counts go up to 100", 1),
        ("a{1,101}", "counts go up to 100", 1),
        ("a{3,2}", "in {n,m}, m is at least n", 1),
        ("a{0}", "{0} repeats nothing", 1),
        ("a{0,0}", "{0} repeats nothing", 1),
        (
            "(?:" * (MAX_NESTING + 1) + "a" + ")" * (MAX_NESTING + 1),
            "groups are nested more than 10 deep",
            30,
        ),
        ("(a)" * (MAX_GROUPS + 1), f"at most {MAX_GROUPS} capture groups", 3 * MAX_GROUPS + 1),
    ],
)
def test_refusals_say_what_and_where(source: str, message: str, offset: int) -> None:
    with pytest.raises(PatternError) as caught:
        pattern(source)
    assert caught.value.message.startswith(message), caught.value.message
    assert caught.value.offset == offset
    assert str(caught.value).endswith(f" (at character {offset + 1} of the pattern)")


def test_the_largest_patterns_are_accepted() -> None:
    assert pattern("x" * MAX_PATTERN).body == "x" * MAX_PATTERN
    assert pattern("(a)" * MAX_GROUPS).groups == MAX_GROUPS
    deep = "(" * MAX_GROUPS + "(?:a)" + ")" * MAX_GROUPS
    assert pattern(deep).groups == MAX_GROUPS
    assert pattern("(?:" * MAX_NESTING + "a" + ")" * MAX_NESTING).groups == 0
    assert pattern("a{100}").body == "a{100}"


@pytest.mark.parametrize(
    ("text", "groups", "duckdb", "postgres"),
    [
        ("", 0, "", ""),
        ("-", 0, "-", "-"),
        ("<\\1>", 1, "<\\1>", "<\\1>"),
        ("[\\0]", 0, "[\\0]", "[\\&]"),
        ("\\2\\1 & $1", 2, "\\2\\1 & $1", "\\2\\1 & $1"),
    ],
)
def test_replacements(text: str, groups: int, duckdb: str, postgres: str) -> None:
    assert replacement(text, groups, postgres=False) == duckdb
    assert replacement(text, groups, postgres=True) == postgres


@pytest.mark.parametrize(
    ("text", "groups", "message", "offset"),
    [
        ("x\\2", 1, "the pattern has no group 2", 1),
        ("\\1", 0, "the pattern has no group 1", 0),
        ("a\\", 0, "in a replacement, \\ is followed by a group number (\\0 is the whole match)", 1),
        ("\\x", 0, "in a replacement, \\ is followed by a group number", 0),
        ("\\\\", 0, "in a replacement, \\ is followed by a group number", 0),
        ("\\٣", 3, "in a replacement, \\ is followed by a group number", 0),  # an Arabic-Indic three
    ],
)
def test_replacement_refusals(text: str, groups: int, message: str, offset: int) -> None:
    with pytest.raises(PatternError) as caught:
        replacement(text, groups, postgres=False)
    assert caught.value.message.startswith(message)
    assert caught.value.offset == offset
