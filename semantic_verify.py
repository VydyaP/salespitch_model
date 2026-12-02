"""Optional semantic verifier: checks whether a piece of evidence actually
supports a claim, using small CPU-friendly models instead of word overlap.

Two scorers:

  NLI (default)  cross-encoder/nli-deberta-v3-xsmall. Premise = the evidence
                 (a fact's source snippet, or a fact for a gap citation),
                 hypothesis = the claim. Score = P(entailment). Catches
                 claims that reuse the evidence's words but add or change a
                 detail, which word overlap cannot.
  embedding      sentence-transformers/all-MiniLM-L6-v2 cosine similarity.
                 A softer topical-similarity signal.

verify.py's word-overlap check stays the default; this module only runs when
asked (``python verify.py "<company>" --semantic``) or from the evaluation
scripts. Models download once from Hugging Face (free, no key) and are
cached locally.

Needs: pip install -r requirements-semantic.txt
"""

import re
from functools import lru_cache

NLI_MODEL = "cross-encoder/nli-deberta-v3-xsmall"  # default: 22M params, fast
NLI_MODEL_BASE = "cross-encoder/nli-deberta-v3-base"  # larger (184M), compared in eval/
EMBED_MODEL = "sentence-transformers/all-MiniLM-L6-v2"

# A-priori cut-off: the claim counts as supported when the model thinks
# entailment is more likely than not. Not tuned on the gold set.
NLI_SUPPORTED_THRESHOLD = 0.5


@lru_cache(maxsize=2)
def _nli_model(name: str = NLI_MODEL):
    from sentence_transformers import CrossEncoder

    return CrossEncoder(name, device="cpu")


@lru_cache(maxsize=1)
def _embed_model():
    from sentence_transformers import SentenceTransformer

    return SentenceTransformer(EMBED_MODEL, device="cpu")


def entailment_index(id2label: dict) -> int:
    """Find the 'entailment' column from the model config rather than assume an order."""
    for idx, label in id2label.items():
        if label.lower() == "entailment":
            return int(idx)
    raise ValueError(f"model has no 'entailment' label: {id2label}")


def split_sentences(text: str) -> list[str]:
    """Split a claim into sentence-like parts on '. ', '; ' and ' -- '.
    Parts shorter than 4 words are merged into the previous one."""
    parts = [p.strip() for p in re.split(r"(?<=[.;])\s+|\s+--\s+", text) if p.strip()]
    merged: list[str] = []
    for part in parts:
        if merged and len(part.split()) < 4:
            merged[-1] = f"{merged[-1]} {part}"
        else:
            merged.append(part)
    return merged or [text]


def nli_entailment(pairs: list[tuple[str, str]], model=None) -> list[float]:
    """P(entailment) for each (premise, hypothesis) pair."""
    if not pairs:
        return []
    model = model or _nli_model()
    probs = model.predict(pairs, apply_softmax=True, batch_size=16, show_progress_bar=False)
    col = entailment_index(model.model.config.id2label)
    return [float(row[col]) for row in probs]


def nli_min_sentence(premise: str, claim: str, model=None) -> float:
    """Strictest NLI score: split the claim into parts, score each against the
    premise, return the lowest. A multi-part claim is only as supported as its
    weakest part."""
    parts = split_sentences(claim)
    return min(nli_entailment([(premise, p) for p in parts], model=model))


def embedding_similarity(pairs: list[tuple[str, str]], model=None) -> list[float]:
    """Cosine similarity between the two texts of each pair."""
    if not pairs:
        return []
    model = model or _embed_model()
    left = model.encode([a for a, _ in pairs], normalize_embeddings=True, show_progress_bar=False)
    right = model.encode([b for _, b in pairs], normalize_embeddings=True, show_progress_bar=False)
    return [float((x * y).sum()) for x, y in zip(left, right, strict=True)]


def citation_support(citation: str, evidence: list[str], model=None) -> list[tuple[float, int]]:
    """Score a (possibly stitched-together) citation against several pieces
    of evidence. Splits the citation into parts and returns, per part,
    (best P(entailment) over the evidence, index of that evidence)."""
    parts = split_sentences(citation)
    n = len(evidence)
    probs = nli_entailment([(e, part) for part in parts for e in evidence], model=model)
    result = []
    for i in range(len(parts)):
        row = probs[i * n:(i + 1) * n]
        best = max(range(n), key=row.__getitem__)
        result.append((row[best], best))
    return result


def verify_gap_semantic(gap: dict, facts: list, model=None) -> dict:
    """NLI second opinion for a gap's `based_on`: every part of the citation
    must be entailed by at least one fact (claim + snippet); the gap's score
    is its weakest part's. Uses the base NLI model, the best-ranking verifier
    in eval/ (see docs/EVALUATION.md)."""
    based_on = gap.get("based_on", "")
    evidence = [f"{f.get('claim', '')} {f.get('source_snippet', '')}".strip() for f in facts]
    if not based_on.strip() or not evidence:
        return {"nli_entailment": 0.0, "nli_supported": False, "weakest_part_best_fact": None}
    per_part = citation_support(based_on, evidence, model=model or _nli_model(NLI_MODEL_BASE))
    score, fact_idx = min(per_part)
    return {
        "nli_entailment": round(score, 3),
        "nli_supported": score >= NLI_SUPPORTED_THRESHOLD,
        "weakest_part_best_fact": facts[fact_idx].get("claim"),
    }


def verify_fact_semantic(fact: dict, model=None) -> dict:
    """NLI check of one fact: does its own source_snippet entail every part
    of its claim? This is where the semantic verifier measurably beats word
    overlap (docs/EVALUATION.md, fact-level tables)."""
    claim, snippet = fact.get("claim", ""), fact.get("source_snippet", "")
    if not claim.strip() or not snippet.strip():
        return {"claim": claim, "nli_entailment": 0.0, "nli_supported": False}
    score = nli_min_sentence(snippet, claim, model=model or _nli_model(NLI_MODEL_BASE))
    return {"claim": claim, "nli_entailment": round(score, 3), "nli_supported": score >= NLI_SUPPORTED_THRESHOLD}
