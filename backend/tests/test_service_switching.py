"""SERVICE=paid|free provider switching. Gemini is exercised through httpx.MockTransport and
OpenAI clients are only constructed (never called): no network access or real keys are needed."""

from __future__ import annotations

import asyncio
import io
import json
import logging

import httpx
import openai
import pytest
from pydantic import ValidationError
from sqlalchemy import select

from app.core.config import ConfigError, Settings, get_settings
from app.core.exceptions import ProviderError
from app.core.logging import redact
from app.db.models import Document, DocumentStatus
from app.services import embedding_service, evaluation_service, gemini_service, llm_service
from app.services.embedding_service import OpenAIEmbeddings
from app.services.evaluation_service import OpenAIJudge
from app.services.gemini_service import (
    EmbeddingPacer,
    GeminiChat,
    GeminiEmbeddings,
    GeminiJudge,
    classify_gemini_error,
    gemini_retry_delay,
)
from app.services.llm_service import OpenAIChat
from app.services.vector_service import PineconeVectorStore
from tests.conftest import personal_workspace, run_worker

DIM = 128
KEY = "test-gemini-key"


def make_settings(**kwargs) -> Settings:
    base = {"app_secret": "x" * 40, "openai_api_key": "", "gemini_api_key": "", "service": "paid"}
    return Settings(_env_file=None, **(base | kwargs))


@pytest.fixture(autouse=True)
def _reset_registry():
    def reset():
        llm_service.set_llm(None)
        embedding_service.set_embedder(None)
        evaluation_service.set_judge(None)

    reset()
    yield
    reset()


@pytest.fixture
def no_sleep(monkeypatch):
    waits: list[float] = []
    monkeypatch.setattr(gemini_service.time, "sleep", waits.append)

    async def fake_sleep(seconds):
        waits.append(seconds)

    monkeypatch.setattr(gemini_service.asyncio, "sleep", fake_sleep)
    return waits


def use_service(monkeypatch, service: str, **overrides) -> None:
    values = {"service": service, "embedding_dimensions": DIM, "openai_api_key": "", "gemini_api_key": ""}
    values["gemini_api_key" if service == "free" else "openai_api_key"] = KEY
    for name, value in (values | overrides).items():
        monkeypatch.setattr(get_settings(), name, value)


@pytest.fixture
def free(monkeypatch):
    use_service(monkeypatch, "free")


@pytest.fixture
def forbid_openai(monkeypatch):
    def boom(*args, **kwargs):
        raise AssertionError("an OpenAI client was created while SERVICE=free")

    for target in (llm_service, embedding_service, evaluation_service):
        for name in ("OpenAI", "AsyncOpenAI"):
            if hasattr(target, name):
                monkeypatch.setattr(target, name, boom)
    monkeypatch.setattr(openai, "OpenAI", boom)
    monkeypatch.setattr(openai, "AsyncOpenAI", boom)


# ------------------------------------------------------------------ configuration


def test_default_service_is_paid_and_value_is_case_insensitive(monkeypatch):
    monkeypatch.delenv("SERVICE", raising=False)
    assert Settings(_env_file=None).service == "paid"
    assert make_settings(service="").service == "paid"
    assert make_settings(service="  FrEe ").service == "free"
    assert make_settings(service="PAID").service == "paid"


@pytest.mark.parametrize("bad", ["gemini", "openai", "free,paid", "true"])
def test_invalid_service_is_rejected_without_leaking_keys(monkeypatch, bad):
    monkeypatch.setenv("SERVICE", bad)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-very-secret-value-123456")
    with pytest.raises(ValidationError) as exc:
        Settings(_env_file=None)
    assert "SERVICE must be 'paid' or 'free'" in str(exc.value)
    assert "sk-very-secret" not in str(exc.value)


def test_empty_gemini_models_fall_back_to_defaults():
    s = make_settings(service="free", gemini_chat_model="", gemini_embedding_model="models/gemini-embedding-001")
    assert s.gemini_chat_model == "gemini-3.5-flash-lite" and s.gemini_embedding_model == "gemini-embedding-001"


