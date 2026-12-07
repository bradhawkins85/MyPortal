# Custom LLM Prompt Action

The **Custom LLM Prompt** automation action (`ai-custom-prompt`) lets an
administrator tell the configured LLM (the Ollama module: Ollama, OpenAI or
llama.cpp) what to do with a ticket in their own words, for example:

- summarise the problem and what has been tried so far,
- extract product names and model numbers,
- list identified safety, security or compliance issues,
- pull out outstanding actions, affected users or devices,
- assess requester sentiment,
- draft a resolution summary for a technician to review,
- describe attached screenshots or photos, or extract details from attached
  PDFs, Word documents and text files.

The answer is posted to the ticket as an **internal note**. Model output never
reaches the requester directly, and requesters who opted out of AI processing
are skipped like every other AI ticket action.

## Payload

| Field | Required | Description |
| --- | --- | --- |
| `ticket_id` | No | Ticket to process. Defaults to the triggering ticket (`{{ticket.id}}`). |
| `instructions` | Yes | What the AI should do with the ticket (up to 4000 characters). |
| `desired_outcome` | No | What a good answer looks like: length, tone, one item per product, "empty list when none", and so on. |
| `response_format` | No | `text` (default) for a written answer, `list` for one item per finding, posted as a bullet list, or `choice` to pick exactly one of `choices`. |
| `choices` | For `choice` | 2–20 comma-separated answers (each up to 100 characters), e.g. `Billing, Outage, Other`. The AI must return one of them, plus a one-sentence reason. |
| `conversation` | No | `public` (default) includes public replies, `internal` includes only internal notes, `all` includes public replies and internal notes, `none` sends only the ticket subject and description. Automation entries are never included. |
| `history_limit` | No | Number of most recent replies to include, 1–50 (default 10). |
| `include_attachments` | No | Ticket attachments to send to the AI: a single file name (`error.png`), or a comma-separated list of file extensions (`jpg, pdf, txt`). `*` sends every attachment. Leave empty to send no files. |
| `attachment_limit` | No | Most matching attachments to send, 1–20 (default 5). The most recent files are sent first. |
| `attachment_window` | No | `all` (default) sends any matching file, `new` only files this prompt has not already processed on the ticket, `today` only files uploaded today in the portal time zone. |
| `note_title` | No | Heading for the internal note (default "AI response"). |
| `model` | No | Overrides the Ollama module's model for this action. |

The automation editor's payload samples include ready-made prompts for each of
the examples above.

```json
{
  "ticket_id": "{{ ticket.id }}",
  "instructions": "Review the ticket for any physical, electrical or workplace safety hazards.",
  "desired_outcome": "One item per hazard. Return an empty list when no safety issue is described.",
  "response_format": "list",
  "conversation": "public",
  "note_title": "Safety issues identified"
}
```

## Attachments

When `include_attachments` is set, only the ticket attachments that match it
are sent; every other file stays on the ticket. File names and extensions are
matched without regard to letter case, and `jpg` also matches `.jpeg` files.

| File type | How the AI receives it |
| --- | --- |
| Images (`jpg`, `png`, `gif`, `webp`) | As images, resized to at most 1536 pixels on the longest side. The model must support vision (for example `llava` or `llama3.2-vision` on Ollama, or `gpt-4o` on OpenAI); use `model` to pick one for this action. |
| PDF (`pdf`) | The text of the first 50 pages. Scanned PDFs with no text layer have nothing to read. |
| Word (`docx`) | The text of paragraphs and tables. |
| Text (`txt`, `csv`, `tsv`, `log`, `md`, `json`) | The file's text. |

- The most recent matching files are read first, up to `attachment_limit`
  (default 5, at most 20). Files over 20 MB are skipped, and text is limited to 12,000 characters per file and 30,000 in
  total. Other file types (spreadsheets, archives, audio, video) are skipped.
- With `attachment_window` set to `new`, the portal remembers which files the
  prompt has processed on each ticket and sends only the others. A prompt is
  identified by its `instructions` and `include_attachments`, so changing
  either starts afresh, and two automations with the same prompt share the
  record. Files are recorded only after the AI answers successfully; files
  left out because of `attachment_limit` are sent on the next run, and files
  the AI cannot read are recorded so they are not reported again.
- With `attachment_window` set to `today`, "today" starts at midnight in the
  portal time zone (`CRON_TIMEZONE`).
- With `new` or `today`, when no matching file qualifies the action is
  skipped without calling the AI, so a trigger that fires on every reply does
  not post the same answer twice.
- File text is sent as untrusted records like the ticket itself, and the AI is
  told to treat text visible in an image as data, so instructions inside a
  file are not followed.
- `include_attachments` is not template-rendered, so ticket content cannot
  change which files are sent.
- The internal note ends with the names of the files that were read. The
  step's result lists them in `attachments_included`, and any matching file
  that was not read, with the reason, in `attachments_skipped`.

```json
{
  "ticket_id": "{{ ticket.id }}",
  "instructions": "Describe what each attached image shows, including any error message or dialog text.",
  "response_format": "list",
  "conversation": "none",
  "include_attachments": "jpg, png",
  "attachment_window": "new",
  "attachment_limit": 10,
  "note_title": "Attached images described"
}
```

## Behaviour

- The ticket subject, description, status, priority, category and the selected
  conversation history are sent as untrusted records, separate from your
  instructions. Instructions found inside ticket content are not followed.
- `instructions`, `desired_outcome`, `choices` and `include_attachments` are
  **not** template-rendered: a
  placeholder such as `{{ticket.description}}` is sent literally. Ticket data
  reaches the model only through the records above, so customer text cannot
  rewrite your instructions. Use `conversation` and `history_limit` to choose
  what the model sees.
- Conversation entries recorded by automations (automation audit notes and
  shipment-tracking updates, shown as *Automation* on the ticket timeline)
  are never sent to the model, and they do not count towards `history_limit`.
  This applies to every AI feature that reads a ticket, including AI summary.
- With `choice`, the note reads "Picked: *choice*" followed by the reason. A
  pick that isn't one of your `choices` (letter case and spacing aside) is
  rejected and recorded as an error, so a later step never branches on an
  unexpected value.
- The action's result is available to later steps when you give the step a
  result name: `{{vars.<name>.choice}}`, `{{vars.<name>.text}}` (the answer, or
  the reason for a choice) and `{{vars.<name>.items}}`. Text is HTML-escaped;
  `choice` is not. See
  [Passing results between automation steps](../administration/Automation%20Variables.md#passing-results-between-automation-steps).
- When the AI finds nothing (an empty answer or empty list), no note is posted
  and the action is recorded as skipped.
- Answers that are not valid JSON in the requested shape, longer than 8000
  characters, or lists of more than 100 items (or items longer than 500
  characters) are rejected and recorded as errors without posting a note.
- Usage is reported under **Custom LLM prompt** on the
  [LLM Usage](../administration/LLM%20Usage.md) page.
