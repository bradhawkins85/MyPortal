# Google Calendar

Technicians can connect their own Google calendars so the times they're busy
there can't be booked. MyPortal reads **free/busy only**: it never sees event
titles, attendees or places, and doesn't write to Google.

Google busy time works with or without Microsoft 365 calendar sync, and both
count together.

## Set up the Google OAuth client (once)

1. In [Google Cloud Console](https://console.cloud.google.com/), choose or
   create a project.
2. *APIs & Services → Library*: enable the **Google Calendar API**.
3. *APIs & Services → OAuth consent screen*: set the app name and support
   email. Add these scopes:
   - `https://www.googleapis.com/auth/calendar.calendarlist.readonly`
   - `https://www.googleapis.com/auth/calendar.freebusy`

   Publish the app, or add each technician's Google account as a test user.
4. *APIs & Services → Credentials → Create credentials → OAuth client ID*:
   type **Web application**. Under *Authorised redirect URIs*, add the URI
   shown on MyPortal's *Scheduling settings → Google Calendar* section:
   `https://<your portal>/admin/profile/google-calendar/callback`.
5. Copy the client ID and secret into the server's `.env` file and restart
   MyPortal:

   ```
   GOOGLE_CALENDAR_CLIENT_ID=1234-abc.apps.googleusercontent.com
   GOOGLE_CALENDAR_CLIENT_SECRET=...
   ```

   They are never entered or shown on a page; *Scheduling settings → Google Calendar*
   only shows whether Google Calendar is on. Clear both and restart to turn
   Google Calendar off; the busy time already read from Google is removed at
   the next sync, and technicians' connections are kept for when it is
   turned back on.

`PORTAL_URL` must be set so the redirect URI matches.

## Technicians connect their calendars

*My profile → Integrations → Google Calendar*:

1. **Connect Google Calendar** and allow access at Google.
2. Tick the calendars that **count as busy**. The main calendar is ticked to
   begin with.
3. Busy time is read every 10 minutes for the next 60 days, and again for
   the days around the chosen time just before a customer books that
   technician.

If Google stops accepting the connection (access revoked, password changed),
the card shows **Needs reconnecting** and that technician's Google busy time
isn't read until they reconnect. *Disconnect* revokes MyPortal's access at
Google and removes their Google busy time.

The *Scheduling settings → Google Calendar* section shows how many technicians are
connected and how many need to reconnect.
