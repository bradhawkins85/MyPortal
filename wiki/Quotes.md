# Quotes

Save a cart as a quote, send the customer its link, and they can accept it, ask a question or decline without signing in. Accepting places the order.

## Sending a quote

1. Fill the cart and choose **Save as quote**. The quote keeps the prices the cart showed, whatever the shop charges later.
2. On **Quotes**, open the quote's **Actions** menu and choose **Quote Link**.
3. Copy the link and send it to the customer. Links sent before this feature still work.

Quotes expire after the number of days in `QUOTE_EXPIRY_DAYS`. An expired quote can still be read, but not accepted.

## What the customer sees

The page lists the items, the freight estimate, the total and the expiry date, with buttons to download the PDF, **Accept quote**, **Ask a question** or **Decline**. It doesn't name anyone at the company or show its address.

### Accepting

The customer enters their name, work email, a PO number (required if the company needs one) and where to deliver. MyPortal emails a 6-digit code to that address and the quote is accepted when they enter it.

- The email address must belong to a current staff member or active portal user of the quote's company. If it doesn't, no code is sent. The page says the same thing either way, so the link can't be used to find out who works there.
- A code works for 15 minutes and 5 tries. Up to 5 codes an hour can be sent for each quote.
- If the freight estimate changes before the code is entered, the page shows the new total and asks again.
- A quote can be accepted once, and only before it expires.

MyPortal then places the same order the cart would, at the quoted prices: stock is taken, subscriptions start, the invoice is created and a *Quote … accepted* ticket is raised. The customer gets a confirmation email. The order belongs to the person who accepted if they have a portal login, and otherwise to the quote's creator.

### When the order can't be placed

If something is out of stock or no longer sold, or the company can only pay by card, the acceptance is still recorded. Instead of an order, MyPortal opens a ticket, *Quote … accepted, but the order needs attention*, with the reason and the delivery details. The Quotes page shows *Not ordered yet* against the quote.

### Asking and declining

A question opens a ticket about the quote. Nothing checks the email address they type, so confirm who you're talking to before sharing anything private. Declining takes an optional reason, and a declined quote can still be accepted until it expires.

## Seeing the answer

The **Quotes** page shows *Accepted* or *Declined*, who answered, when, and the order number or reason. The quote's creator and the person it's assigned to are told through the **Quote accepted or declined** notification, which each person can change in their notification settings.

An accepted quote can't be loaded into a cart, so it isn't ordered twice.

## API

`GET /api/quotes` and `GET /api/quotes/{quoteNumber}` show `accepted` or `declined` as the quote's `status`, and each item's `price` is the locked price.

## Setup

- Outgoing email must be working, because accepting needs the emailed code.
- Set `PORTAL_URL` (or `PUBLIC_BASE_URL`) so the confirmation email can link to the quote.
