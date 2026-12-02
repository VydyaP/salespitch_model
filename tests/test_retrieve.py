"""Tests for retrieve.py's parsing and merging logic and its Tavily/Groq
paths. Every external client is a fake from conftest.py; nothing touches
the network."""

import json
import sys

import pytest

import retrieve
from conftest import groq_response

ACME_JSON = {
    "company_name": "Acme Cold",
    "founded": "1999",
    "hq": "Pune, India",
    "industry": "Cold storage",
    "size": "200 employees",
    "facts": [{"claim": "Runs 5 warehouses", "source_snippet": "5 warehouses", "source_url": "https://a.com"}],
}

TAVILY_RESULTS = {
    "headquarters": [{"title": "About Acme", "url": "https://acme.com/about", "content": "Founded 1999 in Pune."}],
    "warehouse": [{"title": "Facilities", "url": "https://acme.com/ops", "content": "5 warehouses, -18C."}],
    "funding": [{"title": "News", "url": "https://news.com/acme", "content": "Acme raises Series A."}],
}


# ---------- small helpers ----------


def test_slugify():
    assert retrieve.slugify("  TCI Cold Chain Solutions ") == "tci_cold_chain_solutions"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ('{"a": 1}', '{"a": 1}'),
        ('```json\n{"a": 1}\n```', '{"a": 1}'),
        ('```\n{"a": 1}\n```', '{"a": 1}'),
        ('  \n```JSON\n{"a": 1}```  ', '{"a": 1}'),
        ('```json{"a": 1}```', '{"a": 1}'),
        ("", ""),
    ],
)
def test_strip_markdown_fences(text, expected):
    assert retrieve.strip_markdown_fences(text) == expected


def test_strip_markdown_fences_leaves_inner_backticks_alone():
    text = '{"note": "use ```code``` here"}'
    assert retrieve.strip_markdown_fences(text) == text


def test_strip_markdown_fences_does_not_remove_prose_before_a_fence():
    """Documents current behaviour: only a *leading* fence is stripped, so a
    preamble before the JSON is left in and json.loads will reject it."""
    text = 'Here you go:\n```json\n{"a": 1}\n```'
    with pytest.raises(json.JSONDecodeError):
        json.loads(retrieve.strip_markdown_fences(text))


@pytest.mark.parametrize("path", [retrieve.PROMPT_PATH, retrieve.TAVILY_EXTRACT_PROMPT_PATH])
def test_real_prompt_templates_load_and_have_placeholders(path):
    template = retrieve.load_prompt_template(path)
    assert "{company}" in template
    assert not template.startswith("## Prompt template")


def test_load_prompt_template_takes_text_after_heading_line(tmp_path):
    path = tmp_path / "p.md"
    path.write_text("# Title\nnotes\n## Prompt template (fill `{company}`)\n\nHello {company}\n", encoding="utf-8")
    assert retrieve.load_prompt_template(path) == "Hello {company}"


def test_load_prompt_template_without_section_raises(tmp_path):
    path = tmp_path / "p.md"
    path.write_text("# No template here\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Prompt template"):
        retrieve.load_prompt_template(path)


# ---------- merge_angle_results ----------


def test_merge_first_known_value_wins_and_unknown_is_skipped():
    merged = retrieve.merge_angle_results(
        "Acme",
        [
            {"founded": "Unknown", "hq": "", "industry": "unknown"},
            {"founded": "1999", "hq": "Pune", "industry": "Cold storage"},
            {"founded": "2005", "hq": "Mumbai"},
        ],
    )
    assert merged["company_name"] == "Acme"
    assert (merged["founded"], merged["hq"], merged["industry"]) == ("1999", "Pune", "Cold storage")
    assert merged["size"] == "Unknown"


def test_merge_strips_whitespace_and_stringifies_non_strings():
    merged = retrieve.merge_angle_results("Acme", [{"founded": 1999, "phone": "  +91 123 "}])
    assert merged["founded"] == "1999"
    assert merged["phone"] == "+91 123"


def test_merge_concatenates_facts_and_dedupes_by_exact_claim():
    a = {"claim": "Runs 5 warehouses", "source_url": "https://a"}
    b = {"claim": "Raised Series A", "source_url": "https://b"}
    a_again = {"claim": " Runs 5 warehouses ", "source_url": "https://c"}  # same after strip
    blank = {"claim": "   ", "source_url": "https://d"}
    merged = retrieve.merge_angle_results("Acme", [{"facts": [a, blank]}, {"facts": [b, a_again]}])
    assert merged["facts"] == [a, b]


