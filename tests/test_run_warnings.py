"""The warnings a run records (lib/provenance.warn), the API client's part in them, and DataFetchError.

ALARM_AUDIT.md lists the failures behind each code. The generators' codes are in test_signal_warnings.py
and the price checks' in test_run_checks.py.
"""

import json
import math
import os
import re

import polars as pl
import pytest
import requests

from engine import errors
from engine.data_provider import (BhavcopyDataProvider, CRDataProvider, NseChartingDataProvider,
                                  NseChartingRepairedProvider)
from engine.signals import base, earnings_dip, factor_composite, forced_selling_dip, quality_dip_buy
from lib import cr_client, provenance
from lib.cr_client import CetaResearch, CetaResearchError
from tests.api_stub import parquet_bytes, stub_queries
from tests.test_cr_client_tier_clamp import FakeResponse as Reply
from tests.test_hosted import (FUNDAMENTALS_FETCHES, fail_queries, last_stderr_line,  # noqa: F401
                               low_pe_on_synthetic_data, run_main, stub_data, stub_http, synthetic_config)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest.fixture(autouse=True)
def no_current_run():
    provenance._current = None
    yield
    provenance._current = None


@pytest.fixture
def current():
    return provenance.Run({}, "P")


# --- the list ------------------------------------------------------------------------------------

def test_a_clean_run_lists_no_warnings(tmp_path, monkeypatch, stub_http):  # noqa: F811
    code, out = run_main(tmp_path, monkeypatch, synthetic_config())
    assert code == 0 and json.loads(out.read_text())["provenance"]["warnings"] == []


def test_warnings_add_up_and_keep_the_codes_order(current):
    last, first = provenance.WARNING_CODES[-1], provenance.WARNING_CODES[0]
    provenance.warn(last)
    provenance.warn(first, 3)
    provenance.warn(last, 2)
    provenance.warn(provenance.WARNING_CODES[1], 0)
    block = json.loads(json.dumps(current.to_dict()["warnings"]))
    assert block == [{"code": first, "count": 3}, {"code": last, "count": 3}]


def test_a_warning_with_no_run_or_after_its_end_changes_nothing(current):
    current.finish()
    provenance.warn("api_retried")
    assert current.to_dict()["warnings"] == []


@pytest.mark.parametrize("running", [True, False])
def test_an_unknown_code_is_refused(running):
    if running:
        provenance.Run({}, "P")
    with pytest.raises(ValueError):
        provenance.warn("no_such_code")


def test_every_code_is_raised_somewhere_and_listed_in_the_audit():
    source = ""
    for folder in ("engine", "engine/signals", "lib"):
        for name in os.listdir(os.path.join(ROOT, folder)):
            if name.endswith(".py"):
                with open(os.path.join(ROOT, folder, name)) as f:
                    source += f.read()
    with open(os.path.join(ROOT, "ALARM_AUDIT.md")) as f:
        rows = [line for line in f if line.startswith("| BT-") and "| alarm-now |" in line]
    audited = {code for row in rows for code in re.findall(r"`([a-z]+(?:_[a-z]+)+)`", row.rsplit("|", 2)[1])}
    codes = set(provenance.WARNING_CODES)
    assert len(codes) == len(provenance.WARNING_CODES)
    assert {c for c in codes if re.search(rf"warn\(\s*[\"']{c}[\"']", source)} == codes
    assert codes == audited


# --- fetches -------------------------------------------------------------------------------------

def codes(run):
    return {w["code"]: w["count"] for w in run.to_dict()["warnings"]}


def test_a_cut_fetch_and_an_unreadable_one_warn(current):
    provenance.record_fetch("SELECT * FROM fmp.profile", [{}], 1, "t1", {})
    provenance.record_fetch("SELECT * FROM fmp.profile", b"not parquet", 1000, "t2", {})
    provenance.record_fetch("SELECT * FROM fmp.profile", [{}], 10, "t3", {"rowLimitApplied": False})
    assert codes(current) == {"fetch_truncated": 1, "fetch_unrecorded": 1}


