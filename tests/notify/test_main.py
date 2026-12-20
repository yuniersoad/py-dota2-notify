from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from dota2_notify.notify import main as notify_main
from dota2_notify.notify.main import compute_backoff, consume_match_feed, parse_retry_after


class TestParseRetryAfter:
    def test_none(self):
        assert parse_retry_after(None) is None

    def test_integer(self):
        assert parse_retry_after("30") == 30.0

    def test_float(self):
        assert parse_retry_after("1.5") == 1.5

    def test_negative_floored(self):
        assert parse_retry_after("-5") == 0.0

    def test_http_date(self):
        future = datetime.now(timezone.utc) + timedelta(seconds=120)
        result = parse_retry_after(format_datetime(future, usegmt=True))
        assert result is not None
        assert 110 <= result <= 121

    def test_past_http_date(self):
        past = datetime.now(timezone.utc) - timedelta(seconds=120)
        assert parse_retry_after(format_datetime(past, usegmt=True)) == 0.0

    @pytest.mark.parametrize("value", ["", "   ", "garbage", "nan", "inf"])
    def test_invalid(self, value):
        assert parse_retry_after(value) is None


class TestComputeBackoff:
    def test_uses_retry_after_first_attempt(self):
        assert compute_backoff(30, 1, 60, 300) == 30

    def test_uses_base_without_header(self):
        assert compute_backoff(None, 1, 60, 300) == 60

    def test_doubles_on_repeat(self):
        assert [compute_backoff(None, n, 60, 300) for n in (1, 2, 3)] == [60, 120, 240]

    def test_capped(self):
        assert compute_backoff(None, 4, 60, 300) == 300
        assert compute_backoff(None, 1000, 60, 300) == 300

    def test_retry_after_larger_than_cap_is_capped(self):
        assert compute_backoff(1000, 1, 60, 300) == 300


def _status_error(status: int, headers: dict | None = None) -> httpx.HTTPStatusError:
    request = httpx.Request("GET", "https://api.steampowered.com/x")
    response = httpx.Response(status, headers=headers or {}, request=request)
    return httpx.HTTPStatusError("error", request=request, response=response)


def _empty_history():
    history = MagicMock()
    history.result.matches = []
    return history


def _history_with_matches(count: int, lag_seconds: int):
    now = 1_700_000_000
    duration = 1800
    start_time = now - lag_seconds - duration
    matches = []
    for idx in range(count):
        m = MagicMock()
        m.match_seq_num = 1000 + idx
        m.match_id = 5000 + idx
        m.start_time = start_time
        m.duration = duration
        matches.append(m)
    history = MagicMock()
    history.result.matches = matches
    return history, now


@pytest.fixture
def loop_env(monkeypatch):
    """Patch sleeps, record them, and stop the loop after N steam calls."""
    sleeps: list[float] = []

    async def fake_interruptible(seconds):
        sleeps.append(seconds)

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(notify_main, "interruptible_sleep", fake_interruptible)
    monkeypatch.setattr(notify_main.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(notify_main, "keep_running", True)
    monkeypatch.setattr(notify_main, "get_match_sequence_num", AsyncMock(return_value=1000))
    monkeypatch.setattr(notify_main, "save_match_sequence_num", AsyncMock())
    monkeypatch.setattr(notify_main, "process_match", AsyncMock())
    return sleeps


async def _run(side_effects, **kwargs):
    steam = MagicMock()
    calls = {"n": 0}

    async def fake_call(**_):
        i = calls["n"]
        calls["n"] += 1
        effect = side_effects[i]
        if i == len(side_effects) - 1:
            notify_main.keep_running = False
        if isinstance(effect, Exception):
            raise effect
        return effect

    steam.get_match_history_by_sequence_num = fake_call
    await consume_match_feed(
        steam, MagicMock(), MagicMock(), MagicMock(), MagicMock(),
        poll_interval=5.0, rate_limit_backoff_time=60.0,
        rate_limit_max_backoff_time=300.0, **kwargs,
    )


@pytest.mark.asyncio
async def test_first_call_generic_error_does_not_raise_unbound(loop_env):
    await _run([RuntimeError("boom")])
    assert loop_env == []  # keep_running False after the failure, nothing to sleep


@pytest.mark.asyncio
async def test_error_then_success_uses_fresh_matches(loop_env):
    await _run([RuntimeError("boom"), _empty_history()])
    # error path falls through with matches=[] -> 2*poll_interval
    assert loop_env[0] == 10.0


@pytest.mark.asyncio
async def test_non_rate_limit_http_error_does_not_raise(loop_env):
    await _run([_status_error(500), _empty_history()])


@pytest.mark.asyncio
async def test_429_uses_retry_after_then_doubles(loop_env):
    await _run([
        _status_error(429, {"Retry-After": "30"}),
        _status_error(429, {"Retry-After": "30"}),
        _empty_history(),
    ])
    assert loop_env[:2] == [30, 60]


@pytest.mark.asyncio
async def test_503_without_header_uses_base(loop_env):
    await _run([_status_error(503), _status_error(503), _empty_history()])
    assert loop_env[:2] == [60, 120]


@pytest.mark.asyncio
async def test_success_resets_counter(loop_env):
    await _run([
        _status_error(429, {"Retry-After": "7"}),
        _empty_history(),
        _status_error(429, {"Retry-After": "7"}),
        _empty_history(),
    ])
    backoffs = [s for s in loop_env if s in (7, 14)]
    assert backoffs == [7, 7]


@pytest.mark.asyncio
async def test_backoff_is_capped(loop_env):
    await _run([_status_error(429)] * 6 + [_empty_history()])
    assert loop_env[:6] == [60, 120, 240, 300, 300, 300]


@pytest.mark.asyncio
async def test_empty_batch_sleeps_once(loop_env):
    await _run([_empty_history(), _empty_history()])
    assert loop_env == [10.0]


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [50, 95, 100])
async def test_lagging_uses_catchup_interval_regardless_of_batch_size(loop_env, monkeypatch, count):
    history, now = _history_with_matches(count=count, lag_seconds=600)
    monkeypatch.setattr(notify_main.time, "time", lambda: now)
    await _run([history, _empty_history()], catchup_poll_interval=1.0, catchup_lag_threshold=300.0)
    assert loop_env == [1.0]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("count", "expected_sleep"),
    [
        (50, 10.0),
        (95, 6.0),
        (100, 5.0),
    ],
)
async def test_caught_up_uses_normal_poll_intervals(loop_env, monkeypatch, count, expected_sleep):
    history, now = _history_with_matches(count=count, lag_seconds=180)
    monkeypatch.setattr(notify_main.time, "time", lambda: now)
    await _run([history, _empty_history()], catchup_poll_interval=1.0, catchup_lag_threshold=300.0)
    assert loop_env == [expected_sleep]
