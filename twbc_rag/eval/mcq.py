"""Construction-law multiple choice from lianghsun/tw-legal-benchmark-v2.

Closed-book and hybrid-retrieval runs both use the configured local model.
A retrieval-only proxy is available for the case where that model cannot run.
"""

from __future__ import annotations

import csv
import hashlib
import random
import re
import time
from collections import Counter, defaultdict
from pathlib import Path

import httpx

from twbc_rag.eval.coverage import canonical_statute, classify_stem
from twbc_rag.eval.metrics import mean, median, wilson_interval
from twbc_rag.paths import DEFAULT_RAW_DIR, REPO_ROOT
from twbc_rag.rag.engine import get_engine
from twbc_rag.rag.generate import complete_text, ollama_base_url, ollama_model, selected_provider

DATASET_ID = "lianghsun/tw-legal-benchmark-v2"
DATASET_URL = (
    "https://huggingface.co/datasets/lianghsun/tw-legal-benchmark-v2/resolve/main/benchmark.csv"
)
DATASET_CARD_CONSTRUCTION_N = 1090
MCQ_SEED = 20261201
DEFAULT_MCQ_SAMPLE = 80
RAG_TOP_K = 4
RAG_CHARS = 450
MCQ_MAX_TOKENS = 16

_CHOICE = re.compile(r"[ABCD]")


def dataset_cache_path() -> Path:
    return DEFAULT_RAW_DIR / "tw-legal-benchmark-v2.csv"


def ensure_dataset(path: Path | None = None) -> Path:
    target = path or dataset_cache_path()
    if target.exists() and target.stat().st_size > 0:
        return target
    target.parent.mkdir(parents=True, exist_ok=True)
    with httpx.stream("GET", DATASET_URL, follow_redirects=True, timeout=120) as response:
        response.raise_for_status()
        with target.open("wb") as handle:
            for chunk in response.iter_bytes():
                handle.write(chunk)
    return target


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def load_construction_rows(path: Path | None = None) -> tuple[list[dict], dict]:
    csv_path = ensure_dataset(path)
    rows: list[dict] = []
    with csv_path.open(newline="", encoding="utf-8") as handle:
        for index, raw in enumerate(csv.DictReader(handle)):
            if raw.get("subject") != "construction":
                continue
            answer = (raw.get("answer") or "").strip().upper()
            options = {letter: (raw.get(letter) or "").strip() for letter in "ABCD"}
            if answer not in set("ABCD") or any(not options[letter] for letter in "ABCD"):
                continue
            coverage = classify_stem(raw.get("question") or "")
            rows.append(
                {
                    "id": (
                        f"{raw.get('year')}-{raw.get('source_papers')}"
                        f"-q{raw.get('q_no')}-{index}"
                    ),
                    "question": raw.get("question") or "",
                    "options": options,
                    "answer": answer,
                    "year": raw.get("year") or "",
                    "year_roc": raw.get("year_roc") or "",
                    "subject": raw.get("subject") or "",
                    "subject_zh": raw.get("subject_zh") or "",
                    "exam_level": raw.get("exam_level") or "",
                    "exam_name": raw.get("exam_name") or "",
                    "tier": raw.get("tier") or "",
                    "q_no": raw.get("q_no") or "",
                    "source_papers": raw.get("source_papers") or "",
                    "coverage": coverage["coverage"],
                    "subtopic": coverage["subtopic"],
                    "statutes": coverage["statutes"],
                    "in_statutes": coverage["in_statutes"],
                    "outside_statutes": coverage["outside_statutes"],
                }
            )
    meta = {
        "dataset": DATASET_ID,
        "url": DATASET_URL,
        "sha256": file_sha256(csv_path),
        "card_construction_n": DATASET_CARD_CONSTRUCTION_N,
        "extracted_n": len(rows),
        "filter": "subject == 'construction'",
        "subject_zh": sorted({row["subject_zh"] for row in rows}),
    }
    return rows, meta


def sample_rows(rows: list[dict], n: int, seed: int) -> list[dict]:
    if n >= len(rows):
        return list(rows)
    picked = random.Random(seed).sample(rows, n)
    picked.sort(key=lambda row: row["id"])
    return picked


def parse_choice(text: str) -> str | None:
    match = _CHOICE.search((text or "").upper())
    if not match:
        return None
    return match.group(0)


def _option_block(row: dict) -> str:
    return "\n".join(f"{letter}. {row['options'][letter]}" for letter in "ABCD")


def closed_book_prompt(row: dict) -> str:
    return (
        "你是台灣法律選擇題作答程式。只輸出一個大寫字母 A、B、C 或 D，不要解釋。\n"
        f"題目：{row['question']}\n"
        f"{_option_block(row)}\n"
        "答案："
    )


def rag_prompt(row: dict, evidence: str) -> str:
    return (
        "你是台灣法律選擇題作答程式。只根據下方「檢索條文」作答。"
        "條文不夠時仍要選擇最接近的選項。只輸出一個大寫字母 A、B、C 或 D，不要解釋。\n"
        f"檢索條文：\n{evidence}\n\n"
        f"題目：{row['question']}\n"
        f"{_option_block(row)}\n"
        "答案："
    )


