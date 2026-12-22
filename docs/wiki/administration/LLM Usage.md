# LLM Usage

**Administration → Automation & AI → LLM Usage** (`/admin/llm-usage`, super
admins only) shows how much MyPortal uses its LLM providers.

## What the page shows

- **Date range** – pick a *From* and *To* day (inclusive, UTC) or use the
  *Last 7 / 30 / 90 days* shortcuts. The default is the last 7 days.
- **Totals** – requests, input tokens, output tokens, total tokens and failed
  requests in the range.
- **Tokens per day** – stacked input/output bars, with the daily figures in an
  expandable table.
- **Token share by MyPortal function** – every MyPortal function that calls the
  LLM (ticket AI summaries, tags, insights, reply suggestions, the Agent, AI
  automation actions, knowledge base search, call summaries, RAG embeddings and
  so on), with the distinct model(s) it used in the selected range, its requests,
  tokens and percentage of total tokens. Missing model names show as *Not reported*. Functions
  that did not run in the range are listed with 0%.
  Click a function's **failed** count to open its corresponding webhook calls
  for the same UTC date range. Inspect each call's attempts, errors and response,
  or retry it from the webhook monitor. Calls that later succeed after a retry
  still appear in this view because the original LLM request failed. Search,
  queue state and history-window controls can further narrow the results.
- **Usage by model** – the same totals per provider and model.

- **Model routing** – the model each tier runs on and the fallback provider,
  if one is set. See *Model tiers and fallback* below.
- **Model tier** column – choose *Fast*, *Standard* or *Reasoning* for each
  function and click **Save**. The default tier is marked *(default)*.

## Model tiers and fallback

Every function that uses the shared AI module (Administration → Modules →
Ollama) runs on a tier:

| Tier | Use | Model |
|---|---|---|
| Fast | Short structured jobs: ticket and article tags, classification, renaming, link checks | `OLLAMA_FAST_MODEL` |
| Standard | Everyday writing: summaries, replies, insights, the Agent | `OLLAMA_MODEL` |
| Reasoning | Longer analysis: report queries | `OLLAMA_REASONING_MODEL` |

A tier with no model of its own uses `OLLAMA_MODEL`, so nothing changes until a
tier model is set. A model named by the caller (for example
`REPORT_QUERY_BUILDER_MODEL`) still wins. The AI troubleshooter, health checks,
minidump analysis, RMM findings and the Marketing Assistant use the
troubleshooter AI settings (`TROUBLESHOOT_LLM_*`) and show *Uses the
troubleshooter AI settings* instead of a tier. Embeddings and speech
transcription show *Not a chat model*.

Set `OLLAMA_FALLBACK_PROVIDER`, `OLLAMA_FALLBACK_BASE_URL`,
`OLLAMA_FALLBACK_MODEL` and `OLLAMA_FALLBACK_API_KEY` to name a backup
provider. When a request to the main provider fails it is sent once to the
fallback. A streamed answer that has already started showing is not retried.
Both attempts appear in the webhook monitor and in the usage figures.

### Context size (Ollama)

Ollama silently drops the start of a prompt that does not fit its context
window, which is where the instructions are. MyPortal therefore asks for a
window that fits each prompt: 8,192, 16,384 or 32,768 tokens. A prompt that may
still not fit is written to the application log.

| Setting | Effect |
|---|---|
| `OLLAMA_NUM_CTX` | Fixed size for every request; `0` leaves it to the Ollama server |
| `OLLAMA_FAST_NUM_CTX`, `OLLAMA_REASONING_NUM_CTX` | Fixed size for one tier |
| `OLLAMA_NUM_CTX_MAX` | Largest size chosen automatically (default 32768) |

A larger window uses more graphics memory. If the model fails to load or slows
down, lower `OLLAMA_NUM_CTX_MAX`.

Tier choices are audited (`llm_usage.tier.update`) and available through the
API: `GET /api/admin/llm-usage/tiers` and
`PUT /api/admin/llm-usage/tiers/{feature}` with `{"tier": "fast"}`.

The same data is available as JSON from `GET /api/admin/llm-usage?start=YYYY-MM-DD&end=YYYY-MM-DD`.

## How usage is recorded

Each request sent through the Ollama module (Ollama, OpenAI and llama.cpp
providers), the Matrix chat waiting assistant and the RAG embedding provider
writes one row to `llm_usage_events`. Only metadata is stored: the MyPortal
function, provider, model, status, token counts, duration and the related
webhook monitor event. Prompts and responses are never stored.

Token counts come from the provider response (`prompt_eval_count`/`eval_count`
for Ollama, `usage` for OpenAI-compatible APIs). When a provider does not report
usage, tokens are estimated at roughly four characters per token and the page
says how many requests were estimated. Failed requests are recorded with zero
tokens.

Speech transcription (WhisperX or whisper.cpp) is listed as **Speech
transcription**. One row is written per transcribed call recording, ticket
voicemail transcription run and voice monitor call, with the engine as the
provider and model. Speech services do not report tokens, so input tokens are 0
and output tokens are estimated from the transcript text.

Usage is recorded from the time this feature is installed; earlier requests are
not backfilled.

Known functions include RMM script summaries, reporting queries and RAG
relationship workers. Newly added callers retain their application function
name until a friendly label is registered, including when dispatched to a
background task. They are never grouped into an “Other” function.

Historical requests recorded without a caller cannot be reliably reassigned.
Their request and token counts remain in the totals and are explained in a
separate note rather than listed as a function. Older requests may also lack a
webhook link, and webhook retention rules may have removed the associated
calls; these cases show no retained webhook calls in the drilldown.

## Disabling

Add `llm_usage` to `DISABLED_FEATURE_PACKS` to hide the page and API. Usage is
still recorded so the history is complete if the page is re-enabled.