def test_a_fetch_its_hook_cant_record_warns_and_still_returns(monkeypatch, current):
    def broken(*a):
        raise RuntimeError("boom")
    monkeypatch.setattr(provenance, "fetch_record", broken)
    stub_queries(monkeypatch, lambda sql, format: [{"a": 1}])
    assert CetaResearch().query("SELECT * FROM fmp.profile") == [{"a": 1}]
    assert codes(current) == {"fetch_unrecorded": 1}


def test_a_failing_warning_hook_never_fails_the_query(monkeypatch, current):
    def broken(*a):
        raise RuntimeError("boom")
    monkeypatch.setattr(cr_client, "WARNING_HOOKS", [broken])
    monkeypatch.setattr(provenance, "fetch_record", broken)
    stub_queries(monkeypatch, lambda sql, format: [{"a": 1}])
    assert CetaResearch().query("SELECT * FROM fmp.profile") == [{"a": 1}]


# --- the client ----------------------------------------------------------------------------------

class Clock:
    """time as the client sees it: sleeps and slow requests move it, nothing waits."""

    def __init__(self):
        self.now, self.slept = 1000.0, []

    def time(self):
        return self.now

    monotonic = time

    def sleep(self, seconds):
        assert seconds >= 0
        self.slept.append(seconds)
        self.now += seconds


class Server:
    """Answers each session call with the next scripted reply; an exception in the script is raised after
    the request's own connect and read timeouts have passed."""

    def __init__(self, clock, replies):
        self.clock, self.replies, self.calls = clock, list(replies), []

    def request(self, session, method, url, **kwargs):
        self.calls.append((method.upper(), url, kwargs.get("timeout")))
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if callable(reply):  # an answer that depends on the clock
            reply = reply()
        if isinstance(reply, Exception):
            timeout = kwargs["timeout"]
            self.clock.now += sum(timeout) if isinstance(timeout, tuple) else timeout
            raise reply
        return reply


@pytest.fixture
def serve(monkeypatch):
    """serve(*replies): a client whose session gets those replies, the last one for good."""
    clock = Clock()
    monkeypatch.setattr(cr_client, "time", clock)
    monkeypatch.setattr(CetaResearch, "_tier_limits", lambda self: None)

    def start(*replies):
        server = Server(clock, replies)
        monkeypatch.setattr(requests.Session, "request", lambda session, *a, **k: server.request(session, *a, **k))
        return CetaResearch(api_key="test-only"), server, clock
    return start


TIMED_OUT = requests.exceptions.ReadTimeout("read timed out")
RESET = requests.exceptions.ConnectionError("Read timed out.")
ACCEPTED = Reply(202, {"taskId": "t1"})
DONE = Reply(200, {"status": "completed"})


def test_every_session_request_has_a_timeout_and_the_callers_own_wins(serve):
    client, server, _ = serve(Reply(200, {}))
    client.session.get("https://example.invalid/a")
    client.session.post("https://example.invalid/b", json={})
    client.session.request("DELETE", "https://example.invalid/c")
    client.session.get("https://example.invalid/d", timeout=7)
    assert [t for _, _, t in server.calls] == [cr_client.REQUEST_TIMEOUT] * 3 + [7]


@pytest.mark.parametrize("header,slept", [
    ("99999", cr_client.MAX_WAIT), ("7", 7), ("0", 1), ("-5", 1), ("nan", 60), ("inf", 60),
    ("Wed, 21 Oct 2026 07:28:00 GMT", 60), (None, 60)])
def test_a_rate_limited_submit_waits_what_it_is_asked_within_the_cap(header, slept, serve, current):
    headers = {} if header is None else {"Retry-After": header}
    client, _, clock = serve(Reply(429, headers=headers), ACCEPTED)
    assert client._submit("SELECT 1") == "t1"
    assert clock.slept == [slept] and codes(current) == {"api_retried": 1}


def test_a_submit_gives_up_without_a_last_wait(serve, current):
    client, server, clock = serve(Reply(429, headers={"Retry-After": "5"}))
    with pytest.raises(CetaResearchError):
        client._submit("SELECT 1")
    assert len(server.calls) == 5 and clock.slept == [5] * 4 and codes(current) == {"api_retried": 4}