@pytest.mark.parametrize(
    ("service", "own_key", "required", "not_required"),
    [("free", "gemini_api_key", "GEMINI_API_KEY", "OPENAI_API_KEY"),
     ("paid", "openai_api_key", "OPENAI_API_KEY", "GEMINI_API_KEY")],
)
def test_production_requires_only_the_selected_ai_key(service, own_key, required, not_required):
    common = dict(service=service, app_env="production", cookie_secure=True,
                  pinecone_api_key="p", cohere_api_key="c", embedding_dimensions=1536)
    make_settings(**common, **{own_key: "k"}).validate_runtime()  # the other AI key is empty: fine
    with pytest.raises(ConfigError) as exc:
        make_settings(**common).validate_runtime()
    assert required in str(exc.value) and not_required not in str(exc.value)


@pytest.mark.parametrize("kwargs", [{"gemini_embedding_model": "text-embedding-004"},
                                    {"embedding_dimensions": 4096}, {"embedding_dimensions": 64}])
def test_free_mode_rejects_unusable_embedding_settings_but_paid_ignores_them(kwargs):
    with pytest.raises(ConfigError):
        make_settings(service="free", **kwargs).validate_runtime()
    make_settings(service="paid", **kwargs).validate_runtime()


# ------------------------------------------------------------------ provider selection


def test_paid_selects_openai_without_any_gemini_credentials(monkeypatch):
    use_service(monkeypatch, "paid")
    assert type(llm_service.get_llm()) is OpenAIChat
    assert type(embedding_service.get_embedder()) is OpenAIEmbeddings
    assert type(evaluation_service.get_judge()) is OpenAIJudge


def test_free_selects_gemini_without_an_openai_key(free, forbid_openai):
    assert type(llm_service.get_llm()) is GeminiChat
    assert type(embedding_service.get_embedder()) is GeminiEmbeddings
    assert type(evaluation_service.get_judge()) is GeminiJudge
    assert llm_service.get_llm() is llm_service.get_llm()  # cached
    assert embedding_service.get_embedder() is embedding_service.get_embedder()


@pytest.mark.parametrize(("service", "env_name"), [("free", "GEMINI_API_KEY"), ("paid", "OPENAI_API_KEY")])
def test_missing_selected_key_gives_clear_error_and_no_fallback(monkeypatch, service, env_name):
    use_service(monkeypatch, service, openai_api_key="", gemini_api_key="")
    # A key for the OTHER vendor is present and must not be used.
    monkeypatch.setattr(get_settings(), "openai_api_key" if service == "free" else "gemini_api_key", "other-key")
    for factory in (llm_service.get_llm, embedding_service.get_embedder, evaluation_service.get_judge):
        with pytest.raises(ProviderError) as exc:
            factory()
        assert env_name in exc.value.message


@pytest.mark.parametrize("service", ["paid", "free"])
def test_readiness_and_run_config_describe_only_the_active_provider(client, monkeypatch, service):
    use_service(monkeypatch, service)
    checks = client.get("/api/v1/health/ready").json()["checks"]
    active, other = ("gemini", "openai") if service == "free" else ("openai", "gemini")
    assert checks[active] == "configured" and other not in checks and KEY not in json.dumps(checks)
    config = evaluation_service.run_config(False, [], None)
    assert config["service"] == service and config["chat_model"] == get_settings().active_chat_model


# ------------------------------------------------------------------ vector space isolation


def test_namespaces_and_profile_compatibility(monkeypatch):
    use_service(monkeypatch, "paid")
    s = get_settings()
    assert s.namespace_for("abc") == "ws-abc"  # unchanged, existing vectors keep working
    assert s.is_compatible_profile(None) and s.is_compatible_profile("openai:legacy")
    paid_profile = s.embedding_profile

    use_service(monkeypatch, "free")
    assert s.namespace_for("abc") == f"ws-abc--gemini-gemini-embedding-2-{DIM}"
    assert s.namespace_for("abc", "openai:legacy") == "ws-abc"
    assert not s.is_compatible_profile(None) and not s.is_compatible_profile(paid_profile)
    assert s.is_compatible_profile(s.embedding_profile)
    monkeypatch.setattr(s, "gemini_embedding_model", "gemini-embedding-001")  # same size, other space
    assert not s.is_compatible_profile(f"gemini:gemini-embedding-2:{DIM}")


