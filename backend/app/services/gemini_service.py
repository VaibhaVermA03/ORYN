"""Google Gemini API adapters used when SERVICE=free: chat streaming, embeddings and the eval judge.

Calls the REST API directly with httpx (already a dependency). The API key is only ever sent in the
`x-goog-api-key` header, never in a URL, and raw provider responses are never shown to clients or
logged.

Whether a call is free of charge is decided by the Google project that owns the key: use a key from
a project WITHOUT billing enabled to stay on the free tier.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import random
import re
import threading
import time
from collections import deque
from collections.abc import AsyncIterator, Callable, Sequence
from typing import Any

import httpx

from app.core.config import SUPPORTED_GEMINI_EMBEDDING_MODELS, get_settings
from app.core.exceptions import ProviderError
from app.core.retry import call_with_retries

logger = logging.getLogger("oryn.gemini")

BASE_URL = "https://generativelanguage.googleapis.com/v1beta/"
_PROVIDER = "gemini"
_MODEL_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._\-]*$")
# Longest wait we accept while a user is waiting (chat) vs. in background ingestion/evaluation.
_INTERACTIVE_MAX_DELAY = 8.0
_BACKGROUND_MAX_DELAY = 65.0


# ------------------------------------------------------------------ errors


class GeminiAPIError(Exception):
    """A non-success response (or in-stream error object). `payload` is used only for classification."""

    def __init__(self, status: int, payload: Any = None) -> None:
        super().__init__(f"Gemini API error (status {status})")
        self.status = status
        error = payload.get("error") if isinstance(payload, dict) else None
        self.error: dict[str, Any] = error if isinstance(error, dict) else {}

    @classmethod
    def from_response(cls, response: httpx.Response) -> GeminiAPIError:
        try:
            payload = response.json()
        except ValueError:
            payload = None
        if isinstance(payload, list) and payload:  # some streaming errors are wrapped in an array
            payload = payload[0]
        return cls(response.status_code, payload)

    @property
    def details(self) -> list[dict[str, Any]]:
        return [d for d in self.error.get("details") or [] if isinstance(d, dict)]

    @property
    def message_text(self) -> str:
        return str(self.error.get("message") or "")


def _quota_problem(exc: GeminiAPIError) -> str | None:
    """Return a message when a 429 cannot be fixed by waiting a short while, else None."""
    violations = [v for d in exc.details for v in d.get("violations") or [] if isinstance(v, dict)]
    if any("perday" in str(v.get("quotaId", "")).lower() for v in violations):
        return ("The Gemini API daily quota is exhausted. It resets at midnight Pacific time. "
                "Retry afterwards.")
    if any(str(v.get("quotaValue", "")) == "0" for v in violations) or re.search(r"limit:\s*0\b", exc.message_text):
        return "This Gemini model has no quota for your project. Check the model name and limits in Google AI Studio."
    return None


def classify_gemini_error(exc: Exception) -> tuple[bool, str]:
    if isinstance(exc, GeminiAPIError):
        status = exc.status
        if status == 429:
            permanent = _quota_problem(exc)
            if permanent:
                return False, permanent
            return True, "The Gemini API rate limit was reached. Please retry shortly."
        if status in (401, 403) or any(d.get("reason") == "API_KEY_INVALID" for d in exc.details):
            return False, "The Gemini API key is invalid or lacks access."
        if status == 400 and exc.error.get("status") == "FAILED_PRECONDITION":
            return False, "The Gemini API free tier is not available for this project or region."
        if status == 400:
            return False, "The Gemini API rejected the request."
        if status == 404:
            return False, "The configured Gemini model was not found. Check the GEMINI_*_MODEL settings."
        if status in (408, 504):
            return True, "The Gemini API did not respond in time."
        if status >= 500:
            return True, "The Gemini API is temporarily unavailable."
        return False, f"The Gemini API returned an error (status {status})."
    if isinstance(exc, (httpx.TimeoutException, httpx.TransportError)):
        return True, "The Gemini API did not respond in time."
    return False, "Unexpected error while calling the Gemini API."


def gemini_retry_delay(exc: Exception) -> float | None:
    """The wait Google asked for (google.rpc.RetryInfo.retryDelay, for example "37s")."""
    if isinstance(exc, GeminiAPIError):
        for detail in exc.details:
            match = re.fullmatch(r"(\d+(?:\.\d+)?)s", str(detail.get("retryDelay", "")))
            if match:
                return float(match.group(1))
    return None


# ------------------------------------------------------------------ shared helpers


def _require_key() -> str:
    key = get_settings().gemini_api_key
    if not key:
        raise ProviderError(_PROVIDER, "GEMINI_API_KEY is not configured (required when SERVICE=free)")
    return key


def _model(name: str) -> str:
    if not _MODEL_NAME.fullmatch(name):
        raise ProviderError(_PROVIDER, "The configured Gemini model name is not valid")
    return name


def _client_options(api_key: str) -> dict[str, Any]:
    return {
        "base_url": BASE_URL,
        "headers": {"x-goog-api-key": api_key},
        "timeout": get_settings().gemini_timeout_seconds,
    }


def _post_json(client: httpx.Client, path: str, body: dict[str, Any]) -> dict[str, Any]:
    response = client.post(path, json=body)
    if response.status_code != 200:
        raise GeminiAPIError.from_response(response)
    try:
        data = response.json()
    except ValueError as exc:
        raise ProviderError(_PROVIDER, "The Gemini API returned an unreadable response", retryable=True) from exc
    if not isinstance(data, dict):
        raise ProviderError(_PROVIDER, "The Gemini API returned an unexpected response", retryable=True)
    return data


def _to_gemini_request(messages: Sequence[dict[str, str]]) -> dict[str, Any]:
    """Translate OpenAI-style messages: system -> systemInstruction, assistant -> model."""
    system: list[str] = []
    contents: list[dict[str, Any]] = []
    for message in messages:
        text = message.get("content") or ""
        if not text:
            continue
        if message["role"] == "system":
            system.append(text)
            continue
        role = "model" if message["role"] == "assistant" else "user"
        if contents and contents[-1]["role"] == role:  # keep strict user/model alternation
            contents[-1]["parts"].append({"text": text})
        else:
            contents.append({"role": role, "parts": [{"text": text}]})
    body: dict[str, Any] = {"contents": contents}
    if system:
        body["systemInstruction"] = {"parts": [{"text": "\n\n".join(system)}]}
    return body


def _answer_text(candidate: dict[str, Any]) -> str:
    parts = (candidate.get("content") or {}).get("parts") or []
    return "".join(p.get("text", "") for p in parts if isinstance(p, dict) and not p.get("thought"))


def _check_finish(data: dict[str, Any]) -> str | None:
    """Return the finish reason; raise when the response was blocked or cut off by the provider."""
    if (data.get("promptFeedback") or {}).get("blockReason"):
        raise ProviderError(_PROVIDER, "The Gemini API blocked this request.")
    candidates = data.get("candidates") or []
    reason = candidates[0].get("finishReason") if candidates else None
    if reason and reason not in ("STOP", "MAX_TOKENS"):
        raise ProviderError(_PROVIDER, "The Gemini API stopped the answer before it was complete.")
    return reason


def _thinking(config: dict[str, Any]) -> dict[str, Any]:
    level = get_settings().gemini_thinking_level.strip().lower()
    if level:
        config["thinkingConfig"] = {"thinkingLevel": level}
    return config


# ------------------------------------------------------------------ chat


class GeminiChat:
    def __init__(self, transport: httpx.AsyncBaseTransport | None = None) -> None:
        s = get_settings()
        self._key = _require_key()
        self.model = _model(s.gemini_chat_model)
        self._s = s
        self._transport = transport  # tests only

    async def stream(self, messages: Sequence[dict[str, str]]) -> AsyncIterator[str]:
        body = _to_gemini_request(messages)
        # No temperature: Google has deprecated sampling parameters on current Gemini models.
        # Thinking tokens count against maxOutputTokens, hence the "minimal" default level.
        body["generationConfig"] = _thinking({"maxOutputTokens": self._s.chat_max_output_tokens})
        attempt = 0
        while True:
            emitted = False
            try:
                async for delta in self._stream_once(body):
                    emitted = True
                    yield delta
                return
            except ProviderError as exc:
                if emitted or not exc.retryable or attempt >= self._s.gemini_max_retries:
                    raise
                hint = None
            except (GeminiAPIError, httpx.HTTPError, ValueError) as exc:
                retryable, message = classify_gemini_error(exc)
                hint = gemini_retry_delay(exc)
                # Never retry after text was sent: the user would see the answer twice.
                if (emitted or not retryable or attempt >= self._s.gemini_max_retries
                        or (hint is not None and hint > _INTERACTIVE_MAX_DELAY)):
                    logger.warning("provider_call_failed",
                                   extra={"provider": _PROVIDER, "exc_type": type(exc).__name__,
                                          "attempts": attempt + 1, "retryable": retryable})
                    raise ProviderError(_PROVIDER, message, retryable=retryable) from exc
            backoff = min(_INTERACTIVE_MAX_DELAY, 0.5 * (2**attempt)) * (0.5 + random.random() / 2)  # noqa: S311
            await asyncio.sleep(max(backoff, hint or 0.0))
            attempt += 1

    async def _stream_once(self, body: dict[str, Any]) -> AsyncIterator[str]:
        # A client per request: evaluation runs each call in a new event loop, and an AsyncClient
        # must not be shared between loops.
        async with httpx.AsyncClient(**_client_options(self._key), transport=self._transport) as client:
            async with client.stream(
                "POST", f"models/{self.model}:streamGenerateContent", params={"alt": "sse"}, json=body
            ) as response:
                if response.status_code != 200:
                    await response.aread()
                    raise GeminiAPIError.from_response(response)
                finished = False
                async for line in response.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    data = json.loads(line[5:].strip())
                    if "error" in data:
                        code = (data.get("error") or {}).get("code")
                        raise GeminiAPIError(code if isinstance(code, int) else 500, data)
                    candidates = data.get("candidates") or []
                    text = _answer_text(candidates[0]) if candidates else ""
                    if text:
                        yield text
                    finished = _check_finish(data) is not None or finished
                if not finished:
                    raise ProviderError(_PROVIDER, "The Gemini API stream ended unexpectedly.", retryable=True)


# ------------------------------------------------------------------ embeddings


def _estimate_tokens(text: str) -> int:
    return max(1, len(text) // 4)


class EmbeddingPacer:
    """Sliding one-minute window over embedded texts and estimated tokens (per process)."""

    def __init__(
        self, requests_per_minute: int, tokens_per_minute: int,
        clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.requests_per_minute = requests_per_minute
        self.tokens_per_minute = tokens_per_minute
        self._clock, self._sleep = clock, sleep
        self._events: deque[tuple[float, int, int]] = deque()
        self._lock = threading.Lock()

    def acquire(self, requests: int, tokens: int, *, wait: bool = True) -> None:
        """Reserve capacity. With wait=False the usage is recorded but the caller is never delayed."""
        while True:
            with self._lock:
                now = self._clock()
                while self._events and now - self._events[0][0] >= 60:
                    self._events.popleft()
                used_requests = sum(e[1] for e in self._events)
                used_tokens = sum(e[2] for e in self._events)
                fits = (
                    (not self.requests_per_minute or used_requests + requests <= self.requests_per_minute)
                    and (not self.tokens_per_minute or used_tokens + tokens <= self.tokens_per_minute)
                )
                # An empty window always admits one call, so an oversized item cannot block forever.
                if fits or not wait or not self._events:
                    self._events.append((now, requests, tokens))
                    return
                delay = 60 - (now - self._events[0][0])
            self._sleep(max(delay, 0.05))


class GeminiEmbeddings:
    def __init__(self, client: httpx.Client | None = None, pacer: EmbeddingPacer | None = None) -> None:
        s = get_settings()
        if client is None:
            client = httpx.Client(**_client_options(_require_key()))
        self._client = client
        self.model = _model(s.gemini_embedding_model)
        if self.model not in SUPPORTED_GEMINI_EMBEDDING_MODELS:
            raise ProviderError(
                _PROVIDER, "GEMINI_EMBEDDING_MODEL must be one of: " + ", ".join(SUPPORTED_GEMINI_EMBEDDING_MODELS)
            )
        self.dimensions = s.embedding_dimensions
        self._s = s
        self._pacer = pacer or EmbeddingPacer(
            s.gemini_embedding_requests_per_minute, s.gemini_embedding_tokens_per_minute
        )

    def _request(self, text: str, *, is_query: bool) -> dict[str, Any]:
        request: dict[str, Any] = {"model": f"models/{self.model}", "outputDimensionality": self.dimensions}
        if self.model == "gemini-embedding-001":
            request["taskType"] = "RETRIEVAL_QUERY" if is_query else "RETRIEVAL_DOCUMENT"
        else:  # gemini-embedding-2 has no taskType; the task is written into the text
            text = f"task: search result | query: {text}" if is_query else f"title: none | text: {text}"
        request["content"] = {"parts": [{"text": text}]}
        return request

    def _vector(self, item: Any) -> list[float]:
        values = item.get("values") if isinstance(item, dict) else None
        if not isinstance(values, list) or len(values) != self.dimensions:
            got = len(values) if isinstance(values, list) else 0
            raise ProviderError(
                _PROVIDER, f"Gemini returned a {got}-dimension vector but EMBEDDING_DIMENSIONS is {self.dimensions}"
            )
        if self.model == "gemini-embedding-001" and self.dimensions != 3072:
            # This model does not normalise truncated vectors itself.
            norm = math.sqrt(sum(v * v for v in values)) or 1.0
            return [v / norm for v in values]
        return [float(v) for v in values]

    def _embed_batch(self, texts: Sequence[str], *, is_query: bool) -> list[list[float]]:
        requests = [self._request(t, is_query=is_query) for t in texts]
        tokens = sum(_estimate_tokens(r["content"]["parts"][0]["text"]) for r in requests)

        def call() -> list[list[float]]:
            # Questions are never queued behind ingestion pacing: a user is waiting for them.
            self._pacer.acquire(len(requests), tokens, wait=not is_query)
            data = _post_json(self._client, f"models/{self.model}:batchEmbedContents", {"requests": requests})
            embeddings = data.get("embeddings")
            if not isinstance(embeddings, list) or len(embeddings) != len(requests):
                raise ProviderError(_PROVIDER, "Embedding response had an unexpected length")
            return [self._vector(e) for e in embeddings]  # the API preserves request order

        return call_with_retries(
            call, provider=_PROVIDER, classify=classify_gemini_error, delay_hint=gemini_retry_delay,
            max_retries=self._s.gemini_max_retries if is_query else self._s.gemini_embedding_max_retries,
            base_delay=0.5 if is_query else 2.0,
            max_delay=_INTERACTIVE_MAX_DELAY if is_query else _BACKGROUND_MAX_DELAY,
            sleep=time.sleep,
        )

    def _batches(self, texts: Sequence[str]) -> list[Sequence[str]]:
        """Split by count and by estimated tokens so that one batch fits in a one-minute window."""
        max_items = min(self._s.embedding_batch_size, self._s.gemini_embedding_batch_size)
        if self._pacer.requests_per_minute:
            max_items = min(max_items, self._pacer.requests_per_minute)
        token_limit = self._pacer.tokens_per_minute
        batches: list[Sequence[str]] = []
        start, tokens = 0, 0
        for i, text in enumerate(texts):
            size = _estimate_tokens(text) + 8  # task prefix
            if i > start and (i - start >= max_items or (token_limit and tokens + size > token_limit)):
                batches.append(texts[start:i])
                start, tokens = i, 0
            tokens += size
        if texts:
            batches.append(texts[start:])
        return batches

    def embed_texts(self, texts: Sequence[str], on_batch: Callable[[int, int], None] | None = None) -> list[list[float]]:
        out: list[list[float]] = []
        total = len(texts)
        for batch in self._batches(texts):
            out.extend(self._embed_batch(batch, is_query=False))
            if on_batch:
                on_batch(len(out), total)
        return out

    def embed_query(self, text: str) -> list[float]:
        return self._embed_batch([text], is_query=True)[0]


# ------------------------------------------------------------------ evaluation judge


class GeminiJudge:
    def __init__(self, client: httpx.Client | None = None) -> None:
        s = get_settings()
        if client is None:
            client = httpx.Client(**_client_options(_require_key()))
        self._client = client
        self.model = _model(s.gemini_judge_model.strip().removeprefix("models/") or s.gemini_chat_model)
        self._s = s

    def judge(self, system: str, user: str) -> dict[str, Any]:
        body = _to_gemini_request([{"role": "system", "content": system}, {"role": "user", "content": user}])
        body["generationConfig"] = _thinking({"responseMimeType": "application/json"})
        data = call_with_retries(
            lambda: _post_json(self._client, f"models/{self.model}:generateContent", body),
            provider=_PROVIDER, classify=classify_gemini_error, delay_hint=gemini_retry_delay,
            max_retries=self._s.gemini_embedding_max_retries, base_delay=2.0, max_delay=_BACKGROUND_MAX_DELAY,
            sleep=time.sleep,
        )
        _check_finish(data)
        candidates = data.get("candidates") or []
        try:
            result = json.loads((_answer_text(candidates[0]) if candidates else "") or "{}")
        except json.JSONDecodeError:
            return {}
        return result if isinstance(result, dict) else {}
