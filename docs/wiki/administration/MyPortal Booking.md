# MyPortal Booking

MyPortal booking lets customers pick a time with the technician assigned to
their ticket, straight from a link. It replaces an external booking page such
as cal.com, which stays available as the other option.

## Choose the booking system

*Schedule → Actions → Scheduling settings → Booking system*
(`/admin/schedule/settings#sch-booking-system`, super admins). Only one system is active at a time:

- **External booking link** – each technician's *Booking link* from their
  profile, as before.
- **MyPortal booking** – customers see their technician's free times and book
  onto the dispatch board.

The same card sets:

- **Minimum notice** – how soon a customer can book (default 2 hours).
- **How far ahead** – how many days of times are offered (default 30).
- **Email customers about their bookings** – a confirmation with a calendar
  entry when a booking is made, moved or cancelled.
- **Ticket status after a customer books** – optional. When a customer books
  a new time through the ticket's booking link (`{{ticket.booking_url}}`),
  the ticket moves to this status and the usual *ticket updated* automations
  run. Moving or cancelling a booking leaves the status alone. Only open
  statuses are offered, so the booking link keeps working. External booking
  links can't report bookings back, so this applies to MyPortal booking only.
- **Email the assigned technician when a customer books** – optional, off by
  default. When a customer books a new time through the ticket's booking
  link, the ticket's technician is emailed the kind, time, customer and
  company, the phone number or address given, any notes, and a link to the
  ticket. Moving or cancelling a booking doesn't send it. Nothing is sent if
  the technician has no email address, and a failed email never undoes the
  booking.

## What customers can book

Open *Booking kinds* from the schedule page's *Actions* menu. For each kind,
the *Customer booking* section sets:

- **Customers can book this** – shown on the booking page.
- **Lengths** – the choices offered (for example 5, 15, 30 and 60 minutes for
  a call; 1, 2, 4 and 8 hours onsite) and the default.
- **Labour type** – recorded on the appointment and its ticket note.
- **Needs a phone number** / **Needs an address** – asked for only when
  MyPortal holds none.

Start times are every 15 minutes inside the global business hours
(*Tickets → Actions → Business hours*). A time is offered only when the whole
booking fits without touching the technician's other appointments or busy
time from their Microsoft 365 or Google calendars. Busy time is read again
for that technician just before a booking is confirmed.

## Booking links

Each ticket has one booking link. It appears as `{{ticket.booking_url}}` in
email templates and as the *Book a time* button on the ticket; it is made the
first time either needs it and is never sent in webhook ticket data. The link:

- works without signing in while the ticket is open, and stops working once
  it is resolved or closed;
- books, moves or cancels the customer's own booking; bookings your team
  made are shown but can't be changed there;
- is reset from the ticket's *Actions* menu (*Reset booking link*), after
  which the old link no longer works.

### Privacy

Anyone holding the link can open the page, so it never shows the customer's
phone number, email or address. When a booking kind needs a number or address
and MyPortal holds one, it is used without asking. When it holds none, the
customer is asked for it, and a phone number given is saved to their profile
only if it was empty. The page and its calendar file show the ticket number,
subject, technician and time only.

## Staff bookings

When staff book, move or cancel an appointment, *Send confirmation to …*
emails the requester the time with a calendar entry. It is ticked by default
for bookings the customer made. Dragging a customer's booking on the dispatch
board asks whether to email them the new time.

## Emails

Confirmation, update and cancellation emails go to the ticket's requester
with an `appointment.ics` calendar entry. The entry keeps the same identity
across changes, so calendar apps move or remove the one they already have.