@pytest.mark.parametrize(("index_dim", "ok"), [(1536, True), (768, False)])
def test_gemini_dimensions_must_match_pinecone_index(monkeypatch, index_dim, ok):
    use_service(monkeypatch, "free", embedding_dimensions=1536)
    import threading
    from types import SimpleNamespace

    store = PineconeVectorStore.__new__(PineconeVectorStore)
    desc = SimpleNamespace(dimension=index_dim, host="h", status=SimpleNamespace(ready=True))
    store._pc = SimpleNamespace(has_index=lambda n: True, describe_index=lambda n: desc, Index=lambda host: "index")
    store._s, store._index, store._lock = get_settings(), None, threading.Lock()
    embedder = GeminiEmbeddings(client=gemini_client(embed_handler([])), pacer=EmbeddingPacer(0, 0))
    assert len(embedder.embed_query("q")) == get_settings().embedding_dimensions == 1536
    if ok:
        store.check_ready()
    else:
        with pytest.raises(ProviderError, match="does not match"):
            store.check_ready()


# ------------------------------------------------------------------ Gemini embeddings


def gemini_client(handler) -> httpx.Client:
    return httpx.Client(base_url=gemini_service.BASE_URL, headers={"x-goog-api-key": KEY},
                        transport=httpx.MockTransport(handler))


def embed_handler(calls: list, dim: int | None = None):
    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        items = json.loads(request.content)["requests"]
        out = []
        for item in items:
            size = dim or item["outputDimensionality"]
            # First component identifies the input so that ordering can be asserted.
            out.append({"values": [float(len(item["content"]["parts"][0]["text"]))] + [0.5] * (size - 1)})
        return httpx.Response(200, json={"embeddings": out})

    return handler


def rate_limit(quota_id="GenerateRequestsPerMinutePerProjectPerModel-FreeTier", retry="2s") -> httpx.Response:
    details = [{"@type": "type.googleapis.com/google.rpc.QuotaFailure",
                "violations": [{"quotaId": quota_id, "quotaValue": "100"}]}]
    if retry:
        details.append({"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": retry})
    return httpx.Response(429, json={"error": {"code": 429, "status": "RESOURCE_EXHAUSTED",
                                               "message": "quota secret-project-123", "details": details}})


def test_free_embeddings_batching_order_progress_and_request_shape(free, monkeypatch, forbid_openai):
    monkeypatch.setattr(get_settings(), "gemini_embedding_batch_size", 2)
    calls: list[httpx.Request] = []
    emb = GeminiEmbeddings(client=gemini_client(embed_handler(calls)), pacer=EmbeddingPacer(0, 0))
    progress = []
    texts = ["a", "bb", "ccc", "dddd", "eeeee"]
    vectors = emb.embed_texts(texts, on_batch=lambda d, t: progress.append((d, t)))
    prefix = len("title: none | text: ")
    assert [v[0] - prefix for v in vectors] == [1, 2, 3, 4, 5]
    assert progress == [(2, 5), (4, 5), (5, 5)]
    assert [len(json.loads(c.content)["requests"]) for c in calls] == [2, 2, 1]
    first = json.loads(calls[0].content)["requests"][0]
    assert first == {"model": "models/gemini-embedding-2", "outputDimensionality": DIM,
                     "content": {"parts": [{"text": "title: none | text: a"}]}}
    assert str(calls[0].url).endswith("/models/gemini-embedding-2:batchEmbedContents")
    assert KEY not in str(calls[0].url) and calls[0].headers["x-goog-api-key"] == KEY

    query = emb.embed_query("hello")
    assert len(query) == len(vectors[0]) == DIM and all(isinstance(x, float) for x in query)
    sent = json.loads(calls[-1].content)["requests"][0]["content"]["parts"][0]["text"]
    assert sent == "task: search result | query: hello"
    assert emb.embed_texts([]) == []


def test_embedding_001_uses_task_type_and_normalises(free, monkeypatch):
    monkeypatch.setattr(get_settings(), "gemini_embedding_model", "gemini-embedding-001")
    calls: list[httpx.Request] = []
    emb = GeminiEmbeddings(client=gemini_client(embed_handler(calls)), pacer=EmbeddingPacer(0, 0))
    doc, query = emb.embed_texts(["abc"])[0], emb.embed_query("abc")
    assert [json.loads(c.content)["requests"][0]["taskType"] for c in calls] == ["RETRIEVAL_DOCUMENT", "RETRIEVAL_QUERY"]
    for vector in (doc, query):
        assert sum(v * v for v in vector) == pytest.approx(1.0)


