# Help while writing a request

When a customer opens **Tickets → New ticket** and starts typing, MyPortal lists
articles and their own resolved tickets that look alike. With the AI module on
(Administration → Modules → Ollama) the form also shows **Check for an answer**.

It sends one AI request only when the customer presses it, and can return:

- **An answer** with links to the knowledge base articles it came from. An
  answer that names no article is not shown. Articles, and parts of articles,
  the customer can't open are never used. Resolved tickets are never read.
- **The right form** when there is a custom form or service catalog request
  made for this. Only forms the customer can use are offered.
- **Missing details** as up to three questions, such as which computer it is.
  *Add these to my description* puts them in the text to be answered.

The customer can always send the request without using it. People who have opted
out of AI don't see the button. Requests appear in LLM Usage as *Help while
writing a request*.
