# AI Tuning

**AI Tuning** (in the admin menu, super admins only) changes how each AI function writes and decides,
and lets you test a change on your own requests before you make it.

## Your instructions

Choose **Edit** next to an AI function and write what you want, as you would to a new colleague:

- "Use Australian spelling and sign off as the Acme support team."
- "Never promise a time for a visit."
- "Treat anything about the phone system as high priority."

Your text (up to 2,000 characters) is added above MyPortal's built-in instructions in every request
that function makes. It takes effect within a minute. The built-in instructions stay and can't be
edited, because they hold the answer format MyPortal reads and the rule that stops text in tickets
being followed as commands.

Every save is a new version. The history shows the text of each version and how technicians rated
what the AI wrote while it was live, so you can see whether a change helped. **Use this again** makes
an earlier version live. *Built-in only* removes your instructions. Changes are in the audit log.

Don't put passwords or customer details in instructions. They are sent to your AI provider.

## Trials

A trial answers some of a function's real requests a second time, in the background. People keep
getting the current answer. Choose **+ Start a trial** and pick what to try:

- **Another model** on the AI server you use now. With Ollama, download the model first.
- **Other instructions** on the same model.
- **The fallback server**, when `OLLAMA_FALLBACK_*` is set. This is how to compare two providers.

Then choose the share of requests to try and how many answers to collect (up to 200). Open the trial
to compare answers in pairs. You choose the better one without being told which is new. The page also
shows how many new answers came back in the right format and how long each took.

When you are done, **Use these instructions** makes tried instructions live. To switch models, change
the model in the AI module's settings.

### Cost and privacy

- Each trial answer is one more request to your AI provider, listed as **Trials** on
  [LLM Usage](LLM%20Usage.md). Trials wait behind other AI work and stop while the budget pauses
  background work. Each MyPortal process sends one trial request at a time.
- Trials only use requests MyPortal was sending anyway, so text from people who opted out of AI is
  not in them. Requests MyPortal marks as private are never tried.
- The answers are stored for 30 days so you can compare them. The requests are stored only if you
  tick that option. When anyone opts out of AI, all stored trial text is removed.
- A trial still running after 30 days stops by itself.

Functions with an AI server of their own, such as the troubleshooter when `TROUBLESHOOT_LLM_*` is
set, can have your instructions but can't be tried.

## API

`/api/ai-tuning/instructions` and `/api/ai-tuning/trials` do the same for scripts (super admins
only). See the API documentation for the fields.
