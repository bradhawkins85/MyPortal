# Writing replies with AI

The **Add a reply** card on a ticket can draft a reply, tidy up one you wrote and
translate. Nothing is sent until you post the reply. It needs the shared AI
module (Administration → Modules → Ollama) and is hidden for tickets whose
requester opted out of AI.

## Draft a reply

Choose what the reply should do and a tone, then **Draft reply**:

| Choice | What you get |
|---|---|
| Answer the customer | An answer to their latest message, using a linked known fix when there is one |
| Say we're working on it | What has happened so far, without promising a time |
| Ask for missing details | One to three questions, with how to find each answer |
| Say it's fixed | What was done, and a request to confirm |
| Follow up on no reply | A polite reminder of what is still outstanding |

The AI reads the ticket and its latest public messages. It never sees internal
notes here, because the draft is written to the customer. When a linked ticket
or article was used, it is listed under the buttons.

## Improve my text

Works on what is in the editor: **Make it clearer**, **Make it shorter**, **Fix
spelling and grammar** or **Translate** into another language. **Undo** brings
your version back. Formatting becomes plain paragraphs; text with pictures or
tables is left alone.

**Translate to English** under a customer's message shows the translation below
it. The message itself is not changed.

Usage appears on LLM Usage as *Ticket reply suggestions* and *Rewriting and
translation*.
