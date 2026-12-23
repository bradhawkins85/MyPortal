# Long tickets and attached files

## Long tickets

An AI summary is written from a ticket's latest replies. On a ticket with more
than about 18 replies, MyPortal first keeps short notes on the older ones: what
is wrong, what was tried, decisions, promises and dates. The summary, tags and
the AI reports on a ticket then use the notes together with the latest replies.

The notes are extended after every six or so replies, not written again each
time. They are rewritten from the start when an older reply is edited or
deleted, or its writer opts out of AI. They can include internal notes, so they
are never used for text meant for the customer.

## Screenshots and documents

A super admin can turn on **Read screenshots and documents on tickets** under
**AI Insights → What the AI does by itself**. Each file is read once, and its
error messages and other details are used for the ticket's summary and tags and
for the AI reports on the ticket.

- Images (JPG, PNG, GIF, WebP) go to the AI, which must be able to read images.
  Images under 12 kB are taken for logos and left out.
- PDF, Word, text, CSV and log files are reduced to their text by MyPortal.
- Up to four new files are read each time the summary is refreshed.
- Files marked *Restricted*, and files from people who opted out of AI, are
  never read.

Usage appears in LLM Usage as *Notes on long tickets* and *Files on tickets*.
