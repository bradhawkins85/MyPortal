"""Technician scheduling and dispatch feature pack (:mod:`app.services.scheduling`).

* ``GET /admin/schedule`` the dispatch board: technicians across the working
  day, tickets waiting to be scheduled, and the booking editor
* ``GET /admin/schedule/me`` a technician's week
* ``POST /admin/schedule/appointments`` (and ``/{id}``, ``/{id}/status``,
  ``/{id}/sync``) book, move, complete, cancel and re-sync appointments
* ``GET /admin/schedule/settings`` (super admins) the scheduling settings
  workspace: working day, Microsoft 365 and Google calendars, customer booking
* ``POST /admin/schedule/settings`` (super admins) calendar sync, time zone,
  working hours and default length, and the customer booking settings when the
  form carries them
* ``POST /admin/schedule/kinds`` (and ``/{id}``, ``/{id}/default``,
  ``/{id}/delete``; super admins) add, rename, remove and choose the default
  booking kind, from the schedule page's Actions menu
* ``/api/appointments`` (``/{id}/move`` backs dragging on the board), ``/api/tickets/{id}/appointments`` and
  ``/api/scheduling/kinds``
* ``GET /api/scheduling/availability`` a technician's taken time on a day
* each ticket page's Appointments card, which books in place and returns to
  the ticket; staff can email the requester a confirmation
* ``POST /admin/schedule/booking-settings`` (super admins) the booking system
  customers use (an external booking link or MyPortal booking) and its limits
* ``POST /admin/tickets/{id}/booking-link/reset`` replace a ticket's booking link
* ``/public/book/{token}`` (``/slots``, ``/appointment.ics``, ``/reschedule``,
  ``/cancel``) MyPortal booking: customers book, move or cancel a time with
  their ticket's technician from the ticket's link, without signing in
* ``/admin/profile/google-calendar/`` (``connect``, ``callback``,
  ``calendars``, ``disconnect``) technicians connect Google calendars, through
  the OAuth client set in .env (``GOOGLE_CALENDAR_CLIENT_ID`` and
  ``GOOGLE_CALENDAR_CLIENT_SECRET``)

A background job retries Microsoft 365 calendar writes that failed and imports
technicians' busy time (only when, never what) from their Microsoft 365 and
Google calendars, on one instance at a time (see
:mod:`app.services.singleton_jobs`).

Disable it with ``DISABLED_FEATURE_PACKS=scheduling``. Appointments stay in
the database and in technicians' calendars.
"""

from __future__ import annotations

from app.core.features import FeaturePack
from app.services import scheduling

from .booking_routes import router as booking_router
from .routes import router

PACK = FeaturePack(
    slug="scheduling",
    version="1.8.0",
    routers=(router, booking_router),
    background_jobs=(scheduling.sync_job,),
)

__all__ = ["PACK"]
