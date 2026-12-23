# Authentication API

MyPortal provides comprehensive authentication features including session-based authentication, password management, and TOTP multi-factor authentication.

## Overview

- Session-based authentication with secure cookies and sliding expiration
- Built-in rate limiting and CSRF protection
- Password reset flows
- Optional TOTP multi-factor authentication with QR-code provisioning
- First-time registration automatically creates super administrator

## Authentication Flow

### First-Time Setup

When no users exist in the system:
1. Visit the application at http://localhost:8000
2. You'll be automatically redirected to the registration page
3. Enter the setup code printed by the installer, or by `python manage.py setup-code` on the server
4. The first registered user becomes the super administrator
5. Session is automatically established after registration

### Standard Login

For subsequent users:
1. Navigate to the login page
2. Enter email and password
3. If TOTP is enabled, provide the 6-digit code
4. Session cookie is set upon successful authentication

## API Endpoints

All authentication routes are documented in the interactive Swagger UI at `/docs`.

### Profile work details and integrations

The `/admin/profile#details` and `/admin/profile#integrations` sections require
super administrator access, company admin access, or the Technician permission
on the active company membership. Ticket write access alone does not grant access.
The same rule applies while simulating a role.

Unauthorized users receive `403` from the Microsoft 365 contacts connect,
callback, disconnect and phone lookup actions, and from `GET`/`PUT`
`/api/click-to-call/settings`. Updates to `mobile_phone`, `booking_link_url`,
`email_signature` or `matrix_user_id` through `PATCH /api/users/{user_id}` also
require this access. Security, privacy and navigation preferences remain
available through the profile.

### Registration

**POST /auth/register**

Creates the first super administrator when no users exist and issues a session
cookie. This needs `setup_code` in the request body; without the right code the
request is refused with HTTP 403. For subsequent sign-ups the account is created
pending email verification.

The request body must include ``accept_policies`` set to ``true`` to confirm
agreement with the portal's Terms and Conditions, Acceptable Use Policy, and
Privacy Policy. Registration is rejected with HTTP 400 when the field is
missing or ``false``.

Request body:
```json
{
  "email": "user@example.com",
  "password": "securepassword",
  "first_name": "Alex",
  "last_name": "Rivera",
  "accept_policies": true
}
```

On success the accepted policy version (the current
``LEGAL_POLICIES_UPDATED`` date) and UTC timestamp are stored on the user
record.

### Login

**POST /auth/login**

Authenticates credentials (and optional TOTP code) to establish a session and CSRF token.

Request body:
```json
{
  "email": "user@example.com",
  "password": "securepassword",
  "totp_code": "123456"
}
```

### Logout

**POST /auth/logout**

Revokes the active session and clears authentication cookies.

### Session Information

**GET /auth/session**

Returns the current session metadata and user profile.

Response includes:
- User ID and email
- First and last name
- Super admin status
- Active company information
- Session expiry

### Password Management

#### Forgot Password

**POST /auth/password/forgot**

Generates a time-bound password reset token and triggers the outbound notification pipeline.

Request body:
```json
{
  "email": "user@example.com"
}
```

#### Reset Password

**POST /auth/password/reset**

Validates the token and updates the user password with bcrypt hashing.

Request body:
```json
{
  "token": "reset-token-from-email",
  "new_password": "newsecurepassword"
}
```

#### Change Password

**POST /auth/password/change**

Allows an authenticated user to rotate their password after validating the current credential.

Request body:
```json
{
  "current_password": "currentpassword",
  "new_password": "newsecurepassword"
}
```

## TOTP Multi-Factor Authentication

MyPortal supports TOTP-based two-factor authentication compatible with Google Authenticator, Authy, and other TOTP apps.

### List Authenticators

**GET /auth/totp**

Lists active TOTP authenticators for the current user.

### Setup TOTP

**POST /auth/totp/setup**

Generates a pending TOTP secret and provisioning URI for enrollment.

Response includes:
- Secret key (for manual entry)
- Provisioning URI (for QR code generation)
- QR code can be displayed to user for easy scanning

### Verify TOTP

**POST /auth/totp/verify**

Confirms the authenticator code and persists it for future logins.

Request body:
```json
{
  "code": "123456"
}
```

After verification, future logins will require the TOTP code along with password.

### Remove TOTP

**DELETE /auth/totp/{id}**

Removes an existing authenticator. Users can have multiple authenticators for backup purposes.

## CSRF Protection

Authenticated POST, PUT, PATCH, and DELETE routes require a CSRF token. After login the API sets a `myportal_session_csrf` cookie containing a random token that must be echoed back via:

- `X-CSRF-Token` header, or
- `_csrf` form field

The cookie is readable by client-side JavaScript so that single-page enhancements can propagate the header automatically.

## Session Management

Sessions use secure, HTTP-only cookies with the following features:

- **Sliding expiration** - Session timeout extends with each request
- **Secure cookie** - Only transmitted over HTTPS in production
- **HTTP-only** - Not accessible via JavaScript (except CSRF token)
- **SameSite protection** - Prevents CSRF attacks

Session secrets are configured via the `SESSION_SECRET` environment variable.

Super admins have [shorter sessions](../compliance/Security%20Configuration.md#super-admin-sign-in).
When passkeys are required and a super admin has none, other endpoints answer `401` with the header
`X-MyPortal-Passkey-Required` until they add one.

## Confirming it's you

Some [RMM actions](../compliance/Security%20Configuration.md#confirming-risky-device-actions) answer `403`
with the header `X-MyPortal-Confirmation-Required` until the person confirms who they are. Confirm with one
of these, then send the original request again:

- `POST /auth/confirm/code` with a code from their authenticator app
- `POST /auth/confirm/passkey/options`, then `POST /auth/confirm/passkey/verify`

`GET /auth/confirm` returns which of the two the person can use. A confirmation lasts 15 minutes for that
session.

## Rate Limiting

Authentication endpoints are protected by rate limiting to prevent brute force attacks:

- **Per address:** five sign-in attempts per email and IP address every five minutes.
- **Per account:** ten wrong passwords or authenticator codes from any addresses lock password sign-in for
  15 minutes. Each further lockout within a day lasts longer: 30 minutes, then an hour. The response is the
  same as for a wrong password.
- **Known browsers:** a browser that has signed in to the account before is counted separately, through the
  signed `myportal_known_device` cookie (180 days). Someone guessing from elsewhere cannot lock the owner out
  of it. The cookie never replaces a password or second factor.
- **Ways back in:** a lockout never affects passkeys or Microsoft sign-in, and resetting the password ends it.
- **Password checks while signed in:** changing the password and adding or removing authenticators and
  passkeys ask for the current password. The fifth wrong one ends that session with `401`, recorded as
  `auth.reauthentication.lock` in the audit log.
- Can be enhanced with [Fail2ban integration](Fail2ban)

## Security Best Practices

1. **Strong passwords** - Enforce minimum password complexity
2. **Enable TOTP** - Require 2FA for administrative accounts
3. **HTTPS only** - Always use SSL/TLS in production
4. **Monitor failures** - Set up Fail2ban for automated blocking
5. **Regular rotation** - Encourage periodic password changes
6. **Audit logs** - Review authentication events regularly

## Related Documentation

- [Fail2ban Integration](Fail2ban)
- [API Keys](API-Keys)
- [Configuration](Configuration)
- [Setup and Installation](Setup-and-Installation)
