"""Tests for rate_limiter.py: rolling-window math, waiting, estimate
correction and on-disk persistence. Time is faked (see conftest.FakeClock)
so nothing actually sleeps."""

import json

import pytest

import rate_limiter as rl

KEY = "test-model"
LIMIT = 8_000


def seed(state_path, key: str, entries: list) -> None:
    """Write a rate-limit state file as if an earlier process had run."""
    state_path.write_text(json.dumps({f"tpm:{key}": entries}), encoding="utf-8")


def entries(state_path, key: str = KEY) -> list:
    return json.loads(state_path.read_text(encoding="utf-8"))[f"tpm:{key}"]


# ---------- estimate_tokens / _prune_window ----------


def test_estimate_is_chars_over_four_plus_output_buffer():
    assert rl.estimate_tokens("") == rl.OUTPUT_TOKEN_BUFFER
    assert rl.estimate_tokens("x" * 400) == 100 + rl.OUTPUT_TOKEN_BUFFER
    assert rl.estimate_tokens("x" * 7) == 1 + rl.OUTPUT_TOKEN_BUFFER  # floor division


def test_prune_keeps_entries_younger_than_window_and_drops_the_rest():
    now = 1000.0
    window = [
        {"ts": now - 59.9, "tokens": 1},  # inside
        {"ts": now - 60.0, "tokens": 2},  # exactly 60s old -> expired (strict <)
        {"ts": now - 120, "tokens": 3},  # long expired
        {"ts": now, "tokens": 4},  # just now
    ]
    kept = rl._prune_window(window, now)
    assert [e["tokens"] for e in kept] == [1, 4]


# ---------- wait_for_tpm_budget ----------


def test_first_call_does_not_wait_and_records_an_estimate(clock, isolated_state):
    rl.wait_for_tpm_budget(KEY, "x" * 400, LIMIT)

    assert clock.sleeps == []
    [entry] = entries(isolated_state)
    assert entry == {"ts": clock.now, "tokens": 100 + rl.OUTPUT_TOKEN_BUFFER, "estimate": True}


def test_no_wait_while_under_the_limit(clock, isolated_state):
    seed(isolated_state, KEY, [{"ts": clock.now - 10, "tokens": 1000, "estimate": False}])
    rl.wait_for_tpm_budget(KEY, "short prompt", LIMIT)
    assert clock.sleeps == []
    assert len(entries(isolated_state)) == 2


def test_exactly_at_the_limit_does_not_wait(clock, isolated_state):
    estimate = rl.estimate_tokens("")
    seed(isolated_state, KEY, [{"ts": clock.now - 10, "tokens": LIMIT - estimate, "estimate": False}])
    rl.wait_for_tpm_budget(KEY, "", LIMIT)  # used + estimate == limit, not over
    assert clock.sleeps == []


def test_waits_until_oldest_entry_ages_out_plus_one_second(clock, isolated_state):
    # 7,000 tokens used 10s ago; the next call's estimate (1,500+) would pass 8,000.
    seed(isolated_state, KEY, [{"ts": clock.now - 10, "tokens": 7000, "estimate": False}])

    rl.wait_for_tpm_budget(KEY, "prompt", LIMIT)

    # 60s window - 10s already elapsed + 1s safety margin
    assert clock.sleeps == [pytest.approx(51.0)]
    # The new entry is stamped *after* the wait.
    assert entries(isolated_state)[-1]["ts"] == clock.now


def test_wait_is_measured_from_the_oldest_entry_not_the_newest(clock, isolated_state):
    seed(
        isolated_state,
        KEY,
        [
            {"ts": clock.now - 40, "tokens": 4000, "estimate": False},
            {"ts": clock.now - 5, "tokens": 4000, "estimate": False},
        ],
    )
    rl.wait_for_tpm_budget(KEY, "prompt", LIMIT)
    assert clock.sleeps == [pytest.approx(21.0)]  # 60 - 40 + 1


def test_expired_entries_do_not_count_and_are_dropped_from_state(clock, isolated_state):
    seed(isolated_state, KEY, [{"ts": clock.now - 61, "tokens": 50_000, "estimate": False}])
    rl.wait_for_tpm_budget(KEY, "prompt", LIMIT)
    assert clock.sleeps == []
    assert len(entries(isolated_state)) == 1  # old one pruned, new one added


