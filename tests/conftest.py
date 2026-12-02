"""Shared pytest fixtures.

Two guarantees for every test in this suite:

1. No network and no API keys. The third-party SDKs the pipeline imports
   (anthropic, groq, tavily) are replaced in ``sys.modules`` with empty stub
   modules *before* any project module is imported. A test that needs a
   client installs a fake one with ``monkeypatch`` (see ``fake_groq`` /
   ``fake_tavily`` below); anything that slips through fails loudly instead
   of calling a real API.
2. No writes to the repo. The rate-limiter state file and the telemetry
   log are redirected to a per-test temporary directory.
"""

import sys
import types
from types import SimpleNamespace

import pytest


def _stub_module(name: str) -> types.ModuleType:
    module = types.ModuleType(name)

    def _unpatched(*_args, **_kwargs):
        raise RuntimeError(f"{name} client used in a test without a fake -- tests must not hit the network")

    # Attribute names the pipeline looks up on each SDK.
    module.Anthropic = _unpatched
    module.Groq = _unpatched
    module.TavilyClient = _unpatched
    return module


for _name in ("anthropic", "groq", "tavily"):
    sys.modules[_name] = _stub_module(_name)


@pytest.fixture(autouse=True)
def isolated_state(tmp_path, monkeypatch):
    """Point every on-disk rate-limit/daily-cap state file at tmp_path."""
    import rate_limiter
    import retrieve

    state_path = tmp_path / "rate_limit_state.json"
    monkeypatch.setenv("TELEMETRY_PATH", str(tmp_path / "telemetry.jsonl"))
    monkeypatch.setattr(rate_limiter, "STATE_PATH", state_path)
    monkeypatch.setattr(retrieve, "RATE_LIMIT_STATE_PATH", state_path)
    return state_path


def groq_response(content: str, total_tokens: int | None = 123) -> SimpleNamespace:
    """Build an object shaped like a Groq chat.completions response."""
    usage = SimpleNamespace(total_tokens=total_tokens) if total_tokens is not None else None
    message = SimpleNamespace(content=content)
    return SimpleNamespace(choices=[SimpleNamespace(message=message)], usage=usage)


class FakeGroq:
    """Stands in for ``groq.Groq``. Returns queued responses in order and
    records every request so tests can inspect the prompts sent.

    A queued item that is an Exception is raised instead of returned."""

    def __init__(self, responses: list):
        self.responses = list(responses)
        self.requests: list[dict] = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def __call__(self, *_args, **_kwargs):
        # The pipeline calls Groq() to build a client; hand back this object.
        return self

    def _create(self, **kwargs):
        self.requests.append(kwargs)
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class FakeTavily:
    """Stands in for ``tavily.TavilyClient``. ``results_by_angle`` maps a
    substring of the query to a list of result dicts (or an Exception)."""

    def __init__(self, results_by_angle: dict):
        self.results_by_angle = results_by_angle
        self.queries: list[str] = []

    def __call__(self, *_args, **_kwargs):
        return self

    def search(self, query: str, **_kwargs):
        self.queries.append(query)
        for key, value in self.results_by_angle.items():
            if key in query:
                if isinstance(value, Exception):
                    raise value
                return {"results": value}
        return {"results": []}


@pytest.fixture
def fake_groq(monkeypatch):
    """Factory: ``fake_groq([resp1, resp2])`` installs a FakeGroq and returns it."""

    def install(responses: list) -> FakeGroq:
        fake = FakeGroq(responses)
        monkeypatch.setattr(sys.modules["groq"], "Groq", fake)
        return fake

    return install


@pytest.fixture
def fake_tavily(monkeypatch):
    """Factory: ``fake_tavily({"headquarters": [...]})`` installs a FakeTavily."""

    def install(results_by_angle: dict) -> FakeTavily:
        fake = FakeTavily(results_by_angle)
        monkeypatch.setattr(sys.modules["tavily"], "TavilyClient", fake)
        return fake

    return install


class FakeClock:
    """Replaces the ``time`` module inside rate_limiter. ``sleep`` advances
    the clock instead of blocking, and every sleep is recorded."""

    def __init__(self, start: float = 1_000_000.0):
        self.now = start
        self.sleeps: list[float] = []

    def time(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


@pytest.fixture
def clock(monkeypatch) -> FakeClock:
    """Install a FakeClock into rate_limiter (only that module is affected)."""
    import rate_limiter

    fake = FakeClock()
    monkeypatch.setattr(rate_limiter, "time", fake)
    return fake
