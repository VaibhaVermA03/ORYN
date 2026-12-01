# AI providers: `SERVICE=paid` / `SERVICE=free`

One backend variable selects the vendor for **chat and embeddings** (and the evaluation judge).

| | `SERVICE=paid` (default) | `SERVICE=free` |
|---|---|---|
| Chat | OpenAI `OPENAI_CHAT_MODEL` (`gpt-4o-mini`) | Gemini `GEMINI_CHAT_MODEL` (`gemini-3.5-flash-lite`) |
| Embeddings | OpenAI `OPENAI_EMBEDDING_MODEL` (`text-embedding-3-small`) | Gemini `GEMINI_EMBEDDING_MODEL` (`gemini-embedding-2`) |
| Key | `OPENAI_API_KEY` ([get one](https://platform.openai.com/api-keys)) | `GEMINI_API_KEY` ([get one](https://aistudio.google.com/apikey)) |
| Pinecone, Cohere | required | required |

The value is case-insensitive. Empty means `paid`; any other value stops startup. Only the selected AI key is needed.
There is no fallback between vendors.

**`SERVICE=free` does not make ORYN free.** It changes only the AI calls. Pinecone, Cohere, PostgreSQL and hosting have
their own plans. Check their current terms yourself (for example, whether your Cohere key is a trial key and what it permits).

## Gemini free tier: read before using it
Checked on 30 November 2026. Google can change any of this, and no model is guaranteed to stay free.

- **Billing decides whether it is free.** Use a key from a project with no active billing account. With billing enabled the
  same calls are paid.
- **Privacy.** On unpaid services Google may use prompts, uploaded content and responses to improve its products, and human
  reviewers may read them. The [terms](https://ai.google.dev/gemini-api/terms) say not to submit sensitive, confidential or
  personal information. In free mode ORYN sends **document chunks and questions**, so use public or dummy documents only.
- **Regions and users.** Apps offered to users in the EEA, Switzerland or the UK must use Paid Services. Users must be 18+.
- **Quotas.** Limits are per Google project and model (not per key), the daily count resets at midnight Pacific time, and Google
  does not guarantee them. Google's [rate-limit page](https://ai.google.dev/gemini-api/docs/rate-limits) publishes no free-tier
  numbers; see yours in [AI Studio](https://aistudio.google.com/rate-limit).
- **Embedding quota (third-party reports, not an official table):** about 100 requests/minute and 1,000/day for
  `gemini-embedding-2`, with **each text in a batch counted as a request**. If that applies to you, one day covers roughly
  1,000 chunks, shared with chat questions. A 30,000 tokens/minute figure has been reported for `gemini-embedding-001`;
  ORYN's default pacing (90 texts and 25,000 estimated tokens per minute) is deliberately cautious. At about 1,000 tokens
  per chunk, that is about 24 chunks per minute. Token counts are estimated as characters / 4, which can undercount
  non-English text.
- **Chat quota** varies by model and project. Check AI Studio.
- **Free-tier status of the chat model:** Google's pricing page confirmed free input for both embedding models and free
  input/output for `gemini-3.1-flash-lite`. The retrieved copy did not show a row for `gemini-3.5-flash-lite`; recent
  third-party guides list it as free. Confirm in AI Studio, or set `GEMINI_CHAT_MODEL=gemini-3.1-flash-lite`.

### Why these models
Both are on the Gemini API, so one key covers chat and embeddings. `gemini-3.5-flash-lite` is listed as stable and defaults to
minimal thinking. `gemini-embedding-2` returns 128-3072 dimensions (default 3072), normalises truncated vectors itself, and
accepts 8,192 input tokens. It has no `taskType`, so ORYN adds Google's text prefixes (`title: none | text: ...` for chunks,
`task: search result | query: ...` for questions). `gemini-embedding-001` is also supported (ORYN sends `taskType` and
normalises its vectors). The adapter uses the `generateContent` REST API, which Google calls legacy but still fully supports.

### Behaviour on errors
- Chat retries only **before the first token**, at most `GEMINI_MAX_RETRIES` times. If Google asks for more than 8 s, the
  error is returned immediately.
- Document batches honour Google's requested delay up to 65 s. If retries run out, normal ingestion retry applies (the whole
  document is embedded again, which uses quota again).
- An exhausted daily quota or a zero quota is not retried. The document is marked failed; retry it after the reset.
- Pacing is per process. Several workers or API instances share one Google quota but not one pacer.
- The single ingestion worker processes one document at a time, so a large file delays the ones behind it.
- A judged evaluation makes several calls per sample and can easily reach the free chat limit. Start with a few samples.

## Pinecone compatibility
Equal dimensions do **not** make two embedding models compatible. Vectors from OpenAI and Gemini (and from
`gemini-embedding-001` and `gemini-embedding-2`) live in different spaces. Pinecone accepts them if the size matches, but
search results would be meaningless. ORYN therefore does three things:

1. **Separate namespaces.** OpenAI keeps `ws-<workspace id>`, so existing vectors stay valid. Gemini uses
   `ws-<workspace id>--gemini-<model>-<dimensions>`.
2. **Per-document tracking.** Migration `0002` adds `documents.embedding_profile` (such as
   `gemini:gemini-embedding-2:1536`) and `vector_profiles`. Existing rows are treated as OpenAI.
3. **Chat guard.** If any *ready* document in a workspace belongs to another model, chat returns the `reindex_required` error
   instead of silently searching part of the knowledge base.

- **Same index?** Yes, with the default `EMBEDDING_DIMENSIONS=1536` and an existing 1536-dimension index. No rebuild.
- **Different dimension?** An index's dimension is fixed. Set a new `PINECONE_INDEX_NAME` and the new
  `EMBEDDING_DIMENSIONS`, then re-index. Keep the old index until you no longer need it. Note that deletes only reach the
  currently configured index, so after changing indexes, vectors of later-deleted documents remain in the old one until you
  delete it. A mismatch between index and setting is refused with an error.
- **Namespace limits.** Each workspace can use one namespace per embedding space. Check your Pinecone plan's limit.
- OpenAI models share the original namespace. After changing `OPENAI_EMBEDDING_MODEL` or its dimensions, re-index everything.
  Documents indexed before migration `0002` have no recorded model and are assumed to match the current OpenAI settings, so
  run `0002` and re-index **before** relying on a changed OpenAI model; the guard cannot detect that change for them.

## Switching modes
**Documents must be re-embedded** when the embedding model changes. PostgreSQL chunks and uploaded originals are enough; users
do not upload again.

1. Back up PostgreSQL. Stop the API and any separate worker.
2. `cd backend && alembic upgrade head` (needed once).
3. Set `SERVICE` and the matching key in `backend/.env`. Every process (API and worker) must use the same settings.
4. Preview, which changes nothing: `python -m app.cli reindex-embeddings`
5. Compare the chunk estimate with your daily quota.
6. Start the API (and worker).
7. Queue: `python -m app.cli reindex-embeddings --apply`. Options: `--workspace <id>`, `--limit N`, `--include-failed`.
   With `INGESTION_WORKER_MODE=off`, nothing is processed until a worker runs.
8. Watch the Knowledge Base until documents are **Ready**. The per-document re-index button also works.

While migrating:
- A workspace's chat stays blocked while any of its ready documents is still on the old model. With `--limit`, finish a whole
  workspace before expecting its chat to work.
- Queued documents are not searchable until they are ready again.
- If ingestion fails (for example, daily quota), the original file and old-model vectors are kept, but that document's chunks
  are removed (existing ORYN behaviour), so it is not searchable until it succeeds. After the reset, run
  `reindex-embeddings --include-failed --apply`.
- For large collections, use `--workspace` and a `--limit` that fits your quota.
- The command skips documents whose stored original is missing.

**Vectors are never deleted automatically by switching or re-indexing across vendors.** Re-indexing replaces a document's
vectors only in the namespace being written. When a user deletes a document or workspace, ORYN removes its vectors from every
recorded namespace in the configured index.

**Switching back** is the same procedure. Documents that were not re-indexed work immediately. Documents that were re-indexed
must be embedded again (for OpenAI, at a cost): chunk IDs change on re-indexing, so the older vectors cannot be reused. A
document that failed during a first free-mode attempt may not be picked up by the command after switching back; use its retry
button.

**Rolling back the code:** the migration only adds two columns, so old code can run with them. Old code does not know about
the Gemini namespaces, so first re-index back to OpenAI, and note that old code will not delete vectors from Gemini namespaces.

**Retrieval quality:** `MIN_RERANK_SCORE` applies to Cohere and is unaffected, but answers and dense retrieval differ between
models. Run your evaluation dataset in both modes before relying on free mode.