@pytest.mark.parametrize("failure", [TIMED_OUT, RESET])
def test_a_submit_that_times_out_is_never_sent_twice(failure, serve, current):
    client, server, _ = serve(failure, ACCEPTED)
    with pytest.raises(requests.exceptions.RequestException):
        client._submit("SELECT 1")
    assert len(server.calls) == 1 and codes(current) == {}


@pytest.mark.parametrize("failure", [Reply(429), Reply(502), TIMED_OUT, RESET])
def test_a_poll_retries_and_counts_it(failure, serve, current):
    client, server, _ = serve(failure, failure, DONE)
    assert client._poll("t1", timeout=600)["status"] == "completed"
    assert len(server.calls) == 3 and codes(current) == {"api_retried": 2}


def test_a_poll_raises_after_five_failures_in_a_row(serve):
    client, server, _ = serve(TIMED_OUT)
    with pytest.raises(CetaResearchError):
        client._poll("t1", timeout=3000)
    assert len(server.calls) == 5


@pytest.mark.parametrize("answer", [Reply(200, {"status": "running"}), Reply(429)])
def test_an_answered_poll_starts_the_count_of_failures_again(answer, serve):
    client, server, _ = serve(*[TIMED_OUT] * 4, answer, *[TIMED_OUT] * 4, DONE)
    assert client._poll("t1", timeout=3000)["status"] == "completed"
    assert len(server.calls) == 10


@pytest.mark.parametrize("replies", [
    [Reply(429, headers={"Retry-After": "100"})], [TIMED_OUT], [Reply(200, {"status": "running"})],
    [Reply(200, {"status": "running"}), TIMED_OUT]])
def test_a_poll_never_runs_past_its_deadline(replies, serve):
    client, _, clock = serve(*replies)
    start = clock.now
    assert client._poll("t1", timeout=60)["status"] == "poll_timeout"
    assert clock.now - start <= 60 + 30 + 1e-6


RUNNING = Reply(200, {"status": "running"})
FAILED_WAIT = 2 * cr_client.DEFAULT_POLL_INTERVAL


KEY_LIMIT = 60  # a key's calls to one route in a minute, by default


def polled(client, clock, done_at, latency=0):
    """The seconds after the submit at which each check of a query that finishes at done_at was answered."""
    start, answered = clock.now, []

    def answer():
        clock.now += latency
        answered.append(clock.now - start)
        return DONE if answered[-1] >= done_at else RUNNING
    client.session.get = lambda url, timeout: answer()
    assert client._poll("t1", timeout=900)["status"] == "completed"
    return answered


@pytest.mark.parametrize("latency", [0, 0.1, 0.4])
@pytest.mark.parametrize("done_at,within", [(0.3, 1), (0.9, 1), (1.9, 1), (2.5, 1), (4.4, 1), (4.9, 1), (7, 2.5)])
def test_a_finished_query_is_collected_soon(done_at, within, latency, serve):
    client, _, clock = serve(DONE)
    assert polled(client, clock, done_at, latency)[-1] <= done_at + within + latency


@pytest.mark.parametrize("done_at", [0.3, 1.9, 4.4, 5.5, 8, 15])
def test_no_query_in_a_row_is_collected_later_than_a_check_every_5_seconds_would(done_at, serve):
    client, _, clock = serve(DONE)
    assert max(polled(client, clock, done_at)[-1] for _ in range(20)) <= math.ceil(done_at / 5) * 5


def test_a_long_query_soon_polls_every_five_seconds(serve):
    client, _, clock = serve(DONE)
    checks = polled(client, clock, 600)
    assert checks == [0, 0.5, 1, 2, 3, 4, 5, 7.5, *range(10, 601, 5)]
    assert 3 * busiest_minute(checks) <= KEY_LIMIT


def test_the_quick_checks_come_back_after_a_minute(serve):
    client, _, clock = serve(DONE)
    assert [polled(client, clock, 90)[1] for _ in range(4)] == [0.5] * 4


