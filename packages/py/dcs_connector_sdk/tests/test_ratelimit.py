"""Rate limits and retries (ADR-0126): the bucket's arithmetic, whose quota a request spends, and the retrying send
that takes a token before every attempt. The Lua twin of ``step`` runs against Redis in the acquire worker's
integration tests (``test_buckets.py``)."""

from __future__ import annotations

import email.utils
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pytest
import requests
from hypothesis import given, settings
from hypothesis import strategies as st
from requests.adapters import BaseAdapter

from dcs_connector_sdk.ratelimit import (
    Bucket,
    Limiter,
    MemoryBuckets,
    Rate,
    Retrier,
    bucket_key,
    limit,
    retry_after,
    step,
)
from dcs_connector_sdk.rest import default_session
from dcs_contracts.connector_spec import RateLimit

LIMIT: RateLimit = {"strategy": "header_retry_after", "default_rps": 5, "scope": "credential"}
URL = "https://api.vendor.test/v1/things"


class Clock:
    """A clock the fake sleep moves on."""

    def __init__(self, now: float = 1000.0) -> None:
        self.now = now
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


class Script(BaseAdapter):
    """Answers in order: a status and headers, or an exception to raise."""

    def __init__(self, *answers: tuple[int, dict[str, str]] | Exception) -> None:
        super().__init__()
        self.answers = list(answers)
        self.sent = 0

    def send(self, request: requests.PreparedRequest, *args: Any, **kwargs: Any) -> requests.Response:
        self.sent += 1
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        response = requests.Response()
        response.status_code, response._content = answer[0], b"{}"
        response.headers.update(answer[1])
        response.request, response.url = request, request.url or ""
        return response

    def close(self) -> None:
        return None


def scripted(script: Script, **retrier: Any) -> requests.Session:
    session = requests.Session()
    session.mount("https://", script)
    session.send = Retrier(session.send, **retrier)  # type: ignore[method-assign]
    return session


# -- rates and keys ---------------------------------------------------------------------------------------------------


def test_a_rate_is_the_specs_or_a_lower_one() -> None:
    assert Rate.of(LIMIT) == Rate(5.0, 5)
    assert Rate.of({**LIMIT, "burst": 20}) == Rate(5.0, 20)
    assert Rate.of(LIMIT, 2) == Rate(2.0, 2)  # an operator's lower rate
    assert Rate.of(LIMIT, 50) == Rate(5.0, 5)  # never above the spec's
    assert Rate.of(LIMIT, 0) == Rate(5.0, 5)  # nothing set
    assert Rate.of({"strategy": "fixed", "default_rps": 0.5}) == Rate(0.5, 1)


def test_whose_quota_a_request_spends() -> None:
    own = bucket_key("hubspot", LIMIT, tenant_id="t_ab12", source_id="s-1")
    assert own == "t:t_ab12:rl:hubspot:s-1"  # the credential's, under the tenant's prefix
    unscoped: RateLimit = {"strategy": "fixed", "default_rps": 4}
    assert bucket_key("hubspot", unscoped, tenant_id="t_ab12", source_id="s-1") == own
    app: RateLimit = {**LIMIT, "scope": "app"}
    assert bucket_key("hubspot", app, tenant_id="t_ab12", source_id="s-1") == "rl:app:hubspot"
    assert (
        bucket_key("hubspot", app, tenant_id="t_cd34", source_id="s-2") == "rl:app:hubspot"
    )  # every owner's


# -- the bucket -------------------------------------------------------------------------------------------------------


def test_a_bucket_lets_its_burst_through_then_paces() -> None:
    rate, bucket, waits = Rate(2.0, 3), None, []
    for _ in range(5):
        bucket, wait = step(bucket, 100.0, rate)
        waits.append(wait)
    assert waits == [0.0, 0.0, 0.0, 0.5, 1.0]  # reserved in turn: nobody spins
    bucket, wait = step(bucket, 100.5, rate)  # a token came back, but two were reserved ahead
    assert wait == 1.0


