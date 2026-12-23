# Find Anything

Press **Ctrl+K** (or **Cmd+K** on a Mac) on any page, or choose **Find anything** in the menu, and
start typing. Results are grouped as you type:

- **Pages** from your own menu.
- **Tickets**, by their words or their number. `#1204` goes straight to that ticket.
- **Knowledge base articles, devices and other records**, by their words. With an
  [embedding model](../administration/AI%20Search.md) set up, records that mean the same thing in
  other words are found too.

Use the up and down arrows to choose a result, **Enter** to open it and **Esc** to close.

You only see records you are allowed to open. Customers see the tickets they asked for or watch,
articles shared with them and devices they can manage. Technicians see every ticket. Super admins
search everything in the AI search index.

No AI writes these results, so there is no wait for an answer and no token cost. To ask a question
instead, technicians can choose *Ask a question instead* in the same box.

If AI is off, or you have opted out of AI, the box still finds pages and tickets by their words.
The same search is available to scripts with `GET /api/search/quick?q=…`.
