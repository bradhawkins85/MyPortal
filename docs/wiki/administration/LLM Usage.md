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

- **Model routing** – the model each tier and the fallback provider runs on,
  beside the environment variables that change it and their current values. See *Model tiers and fallback* below.
- **Model tier** column – choose *Fast*, *Standard*, *Reasoning* or *Image* for each
  function and click **Save**. The default tier is marked *(default)*.

## Model tiers and fallback

Every function that uses the shared AI module (Administration → Modules →
Ollama) runs on a tier:

| Tier | Use | Model |
|---|---|---|
| Fast | Short structured jobs: ticket and article tags, classification, renaming, link checks | `OLLAMA_FAST_MODEL` |
| Standard | Everyday writing: summaries, replies, insights, the Agent | `OLLAMA_MODEL` |
| Reasoning | Longer analysis: report queries | `OLLAMA_REASONING_MODEL` |
| Image | Any request that includes a screenshot or photo, such as *Files on tickets* and custom prompts with image attachments | `OLLAMA_IMAGE_MODEL` |

Requests that include images use the image tier whichever tier their function is
on, because many fast and reasoning models cannot read images. The same
function's text-only requests stay on its own tier. Set `OLLAMA_IMAGE_MODEL` to
a vision model, and restart MyPortal after changing any of these variables. The
one exception is *Files on tickets*, which only sends images: moving it to
another tier in the table sends its images there. PDF, Word and text files are
converted to text by MyPortal first, so they do not need the image model. A
failed image request also goes to the fallback model, so choose one that can
read images.

A tier with no model of its own uses `OLLAMA_MODEL`, so nothing changes until a
tier model is set. A model named by the caller (for example
`REPORT_QUERY_BUILDER_MODEL`) still wins. The AI troubleshooter, health checks,
minidump analysis, RMM findings and the Marketing Assistant default to the
reasoning tier. When they have an AI server of their own (`TROUBLESHOOT_LLM_*`,
`MATRIXBOT_AI_OLLAMA_*`, `FINDINGS_LLM_*` or `MARKETING_ASSISTANT_LLM_*`) they
use only that server, without the fallback provider, and show *Uses the
troubleshooter AI settings* instead of a tier. Embeddings and speech
transcription show *Not a chat model*.

Set `OLLAMA_FALLBACK_PROVIDER`, `OLLAMA_FALLBACK_BASE_URL`,
`OLLAMA_FALLBACK_MODEL` and `OLLAMA_FALLBACK_API_KEY` to name a backup
provider. When a request to the main provider fails it is sent once to the
fallback. A streamed answer that has already started showing is not retried.
Both attempts appear in the webhook monitor and in the usage figures.

Brief failures (the server is busy, restarting or limiting requests) are tried
again first: up to twice for background work and once when a person is waiting.
A request that ran out of time is not repeated.

### Providers

| `OLLAMA_PROVIDER` | Service | Key |
|---|---|---|
| `ollama` | A local Ollama server | None |
| `llamacpp` | A llama.cpp server | Optional `OPENAI_API_KEY` |
| `openai` | OpenAI, or a gateway that copies its API | `OPENAI_API_KEY` |
| `anthropic` | Claude | `ANTHROPIC_API_KEY` |

For Claude, set `OLLAMA_MODEL` to a Claude model; when it is still a local
model's name, `claude-opus-5-6` is used. Anthropic keeps requests to some models
(including this one) for 30 days, so check that suits your privacy policy. A
smaller model such as `claude-haiku-5-5` in `OLLAMA_FAST_MODEL` costs much less
for tags and triage. If Claude declines a request, Anthropic tries its suggested
alternative Claude model before MyPortal reports a failure. Instructions that
repeat between requests are cached, which lowers the cost.

If a server refuses an option such as a temperature or a JSON schema, MyPortal
sends the request again without it and leaves it out until the next restart.

### Speed

| Setting | Effect |
|---|---|
| `LLM_MAX_CONCURRENT` | Requests each MyPortal process sends at once (default 4, `0` for no limit). People waiting for an answer go before background work, which always leaves one place free |
| `OLLAMA_KEEP_ALIVE` | How long Ollama keeps the model loaded (default `30m`). A shorter time frees graphics memory sooner |
| `OLLAMA_REQUEST_TIMEOUT_SECONDS` | Longest wait for an answer (default 120) |
| `OLLAMA_FAST_TIMEOUT_SECONDS`, `OLLAMA_REASONING_TIMEOUT_SECONDS`, `OLLAMA_IMAGE_TIMEOUT_SECONDS` | The same for one tier (defaults 60, 300 and 300) |

### Context size (Ollama)

Ollama silently drops the start of a prompt that does not fit its context
window, which is where the instructions are. MyPortal therefore asks for a
window that fits each prompt: 8,192, 16,384 or 32,768 tokens. A prompt that may
still not fit is written to the application log.

| Setting | Effect |
|---|---|
| `OLLAMA_NUM_CTX` | Fixed size for every request; `0` leaves it to the Ollama server |
| `OLLAMA_FAST_NUM_CTX`, `OLLAMA_REASONING_NUM_CTX`, `OLLAMA_IMAGE_NUM_CTX` | Fixed size for one tier |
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

## Cost and budget

*Edit budget and prices* on the LLM Usage page turns token counts into money:

- **Prices** are per million tokens, from your provider's price list. Leave both
  empty for a model on your own server; it is then left out of the figures.
  A changed price also applies to past usage.
- **Monthly budget** covers a calendar month in UTC. Super admins get a
  notification once when spending reaches the alert level (80% unless changed)
  and once at the full budget. Spending is checked every 30 minutes.
- **Pause background AI work** stops summaries, tags, triage and other work
  nobody is waiting for once the budget is used up, until the next month or
  until the budget is raised. Answers people ask for still run. Skipped work is
  not repeated by itself afterwards.

*Average time* is how long successful requests took, including thinking; hover
over it for the slowest one. The figures come from the token counts MyPortal
records, so your provider's invoice can differ slightly.

The same settings are available at `GET` and `PUT /api/admin/llm-usage/costs`.
