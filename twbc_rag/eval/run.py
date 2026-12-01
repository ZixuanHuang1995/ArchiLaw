"""Recall@1/@5/@10 and MRR for BM25, dense, hybrid, and hybrid_rerank.

Gold ids are annotated in questions.json. Expansion hits are not counted.
MRR is 0 when the first gold article is outside the retrieved list (top 10).
"""

from __future__ import annotations

import json
from pathlib import Path

from twbc_rag.eval.metrics import mrr, recall_at_k
from twbc_rag.rag.chunks import chunk_id_for
from twbc_rag.rag.engine import EMBED_MODEL, RERANK_MODEL, get_engine

QUESTIONS = Path(__file__).with_name("questions.json")
MODES = ("bm25", "dense", "hybrid", "hybrid_rerank")
TOP_K = 10


def evaluate(modes: tuple[str, ...] = ("bm25", "dense", "hybrid"), *, top_k: int = TOP_K) -> dict:
    payload = json.loads(QUESTIONS.read_text(encoding="utf-8"))
    engine = get_engine()
    engine.ensure_ready()
    per_question = []
    metric_names = ("recall@1", "recall@5", "recall@10", "mrr")
    totals = {mode: dict.fromkeys(metric_names, 0.0) for mode in modes}
    for item in payload["questions"]:
        gold = {chunk_id_for(entry["pcode"], entry["main"], entry["sub"]) for entry in item["gold"]}
        missing = sorted(doc_id for doc_id in gold if doc_id not in engine.chunks)
        row: dict = {
            "id": item["id"],
            "question": item["question"],
            "note": item.get("note", ""),
            "gold": sorted(gold),
            "gold_missing_from_index": missing,
            "modes": {},
        }
        for mode in modes:
            result = engine.search(item["question"], mode=mode, top_k=top_k)
            if mode == "hybrid_rerank" and result.rerank_warning:
                raise RuntimeError(result.rerank_warning)
            retrieved = [hit.chunk.chunk_id for hit in result.hits]
            scores = {
                "recall@1": recall_at_k(retrieved, gold, 1),
                "recall@5": recall_at_k(retrieved, gold, 5),
                "recall@10": recall_at_k(retrieved, gold, 10),
                "mrr": mrr(retrieved, gold),
            }
            hits = [
                {
                    "rank": rank,
                    "chunk_id": hit.chunk.chunk_id,
                    "law_name": hit.chunk.law_name,
                    "article_no": hit.chunk.article_no,
                    "channels": hit.channels,
                    "score": hit.score,
                    "snippet": hit.chunk.full_text.replace("\n", " ")[:160],
                }
                for rank, hit in enumerate(result.hits, start=1)
            ]
            row["modes"][mode] = {
                **scores,
                "retrieved": retrieved,
                "hits": hits,
                "timings_ms": result.timings_ms,
                "rerank_warning": result.rerank_warning,
            }
            for name in metric_names:
                totals[mode][name] += scores[name]
        per_question.append(row)
    count = len(payload["questions"])
    summary = {
        mode: {name: round(totals[mode][name] / count, 4) for name in metric_names}
        for mode in modes
    }
    return {
        "source": payload["source"],
        "annotation": payload["annotation"],
        "n": count,
        "top_k": top_k,
        "embed_model": EMBED_MODEL,
        "rerank_model": RERANK_MODEL if "hybrid_rerank" in modes else None,
        "summary": summary,
        "questions": per_question,
    }


def format_table(report: dict) -> str:
    modes = list(report["summary"])
    header = "| mode | Recall@1 | Recall@5 | Recall@10 | MRR |"
    sep = "| --- | ---: | ---: | ---: | ---: |"
    lines = [header, sep]
    for mode in modes:
        row = report["summary"][mode]
        lines.append(
            f"| {mode} | {row['recall@1']:.3f} | {row['recall@5']:.3f} | "
            f"{row['recall@10']:.3f} | {row['mrr']:.3f} |"
        )
    return "\n".join(lines)