def test_quick_checks_come_at_fixed_times_however_long_a_request_takes(serve):
    client, _, clock = serve(DONE)
    assert polled(client, clock, 4.3, latency=0.4) == pytest.approx([0.4, 0.9, 1.4, 2.4, 3.4, 4.4])
    client, _, clock = serve(DONE)
    assert polled(client, clock, 4.6, latency=0.7) == pytest.approx([0.7, 1.7, 2.7, 3.7, 4.7])  # the 0.5 s one is late


def test_a_query_right_after_one_that_took_a_minute_gets_no_quick_checks(serve):
    """Of the first one's 19 checks, 13 fall in its last 55 s."""
    client, _, clock = serve(DONE)
    assert len(polled(client, clock, 60)) == 19
    assert polled(client, clock, 1) == [0, 5]


def test_a_client_that_was_rate_limited_keeps_the_pace_of_a_wait_after_each_answer(serve):
    """Three of them, running short queries in a row side by side on one key, stay under its limit."""
    client, _, clock = serve(Reply(429), DONE)
    client._poll("t1")
    times = []
    for _ in range(30):
        start = clock.now
        times += [start + t for t in polled(client, clock, 1.9, latency=0.4)]
        clock.now += 0.5  # the submit and the file itself
    assert times[1] - times[0] == pytest.approx(5.4) and 3 * busiest_minute(times) <= KEY_LIMIT


def test_each_route_has_its_own_count_of_checks(serve, file_ok):
    client, _, clock = serve(DONE)
    for _ in range(cr_client.QUICK_BELOW):
        client._poll("t1")
    assert polled(client, clock, 1)[1] == 5
    replies, clock.slept = iter([PREPARING, LINK]), []
    client.session.get = lambda url, timeout: next(replies)
    client._fetch_with_retry("https://example.invalid/x", "parquet")
    assert clock.slept == [0.5]


@pytest.mark.parametrize("route", ["poll", "download"])
def test_a_client_that_was_rate_limited_makes_no_more_quick_checks_on_either_route(route, serve, file_ok):
    client, _, clock = serve(Reply(429), DONE if route == "poll" else LINK)
    client._poll("t1") if route == "poll" else client._fetch_with_retry("https://example.invalid/x", "parquet")
    clock.now += 3600
    assert polled(client, clock, 12) == [0, 5, 10, 15]
    client.session.get = lambda url, timeout: next(replies)
    replies, clock.slept = iter([PREPARING, LINK]), []
    client._fetch_with_retry("https://example.invalid/x", "parquet")
    assert clock.slept == [5]


def busiest_minute(times):
    return max(sum(start <= t < start + 60 for t in times) for start in times)


@pytest.mark.parametrize("done_at,stored_after", [(0.1, 0), (0.1, 0.1), (0.9, 0), (0.9, 1.9), (1.9, 0), (4.4, 1.9), (0, 1.9)])
def test_many_short_queries_in_a_row_stay_under_the_keys_limit(done_at, stored_after, serve, file_ok):
    client, _, clock = serve(DONE)
    calls = {"poll": [], "download": []}
    for _ in range(60):
        for route, ready_at, yes, no in (("poll", done_at, DONE, RUNNING), ("download", stored_after, LINK, PREPARING)):
            start = clock.now

            def answer(url, timeout):
                calls[route].append(clock.now)
                return yes if clock.now - start >= ready_at else no
            client.session.get = answer
            client._poll("t1") if route == "poll" else client._fetch_with_retry("https://example.invalid/x", "parquet")
        clock.now += 0.5  # the submit and the file itself
    assert max(map(busiest_minute, calls.values())) <= KEY_LIMIT


def test_a_rate_limit_ends_the_quick_checks_and_slows_the_later_ones(serve):
    client, _, clock = serve(RUNNING, Reply(429, headers={"Retry-After": "1"}), RUNNING, Reply(503), RUNNING, DONE)
    assert client._poll("t1", timeout=600)["status"] == "completed"
    assert clock.slept == [0.5, 1, 10, 20, 10]


