# Local admin password rotation: design

**Why:** Shared local admin passwords let one stolen device open every other. Each device should have
its own password that technicians can look up, and that stops working soon after.

## Goals

* A unique local administrator password on each Windows device, changed on a schedule and after use.
* Technicians look it up in MyPortal, with every view recorded.
* **Never lose the password a device is using**, whatever fails and whenever it fails.

## Decisions

* **Off until turned on for a company**, and it needs the credential vault, like recovery keys.
* **Which account:** one MyPortal creates (default `MyPortalAdmin`), or the built-in Administrator.
  MyPortal never takes over another account that already exists: it marks its own in the account's
  description, and stops if the name is taken.
* **Domain controllers are always skipped.** Their "local" Administrator is the domain's. Other
  servers are skipped unless included. A built-in account that Windows LAPS manages is left alone.
* **Vault first, device second.** The new password is saved as a new vault version before it's sent.
  A version is only treated as the device's password once the device confirms it. If a device might
  have changed its password without saying so, viewing shows both.
* **After a view** the password changes again (8 hours by default). An offline device changes when it
  next connects.
* **The password never appears in logs.** It travels encrypted, reaches the script as an environment
  variable, and is set with an ADSI method, which PowerShell's logging doesn't record.
* **Same permissions as recovery keys:** vault edit access, no impersonation, rate limited, audited.

## Approaches considered

1. Built-in script and vault (chosen): no new agent version, and works on every Windows edition.
2. Turn on Windows LAPS: needs Entra or Active Directory, and leaves out other devices.
3. The device chooses the password and reports it: if the report is lost, so is the password.

## Not included

macOS and Linux. Signing in for the technician. Removing the account when rotation is turned off.
