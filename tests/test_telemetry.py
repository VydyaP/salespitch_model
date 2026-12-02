"""Tests for telemetry.py and the stage instrumentation in retrieve.py /
analyze.py: records land in TELEMETRY_PATH (a temp file, see conftest), cost
uses the price table, and summaries add up."""

import json
from types import SimpleNamespace

import pytest

import analyze
import telemetry
from tests.conftest import groq_response


def usage(prompt, completion):
    return SimpleNamespace(prompt_tokens=prompt, completion_tokens=completion, total_tokens=prompt + completion)


def logged() -> list[dict]:
    return telemetry.read(telemetry.telemetry_path())


def test_estimate_cost_uses_published_prices():
    price_in, price_out = telemetry.PRICES["openai/gpt-oss-120b"]
    expected = (2_000 * price_in + 1_000 * price_out) / 1_000_000
    assert telemetry.estimate_cost("openai/gpt-oss-120b", 2_000, 1_000) == pytest.approx(expected)
    tavily_3 = 3 * telemetry.PRICES["tavily:search"]
    assert telemetry.estimate_cost("tavily:search", None, None, search_credits=3) == pytest.approx(tavily_3)
    assert telemetry.estimate_cost(None, None, None, search_credits=3) == pytest.approx(tavily_3)
    assert telemetry.estimate_cost("unknown-model", 10, 10) is None
    assert telemetry.estimate_cost("openai/gpt-oss-120b", None, None) is None  # no token split


def test_record_appends_one_json_line_per_call():
    telemetry.record("analyze", "Acme", 1.23456, model="openai/gpt-oss-120b", usage=usage(100, 50), wait_seconds=0.5)
    telemetry.record("verify", "Acme", 0.01)
    rows = logged()
    assert [r["stage"] for r in rows] == ["analyze", "verify"]
    assert rows[0]["seconds"] == 1.235 and rows[0]["total_tokens"] == 150 and rows[0]["wait_seconds"] == 0.5
    assert rows[0]["est_cost_usd"] > 0 and rows[1]["est_cost_usd"] == 0


def test_record_never_raises_when_the_log_cannot_be_written(monkeypatch, tmp_path, capsys):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    monkeypatch.setenv("TELEMETRY_PATH", str(blocker / "telemetry.jsonl"))  # parent is a file
    assert telemetry.record("verify", "Acme", 0.1) is None
    assert "not recorded" in capsys.readouterr().out


def test_summarise_per_stage_and_per_company():
    for company, seconds in (("A", 10.0), ("B", 20.0)):
        telemetry.record("retrieve.extract", company, seconds, model="openai/gpt-oss-120b", usage=usage(1000, 500))
        telemetry.record("analyze", company, 2.0, model="openai/gpt-oss-120b", usage=usage(800, 200))
        telemetry.record(telemetry.TOTAL_STAGE, company, seconds + 30)
    telemetry.record("analyze", "C", 99.0, ok=False)  # failures don't count towards medians
    s = telemetry.summarise(logged())
    assert s["stages"]["retrieve.extract"]["median_seconds"] == 15.0
    assert s["stages"]["analyze"]["runs"] == 3 and s["stages"]["analyze"]["ok"] == 2
    assert s["stages"]["analyze"]["median_seconds"] == 2.0
    assert s["companies"] == 2
    assert s["per_company_median"]["total_tokens"] == 2500  # 1500 + 1000, the total stage adds none
    assert s["per_company_median"]["seconds"] == 45.0  # wall time from pipeline.total


def test_analyze_call_groq_logs_tokens_and_latency(fake_groq):
    fake_groq([groq_response('{"gaps": []}')])
    analyze.call_groq("PROMPT", "Acme Cold")
    (row,) = logged()
    assert row["stage"] == "analyze" and row["company"] == "Acme Cold" and row["model"] == analyze.GROQ_MODEL
    assert row["total_tokens"] == 123 and row["ok"] is True


def test_tavily_pipeline_logs_search_and_extraction(fake_tavily, fake_groq):
    import retrieve

    fake_tavily({"Acme": [{"title": "T", "url": "https://x.com", "content": "c"}]})
    fake_groq([groq_response(json.dumps({"company_name": "Acme", "facts": []}))])
    assert retrieve.call_tavily_search_multi("Acme") is not None
    rows = {r["stage"]: r for r in logged()}
    assert rows["retrieve.search"]["search_credits"] == len(retrieve.TAVILY_SEARCH_ANGLES)
    assert rows["retrieve.search"]["est_cost_usd"] > 0
    assert rows["retrieve.extract"]["ok"] is True and rows["retrieve.extract"]["model"] == retrieve.TAVILY_EXTRACT_MODEL