def format_evidence(hits: list, *, top_k: int = RAG_TOP_K, chars: int = RAG_CHARS) -> str:
    blocks: list[str] = []
    for hit in hits[:top_k]:
        chunk = hit.chunk
        body = chunk.full_text.replace("\n", " ")
        if len(body) > chars:
            body = body[:chars] + "…"
        blocks.append(f"{chunk.law_name} {chunk.article_no}：{body}")
    return "\n".join(blocks)


def _accuracy_block(rows: list[dict], field: str) -> dict:
    correct = sum(1 for row in rows if row.get(field) == row["answer"])
    n = len(rows)
    interval = wilson_interval(correct, n)
    return {
        "n": n,
        "correct": correct,
        "accuracy": round(correct / n, 4) if n else None,
        "wilson95": (
            [round(interval[0], 4), round(interval[1], 4)] if interval is not None else None
        ),
        "unparsed": sum(1 for row in rows if row.get(field) is None),
    }


def _by_key(rows: list[dict], key: str, field: str) -> list[dict]:
    groups: dict[str, list[dict]] = defaultdict(list)
    for row in rows:
        groups[str(row.get(key) or "")].append(row)
    payload = []
    for name in sorted(groups):
        block = _accuracy_block(groups[name], field)
        block["name"] = name
        payload.append(block)
    payload.sort(key=lambda item: (-item["n"], item["name"]))
    return payload


def coverage_summary(rows: list[dict]) -> dict:
    counts = Counter(row["coverage"] for row in rows)
    outside_laws = Counter(
        canonical_statute(title) for row in rows for title in row["outside_statutes"]
    )
    subtopics = Counter(row["subtopic"] for row in rows)
    return {
        "n": len(rows),
        "coverage_counts": dict(counts),
        "outside_or_mixed": counts["outside"] + counts["mixed"],
        "in_corpus": counts["in_corpus"],
        "unspecified": counts["unspecified"],
        "subtopics": subtopics.most_common(),
        "outside_statutes": outside_laws.most_common(40),
    }


def score_option_relevance(question: str, options: dict[str, str], search) -> dict:
    """Retrieval-only proxy: sum of the top hybrid scores for question+option."""
    scores: dict[str, float] = {}
    top_hits: dict[str, str | None] = {}
    for letter in "ABCD":
        result = search(f"{question}\n{options[letter]}")
        hits = list(result.hits)[:5]
        scores[letter] = float(sum(hit.score for hit in hits))
        top_hits[letter] = hits[0].chunk.chunk_id if hits else None
    prediction = max(scores, key=lambda letter: (scores[letter], -ord(letter)))
    tied = [letter for letter, score in scores.items() if score == scores[prediction]]
    return {
        "prediction": prediction,
        "scores": scores,
        "top_chunk": top_hits,
        "tie": len(tied) > 1,
    }


def run_proxy(rows: list[dict]) -> dict:
    engine = get_engine()

    def search(text: str):
        return engine.search(text, mode="hybrid", top_k=5)

    scored = []
    started = time.perf_counter()
    for index, row in enumerate(rows, start=1):
        item_started = time.perf_counter()
        proxy = score_option_relevance(row["question"], row["options"], search)
        elapsed = time.perf_counter() - item_started
        scored.append(
            {
                **row,
                "proxy_prediction": proxy["prediction"],
                "proxy_correct": proxy["prediction"] == row["answer"],
                "proxy_scores": proxy["scores"],
                "proxy_tie": proxy["tie"],
                "proxy_seconds": round(elapsed, 3),
            }
        )
        if index % 25 == 0:
            print(f"proxy {index}/{len(rows)}", flush=True)
    accuracy = _accuracy_block(
        [
            {
                "answer": row["answer"],
                "proxy": row["proxy_prediction"],
            }
            for row in scored
        ],
        "proxy",
    )
    return {
        "method": "retrieval_proxy",
        "label": "retrieval-only proxy，不是語言模型答題",
        "description": (
            "每個選項用「題幹加選項文字」做 hybrid 檢索，取前 5 名 RRF 分數總和，"
            "選最高者。分數相同時取字母較前者。"
        ),
        "n": len(scored),
        "seconds_total": round(time.perf_counter() - started, 1),
        "summary": accuracy,
        "random_baseline": 0.25,
        "questions": scored,
    }


