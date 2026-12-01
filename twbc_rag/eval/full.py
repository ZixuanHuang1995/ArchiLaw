"""Write retrieval, generation, and multiple-choice eval artifacts."""

from __future__ import annotations

import csv
import gc
import json
from pathlib import Path

from twbc_rag.eval.generate_check import run_generation_check
from twbc_rag.eval.mcq import (
    DEFAULT_MCQ_SAMPLE,
    MCQ_SEED,
    coverage_summary,
    hardware_info,
    load_construction_rows,
    ollama_show,
    results_dir,
    run_llm,
    run_proxy,
    sample_rows,
)
from twbc_rag.eval.run import MODES, evaluate
from twbc_rag.rag.engine import get_engine
from twbc_rag.rag.generate import selected_provider


def _write_json(path: Path, payload: dict) -> None:
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _write_retrieval_csv(report: dict, path: Path) -> None:
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(
            handle,
            fieldnames=[
                "id",
                "mode",
                "recall@1",
                "recall@5",
                "recall@10",
                "mrr",
                "gold",
                "retrieved",
            ],
        )
        writer.writeheader()
        for row in report["questions"]:
            for mode, scores in row["modes"].items():
                writer.writerow(
                    {
                        "id": row["id"],
                        "mode": mode,
                        "recall@1": f"{scores['recall@1']:.4f}",
                        "recall@5": f"{scores['recall@5']:.4f}",
                        "recall@10": f"{scores['recall@10']:.4f}",
                        "mrr": f"{scores['mrr']:.4f}",
                        "gold": " ".join(row["gold"]),
                        "retrieved": " ".join(scores["retrieved"]),
                    }
                )


def _write_mcq_csv(report: dict, path: Path) -> None:
    field = "closed_prediction" if report.get("method") == "local_llm" else "proxy_prediction"
    rag_field = "rag_prediction" if report.get("method") == "local_llm" else None
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(
            handle,
            fieldnames=[
                "id",
                "answer",
                "prediction",
                "correct",
                "rag_prediction",
                "rag_correct",
                "coverage",
                "subtopic",
                "seconds",
                "rag_seconds",
            ],
        )
        writer.writeheader()
        for row in report["questions"]:
            writer.writerow(
                {
                    "id": row["id"],
                    "answer": row["answer"],
                    "prediction": row.get(field),
                    "correct": row.get("closed_correct", row.get("proxy_correct")),
                    "rag_prediction": row.get(rag_field) if rag_field else "",
                    "rag_correct": row.get("rag_correct", ""),
                    "coverage": row.get("coverage"),
                    "subtopic": row.get("subtopic"),
                    "seconds": row.get("closed_seconds", row.get("proxy_seconds")),
                    "rag_seconds": row.get("rag_seconds", ""),
                }
            )


def _release_reranker() -> None:
    engine = get_engine()
    engine._reranker = None
    gc.collect()


def run_full(
    *,
    mcq_sample: int = DEFAULT_MCQ_SAMPLE,
    seed: int = MCQ_SEED,
    skip_retrieval: bool = False,
    skip_generation: bool = False,
    skip_mcq: bool = False,
    out_dir: Path | None = None,
) -> dict:
    target = out_dir or results_dir()
    target.mkdir(parents=True, exist_ok=True)
    summary: dict = {"results_dir": str(target)}

    retrieval_path = target / "retrieval.json"
    if skip_retrieval and retrieval_path.exists():
        summary["retrieval"] = json.loads(retrieval_path.read_text(encoding="utf-8"))["summary"]
    else:
        report = evaluate(MODES, top_k=10)
        _write_json(retrieval_path, report)
        _write_retrieval_csv(report, target / "retrieval_per_question.csv")
        _write_json(
            target / "retrieval_summary.json",
            {
                "n": report["n"],
                "top_k": report["top_k"],
                "embed_model": report["embed_model"],
                "rerank_model": report["rerank_model"],
                "summary": report["summary"],
            },
        )
        summary["retrieval"] = report["summary"]
        _release_reranker()

    if not skip_generation:
        generation = run_generation_check()
        _write_json(target / "generation_check.json", generation)
        summary["generation"] = {
            "n": generation["n"],
            "refused": generation["refused"],
            "retrieval_only": generation["retrieval_only"],
            "any_gold_cited": generation["any_gold_cited"],
        }

    if skip_mcq:
        return summary

    rows, dataset_meta = load_construction_rows()
    coverage = coverage_summary(rows)
    _write_json(target / "coverage_summary.json", {**dataset_meta, **coverage})
    with (target / "coverage_per_question.csv").open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(
            handle,
            fieldnames=["id", "year", "q_no", "coverage", "subtopic", "statutes", "question"],
        )
        writer.writeheader()
        for row in rows:
            writer.writerow(
                {
                    "id": row["id"],
                    "year": row["year"],
                    "q_no": row["q_no"],
                    "coverage": row["coverage"],
                    "subtopic": row["subtopic"],
                    "statutes": " ".join(row["statutes"]),
                    "question": row["question"],
                }
            )
    sample_n = len(rows) if mcq_sample <= 0 or mcq_sample >= len(rows) else mcq_sample
    sample = sample_rows(rows, sample_n, seed)
    population = {
        "population_n": len(rows),
        "sample_n": len(sample),
        "seed": seed,
        "sampled": len(sample) < len(rows),
        "sample_ids": [row["id"] for row in sample],
        "dataset": dataset_meta,
        "hardware": hardware_info(),
    }
    llm_failed = selected_provider() is None
    mcq: dict
    if not llm_failed:
        try:
            mcq = run_llm(sample)
            mcq.update(population)
            try:
                mcq["model_info"] = ollama_show()
            except Exception as exc:
                mcq["model_info_error"] = f"{type(exc).__name__}: {exc}"
            if mcq["errors"] >= len(sample):
                llm_failed = True
                mcq["llm_failed"] = True
                _write_json(target / "mcq_llm_failed.json", mcq)
        except Exception as exc:
            llm_failed = True
            _write_json(
                target / "mcq_llm_error.json",
                {"error": f"{type(exc).__name__}: {exc}", **population},
            )
    if llm_failed:
        proxy = run_proxy(sample)
        proxy.update(population)
        proxy["llm_failed"] = True
        _write_json(target / "mcq_proxy.json", proxy)
        _write_mcq_csv(proxy, target / "mcq_per_question.csv")
        summary["mcq"] = {"method": "retrieval_proxy", "summary": proxy["summary"]}
        return summary

    _write_json(target / "mcq_llm.json", mcq)
    _write_mcq_csv(mcq, target / "mcq_per_question.csv")
    summary["mcq"] = {
        "method": "local_llm",
        "n": mcq["n"],
        "closed_book": mcq["closed_book"],
        "rag": mcq["rag"],
        "model_info": mcq.get("model_info"),
        "timing": mcq["timing"],
    }
    return summary