def test_wrong_dimension_or_count_is_never_returned(free):
    emb = GeminiEmbeddings(client=gemini_client(embed_handler([], dim=3072)), pacer=EmbeddingPacer(0, 0))
    with pytest.raises(ProviderError, match="3072-dimension"):
        emb.embed_texts(["x"])
    short = GeminiEmbeddings(client=gemini_client(lambda r: httpx.Response(200, json={"embeddings": []})),
                             pacer=EmbeddingPacer(0, 0))
    with pytest.raises(ProviderError, match="unexpected length"):
        short.embed_query("x")


def test_embedding_waits_as_long_as_google_asks_then_succeeds(free, no_sleep):
    ok, state = embed_handler([]), {"n": 0}

    def handler(request):
        state["n"] += 1
        return rate_limit(retry="37s") if state["n"] == 1 else ok(request)

    emb = GeminiEmbeddings(client=gemini_client(handler), pacer=EmbeddingPacer(0, 0))
    assert len(emb.embed_texts(["x"])) == 1 and state["n"] == 2 and no_sleep == [37.0]


def test_query_does_not_retry_when_the_required_wait_is_long(free, no_sleep):
    calls = []
    emb = GeminiEmbeddings(client=gemini_client(lambda r: calls.append(r) or rate_limit(retry="37s")),
                           pacer=EmbeddingPacer(0, 0))
    with pytest.raises(ProviderError) as exc:
        emb.embed_query("x")
    assert exc.value.retryable and len(calls) == 1 and no_sleep == []


def test_daily_quota_is_not_retried_and_message_is_safe(free, no_sleep):
    calls = []
    handler = lambda r: calls.append(r) or rate_limit("EmbedContentRequestsPerDayPerProjectPerModel-FreeTier")  # noqa: E731
    emb = GeminiEmbeddings(client=gemini_client(handler), pacer=EmbeddingPacer(0, 0))
    with pytest.raises(ProviderError) as exc:
        emb.embed_texts(["x"])
    assert not exc.value.retryable and len(calls) == 1
    assert "daily quota" in exc.value.message and "secret-project" not in exc.value.message


def test_embedding_retries_are_bounded(free, no_sleep):
    calls = []
    emb = GeminiEmbeddings(client=gemini_client(lambda r: calls.append(r) or httpx.Response(503, text="x")),
                           pacer=EmbeddingPacer(0, 0))
    with pytest.raises(ProviderError) as exc:
        emb.embed_texts(["x"])
    assert exc.value.retryable and len(calls) == get_settings().gemini_embedding_max_retries + 1
    assert no_sleep[-1] > no_sleep[0]  # exponential backoff


@pytest.mark.parametrize(
    ("status", "payload", "retryable", "word"),
    [(401, {}, False, "invalid"), (403, {}, False, "invalid"),
     (400, {"error": {"details": [{"reason": "API_KEY_INVALID"}]}}, False, "invalid"),
     (400, {"error": {"status": "FAILED_PRECONDITION"}}, False, "region"),
     (400, {}, False, "rejected"), (404, {}, False, "not found"), (429, {}, True, "rate limit"),
     (429, {"error": {"message": "Quota exceeded, limit: 0, model: x"}}, False, "no quota"),
     (500, {}, True, "unavailable"), (504, {}, True, "in time")],
)
def test_gemini_error_classification(status, payload, retryable, word):
    got_retryable, message = classify_gemini_error(gemini_service.GeminiAPIError(status, payload))
    assert got_retryable is retryable and word in message


def test_gemini_transport_errors_and_retry_delay():
    assert classify_gemini_error(httpx.ReadTimeout("t"))[0] is True
    assert classify_gemini_error(RuntimeError("?"))[0] is False
    err = gemini_service.GeminiAPIError.from_response(rate_limit(retry="1.5s"))
    assert gemini_retry_delay(err) == 1.5 and gemini_retry_delay(RuntimeError()) is None


def test_pacer_waits_for_the_window_and_never_delays_queries():
    now, waits = [0.0], []

    def sleep(seconds):
        waits.append(seconds)
        now[0] += seconds

    pacer = EmbeddingPacer(10, 0, clock=lambda: now[0], sleep=sleep)
    pacer.acquire(10, 1)
    pacer.acquire(1, 1, wait=False)
    assert waits == []
    pacer.acquire(5, 1)
    assert waits == [60.0]
    tokens = EmbeddingPacer(0, 100, clock=lambda: now[0], sleep=sleep)
    tokens.acquire(1, 500)  # larger than the budget: admitted into an empty window
    tokens.acquire(1, 1)
    assert waits == [60.0, 60.0]