def test_a_bucket_fills_to_its_size_and_no_further() -> None:
    rate = Rate(2.0, 3)
    bucket, _ = step(None, 0.0, rate)
    bucket, wait = step(bucket, 1000.0, rate)
    assert (bucket.tokens, wait) == (2.0, 0.0)


def test_a_hold_empties_the_bucket_for_as_long_as_the_vendor_asked() -> None:
    rate = Rate(2.0, 3)
    held, wait = step(None, 0.0, rate, hold_s=10)
    assert (held.tokens, wait) == (-20.0, 0.0)
    assert step(held, 0.0, rate)[1] == 10.5  # ten seconds, then the next token's half second
    deeper, _ = step(Bucket(-30.0, 0.0), 0.0, rate, hold_s=1)
    assert deeper.tokens == -30.0  # a hold never gives tokens back


def test_a_clock_that_goes_back_gives_nothing_back() -> None:
    bucket, wait = step(Bucket(0.0, 100.0), 99.0, Rate(2.0, 3))
    assert (bucket, wait) == (Bucket(-1.0, 100.0), 0.5)


@settings(max_examples=200, deadline=None)
@given(
    gaps=st.lists(st.floats(min_value=0, max_value=3, allow_nan=False), min_size=1, max_size=60),
    rps=st.floats(min_value=0.1, max_value=50, allow_nan=False),
    burst=st.integers(min_value=1, max_value=20),
)
def test_no_window_ever_starts_more_than_the_burst_and_the_rate(
    gaps: list[float], rps: float, burst: int
) -> None:
    """Whenever callers ask, the requests that start in any T seconds are at most ``burst + rate * T``."""
    rate, bucket, now, starts = Rate(rps, burst), None, 0.0, []
    for gap in gaps:
        now += gap
        bucket, wait = step(bucket, now, rate)
        starts.append(now + wait)
    assert starts == sorted(starts)  # served in the order they asked
    for i, first in enumerate(starts):
        for j in range(i, len(starts)):
            assert j - i + 1 <= burst + rps * (starts[j] - first) + 1e-6


def test_callers_that_ask_at_once_queue_in_turn() -> None:
    buckets, rate = MemoryBuckets(clock=lambda: 50.0), Rate(4.0, 1)
    with ThreadPoolExecutor(8) as pool:
        waits = sorted(pool.map(lambda _: buckets.take("k", rate), range(8)))
    assert waits == [0.0, 0.25, 0.5, 0.75, 1.0, 1.25, 1.5, 1.75]
    assert buckets.take("other", rate) == 0.0  # another quota is another bucket


# -- Retry-After ------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("header", "seconds"),
    [
        (None, None),
        ("30", 30.0),
        (" 7 ", 7.0),
        ("0", None),
        ("soon", None),
        (email.utils.formatdate(1_000_120, usegmt=True), 120.0),
        (email.utils.formatdate(999_000, usegmt=True), None),  # already past
    ],
)
def test_retry_after_is_seconds_or_a_date(header: str | None, seconds: float | None) -> None:
    response = requests.Response()
    if header is not None:
        response.headers["Retry-After"] = header
    assert retry_after(response, now=lambda: 1_000_000.0) == seconds


# -- the retrying send ------------------------------------------------------------------------------------------------


def test_every_attempt_takes_a_token() -> None:
    clock = Clock()
    limiter = Limiter(MemoryBuckets(clock), "k", Rate(1.0, 1))
    script = Script((503, {}), (503, {}), (200, {}))
    session = scripted(script, attempts=5, backoff=0, max_delay_s=0, limiter=limiter, sleep=clock.sleep)
    assert session.get(URL).status_code == 200
    assert script.sent == 3 and clock.slept == [1.0, 1.0]  # the first token was there; then one a second


def test_a_429_holds_the_quota_then_the_retry_waits_its_turn() -> None:
    clock = Clock()
    buckets = MemoryBuckets(clock)
    limiter = Limiter(buckets, "k", Rate(10.0, 10))
    script = Script((429, {"Retry-After": "30"}), (200, {}))
    session = scripted(script, attempts=3, backoff=1, max_delay_s=300, limiter=limiter, sleep=clock.sleep)
    assert session.get(URL).status_code == 200
    assert clock.slept == [pytest.approx(30.1)]  # one wait: the hold, then a token
    other = Limiter(buckets, "k", Rate(10.0, 10))  # another worker on the same quota, at once
    assert other.reserve() == pytest.approx(0.1)


