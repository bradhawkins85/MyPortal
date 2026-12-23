# Company Logos Implementation Plan

**Goal:** Store a banner and icon per company and show the icon on Unifi Talk contacts.
**Spec:** `docs/superpowers/specs/2026-12-23-company-logos-design.md`
**Execution:** inline, test first.

## Review Focus

- Polyglot, SVG or oversized-dimension uploads: refused, output always re-encoded PNG.
- Transparent icon sent to Talk (which stores JPEG): flattened on white, not black.
- Talk re-read fails after sending: the picture is still recognised as ours next time.
- Contact taken over from ex-staff or relinked by a technician: picture ownership follows the contact.
- A user from another company requesting a logo: 404.

## Tasks

- [x] **1. Storage.** `migrations/681_company_logos.sql` (`company_logos`, link columns
  `avatar_hash`, `avatar_filename`); `app/repositories/company_logos.py`
  (`list_for_company`, `get`, `save`, `delete`); `app/services/company_logos.py`
  (`save_logo`, `remove_logo`, `logo_path`, `talk_picture`). Tests: `tests/test_company_logos.py`.
- [x] **2. Routes and page.** `/api/companies/{id}/logos[/{kind}]` GET/PUT/DELETE, admin form
  posts, Branding section, `macros/company_logo.html`, `company_branding.js`.
- [x] **3. Talk sync.** `TalkSession.update_contact(..., picture=None)`,
  `picture_change()`, send then confirm by re-reading; `links_repo.set_avatar()`.
  Tests: `tests/test_unifi_talk_contact_pictures.py`.
- [x] **4. Docs, change log, browser check, full suite.**