def run_llm(rows: list[dict]) -> dict:
    if selected_provider() is None:
        raise RuntimeError("no LLM configured")
    engine = get_engine()
    engine.ensure_ready()
    answered = []
    errors = 0
    for index, row in enumerate(rows, start=1):
        closed_started = time.perf_counter()
        try:
            closed_raw = complete_text(closed_book_prompt(row), max_tokens=MCQ_MAX_TOKENS)
            closed_error = None
        except Exception as exc:
            closed_raw = ""
            closed_error = f"{type(exc).__name__}: {exc}"
            errors += 1
        closed_seconds = time.perf_counter() - closed_started
        closed_letter = parse_choice(closed_raw)

        rag_started = time.perf_counter()
        try:
            result = engine.search(row["question"], mode="hybrid", top_k=RAG_TOP_K)
            evidence = format_evidence(result.hits)
            rag_raw = complete_text(rag_prompt(row, evidence), max_tokens=MCQ_MAX_TOKENS)
            rag_error = None
            retrieved = [hit.chunk.chunk_id for hit in result.hits]
        except Exception as exc:
            rag_raw = ""
            rag_error = f"{type(exc).__name__}: {exc}"
            retrieved = []
            errors += 1
        rag_seconds = time.perf_counter() - rag_started
        rag_letter = parse_choice(rag_raw)
        answered.append(
            {
                "id": row["id"],
                "year": row["year"],
                "q_no": row["q_no"],
                "source_papers": row["source_papers"],
                "question": row["question"],
                "options": row["options"],
                "answer": row["answer"],
                "coverage": row["coverage"],
                "subtopic": row["subtopic"],
                "statutes": row["statutes"],
                "closed_prediction": closed_letter,
                "closed_raw": closed_raw,
                "closed_error": closed_error,
                "closed_correct": closed_letter == row["answer"],
                "closed_seconds": round(closed_seconds, 3),
                "rag_prediction": rag_letter,
                "rag_raw": rag_raw,
                "rag_error": rag_error,
                "rag_correct": rag_letter == row["answer"],
                "rag_seconds": round(rag_seconds, 3),
                "rag_retrieved": retrieved,
            }
        )
        if index % 5 == 0 or index == len(rows):
            print(
                f"mcq {index}/{len(rows)} closed={closed_seconds:.1f}s rag={rag_seconds:.1f}s",
                flush=True,
            )
    closed_times = [row["closed_seconds"] for row in answered]
    rag_times = [row["rag_seconds"] for row in answered]
    majority_letter, majority_n = Counter(row["answer"] for row in answered).most_common(1)[0]
    return {
        "method": "local_llm",
        "provider": selected_provider(),
        "model": ollama_model() if selected_provider() == "ollama" else selected_provider(),
        "base_url": ollama_base_url() if selected_provider() == "ollama" else None,
        "rag_mode": "hybrid",
        "rag_top_k": RAG_TOP_K,
        "rag_chars_per_article": RAG_CHARS,
        "max_tokens": MCQ_MAX_TOKENS,
        "seed": MCQ_SEED,
        "n": len(answered),
        "errors": errors,
        "random_baseline": 0.25,
        "majority_baseline": {
            "letter": majority_letter,
            "n": majority_n,
            "accuracy": round(majority_n / len(answered), 4) if answered else None,
        },
        "closed_book": _accuracy_block(answered, "closed_prediction"),
        "rag": _accuracy_block(answered, "rag_prediction"),
        "closed_by_coverage": _by_key(answered, "coverage", "closed_prediction"),
        "rag_by_coverage": _by_key(answered, "coverage", "rag_prediction"),
        "closed_by_subtopic": _by_key(answered, "subtopic", "closed_prediction"),
        "rag_by_subtopic": _by_key(answered, "subtopic", "rag_prediction"),
        "timing": {
            "closed_mean_s": None if mean(closed_times) is None else round(mean(closed_times), 3),
            "closed_median_s": None
            if median(closed_times) is None
            else round(median(closed_times), 3),
            "rag_mean_s": None if mean(rag_times) is None else round(mean(rag_times), 3),
            "rag_median_s": None if median(rag_times) is None else round(median(rag_times), 3),
        },
        "questions": answered,
    }


def ollama_show() -> dict:
    """Quantization and parameter size reported by the local Ollama server."""
    response = httpx.post(
        f"{ollama_base_url()}/api/show",
        json={"model": ollama_model()},
        timeout=60,
    )
    response.raise_for_status()
    payload = response.json()
    details = payload.get("details") or {}
    return {
        "model": ollama_model(),
        "family": details.get("family"),
        "parameter_size": details.get("parameter_size"),
        "quantization": details.get("quantization_level"),
        "format": details.get("format"),
        "digest": payload.get("digest") or details.get("digest"),
    }


def hardware_info() -> dict:
    cpu = ""
    try:
        for line in Path("/proc/cpuinfo").read_text(encoding="utf-8").splitlines():
            if line.startswith("model name"):
                cpu = line.split(":", 1)[1].strip()
                break
    except OSError:
        cpu = ""
    mem_kb = None
    try:
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            if line.startswith("MemTotal"):
                mem_kb = int(line.split()[1])
                break
    except OSError:
        mem_kb = None
    return {
        "cpu": cpu,
        "cpu_count": __import__("os").cpu_count(),
        "mem_total_gb": None if mem_kb is None else round(mem_kb / 1024 / 1024, 2),
        "gpu": None,
    }


def results_dir() -> Path:
    path = REPO_ROOT / "eval" / "results"
    path.mkdir(parents=True, exist_ok=True)
    return path
