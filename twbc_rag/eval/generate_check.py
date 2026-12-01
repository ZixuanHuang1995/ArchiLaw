"""Citation and refusal check on the 15-question building-code set.

Uses the same answer path as the API: hybrid retrieval, then the configured
local model, then the citation checker. This is a small qualitative check,
not a second accuracy benchmark.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

from twbc_rag.rag.answer import answer_question
from twbc_rag.rag.chunks import chunk_id_for

QUESTIONS = Path(__file__).with_name("questions.json")
TOP_K = 4
MAX_TOKENS = 320
CLAUSE_CHARS = 500


def _cited_chunk_ids(citations: list[str], evidence: list[dict]) -> list[str]:
    found: list[str] = []
    for hit in evidence:
        label = f"{hit['law_name']} {hit['article_no']}"
        if any(label in citation for citation in citations):
            found.append(hit["chunk_id"])
    return found


def run_generation_check() -> dict:
    payload = json.loads(QUESTIONS.read_text(encoding="utf-8"))
    rows = []
    for item in payload["questions"]:
        gold = {chunk_id_for(entry["pcode"], entry["main"], entry["sub"]) for entry in item["gold"]}
        started = time.perf_counter()
        result = answer_question(
            item["question"],
            mode="hybrid",
            top_k=TOP_K,
            max_tokens=MAX_TOKENS,
            clause_chars=CLAUSE_CHARS,
        )
        elapsed = time.perf_counter() - started
        evidence = result["evidence"]
        retrieved = [hit["chunk_id"] for hit in evidence]
        citations = list(result["citations"])
        cited = _cited_chunk_ids(citations, evidence)
        cited_gold = sorted(set(cited) & gold)
        rows.append(
            {
                "id": item["id"],
                "question": item["question"],
                "gold": sorted(gold),
                "refused": bool(result["refused"]),
                "retrieval_only": bool(result["retrieval_only"]),
                "answer": result["answer"],
                "citations": citations,
                "dropped_citations": result["dropped_citations"],
                "retrieved": retrieved,
                "cited_chunk_ids": cited,
                "cited_gold": cited_gold,
                "citation_precision": (len(cited_gold) / len(cited)) if cited else None,
                "citation_recall": (len(cited_gold) / len(gold)) if gold else None,
                "seconds": round(elapsed, 3),
                "timings_ms": result["timings_ms"],
                "rerank_warning": result["rerank_warning"],
                "llm": result["llm"],
            }
        )
        print(
            f"gen {item['id']} refused={result['refused']} "
            f"citations={len(citations)} {elapsed:.1f}s",
            flush=True,
        )
    n = len(rows)
    refused = sum(1 for row in rows if row["refused"])
    retrieval_only = sum(1 for row in rows if row["retrieval_only"])
    with_citation = [row for row in rows if row["citations"]]
    precision_values = [
        row["citation_precision"] for row in with_citation if row["citation_precision"] is not None
    ]
    recall_values = [row["citation_recall"] for row in rows if row["citation_recall"] is not None]
    any_gold_cited = sum(1 for row in rows if row["cited_gold"])
    return {
        "n": n,
        "mode": "hybrid",
        "top_k": TOP_K,
        "max_tokens": MAX_TOKENS,
        "clause_chars": CLAUSE_CHARS,
        "refused": refused,
        "answered": n - refused,
        "retrieval_only": retrieval_only,
        "with_kept_citation": len(with_citation),
        "any_gold_cited": any_gold_cited,
        "mean_citation_precision_when_cited": (
            round(sum(precision_values) / len(precision_values), 4) if precision_values else None
        ),
        "mean_citation_recall": (
            round(sum(recall_values) / len(recall_values), 4) if recall_values else None
        ),
        "questions": rows,
    }