def test_merge_with_no_results_returns_all_unknown():
    merged = retrieve.merge_angle_results("Acme", [])
    assert merged["facts"] == []
    assert all(merged[k] == "Unknown" for k in ("founded", "hq", "industry", "size", "website"))


# ---------- call_tavily_search_multi ----------


def test_tavily_happy_path_returns_parsed_json(fake_tavily, fake_groq, isolated_state):
    tavily = fake_tavily(TAVILY_RESULTS)
    groq = fake_groq([groq_response(json.dumps(ACME_JSON), total_tokens=900)])

    data = retrieve.call_tavily_search_multi("Acme Cold")

    assert data == ACME_JSON
    assert len(tavily.queries) == 3 and all("Acme Cold" in q for q in tavily.queries)
    [request] = groq.requests
    assert request["model"] == retrieve.TAVILY_EXTRACT_MODEL
    assert request["max_tokens"] == retrieve.TAVILY_EXTRACT_MAX_TOKENS
    prompt = request["messages"][0]["content"]
    assert "Acme Cold" in prompt and "https://acme.com/ops" in prompt and "[signals] News" in prompt
    assert "{results_block}" not in prompt and "{company}" not in prompt
    # Real usage from the API replaced the pre-call estimate in the limiter.
    state = json.loads(isolated_state.read_text(encoding="utf-8"))
    assert state["tpm:gpt-oss-120b-shared"][-1]["tokens"] == 900


def test_tavily_accepts_fenced_json(fake_tavily, fake_groq):
    fake_tavily(TAVILY_RESULTS)
    fake_groq([groq_response("```json\n" + json.dumps(ACME_JSON) + "\n```")])
    assert retrieve.call_tavily_search_multi("Acme Cold") == ACME_JSON


def test_tavily_truncates_each_result_to_500_chars(fake_tavily, fake_groq):
    fake_tavily({"headquarters": [{"title": "T", "url": "u", "content": "a" * 499 + "XYZ"}]})
    groq = fake_groq([groq_response(json.dumps(ACME_JSON))])
    retrieve.call_tavily_search_multi("Acme")
    prompt = groq.requests[0]["messages"][0]["content"]
    assert "a" * 499 + "X" in prompt and "XY" not in prompt


def test_tavily_partial_search_failure_still_extracts(fake_tavily, fake_groq):
    fake_tavily({**TAVILY_RESULTS, "warehouse": RuntimeError("tavily 500")})
    groq = fake_groq([groq_response(json.dumps(ACME_JSON))])
    assert retrieve.call_tavily_search_multi("Acme") == ACME_JSON
    assert "https://acme.com/ops" not in groq.requests[0]["messages"][0]["content"]


def test_tavily_no_results_returns_none_without_calling_the_llm(fake_tavily, fake_groq):
    fake_tavily({})
    groq = fake_groq([])
    assert retrieve.call_tavily_search_multi("Nobody") is None
    assert groq.requests == []


def test_tavily_invalid_json_returns_none(fake_tavily, fake_groq, capsys):
    fake_tavily(TAVILY_RESULTS)
    fake_groq([groq_response('{"company_name": "Acme", "facts": [')])  # cut off mid-JSON
    assert retrieve.call_tavily_search_multi("Acme") is None
    assert "failed to parse JSON" in capsys.readouterr().out


def test_tavily_extraction_api_error_returns_none(fake_tavily, fake_groq, capsys):
    fake_tavily(TAVILY_RESULTS)
    fake_groq([RuntimeError("429 rate limited")])
    assert retrieve.call_tavily_search_multi("Acme") is None
    assert "call failed" in capsys.readouterr().out


def test_tavily_empty_llm_content_returns_none(fake_tavily, fake_groq):
    fake_tavily(TAVILY_RESULTS)
    fake_groq([groq_response(None, total_tokens=None)])
    assert retrieve.call_tavily_search_multi("Acme") is None


# ---------- call_groq_search_multi ----------