def test_repeated_rate_limits_slow_the_checks_to_30_seconds_at_most(serve):
    limited = Reply(429, headers={"Retry-After": "1"})
    client, _, clock = serve(limited, RUNNING, limited, RUNNING, limited, RUNNING, limited, RUNNING, DONE)
    assert client._poll("t1", timeout=600)["status"] == "completed"
    assert clock.slept == [1, 10, 1, 20, 1, 30, 1, 30]


@pytest.mark.parametrize("failure", [Reply(503), TIMED_OUT, RESET])
def test_a_failed_check_waits_as_long_as_ever(failure, serve):
    client, _, clock = serve(RUNNING, failure, RUNNING, RUNNING, DONE)
    assert client._poll("t1", timeout=900)["status"] == "completed"
    assert clock.slept == [0.5, FAILED_WAIT, 5, 5]


def test_five_failed_checks_take_as_long_as_ever_to_end_a_poll(serve, current):
    client, server, clock = serve(Reply(503), TIMED_OUT, RESET, Reply(500))
    with pytest.raises(CetaResearchError):
        client._poll("t1", timeout=3000)
    assert len(server.calls) == 5 and clock.slept == [FAILED_WAIT] * 4 and codes(current) == {"api_retried": 4}


def test_a_query_done_at_the_first_check_never_sleeps(serve):
    client, _, clock = serve(DONE)
    assert client._poll("t1", timeout=600)["status"] == "completed" and clock.slept == []


def test_an_answer_that_lands_as_the_time_runs_out_is_kept(serve, monkeypatch, file_ok):
    client, server, clock = serve(DONE)
    answer = server.request

    def slow(*a, **k):
        clock.now += 10_000
        return answer(*a, **k)
    monkeypatch.setattr(server, "request", slow)
    assert client._poll("t1", timeout=60)["status"] == "completed"
    server.replies = [LINK]
    assert client._fetch_with_retry("https://example.invalid/x", "parquet") is file_ok


LINK = Reply(200, {"available": True, "url": "https://example.invalid/file"})
PREPARING = Reply(200, {"available": False, "retryAfter": 5})


@pytest.fixture
def file_ok(monkeypatch):
    got = Reply(200, {"ok": True})
    monkeypatch.setattr(cr_client.requests, "get", lambda url, timeout: got)
    return got


@pytest.mark.parametrize("failure", [Reply(503), TIMED_OUT, RESET])
def test_a_download_link_retries_and_counts_it(failure, serve, current, file_ok):
    client, server, _ = serve(failure, LINK)
    assert client._fetch_with_retry("https://example.invalid/x", "parquet") is file_ok
    assert len(server.calls) == 2 and codes(current) == {"api_retried": 1}


def test_waiting_for_a_file_being_prepared_is_no_retry(serve, current, file_ok):
    client, _, clock = serve(PREPARING, Reply(200, {"available": False, "retryAfter": 99999}), LINK)
    assert client._fetch_with_retry("https://example.invalid/x", "json") is file_ok
    assert clock.slept == [0.5, cr_client.MAX_WAIT] and codes(current) == {}


def link_when(serve, ready_at):
    """The seconds after a query's end at which its file, in storage ready_at seconds after it, was collected."""
    client, _, clock = serve(lambda: LINK if clock.now - start >= ready_at else PREPARING)
    start = clock.now
    client._fetch_with_retry("https://example.invalid/x", "parquet")
    return clock.now - start


@pytest.mark.parametrize("ready_at,within", [(0, 0), (0.3, 1), (1.9, 1), (4.4, 1), (7, 2.5), (95, 5)])
def test_a_file_is_collected_soon_after_it_is_stored(ready_at, within, serve, file_ok):
    collected = link_when(serve, ready_at)
    assert ready_at <= collected <= ready_at + within
    assert collected <= math.ceil(ready_at / 5) * 5


FAILED_LINK = [Reply(503), Reply(429, headers={"Retry-After": "2"})]


@pytest.mark.parametrize("latency", [0, 0.2, 0.4])
@pytest.mark.parametrize("replies", [
    [], *([failure] for failure in FAILED_LINK), *([PREPARING, failure] for failure in FAILED_LINK),
    [PREPARING, *[Reply(503)] * 3], [PREPARING, FAILED_LINK[1], *[Reply(503)] * 2], [PREPARING] * 6 + [Reply(503)],
    FAILED_LINK, [PREPARING, *FAILED_LINK], [PREPARING, *FAILED_LINK * 3], [FAILED_LINK[1]] * 10])