def test_batches_respect_the_token_budget(free):
    emb = GeminiEmbeddings(client=gemini_client(embed_handler([])), pacer=EmbeddingPacer(90, 2100))
    texts = ["x" * 4000] * 5  # about 1008 tokens each
    batches = emb._batches(texts)
    assert [len(b) for b in batches] == [2, 2, 1]


# ------------------------------------------------------------------ Gemini chat streaming


def sse_body(*chunks: str, finish: str | None = "STOP") -> bytes:
    frames = [{"candidates": [{"content": {"parts": [{"text": c}], "role": "model"}}]} for c in chunks]
    if finish:
        frames.append({"candidates": [{"content": {"parts": []}, "finishReason": finish}]})
    return "".join(f"data: {json.dumps(f)}\r\n\r\n" for f in frames).encode()


def chat_with(handler) -> GeminiChat:
    return GeminiChat(transport=httpx.MockTransport(handler))


def collect(llm, messages=None) -> list[str]:
    async def run():
        return [d async for d in llm.stream(messages or [{"role": "user", "content": "hi"}])]

    return asyncio.run(run())


def test_free_chat_streams_and_converts_messages(free, forbid_openai):
    calls = []

    def handler(request):
        calls.append(request)
        thought = {"candidates": [{"content": {"parts": [{"text": "hidden", "thought": True}]}}]}
        return httpx.Response(200, content=f"data: {json.dumps(thought)}\n\n".encode() + sse_body("Hel", "lo [1]"))

    messages = [{"role": "system", "content": "rules"}, {"role": "user", "content": "q1"},
                {"role": "assistant", "content": "a1"}, {"role": "user", "content": "q2"},
                {"role": "user", "content": "q3"}]
    llm = chat_with(handler)
    assert collect(llm, messages) == ["Hel", "lo [1]"]
    assert collect(llm) == ["Hel", "lo [1]"]  # a second event loop works with the cached provider
    body = json.loads(calls[0].content)
    assert body["systemInstruction"] == {"parts": [{"text": "rules"}]}
    assert [c["role"] for c in body["contents"]] == ["user", "model", "user"]
    assert [p["text"] for p in body["contents"][-1]["parts"]] == ["q2", "q3"]
    assert body["generationConfig"] == {"maxOutputTokens": get_settings().chat_max_output_tokens,
                                        "thinkingConfig": {"thinkingLevel": "minimal"}}
    url = calls[0].url
    assert url.host == "generativelanguage.googleapis.com" and url.params["alt"] == "sse" and KEY not in str(url)


def test_chat_retries_before_first_token(free, no_sleep):
    state = {"n": 0}

    def handler(request):
        state["n"] += 1
        if state["n"] == 1:
            raise httpx.ConnectTimeout("t")
        return rate_limit(retry="2s") if state["n"] == 2 else httpx.Response(200, content=sse_body("ok"))

    assert collect(chat_with(handler)) == ["ok"] and state["n"] == 3 and no_sleep[-1] >= 2.0


@pytest.mark.parametrize(
    ("response", "retryable", "expected_calls"),
    [(lambda: httpx.Response(403, json={}), False, 1), (lambda: rate_limit(retry="50s"), True, 1),
     (lambda: httpx.Response(503, json={}), True, 3),
     (lambda: httpx.Response(200, content=b'data: {"promptFeedback": {"blockReason": "SAFETY"}}\n\n'), False, 1),
     (lambda: httpx.Response(200, content=sse_body(finish="SAFETY")), False, 1)],
)
def test_chat_failures_become_safe_provider_errors(free, no_sleep, response, retryable, expected_calls):
    calls = []
    with pytest.raises(ProviderError) as exc:
        collect(chat_with(lambda r: calls.append(r) or response()))
    assert exc.value.provider == "gemini" and exc.value.retryable is retryable and len(calls) == expected_calls


@pytest.mark.parametrize("tail", [b"", b'data: {"error": {"code": 503, "message": "x"}}\n\n'])
def test_chat_never_retries_after_text_was_sent(free, no_sleep, tail):
    calls, got = [], []
    llm = chat_with(lambda r: calls.append(r) or httpx.Response(200, content=sse_body("part", finish=None) + tail))

    async def run():
        async for delta in llm.stream([{"role": "user", "content": "q"}]):
            got.append(delta)

    with pytest.raises(ProviderError):
        asyncio.run(run())
    assert got == ["part"] and len(calls) == 1


