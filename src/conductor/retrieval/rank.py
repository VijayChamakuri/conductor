"""Hybrid rank: BM25 plus cosine similarity of the local hash embedding."""

from __future__ import annotations

import math
from collections import Counter

from conductor.retrieval.embed import embed, tokenize


def hybrid_rank(
    query: str,
    documents: list[tuple[str, str]],
    k: int,
) -> list[str]:
    """Return up to `k` paths. `documents` is `(path, text)`."""

    if k < 1 or not documents:
        return []
    lexical = _bm25(query, documents)
    query_vector = embed(query)
    dense = []
    for path, text in documents:
        dense.append((path, _cosine(query_vector, embed(text))))
    lexical_n = _unit(lexical)
    dense_n = _unit(dense)
    scores = {
        path: 0.5 * lexical_n.get(path, 0.0) + 0.5 * dense_n.get(path, 0.0) for path, _ in documents
    }
    ordered = sorted(scores, key=lambda path: scores[path], reverse=True)
    return ordered[:k]


def recall_at_k(
    queries: list[dict[str, object]], documents: list[tuple[str, str]], k: int
) -> float:
    if not queries:
        raise ValueError("recall needs at least one query")
    hits = 0
    for item in queries:
        ranked = hybrid_rank(str(item["query"]), documents, k)
        raw = item["relevant"]
        if not isinstance(raw, list):
            raise ValueError("relevant must be a list of paths")
        relevant = {str(path) for path in raw}
        if relevant & set(ranked):
            hits += 1
    return hits / len(queries)


def _bm25(query: str, documents: list[tuple[str, str]]) -> list[tuple[str, float]]:
    tokenized = [(path, tokenize(text)) for path, text in documents]
    df: Counter[str] = Counter()
    for _path, tokens in tokenized:
        df.update(set(tokens))
    avg = sum(len(tokens) for _path, tokens in tokenized) / len(tokenized)
    n_docs = len(tokenized)
    query_tokens = tokenize(query)
    scored: list[tuple[str, float]] = []
    for path, tokens in tokenized:
        counts = Counter(tokens)
        score = 0.0
        for token in query_tokens:
            if token not in counts:
                continue
            idf = math.log(1 + (n_docs - df[token] + 0.5) / (df[token] + 0.5))
            freq = counts[token]
            denom = freq + 1.2 * (1 - 0.75 + 0.75 * len(tokens) / avg)
            score += idf * (freq * 2.2) / denom
        scored.append((path, score))
    return scored


def _cosine(left: list[float], right: list[float]) -> float:
    return sum(a * b for a, b in zip(left, right, strict=True))


def _unit(scored: list[tuple[str, float]]) -> dict[str, float]:
    if not scored:
        return {}
    values = [score for _path, score in scored]
    low = min(values)
    high = max(values)
    span = high - low
    if span == 0:
        return {path: 1.0 if score > 0 else 0.0 for path, score in scored}
    return {path: (score - low) / span for path, score in scored}