@pytest.mark.parametrize("quick", [True, False])
def test_a_slow_file_gets_all_the_patience_it_had(quick, replies, latency, serve, file_ok):
    """20 checks, each 5 s after the last answer: the old client's last one went out 19 waits after its first."""
    def timed(reply):
        answer = reply() if callable(reply) else reply  # as things stand when the request goes out
        clock.now += latency
        return answer
    ready_at = 19 * (5 + latency)
    client, _, clock = serve(*[lambda reply=reply: timed(reply) for reply in [
        *replies, lambda: LINK if clock.now - start >= ready_at else PREPARING]])
    client._limited, start = not quick, clock.now
    assert client._fetch_with_retry("https://example.invalid/x", "parquet") is file_ok


@pytest.mark.parametrize("route", ["poll", "download"])
@pytest.mark.parametrize("left,overslept", [(0.25, 0), (30, 3600)])
def test_no_quick_check_goes_out_after_the_deadline(left, overslept, route, serve, monkeypatch):
    """The second case is a computer that slept through it."""
    client, server, clock = serve(RUNNING if route == "poll" else PREPARING)
    sleep = clock.sleep
    monkeypatch.setattr(clock, "sleep", lambda seconds: sleep(seconds) or setattr(clock, "now", clock.now + overslept))
    if route == "poll":
        assert client._poll("t1", timeout=left - 30)["status"] == "poll_timeout"  # _poll adds 30 s
    else:
        monkeypatch.setattr(cr_client, "DOWNLOAD_BUDGET", left)
        with pytest.raises(CetaResearchError, match="timed out"):
            client._fetch_with_retry("https://example.invalid/x", "parquet")
    assert len(server.calls) == 1 and clock.slept == [min(left, 0.5)]


def test_a_file_that_is_never_stored_ends_the_download(serve):
    client, server, clock = serve(PREPARING)
    with pytest.raises(CetaResearchError, match="still preparing after 21 attempts"):
        client._fetch_with_retry("https://example.invalid/x", "json")
    assert clock.slept == [0.5, 0.5, 1, 1, 1, 1, 2.5, 2.5, *[5] * 20] and len(server.calls) == 29


@pytest.mark.parametrize("headers,slept", [({}, 60), ({"Retry-After": "7"}, 7), ({"Retry-After": "2"}, 5)])
def test_a_rate_limited_download_link_waits_and_counts_it(headers, slept, serve, current, file_ok):
    client, server, clock = serve(Reply(429, headers=headers), LINK)
    assert client._fetch_with_retry("https://example.invalid/x", "parquet") is file_ok
    assert clock.slept == [slept] and len(server.calls) == 2 and codes(current) == {"api_retried": 1}


@pytest.mark.parametrize("headers,waits", [
    ({"Retry-After": "7"}, [7] * 20),  # to the last attempt
    ({}, [60] * 9),  # to the end of the budget
    ({"Retry-After": "36000"}, []),  # a daily cap: nothing to wait for
    ({"Retry-After": "120"}, [120] * 4), ({"Retry-After": "121"}, [])])
def test_a_link_that_stays_limited_raises_what_the_server_said(headers, waits, serve):
    limited = Reply(429, {"code": "DAILY_DOWNLOAD_LIMIT"}, headers)
    client, server, clock = serve(limited)
    with pytest.raises(CetaResearchError) as raised:
        client._fetch_with_retry("https://example.invalid/x", "json")
    assert str(raised.value) == f"Download failed (429): {limited.text}" and "DAILY_DOWNLOAD_LIMIT" in limited.text
    assert clock.slept == waits and len(server.calls) == len(waits) + 1


@pytest.mark.parametrize("reply", [PREPARING, TIMED_OUT, Reply(503), Reply(429)])
def test_a_download_gives_up_within_its_budget(reply, serve):
    client, server, clock = serve(reply)
    start = clock.now
    with pytest.raises(CetaResearchError):
        client._fetch_with_retry("https://example.invalid/x", "json")
    assert len(server.calls) <= 29 and clock.now - start <= cr_client.DOWNLOAD_BUDGET + 1e-6


