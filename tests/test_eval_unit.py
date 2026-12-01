import os

from twbc_rag.eval.coverage import classify_stem, extract_statutes
from twbc_rag.eval.mcq import parse_choice, sample_rows, score_option_relevance
from twbc_rag.eval.metrics import mean, median, mrr, recall_at_k, wilson_interval
from twbc_rag.rag.generate import ollama_base_url, ollama_model, selected_provider


def test_recall_and_mrr() -> None:
    retrieved = ["a", "b", "c", "d"]
    gold = {"b", "c", "z"}
    assert recall_at_k(retrieved, gold, 1) == 0.0
    assert recall_at_k(retrieved, gold, 2) == 1 / 3
    assert mrr(retrieved, gold) == 0.5
    assert mrr(["x"], gold) == 0.0
    assert recall_at_k([], set(), 5) == 0.0


def test_wilson_interval_for_even_coin() -> None:
    interval = wilson_interval(50, 100)
    assert interval is not None
    low, high = interval
    assert abs(low - 0.4038) < 1e-3
    assert abs(high - 0.5962) < 1e-3
    assert wilson_interval(0, 0) is None


def test_mean_and_median() -> None:
    assert mean([]) is None
    assert median([3, 1, 2]) == 2
    assert median([1, 2]) == 1.5


def test_statute_coverage_labels() -> None:
    building = classify_stem("依建築法第30條，申請建造執照應檢附哪些文件？")
    assert building["coverage"] == "in_corpus"
    assert building["statutes"] == ["建築法"]

    architect = classify_stem("依建築師法第16條之規定，下列何者並非建築師業務？")
    assert architect["coverage"] == "outside"
    assert "建築師法" in architect["statutes"]

    mixed = classify_stem("依建築法及都市計畫法，容積率如何決定？")
    assert mixed["coverage"] == "mixed"

    unspecified = classify_stem("有關天花板淨高之敘述，下列何者錯誤？")
    assert unspecified["coverage"] == "unspecified"
    assert extract_statutes(unspecified and "有關天花板淨高之敘述，下列何者錯誤？") == []

    rules = classify_stem("依建築技術規則建築設計施工編第97條，特別安全梯牆壁的防火時效？")
    assert rules["coverage"] == "in_corpus"
    assert "建築技術規則" in rules["subtopic"]

    false_span = classify_stem("依建築技術規則規定，防空避難設備之附建標準，下列何者正確？")
    assert "附建標準" not in false_span["statutes"]
    assert false_span["coverage"] == "in_corpus"


def test_sample_is_stable() -> None:
    rows = [{"id": f"{index:03d}"} for index in range(100)]
    first = [row["id"] for row in sample_rows(rows, 10, 20261201)]
    second = [row["id"] for row in sample_rows(rows, 10, 20261201)]
    assert first == second
    assert len(first) == 10
    assert len(set(first)) == 10


def test_parse_choice() -> None:
    assert parse_choice("C") == "C"
    assert parse_choice("答案：B") == "B"
    assert parse_choice("我認為應選 D。") == "D"
    assert parse_choice("無法判斷") is None


class _Hit:
    def __init__(self, score: float, chunk_id: str) -> None:
        self.score = score
        self.chunk = type("Chunk", (), {"chunk_id": chunk_id})()


class _Result:
    def __init__(self, scores: list[float]) -> None:
        self.hits = [_Hit(score, f"id-{index}") for index, score in enumerate(scores)]


def test_proxy_picks_the_higher_score_and_breaks_ties_toward_a() -> None:
    calls: list[str] = []

    def search(text: str) -> _Result:
        calls.append(text)
        if text.endswith("甲"):
            return _Result([0.2, 0.1])
        if text.endswith("乙"):
            return _Result([0.5])
        return _Result([0.5])

    scored = score_option_relevance("題目", {"A": "甲", "B": "乙", "C": "丙", "D": "丁"}, search)
    assert scored["prediction"] == "B"
    tied = score_option_relevance(
        "題目",
        {"A": "甲", "B": "乙", "C": "丙", "D": "丁"},
        lambda _text: _Result([0.1]),
    )
    assert tied["prediction"] == "A"
    assert tied["tie"] is True
    assert len(calls) == 4


def test_ollama_provider_from_env(monkeypatch) -> None:
    for name in (
        "LLM_PROVIDER",
        "ANTHROPIC_API_KEY",
        "OPENAI_API_KEY",
        "OPENAI_BASE_URL",
        "OPENAI_MODEL",
        "OLLAMA_BASE_URL",
        "OLLAMA_MODEL",
    ):
        monkeypatch.delenv(name, raising=False)
    assert selected_provider() is None
    monkeypatch.setenv("LLM_PROVIDER", "ollama")
    assert selected_provider() == "ollama"
    assert ollama_model() == "qwen2.5:7b-instruct"
    assert ollama_base_url() == "http://127.0.0.1:11434"
    monkeypatch.setenv("OLLAMA_MODEL", "qwen2.5:3b")
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1/")
    assert ollama_model() == "qwen2.5:3b"
    assert ollama_base_url() == "http://127.0.0.1:11434"
    monkeypatch.delenv("OLLAMA_BASE_URL")
    monkeypatch.setenv("OPENAI_BASE_URL", "http://host.docker.internal:11434/v1")
    monkeypatch.setenv("OPENAI_MODEL", "qwen2.5")
    monkeypatch.delenv("OLLAMA_MODEL")
    assert ollama_base_url() == "http://host.docker.internal:11434"
    assert ollama_model() == "qwen2.5"
    monkeypatch.setenv("LLM_PROVIDER", "openai")
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    assert selected_provider() == "openai"
    assert "OLLAMA" not in os.environ["LLM_PROVIDER"]
