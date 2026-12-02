"""Deterministic source check for every fact in eval/gold/facts.csv.

For each fact, fetch its source_url and measure whether the fact's
source_snippet really appears on that page -- no LLM involved:

  segments_found / segments_total
      The snippet is split on "..." (the extractor uses it to join quoted
      excerpts). A segment counts as found if, after normalising case,
      punctuation and whitespace, it occurs verbatim in the page text.
      Segments shorter than MIN_SEGMENT_WORDS words are ignored.
  word_coverage
      Fraction of the snippet's distinct words (3+ chars) present anywhere
      on the page. A softer signal for pages that reword slightly.

Pages that can't be fetched (403, timeouts, JS-only pages with no text)
are reported with their fetch_status so they can be judged on the snippet
alone.

Fetched pages are cached in eval/gold/.source_cache/ (gitignored) so
re-runs don't hit the sites again; pass --refresh to re-fetch.

Output: eval/gold/source_check.csv (one row per fact) and a printed summary.

Usage:
    python eval/check_sources.py [--refresh]
"""

import csv
import hashlib
import html
import re
import ssl
import sys
import time
import urllib.error
import urllib.request
from html.parser import HTMLParser
from pathlib import Path

GOLD_DIR = Path(__file__).resolve().parent / "gold"
FACTS_CSV = GOLD_DIR / "facts.csv"
OUT_CSV = GOLD_DIR / "source_check.csv"
CACHE_DIR = GOLD_DIR / ".source_cache"

USER_AGENT = "Mozilla/5.0 (compatible; prospect-scan-eval/1.0)"
TIMEOUT_S = 20
DELAY_S = 0.5  # politeness delay between live fetches
MIN_SEGMENT_WORDS = 4
MIN_PAGE_CHARS = 500  # less text than this = blocked/JS-only page
RETRY_429_WAIT_S = 10


def _ssl_context() -> ssl.SSLContext:
    """Use certifi's CA bundle when installed: some Python builds (e.g. uv's
    on macOS) can't see the OS certificate store and fail every HTTPS fetch."""
    try:
        import certifi
    except ImportError:
        return ssl.create_default_context()
    return ssl.create_default_context(cafile=certifi.where())


SSL_CONTEXT = _ssl_context()

OUT_FIELDS = ["fact_id", "source_url", "fetch_status", "page_chars", "segments_found", "segments_total",
              "word_coverage"]


class _TextExtractor(HTMLParser):
    """Collects visible text, skipping script/style/noscript/svg blocks."""

    SKIP = {"script", "style", "noscript", "svg", "template"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self._skip_depth += 1

    def handle_endtag(self, tag):
        if tag in self.SKIP and self._skip_depth:
            self._skip_depth -= 1

    def handle_data(self, data):
        if not self._skip_depth:
            self.parts.append(data)


def html_to_text(raw_html: str) -> str:
    parser = _TextExtractor()
    parser.feed(raw_html)
    return html.unescape(" ".join(parser.parts))


def normalise(text: str) -> str:
    """Lowercase, unify quotes/dashes, turn every non-alphanumeric run into one space."""
    text = text.lower()
    text = re.sub(r"[‘’“”'\"`]", "", text)
    return re.sub(r"[^0-9a-z\u0080-￿]+", " ", text).strip()


def snippet_segments(snippet: str) -> list[str]:
    """Split a snippet on '...' / '…' and keep normalised segments of MIN_SEGMENT_WORDS+ words."""
    pieces = re.split(r"\.\.\.|…", snippet)
    segments = [normalise(p) for p in pieces]
    return [s for s in segments if len(s.split()) >= MIN_SEGMENT_WORDS]


def word_coverage(snippet: str, page_norm: str) -> float:
    words = {w for w in normalise(snippet).split() if len(w) >= 3}
    if not words:
        return 0.0
    page_words = set(page_norm.split())
    return len(words & page_words) / len(words)


def score(snippet: str, page_text: str) -> dict:
    """Compare a snippet with page text. Pure function, used by tests."""
    page_norm = normalise(page_text)
    segments = snippet_segments(snippet)
    found = sum(1 for s in segments if s in page_norm)
    return {
        "segments_found": found,
        "segments_total": len(segments),
        "word_coverage": round(word_coverage(snippet, page_norm), 3),
    }


def fetch(url: str, refresh: bool = False) -> tuple[str, str]:
    """Return (fetch_status, page_text). Uses the on-disk cache unless refresh."""
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cache_path = CACHE_DIR / (hashlib.sha1(url.encode("utf-8")).hexdigest() + ".txt")
    if cache_path.exists() and not refresh:
        status, _, text = cache_path.read_text(encoding="utf-8").partition("\n")
        return status, text

    status, text = _fetch_live(url)
    if status == "http_429":  # rate-limited: one polite retry
        time.sleep(RETRY_429_WAIT_S)
        status, text = _fetch_live(url)

    cache_path.write_text(f"{status}\n{text}", encoding="utf-8")
    return status, text


def _fetch_live(url: str) -> tuple[str, str]:
    """One HTTP GET. Returns (fetch_status, visible_text); never raises."""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept-Language": "en"})
        with urllib.request.urlopen(req, timeout=TIMEOUT_S, context=SSL_CONTEXT) as resp:
            if "pdf" in (resp.headers.get_content_type() or ""):
                return "pdf_not_parsed", ""
            charset = resp.headers.get_content_charset() or "utf-8"
            text = html_to_text(resp.read().decode(charset, errors="replace"))
        status = "ok" if len(text.strip()) >= MIN_PAGE_CHARS else "no_text"
    except urllib.error.HTTPError as e:
        status, text = f"http_{e.code}", ""
    except Exception as e:  # noqa: BLE001 -- any network failure is just a status here
        status, text = f"error:{type(e).__name__}", ""
    finally:
        time.sleep(DELAY_S)
    return status, text


def main() -> None:
    refresh = "--refresh" in sys.argv[1:]
    with FACTS_CSV.open(newline="", encoding="utf-8-sig") as f:
        facts = list(csv.DictReader(f))

    rows = []
    for i, fact in enumerate(facts, start=1):
        status, text = fetch(fact["source_url"], refresh=refresh)
        result = score(fact["source_snippet"], text) if status == "ok" else \
            {"segments_found": "", "segments_total": len(snippet_segments(fact["source_snippet"])), "word_coverage": ""}
        rows.append({"fact_id": fact["fact_id"], "source_url": fact["source_url"], "fetch_status": status,
                     "page_chars": len(text), **result})
        print(f"[{i}/{len(facts)}] {status:<22} {fact['fact_id']}")

    with OUT_CSV.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=OUT_FIELDS)
        writer.writeheader()
        writer.writerows(rows)

    ok = [r for r in rows if r["fetch_status"] == "ok"]
    all_found = [r for r in ok if r["segments_total"] and r["segments_found"] == r["segments_total"]]
    print(f"\nFacts: {len(rows)} | pages fetched with text: {len(ok)} | "
          f"unreachable/blocked/no text: {len(rows) - len(ok)}")
    print(f"Of fetched pages: every snippet segment found verbatim on the page for {len(all_found)}/{len(ok)}")
    print(f"Wrote {OUT_CSV}")


if __name__ == "__main__":
    main()
