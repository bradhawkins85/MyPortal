# Quote acceptance: design

Approved 30 December 2026. First of six features, built one at a time: quote acceptance, Microsoft 365
sign-in alerts, disk space forecasts, recovery key storage, local admin password rotation, access reviews.

## Why

A quote link only downloads a PDF. The customer has to reply, and someone has to retype the order. Letting
them accept from the link wins work faster and removes the chasing.

Two facts about quotes today shape the design:

- A quote does not store its prices. The page, PDF, link and Xero all read today's shop price, so a quote
  can change after it was sent.
- An order raises a ticket and an invoice (which Xero may send) and starts subscriptions, and anyone holding
  the link can open it. Accepting therefore needs proof of who is accepting.

## Goals

- The quote link opens a page showing the items, freight estimate, total and expiry, with **Accept quote**,
  **Ask a question**, **Decline** and **Download PDF**.
- Accepting takes a name, work email, PO number (required when the company requires one) and delivery address
  or pickup, then a 6-digit code emailed to that address. The address must belong to the company's current
  staff or active portal users.
- Prices lock when a quote is saved. Existing quotes lock at the shop price on the day of the update.
- Accepting places the same order as the cart, at the locked prices. A quote is accepted once, and never
  after it expires.
- When an order cannot be placed (stock, a discontinued product, card-only payment), the acceptance is still
  recorded and the team gets a ticket instead.
- The Quotes page shows *Accepted* or *Declined*, by whom and when. The quote's owner is notified and the
  customer gets a confirmation email.
- Links already sent keep working.

## Not included

Drawn signatures, deposits, custom prices or labour lines, reminders for unanswered quotes.

It would be a failure if a stranger with a forwarded link could place an order, a double click placed two
orders, or a customer was charged something other than the total they accepted.

## Approaches

Who may accept:

1. **Emailed code (chosen).** Quick for the customer, and a forwarded link cannot place an order.
2. Portal sign-in only. Strictest, but shuts out managers without a login.
3. Anyone with the link. Fastest, but a stranger could trigger an order and an invoice.

Placing the order: the cart's order steps move into a shared service used by both the cart and quotes.
Copying them would let the two drift apart; loading the quote into a cart needs a signed-in session.

## Calls made while writing this up

- The page never says whether an email address is on file. It says a code was sent *if* the address belongs
  to the company, so the link cannot be used to look people up.
- A code lasts 15 minutes and allows 5 tries. A quote can request 5 codes an hour. Only a hash is stored.
- Declining and asking need no code, so neither has lasting effects: a declined quote can still be accepted
  until it expires.
- The delivery details are stored with the code request, so what is confirmed is what was entered.
- Freight stays an estimate, worked out when the page is shown and again when accepting, as on the PDF.
- The total is sent with the acceptance and checked again when the code is entered. If freight moved it, the
  customer is shown the new total and asked again.
- The order belongs to the person who accepted when they have a portal login, otherwise to the quote's
  creator, with the accepter recorded as the requester.
- An accepted quote can no longer be loaded into a cart, which would order it twice. Loading any other
  quote into the cart starts a new order, so the cart keeps using today's prices.
- The page works without JavaScript.