def test_oversized_single_call_with_empty_window_does_not_crash(clock, isolated_state):
    """Regression: an estimate larger than the whole limit used to hit
    min() on an empty list (ValueError). Waiting can't help here, so the
    limiter now lets the call through."""
    huge_prompt = "x" * (LIMIT * rl.CHARS_PER_TOKEN_ESTIMATE)  # estimate > LIMIT on its own
    assert rl.estimate_tokens(huge_prompt) > LIMIT

    rl.wait_for_tpm_budget(KEY, huge_prompt, LIMIT)

    assert clock.sleeps == []
    assert len(entries(isolated_state)) == 1


def test_burst_of_calls_is_throttled_by_the_placeholder_estimates(clock, isolated_state):
    """Estimates are recorded before the API answers, so back-to-back calls
    in the same instant can't all slip under the limit."""
    prompt = "x" * 8000  # 2,000 + 1,500 = 3,500 tokens each
    rl.wait_for_tpm_budget(KEY, prompt, LIMIT)
    rl.wait_for_tpm_budget(KEY, prompt, LIMIT)
    assert clock.sleeps == []  # 7,000 so far
    rl.wait_for_tpm_budget(KEY, prompt, LIMIT)  # would be 10,500
    assert len(clock.sleeps) == 1


def test_keys_have_independent_budgets(clock, isolated_state):
    seed(isolated_state, "other-model", [{"ts": clock.now - 1, "tokens": 50_000, "estimate": False}])
    rl.wait_for_tpm_budget(KEY, "prompt", LIMIT)
    assert clock.sleeps == []


# ---------- record_actual_usage ----------


def test_actual_usage_replaces_the_latest_estimate(clock, isolated_state):
    rl.wait_for_tpm_budget(KEY, "prompt", LIMIT)
    rl.record_actual_usage(KEY, 321)
    [entry] = entries(isolated_state)
    assert entry["tokens"] == 321
    assert entry["estimate"] is False


def test_actual_usage_only_corrects_the_most_recent_pending_estimate(clock, isolated_state):
    rl.wait_for_tpm_budget(KEY, "first", LIMIT)
    clock.now += 1
    rl.wait_for_tpm_budget(KEY, "second", LIMIT)

    rl.record_actual_usage(KEY, 111)
    first, second = entries(isolated_state)
    assert second["tokens"] == 111 and second["estimate"] is False
    assert first["estimate"] is True  # untouched

    rl.record_actual_usage(KEY, 222)
    first, _ = entries(isolated_state)
    assert first["tokens"] == 222 and first["estimate"] is False


def test_actual_usage_without_a_pending_estimate_is_a_no_op(isolated_state):
    rl.record_actual_usage(KEY, 500)
    assert entries(isolated_state) == []


# ---------- persistence ----------


def test_state_persists_across_processes(clock, isolated_state):
    """A later 'process' (fresh reads from disk) sees earlier usage."""
    rl.wait_for_tpm_budget(KEY, "prompt", LIMIT)
    rl.record_actual_usage(KEY, 7000)

    on_disk = json.loads(isolated_state.read_text(encoding="utf-8"))
    assert on_disk[f"tpm:{KEY}"][0]["tokens"] == 7000

    clock.now += 5
    rl.wait_for_tpm_budget(KEY, "prompt", LIMIT)  # 7,000 + 1,500 > 8,000
    assert clock.sleeps == [pytest.approx(56.0)]


def test_missing_state_file_means_empty_state(isolated_state):
    assert not isolated_state.exists()
    assert rl._load_state() == {}


def test_corrupt_state_file_is_treated_as_empty(clock, isolated_state):
    isolated_state.write_text("{not valid json", encoding="utf-8")
    assert rl._load_state() == {}
    rl.wait_for_tpm_budget(KEY, "prompt", LIMIT)  # recovers and rewrites the file
    assert len(entries(isolated_state)) == 1


def test_state_keeps_other_keys_when_saving(clock, isolated_state):
    isolated_state.write_text(json.dumps({"gemini_grounded": {"date": "2026-01-01", "count": 3}}), encoding="utf-8")
    rl.wait_for_tpm_budget(KEY, "prompt", LIMIT)
    state = json.loads(isolated_state.read_text(encoding="utf-8"))
    assert state["gemini_grounded"] == {"date": "2026-01-01", "count": 3}