# --- DataFetchError ------------------------------------------------------------------------------

def test_reading_names_the_failure_on_one_line():
    with pytest.raises(errors.DataFetchError) as e:
        with errors.reading("the price query"):
            raise CetaResearchError("Poll failed (500): " + "x" * 400 + "\nsecond line")
    assert str(e.value).startswith("the price query failed (CetaResearchError: Poll failed (500): xxx")
    assert "\n" not in str(e.value) and len(str(e.value)) < 200
    assert isinstance(e.value.__cause__, CetaResearchError)


def test_reading_passes_a_fetch_error_and_an_interrupt_through():
    for raised in (errors.DataFetchError("no rows"), KeyboardInterrupt()):
        with pytest.raises(type(raised)) as e:
            with errors.reading("the price query"):
                raise raised
        assert e.value is raised


def test_reading_catches_a_polars_panic():
    with pytest.raises(errors.DataFetchError):
        with errors.reading("the price query"):
            raise pl.exceptions.PanicException("boom")


@pytest.mark.parametrize("fetch, args, query", [
    (base.fetch_fundamentals, (["NSE"],), "fundamentals"),
    (earnings_dip._fetch_earnings_surprises, (["NSE"], 0, 86400), "earnings"),
    (forced_selling_dip._fetch_sector_map, (["NSE"],), "sector"),
    (quality_dip_buy._fetch_sector_map, (), "sector"),
])
def test_signal_screen_distinguishes_empty_from_failure(monkeypatch, fetch, args, query):
    stub_queries(monkeypatch, lambda sql, format: [])
    assert fetch(*args) == {}
    fail_queries(monkeypatch, "query timed out")
    with pytest.raises(errors.DataFetchError, match=f"{query} query failed .*query timed out"):
        fetch(*args)


def test_there_is_one_fetch_error():
    assert base.DataFetchError is errors.DataFetchError is factor_composite.DataFetchError


@pytest.mark.parametrize("provider", [CRDataProvider, BhavcopyDataProvider, NseChartingDataProvider,
                                      NseChartingRepairedProvider])
@pytest.mark.parametrize("answer", [CetaResearchError("Submit failed (403): forbidden"), TIMED_OUT, b"garbage",
                                    parquet_bytes(pl.DataFrame({"other": [1]}))],
                         ids=["client", "timeout", "garbage", "columns"])
def test_a_provider_that_cant_read_prices_raises_a_fetch_error(provider, answer, monkeypatch):
    def answers(sql, format):
        if isinstance(answer, Exception):
            raise answer
        return answer
    stub_queries(monkeypatch, answers)
    source = provider(format="parquet") if provider is CRDataProvider else provider()
    with pytest.raises(errors.DataFetchError, match=r"^the price query failed \("):
        source.fetch_ohlcv(["NSE"], None, 1577836800, 1582934400, 0)


@pytest.mark.parametrize("provider", [CRDataProvider, BhavcopyDataProvider, NseChartingDataProvider,
                                      NseChartingRepairedProvider])
@pytest.mark.parametrize("lost", ["open", "volume"])
def test_prices_without_a_column_are_a_fetch_error(provider, lost, monkeypatch):
    day = 1577836800
    prices = pl.DataFrame({"symbol": ["A.NS" if provider is CRDataProvider else "A"] * 2, "date_epoch": [day, day + 86400],
                           **{c: [10.0, 10.0] for c in ("open", "high", "low", "close", "average_price", "volume")}})
    splits = pl.DataFrame({"symbol": ["B"], "ex_epoch": [1577836800], "ex_date": ["2020-01-01"], "num": [2.0], "den": [1.0]})
    monkeypatch.setenv("CR_API_KEY", "test-only")
    source = provider(format="parquet") if provider is CRDataProvider else provider()

    def fetch(df):
        stub_queries(monkeypatch, lambda sql, format: parquet_bytes(splits if "splits_calendar" in sql else df))
        return source.fetch_ohlcv(["NSE"], ["A"], day, day + 86400, 0)
    assert fetch(prices).height == 2
    with pytest.raises(errors.DataFetchError, match=f"^the price query failed .*{lost}"):
        fetch(prices.drop(lost))


