# AI Search

The Agent, new-ticket suggestions, ticket relationships and knowledge base search all
use one search index. This page explains how to make its results better.

## How a search works

1. A follow-up question ("And on Windows?") is first rewritten as a complete question.
   This uses the *Fast* model and appears as *Agent follow-up questions* on the LLM
   Usage page.
2. Each indexed passage is scored by meaning, by shared words and by exact names or
   numbers.
3. The person's access is checked against the live record. Internal ticket notes are
   only searchable by super admins.
4. Optionally, a reranking model puts the best results first.

Knowledge base sections and `<kb-if>` blocks limited to one company are not part of
the shared index. The knowledge base's own search still finds them by word for the
people allowed to read them.

## Use an embedding model

By default MyPortal compares words only (`RAG_EMBEDDING_PROVIDER=lexical`). It needs no
setup, but "Wi-Fi drops out" does not find "wireless disconnects". An embedding model
finds text by meaning and is the biggest single improvement you can make.

With Ollama:

```bash
ollama pull nomic-embed-text
```

Then set these values in `.env` and restart MyPortal:

```ini
RAG_EMBEDDING_PROVIDER=ollama
RAG_EMBEDDING_MODEL=nomic-embed-text
RAG_EMBEDDING_BASE_URL=http://127.0.0.1:11434
RAG_EMBEDDING_DIMENSIONS=768
RAG_EMBEDDING_QUERY_PREFIX="search_query: "
RAG_EMBEDDING_DOCUMENT_PREFIX="search_document: "
```

Keep the quotes: the space after the colon is part of the value. Check the model's own
page for its prefixes and dimensions. For llama.cpp or an OpenAI-style server, use
`RAG_EMBEDDING_PROVIDER=openai_compatible`.

Changing the provider, model, dimensions or document prefix starts a new index. The
Agent finds little until a full index run finishes, so start one straight away and
make the change outside business hours.

Once an embedding model is in use, knowledge base search also returns articles that
share no words with the search. Raise `RAG_KB_MIN_SIMILARITY` (default `0.55`) if
unrelated articles appear, or lower it if good ones are missing. Searches by visitors
who are not signed in, and by people who opted out of AI, only match words.

## Rerank the results

A reranking model reads the question and each result together, which orders them better
than scores alone. It adds a short delay to each question.

```ini
RERANK_ENABLED=true
RAG_RERANK_PROVIDER=rerank
RAG_RERANK_MODEL=bge-reranker-v2-m3
RAG_RERANK_BASE_URL=http://127.0.0.1:8081
```

`rerank` calls `/v1/rerank`, which llama.cpp (`--reranking`), Jina and Cohere-compatible
servers provide. `RAG_RERANK_PROVIDER=chat` asks a chat model instead and is slower. If
the reranker is unavailable the original order is kept. Its use appears as *Search
result reranking* on the LLM Usage page.

## Add your own synonyms

Search uses the groups under **Tickets → Actions → AI tag synonyms**. For example, add
`cmos battery`, `rtc battery` and `cr2032` as one group and a search for any of them
finds the others. MyPortal no longer has built-in synonyms.

## Large indexes

MariaDB 11.7 or later provides a vector index, and MyPortal uses it automatically.
Without one, every passage is scored in Python. The first search after a restart
prepares the passages; later searches reuse them.

## Sources in answers

The Agent may only cite records it was given. Any other citation is taken out as
the answer appears, and the page says so. If every citation was invented the
answer is replaced with a message asking the person to try again. An answer that
names no source is shown with a note to check it first.

## See whether AI helps

**Administration → AI Quality → Results** counts what people did with AI
suggestions in the last 30 days: triage suggestions applied, drafted replies
sent as written, changed or dropped, and answers that solved a problem before a
ticket was raised. A drafted reply is compared with the public reply the same
person sends within 24 hours. Only counts are kept.
