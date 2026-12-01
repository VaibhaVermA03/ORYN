"""The single place where SERVICE decides which AI vendor is used.

    SERVICE=paid -> OpenAI        SERVICE=free -> Google Gemini API

There is deliberately no fallback between vendors: if the selected provider is misconfigured or
failing, its error is reported. Instances are cached by the `get_*` functions of each service, and
settings are read once per process, so changing SERVICE requires a restart.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from app.core.config import get_settings

if TYPE_CHECKING:
    from app.services.embedding_service import EmbeddingProvider
    from app.services.evaluation_service import Judge
    from app.services.llm_service import LLMProvider


def create_llm() -> LLMProvider:
    if get_settings().service == "free":
        from app.services.gemini_service import GeminiChat

        return GeminiChat()
    from app.services.llm_service import OpenAIChat

    return OpenAIChat()


def create_embedder() -> EmbeddingProvider:
    if get_settings().service == "free":
        from app.services.gemini_service import GeminiEmbeddings

        return GeminiEmbeddings()
    from app.services.embedding_service import OpenAIEmbeddings

    return OpenAIEmbeddings()


def create_judge() -> Judge:
    if get_settings().service == "free":
        from app.services.gemini_service import GeminiJudge

        return GeminiJudge()
    from app.services.evaluation_service import OpenAIJudge

    return OpenAIJudge()