def test_a_split_calendar_that_cant_be_read_is_named_apart_from_the_prices(monkeypatch):
    def answers(sql, format):
        if "splits_calendar" in sql:
            raise CetaResearchError("Submit failed (403): forbidden")
        return parquet_bytes(pl.DataFrame({"symbol": ["A"]}))
    stub_queries(monkeypatch, answers)
    with pytest.raises(errors.DataFetchError, match=r"^the split calendar query failed \("):
        NseChartingRepairedProvider().fetch_ohlcv(["NSE"], None, 1577836800, 1582934400, 0)


@pytest.mark.parametrize("fetch", FUNDAMENTALS_FETCHES)
@pytest.mark.parametrize("data", [b"", parquet_bytes(pl.DataFrame(schema={"symbol": pl.Utf8}))], ids=["bytes", "rows"])
def test_fundamentals_with_no_rows_are_a_fetch_error(fetch, data, monkeypatch):
    stub_queries(monkeypatch, lambda sql, format: data)
    with pytest.raises(errors.DataFetchError, match="^the fundamentals query returned no rows$"):
        fetch(["NSE"])


@pytest.mark.parametrize("fetch", FUNDAMENTALS_FETCHES)
def test_fundamentals_with_other_columns_are_a_fetch_error(fetch, monkeypatch):
    stub_queries(monkeypatch, lambda sql, format: parquet_bytes(pl.DataFrame({"other": [1]})))
    with pytest.raises(errors.DataFetchError, match=r"^the fundamentals query failed \("):
        fetch(["NSE"])


def test_a_hosted_run_that_cant_read_prices_ends_with_the_error_name(tmp_path, monkeypatch, capsys):
    fail_queries(monkeypatch)
    code, out = run_main(tmp_path, monkeypatch, synthetic_config())
    assert code == 1 and not out.exists()
    assert last_stderr_line(capsys) == ("DataFetchError: the price query failed "
                                        "(CetaResearchError: Submit failed (403): forbidden)")


def test_a_failed_price_read_still_prints_the_runs_warnings(tmp_path, monkeypatch, capsys):
    def answers(sql, format):
        provenance.warn("api_retried", 4)
        raise CetaResearchError("Submit failed (429): slow down")
    stub_queries(monkeypatch, answers)
    assert run_main(tmp_path, monkeypatch, synthetic_config())[0] == 1
    lines = capsys.readouterr().err.strip().splitlines()
    assert lines[-2] == "RunWarnings: api_retried=4" and lines[-1].startswith("DataFetchError: ")


def test_a_local_run_that_cant_read_prices_still_raises(tmp_path, monkeypatch):
    fail_queries(monkeypatch)
    with pytest.raises(errors.DataFetchError):
        run_main(tmp_path, monkeypatch, synthetic_config(), is_hosted=False)


def test_a_hosted_run_with_no_result_prints_its_warnings_before_the_reason(tmp_path, monkeypatch, capsys,
                                                                            stub_data):  # noqa: F811
    cfg = low_pe_on_synthetic_data(stub_data)
    cfg["entry"]["min_stocks"] = [1]
    late = pl.DataFrame({"symbol": ["SYM0.NS"], "period_epoch": [4_000_000_000], "roe": [0.2], "market_cap": [2e10],
                         "pe_ratio": [5.0], "de_ratio": [0.5]})
    stub_queries(monkeypatch, lambda sql, format: parquet_bytes(late))
    code, out = run_main(tmp_path, monkeypatch, cfg)
    lines = capsys.readouterr().err.strip().splitlines()
    assert code == 1 and not out.exists()
    assert lines[-1] == "NoResultError: the strategy generated no orders for this data and config"
    assert re.fullmatch(r"RunWarnings: (?:[a-z_]+=\d+ )*fundamentals_uncovered=1(?: [a-z_]+=\d+)*", lines[-2])
