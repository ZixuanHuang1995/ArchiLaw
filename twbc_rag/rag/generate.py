"""Pluggable answer generation.

Anthropic is used when ANTHROPIC_API_KEY is set. An OpenAI-compatible endpoint
is used when OPENAI_API_KEY or OPENAI_BASE_URL is set. A local Ollama server is
used when LLM_PROVIDER=ollama (or when OLLAMA_BASE_URL / OLLAMA_MODEL is set
and no cloud key is configured). With none of those, callers stay retrieval-only.
"""

from __future__ import annotations

import os

import httpx

from twbc_rag.rag.chunks import Chunk
from twbc_rag.rag.citations import REFUSAL

_SYSTEM = """你是台灣建築法規問答助理。只根據下方「檢索條文」回答，使用繁體中文。
規則：
1. 每一句涉及法規內容的話，句末加上引用，格式為【法規全名 第N條第M項】。
   法規全名、條號、項次必須出現在檢索條文裡，不可杜撰。
2. 但書、例外、跨條引用要分開寫清楚，不要把但書說成原則。
3. 若檢索條文不足以回答，只輸出這一句，不要補充其他法律常識：
   無法依目前檢索到的條文回答這個問題。
4. 這不是法律意見。不要建議當事人該怎麼訴訟或怎麼送件。"""


def llm_status() -> dict[str, str | bool]:
    provider = selected_provider()
    return {
        "configured": provider is not None,
        "provider": provider or "",
        "model": _model_name(provider),
    }


def ollama_base_url() -> str:
    """Ollama server origin, without a trailing /v1."""
    explicit = os.environ.get("OLLAMA_BASE_URL", "").strip()
    if explicit:
        return explicit.rstrip("/").removesuffix("/v1")
    legacy = os.environ.get("OPENAI_BASE_URL", "").strip()
    if legacy and os.environ.get("LLM_PROVIDER", "").strip().lower() == "ollama":
        return legacy.rstrip("/").removesuffix("/v1")
    return "http://127.0.0.1:11434"


def ollama_model() -> str:
    return (
        os.environ.get("OLLAMA_MODEL", "").strip()
        or os.environ.get("OPENAI_MODEL", "").strip()
        or "qwen2.5:7b-instruct"
    )


def selected_provider() -> str | None:
    choice = os.environ.get("LLM_PROVIDER", "").strip().lower()
    has_anthropic = bool(os.environ.get("ANTHROPIC_API_KEY"))
    has_openai = bool(os.environ.get("OPENAI_API_KEY") or os.environ.get("OPENAI_BASE_URL"))
    has_ollama = bool(os.environ.get("OLLAMA_BASE_URL") or os.environ.get("OLLAMA_MODEL"))
    if choice == "ollama":
        return "ollama"
    if choice == "openai" and has_openai:
        return "openai"
    if choice == "anthropic" and has_anthropic:
        return "anthropic"
    if choice:
        return None
    if has_anthropic:
        return "anthropic"
    if has_openai:
        return "openai"
    if has_ollama:
        return "ollama"
    return None


def generate_answer(
    question: str,
    evidence: list[Chunk],
    *,
    max_tokens: int = 1200,
    clause_chars: int = 1800,
) -> str:
    if not evidence:
        return REFUSAL
    provider = selected_provider()
    if provider is None:
        raise RuntimeError("no LLM configured")
    prompt = _prompt(question, evidence, clause_chars=clause_chars)
    return complete_text(prompt, max_tokens=max_tokens)


def complete_text(prompt: str, *, max_tokens: int = 1200) -> str:
    """One completion from the configured provider. Used by answers and evals."""
    provider = selected_provider()
    if provider is None:
        raise RuntimeError("no LLM configured")
    if provider == "anthropic":
        return _anthropic(prompt, max_tokens=max_tokens)
    if provider == "ollama":
        return _ollama(prompt, max_tokens=max_tokens)
    return _openai(prompt, max_tokens=max_tokens)


def _prompt(question: str, evidence: list[Chunk], *, clause_chars: int = 1800) -> str:
    blocks: list[str] = []
    limit = max(200, clause_chars)
    for chunk in evidence[:5]:
        body = "\n".join(
            f"{'[但書] ' if child.is_proviso else ''}{child.clause_path} {child.text}"
            for child in chunk.clauses
        )
        if len(body) > limit:
            body = body[:limit] + "…"
        note = chunk.effective_note.strip()
        blocks.append(
            "\n".join(
                [
                    f"【法規】{chunk.law_name}",
                    f"【條號】{chunk.article_no}",
                    f"【章節】{chunk.heading_path or '（無）'}",
                    f"【修正日期】{chunk.modified_date}",
                    f"【施行註記】{note or '（無）'}",
                    "【條文】",
                    body,
                ]
            )
        )
    joined = "\n\n".join(blocks)
    return f"{_SYSTEM}\n\n檢索條文：\n{joined}\n\n問題：{question}"


def _model_name(provider: str | None) -> str:
    if provider == "anthropic":
        return os.environ.get("ANTHROPIC_MODEL", "claude-sonnet-4-5")
    if provider == "openai":
        return os.environ.get("OPENAI_MODEL", "gpt-4o-mini")
    if provider == "ollama":
        return ollama_model()
    return ""


def _anthropic(prompt: str, *, max_tokens: int = 1200) -> str:
    response = httpx.post(
        "https://api.anthropic.com/v1/messages",
        headers={
            "x-api-key": os.environ["ANTHROPIC_API_KEY"],
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        },
        json={
            "model": _model_name("anthropic"),
            "max_tokens": max_tokens,
            "messages": [{"role": "user", "content": prompt}],
        },
        timeout=90,
    )
    response.raise_for_status()
    payload = response.json()
    parts = [
        block.get("text", "") for block in payload.get("content", []) if block.get("type") == "text"
    ]
    return "\n".join(parts).strip()


def _openai(prompt: str, *, max_tokens: int = 1200) -> str:
    base = os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/")
    key = os.environ.get("OPENAI_API_KEY", "ollama")
    response = httpx.post(
        f"{base}/chat/completions",
        headers={"Authorization": f"Bearer {key}", "content-type": "application/json"},
        json={
            "model": _model_name("openai"),
            "temperature": 0,
            "max_tokens": max_tokens,
            "messages": [{"role": "user", "content": prompt}],
        },
        timeout=90,
    )
    response.raise_for_status()
    payload = response.json()
    return str(payload["choices"][0]["message"]["content"]).strip()


def _ollama(prompt: str, *, max_tokens: int = 1200) -> str:
    base = ollama_base_url()
    response = httpx.post(
        f"{base}/v1/chat/completions",
        headers={"Authorization": "Bearer ollama", "content-type": "application/json"},
        json={
            "model": ollama_model(),
            "temperature": 0,
            "max_tokens": max_tokens,
            "messages": [{"role": "user", "content": prompt}],
        },
        timeout=600,
    )
    response.raise_for_status()
    payload = response.json()
    return str(payload["choices"][0]["message"]["content"]).strip()