def test_groq_multi_merges_angles_and_survives_one_bad_one(fake_groq):
    basics = {"founded": "1999", "facts": [{"claim": "Founded 1999"}]}
    signals = {"hq": "Pune", "facts": [{"claim": "Raised Series A"}]}
    groq = fake_groq(
        [
            groq_response(json.dumps(basics)),
            groq_response("not json at all"),
            groq_response("```json\n" + json.dumps(signals) + "\n```"),
        ]
    )
    merged = retrieve.call_groq_search_multi("BASE PROMPT", "Acme")

    assert merged["founded"] == "1999" and merged["hq"] == "Pune"
    assert [f["claim"] for f in merged["facts"]] == ["Founded 1999", "Raised Series A"]
    assert len(groq.requests) == 3
    assert all(r["messages"][0]["content"].startswith("BASE PROMPT\n\nFOCUS FOR THIS CALL:") for r in groq.requests)


def test_groq_multi_returns_none_when_every_angle_fails(fake_groq):
    fake_groq([RuntimeError("413"), groq_response("oops"), RuntimeError("429")])
    assert retrieve.call_groq_search_multi("BASE", "Acme") is None


# ---------- main() / CLI ----------


@pytest.fixture
def raw_dir(tmp_path, monkeypatch):
    path = tmp_path / "raw_data"
    monkeypatch.setattr(retrieve, "RAW_DATA_DIR", path)
    return path


def run_cli(monkeypatch, *args: str) -> None:
    monkeypatch.setattr(sys, "argv", ["retrieve.py", *args])
    retrieve.main()


def test_cli_tavily_saves_raw_data(raw_dir, monkeypatch):
    monkeypatch.setattr(retrieve, "call_tavily_search_multi", lambda company: {**ACME_JSON, "company_name": company})
    run_cli(monkeypatch, "Acme Cold", "--tavily")
    saved = json.loads((raw_dir / "acme_cold.json").read_text(encoding="utf-8"))
    assert saved["company_name"] == "Acme Cold"


def test_cli_skips_when_cached_unless_forced(raw_dir, monkeypatch, capsys):
    raw_dir.mkdir()
    (raw_dir / "acme.json").write_text('{"old": true}', encoding="utf-8")
    monkeypatch.setattr(retrieve, "call_tavily_search_multi", lambda company: {"new": True})

    run_cli(monkeypatch, "Acme", "--tavily")
    assert "already cached" in capsys.readouterr().out
    assert json.loads((raw_dir / "acme.json").read_text(encoding="utf-8")) == {"old": True}

    run_cli(monkeypatch, "Acme", "--tavily", "--force")
    assert json.loads((raw_dir / "acme.json").read_text(encoding="utf-8")) == {"new": True}


def test_cli_failed_forced_refresh_keeps_existing_file(raw_dir, monkeypatch):
    """server.py relies on this: --force must never destroy data on failure."""
    raw_dir.mkdir()
    (raw_dir / "acme.json").write_text('{"old": true}', encoding="utf-8")
    monkeypatch.setattr(retrieve, "call_tavily_search_multi", lambda company: None)
    run_cli(monkeypatch, "Acme", "--tavily", "--force")
    assert json.loads((raw_dir / "acme.json").read_text(encoding="utf-8")) == {"old": True}


def test_cli_groq_failure_saves_nothing(raw_dir, monkeypatch):
    monkeypatch.setattr(retrieve, "call_groq_search_multi", lambda prompt, company: None)
    run_cli(monkeypatch, "Acme", "--groq")
    assert not (raw_dir / "acme.json").exists()


def test_cli_usage_error(monkeypatch):
    with pytest.raises(SystemExit) as exc:
        run_cli(monkeypatch, "--tavily")
    assert exc.value.code == 1


# ---------- Gemini daily safety cap ----------


def test_daily_cap_counts_calls_and_refuses_past_the_cap(isolated_state):
    for _ in range(3):
        retrieve._check_and_increment_daily_cap("gemini_grounded", 3)
    with pytest.raises(RuntimeError, match="Daily safety cap hit"):
        retrieve._check_and_increment_daily_cap("gemini_grounded", 3)
    state = json.loads(isolated_state.read_text(encoding="utf-8"))
    assert state["gemini_grounded"]["count"] == 3


def test_daily_cap_resets_on_a_new_day(isolated_state):
    isolated_state.write_text(json.dumps({"gemini_grounded": {"date": "2000-01-01", "count": 99}}), encoding="utf-8")
    retrieve._check_and_increment_daily_cap("gemini_grounded", 3)
    state = json.loads(isolated_state.read_text(encoding="utf-8"))
    assert state["gemini_grounded"]["count"] == 1