def test_judge_parses_json_and_tolerates_garbage(free, forbid_openai):
    def reply(text):
        return lambda r: httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": text}]},
                                                                  "finishReason": "STOP"}]})

    assert GeminiJudge(client=gemini_client(reply('{"score": 4}'))).judge("s", "u") == {"score": 4}
    assert GeminiJudge(client=gemini_client(reply("not json"))).judge("s", "u") == {}


def test_gemini_keys_are_redacted_from_logs():
    for secret in ("AIza" + "B" * 35, "AQ." + "c" * 40):
        assert secret not in redact(f"failed with {secret}")


def test_startup_log_names_the_provider_but_never_the_key(free, caplog):
    from app.core.config import log_ai_selection

    with caplog.at_level(logging.INFO, logger="oryn.config"):
        log_ai_selection(get_settings())
    record = next(r for r in caplog.records if r.getMessage() == "ai_service_selected")
    assert record.service == "free" and KEY not in str(record.__dict__)


# ------------------------------------------------------------------ whole application in free mode


class MockGemini:
    """Routes real adapter requests to canned Gemini responses and records every URL."""

    def __init__(self):
        self.urls: list[str] = []
        self.chat_status = 200

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.urls.append(str(request.url))
        path = request.url.path
        if path.endswith(":batchEmbedContents"):
            return embed_handler([])(request)
        if path.endswith(":streamGenerateContent"):
            if self.chat_status != 200:
                return rate_limit(retry="50s")
            return httpx.Response(200, content=sse_body("Refunds take ", "14 days [1]."))
        verdict = '{"total_claims": 2, "supported_claims": 2, "score": 5}'
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": verdict}]},
                                                         "finishReason": "STOP"}]})


@pytest.fixture
def free_app(client, make_user, providers, free, forbid_openai):
    api = MockGemini()
    embedding_service.set_embedder(GeminiEmbeddings(client=gemini_client(api), pacer=EmbeddingPacer(0, 0)))
    llm_service.set_llm(GeminiChat(transport=httpx.MockTransport(api)))
    user = make_user("Free")
    return client, user, personal_workspace(client, user["headers"]), api, providers


def upload(client, user, ws, name="policy.txt", data=b"Refund policy: request a refund within 14 days."):
    r = client.post(f"/api/v1/workspaces/{ws}/documents", headers=user["headers"],
                    files=[("files", (name, io.BytesIO(data), "text/plain"))])
    assert r.json()["results"][0]["accepted"], r.text
    return r.json()["results"][0]["document"]["id"]


def ask(client, user, ws, message="What is the refund policy?"):
    r = client.post(f"/api/v1/workspaces/{ws}/chat/stream", headers=user["headers"], json={"message": message})
    return [(f.split("\n")[0][7:], json.loads(f.split("\n")[1][6:])) for f in r.text.strip().split("\n\n")]


def test_free_mode_ingestion_chat_and_evaluation_end_to_end(free_app, db):
    client, user, ws, api, providers = free_app
    upload(client, user, ws)
    assert run_worker() == ["ready"]
    doc = db.execute(select(Document)).scalar_one()
    assert doc.embedding_profile == get_settings().embedding_profile
    assert providers.store.count(get_settings().namespace_for(ws)) == 1
    assert providers.store.count(f"ws-{ws}") == 0  # nothing in the OpenAI namespace

    events = ask(client, user, ws)
    names = [e for e, _ in events]
    assert names[-1] == "done" and "sources" in names
    assert "".join(d["text"] for e, d in events if e == "token") == "Refunds take 14 days [1]."

    evaluation_service.set_judge(GeminiJudge(client=gemini_client(api)))
    started = client.post(f"/api/v1/workspaces/{ws}/evaluations", headers=user["headers"], json={
        "dataset": {"name": "d", "samples": [{"question": "What is the refund policy?"}]}, "judge": True})
    assert started.status_code == 202, started.text
    run = client.get(f"/api/v1/workspaces/{ws}/evaluations/{started.json()['id']}", headers=user["headers"]).json()
    assert run["status"] == "completed" and run["metrics"]["faithfulness"]["mean"] == 1.0, run
    assert api.urls and all(u.startswith(gemini_service.BASE_URL) for u in api.urls)