def test_retry_after_is_capped_and_without_a_limiter_the_send_sleeps() -> None:
    clock = Clock()
    script = Script((429, {"Retry-After": "3600"}), (200, {}))
    session = scripted(script, attempts=2, backoff=1, max_delay_s=60, sleep=clock.sleep)
    assert session.get(URL).status_code == 200 and clock.slept == [60]


def test_without_retry_after_the_backoff_is_exponential_with_full_jitter() -> None:
    clock, draws = Clock(), iter([0.5, 0.25, 1.0])
    script = Script((503, {}), (502, {}), (429, {}), (200, {}))
    session = scripted(
        script, attempts=4, backoff=2, max_delay_s=5, sleep=clock.sleep, jitter=lambda: next(draws)
    )
    assert session.get(URL).status_code == 200
    assert clock.slept == [1.0, 1.0, 5.0]  # 0.5 of 2, 0.25 of 4, 1.0 of min(8, 5)


def test_what_is_not_retried_comes_back_at_once() -> None:
    script = Script((404, {}))
    assert scripted(script, attempts=5, backoff=0, max_delay_s=0).get(URL).status_code == 404
    assert script.sent == 1


def test_after_the_last_attempt_its_answer_or_error_comes_back() -> None:
    answers = Script((503, {}), (503, {}))
    assert scripted(answers, attempts=2, backoff=0, max_delay_s=0).get(URL).status_code == 503
    broken = Script(requests.ConnectionError("down"), requests.ConnectionError("down"))
    with pytest.raises(requests.ConnectionError):
        scripted(broken, attempts=2, backoff=0, max_delay_s=0).get(URL)
    assert broken.sent == 2


def _raise(response: requests.Response, *args: Any, **kwargs: Any) -> None:
    if response.status_code >= 400:
        raise requests.HTTPError(f"HTTP {response.status_code}", response=response)


def test_a_hooks_error_is_retried_by_its_status() -> None:
    again = Script((429, {"Retry-After": "0"}), (200, {}))
    session = scripted(again, attempts=2, backoff=0, max_delay_s=0)
    assert session.get(URL, hooks={"response": [_raise]}).status_code == 200 and again.sent == 2
    refused = Script((400, {}))
    with pytest.raises(requests.HTTPError):
        scripted(refused, attempts=3, backoff=0, max_delay_s=0).get(URL, hooks={"response": [_raise]})
    assert refused.sent == 1


def test_limit_puts_a_limiter_on_any_session() -> None:
    limiter = Limiter(MemoryBuckets(), "k", Rate(5.0, 5))
    plain = limit(requests.Session(), limiter)
    send = vars(plain)["send"]
    assert isinstance(send, Retrier) and (send.attempts, send.limiter) == (1, limiter)

    session, stop = default_session(max_attempts=4), threading.Event()
    retrier = vars(session)["send"]
    assert limit(session, limiter, sleep=stop.wait) is session
    assert vars(session)["send"] is retrier and retrier.attempts == 4  # the SDK's own, kept
    assert retrier.limiter is limiter and retrier.sleep == stop.wait


def test_a_limited_wait_ends_early_when_its_sleep_does() -> None:
    """The acquire worker sleeps on its stop event: a cancelled sync does not sit out a long hold."""
    stop = threading.Event()
    stop.set()
    limiter = Limiter(MemoryBuckets(), "k", Rate(0.01, 1))
    script = Script((200, {}), (200, {}))
    session = limit(scripted(script, attempts=1, backoff=0, max_delay_s=0), limiter, sleep=stop.wait)
    started = time.monotonic()
    session.get(URL)
    session.get(URL)  # a hundred seconds' wait, ended by the event
    assert time.monotonic() - started < 5 and script.sent == 2
