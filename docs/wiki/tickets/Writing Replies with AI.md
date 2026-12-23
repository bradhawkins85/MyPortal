# Writing replies with AI

**Write with AI**, next to **Use canned response** on the **Add a reply** card,
opens a popup that drafts a reply or tidies up the one you wrote. You check and
edit the suggestion there, then **Accept** it into the reply box or **Decline**
it. Nothing is sent until you post the reply. It needs the shared AI module
(Administration → Modules → Ollama) and is hidden for tickets whose requester
opted out of AI.

## Draft a reply

Choose what the AI should do and a tone, then **Draft reply**. Accepting adds the
draft below anything already in the reply box.

| Choice | What you get |
|---|---|
| Answer the customer | An answer to their latest message, using a linked known fix when there is one |
| Say we're working on it | What has happened so far, without promising a time |
| Ask for missing details | One to three questions, with how to find each answer |
| Say it's fixed | What was done, and a request to confirm |
| Follow up on no reply | A polite reminder of what is still outstanding |

The AI reads the ticket and its latest public messages. It never sees internal
notes here, because the draft is written to the customer. When a linked ticket
or article was used, it is listed under the draft.

### Add your rough notes

Use **Your rough notes** to list what you did or found, in any shorthand:

```
restarted print spooler
driver was out of date, updated it
test page ok
```

The AI treats your notes as correct and writes them up as a proper reply,
together with what is already on the ticket. It is told to leave out passwords
and remarks meant for colleagues, but check the draft before you accept it.
Closing the popup keeps your notes until you accept a draft or leave the page.
They are not saved on the ticket.

## Improve my text

Works on what is already in the reply box: **Make it clearer**, **Make it
shorter**, **Fix spelling and grammar** or **Translate** into another language.
Accepting replaces your text; declining leaves it as it was. Formatting becomes
plain paragraphs, and text with pictures or tables is left alone.

## Translate an entry

Open the menu on any conversation entry and choose **Translate…**. In the popup:

1. Leave **From** on *Detect language*, or choose the language yourself.
2. Choose the language to translate **To** (English unless you change it).
3. Select **Translate**. The original and the translation appear side by side,
   with the language that was detected.

**Copy** puts the translation on your clipboard and **Add to reply** adds it to
the reply you are writing. The entry itself is not changed.

Usage appears on LLM Usage as *Ticket reply suggestions* and *Rewriting and
translation*.