def test_free_mode_rate_limit_reaches_the_sse_error_event(free_app):
    client, user, ws, api, _ = free_app
    upload(client, user, ws)
    run_worker()
    api.chat_status = 429
    event, data = ask(client, user, ws)[-1]
    assert event == "error" and data["code"] == "provider_error" and data["retryable"] is True
    assert "rate limit" in data["message"] and "secret-project" not in data["message"]


def test_switching_models_blocks_chat_until_reindexed_and_keeps_old_vectors(free_app, db, monkeypatch, capsys):
    from app.cli import main as cli
    from app.services.llm_service import set_llm
    from tests.fakes import FakeEmbedder

    client, user, ws, api, providers = free_app
    gemini_embedder, gemini_llm = embedding_service.get_embedder(), llm_service.get_llm()

    # 1. Index in paid mode (the fake stands in for OpenAI), then make the row look pre-migration.
    use_service(monkeypatch, "paid")
    embedding_service.set_embedder(FakeEmbedder())
    set_llm(providers.llm)
    doc_id = upload(client, user, ws)
    run_worker()
    doc = db.execute(select(Document)).scalar_one()
    doc.embedding_profile, doc.vector_profiles = None, ["openai:legacy"]
    db.commit()
    old_ns = f"ws-{ws}"
    assert providers.store.count(old_ns) == 1

    # 2. Switch to free: chat must refuse instead of searching incompatible vectors.
    use_service(monkeypatch, "free")
    embedding_service.set_embedder(gemini_embedder)
    set_llm(gemini_llm)
    event, data = ask(client, user, ws)[-1]
    assert event == "error" and data["code"] == "reindex_required"
    assert api.urls == []  # no embedding or chat call was made

    # 3. Dry run changes nothing; --apply queues; the old vectors survive.
    assert cli(["reindex-embeddings"]) == 0 and "Dry run" in capsys.readouterr().out
    db.expire_all()
    assert db.execute(select(Document.status)).scalar_one() == DocumentStatus.ready
    assert cli(["reindex-embeddings", "--apply"]) == 0
    assert run_worker() == ["ready"]
    new_ns = get_settings().namespace_for(ws)
    assert providers.store.count(old_ns) == 1 and providers.store.count(new_ns) == 1
    assert ask(client, user, ws)[-1][0] == "done"
    db.expire_all()
    doc = db.execute(select(Document)).scalar_one()
    assert set(doc.vector_profiles) == {"openai:legacy", get_settings().embedding_profile}

    # 4. A user-initiated delete removes the document's vectors from every namespace.
    r = client.delete(f"/api/v1/workspaces/{ws}/documents/{doc_id}", headers=user["headers"])
    assert r.status_code == 204
    assert providers.store.count(old_ns) == 0 and providers.store.count(new_ns) == 0


def test_reindex_skips_documents_whose_original_file_is_missing(free_app, db, capsys):
    from app.cli import main as cli

    client, user, ws, _, providers = free_app
    upload(client, user, ws)
    run_worker()
    doc = db.execute(select(Document)).scalar_one()
    doc.embedding_profile = "openai:text-embedding-3-small:1536"
    db.commit()
    providers.storage.delete(doc.storage_key)
    assert cli(["reindex-embeddings", "--apply"]) == 0
    assert "missing files: 1" in capsys.readouterr().out
    db.expire_all()
    assert db.execute(select(Document.status)).scalar_one() == DocumentStatus.ready


def test_workspace_deletion_clears_every_embedding_namespace(free_app, db):
    client, user, _, _, providers = free_app
    ws = client.post("/api/v1/workspaces", json={"name": "Temp"}, headers=user["headers"]).json()["id"]
    upload(client, user, ws)
    run_worker()
    doc = db.execute(select(Document)).scalar_one()
    doc.vector_profiles = [*doc.vector_profiles, "openai:legacy"]
    db.commit()
    providers.store.namespaces[f"ws-{ws}"] = dict(providers.store.namespaces[get_settings().namespace_for(ws)])
    r = client.delete(f"/api/v1/workspaces/{ws}", headers=user["headers"])
    assert r.status_code in (200, 204), r.text
    assert not any(ws in name for name in providers.store.namespaces)
