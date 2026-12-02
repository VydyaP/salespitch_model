"""Tests for analyze.py: prompt building from prompts/analyze_v1.md, JSON
cleanup/parsing of the model's reply, the Groq call, and the CLI's caching
rules. Model calls are faked; nothing touches the network."""

import json
import sys

import pytest

import analyze
from conftest import groq_response

RAW = {
    "company_name": "Acme Cold",
    "industry": "Cold storage",
    "facts": [{"claim": "Runs 5 warehouses at -18C", "source_snippet": "5 warehouses", "source_url": "https://a"}],
}
ANALYSIS = {
    "gaps": [
        {
            "title": "No live temperature monitoring",
            "detail": "...",
            "severity": "high",
            "gnd_service": "Cold Chain Management (ThinxFresh)",
            "based_on": "Runs 5 warehouses at -18C",
        }
    ],
    "pitch": {"angle": "...", "opener": "..."},
}


# ---------- prompt building ----------


def test_extract_section_stops_at_next_heading(tmp_path, monkeypatch):
    text = "# Doc\n## First (note)\nline 1\nline 2\n## Second\nother\n"
    assert analyze.extract_section(text, "## First") == "line 1\nline 2"
    assert analyze.extract_section(text, "## Second") == "other"


def test_extract_section_missing_heading_raises():
    with pytest.raises(ValueError, match="## Nope"):
        analyze.extract_section("# Doc\n## Other\n", "## Nope")


def test_build_prompt_fills_service_reference_and_raw_data():
    prompt = analyze.build_prompt(RAW)
    assert analyze.SERVICE_REFERENCE_PLACEHOLDER not in prompt
    assert "{raw_data_json}" not in prompt
    assert json.dumps(RAW, indent=2) in prompt
    # The service reference section of the real prompt file was inlined.
    assert "ThinxFresh" in prompt


def test_build_prompt_handles_unicode_in_facts():
    raw = {**RAW, "facts": [{"claim": "₹500 crore plant at 2-8°C", "source_snippet": "", "source_url": ""}]}
    assert "₹500 crore plant at 2-8°C" not in analyze.build_prompt(raw)  # json.dumps escapes non-ASCII
    assert json.dumps(raw, indent=2) in analyze.build_prompt(raw)


@pytest.mark.parametrize(
    "reply",
    [
        json.dumps(ANALYSIS),
        "```json\n" + json.dumps(ANALYSIS, indent=2) + "\n```",
        "\n\n```\n" + json.dumps(ANALYSIS) + "\n```\n",
    ],
)
def test_model_reply_variants_parse_to_the_same_analysis(reply):
    assert json.loads(analyze.strip_markdown_fences(reply)) == ANALYSIS


# ---------- call_groq ----------


def test_call_groq_returns_text_and_records_usage(fake_groq, isolated_state):
    groq = fake_groq([groq_response("  {\"gaps\": []}  ", total_tokens=4321)])
    assert analyze.call_groq("PROMPT") == '{"gaps": []}'
    assert groq.requests[0]["model"] == analyze.GROQ_MODEL
    state = json.loads(isolated_state.read_text(encoding="utf-8"))
    last = state["tpm:gpt-oss-120b-shared"][-1]
    assert (last["tokens"], last["estimate"]) == (4321, False)


def test_call_groq_empty_reply_exits(fake_groq):
    fake_groq([groq_response("", total_tokens=None)])
    with pytest.raises(SystemExit) as exc:
        analyze.call_groq("PROMPT")
    assert exc.value.code == 1


# ---------- main() / CLI ----------


@pytest.fixture
def dirs(tmp_path, monkeypatch):
    raw_dir, analysis_dir = tmp_path / "raw_data", tmp_path / "analysis"
    raw_dir.mkdir()
    monkeypatch.setattr(analyze, "RAW_DATA_DIR", raw_dir)
    monkeypatch.setattr(analyze, "ANALYSIS_DIR", analysis_dir)
    (raw_dir / "acme_cold.json").write_text(json.dumps(RAW), encoding="utf-8")
    return raw_dir, analysis_dir


def run_cli(monkeypatch, reply: str, *args: str) -> list:
    """Run analyze.main() with call_groq faked to return `reply`.
    Returns the prompts the fake received."""
    prompts: list[str] = []

    def fake_call(prompt: str, company: str = "") -> str:
        prompts.append(prompt)
        return reply

    monkeypatch.setattr(analyze, "call_groq", fake_call)
    monkeypatch.setattr(sys, "argv", ["analyze.py", *args])
    analyze.main()
    return prompts


def test_cli_saves_parsed_analysis(dirs, monkeypatch):
    _, analysis_dir = dirs
    prompts = run_cli(monkeypatch, "```json\n" + json.dumps(ANALYSIS) + "\n```", "Acme Cold", "--groq")
    assert json.loads((analysis_dir / "acme_cold.json").read_text(encoding="utf-8")) == ANALYSIS
    assert "Runs 5 warehouses at -18C" in prompts[0]


def test_cli_invalid_json_saves_nothing(dirs, monkeypatch, capsys):
    _, analysis_dir = dirs
    run_cli(monkeypatch, "Sure! Here are the gaps: ...", "Acme Cold", "--groq")
    assert not (analysis_dir / "acme_cold.json").exists()
    assert "Failed to parse model response as JSON" in capsys.readouterr().out


def test_cli_skips_when_cached_and_overwrites_with_force(dirs, monkeypatch, capsys):
    _, analysis_dir = dirs
    analysis_dir.mkdir()
    (analysis_dir / "acme_cold.json").write_text('{"old": true}', encoding="utf-8")

    prompts = run_cli(monkeypatch, json.dumps(ANALYSIS), "Acme Cold", "--groq")
    assert prompts == [] and "already cached" in capsys.readouterr().out

    run_cli(monkeypatch, json.dumps(ANALYSIS), "Acme Cold", "--groq", "--force")
    assert json.loads((analysis_dir / "acme_cold.json").read_text(encoding="utf-8")) == ANALYSIS


def test_cli_failed_forced_rerun_keeps_old_analysis(dirs, monkeypatch):
    _, analysis_dir = dirs
    analysis_dir.mkdir()
    (analysis_dir / "acme_cold.json").write_text('{"old": true}', encoding="utf-8")
    run_cli(monkeypatch, "not json", "Acme Cold", "--groq", "--force")
    assert json.loads((analysis_dir / "acme_cold.json").read_text(encoding="utf-8")) == {"old": True}


def test_cli_without_cached_research_exits(dirs, monkeypatch, capsys):
    with pytest.raises(SystemExit) as exc:
        run_cli(monkeypatch, "{}", "Nobody Inc", "--groq")
    assert exc.value.code == 1
    assert "python retrieve.py" in capsys.readouterr().out


def test_cli_usage_error(monkeypatch):
    with pytest.raises(SystemExit) as exc:
        run_cli(monkeypatch, "{}", "--groq")
    assert exc.value.code == 1


@pytest.mark.parametrize(
    ("flag", "engine"),
    [("--local", "call_ollama"), ("--gemini", "call_gemini"), ("--mistral", "call_mistral"),
     ("--cohere", "call_cohere"), (None, "call_claude")],
)
def test_cli_dispatches_to_the_selected_engine(dirs, monkeypatch, flag, engine):
    called = []
    monkeypatch.setattr(analyze, engine, lambda prompt: called.append(engine) or json.dumps(ANALYSIS))
    monkeypatch.setattr(sys, "argv", ["analyze.py", "Acme Cold", *([flag] if flag else [])])
    analyze.main()
    assert called == [engine]
