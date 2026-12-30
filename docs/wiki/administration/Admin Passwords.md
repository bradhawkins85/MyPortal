# Local Admin Passwords

**Monitoring → Admin passwords** (`/rmm/admin-passwords`) gives a local administrator account on each
of the selected company's Windows devices its own password, and changes it regularly. If someone learns
one device's password, it won't open any other, and it stops working soon after.

## Sign in to a device

1. In **Admin passwords**, find the device and choose **Show password**. The asset page's **Admin
   password** section has the same button.
2. On the device, choose **Run as administrator** and type the account shown, such as
   `.\MyPortalAdmin`, and its password. You can also sign in with it over Remote Desktop, if the device
   allows that.

An account MyPortal creates isn't listed on the Windows sign-in screen. Where the screen offers **Other
user**, as on domain-joined devices, you can type its name there. Other devices may have no way to
sign in with it at that screen.

The password changes 8 hours after someone views it, unless you choose another time. A device that's
offline then changes it when it next connects.

## Turn it on

It's off until you set it up for each company.

1. Check that the server has `VAULT_KEYS` and `VAULT_ACTIVE_KEY_ID` set. The company's credential
   vault is on unless someone turned it off in **Edit company → Credential vault**.
2. Open **Admin passwords** and choose **Set up admin passwords**.
3. Choose the account, how often passwords change, and whether to include servers.

Connected devices get their first password within a few minutes. Try it on a test company or a few
devices first.

> Back up your vault keys (`VAULT_KEYS`). Without them, nobody can read the saved passwords.

### Which account to choose

| Account | What happens |
| --- | --- |
| **An account MyPortal creates** (recommended) | MyPortal adds a local administrator, `MyPortalAdmin` unless you choose another name. If a device already has an account with that name, MyPortal leaves it alone and says so. The account is hidden from the Windows sign-in screen |
| **The built-in Administrator** | MyPortal changes its password, even if it's been renamed. If Windows has the account disabled, it stays disabled, so you can't sign in with it until you enable it |

If you change the account or its name later, the previous account stays on each device with its last
password. The list keeps it as **No longer managed**. Remove it from the devices if you don't need it.

## Devices that are left out

* **Domain controllers**, always. They have no local accounts, and their Administrator is the domain's.
* **Other servers**, unless you include them.
* **Accounts Windows LAPS manages.** Two tools changing one password would lock each other out.

These show **Skipped** with the reason, and are checked again after 7 days or when you save the settings.

## What each status means

| Status | Meaning |
| --- | --- |
| Password set | The device confirmed the password MyPortal has |
| Waiting for the device | A new password is queued. The current one still works |
| Changing now | The device is changing its password |
| Not confirmed | The device didn't say whether its last change worked. **Show password** gives each password it may be using. MyPortal tries again within a few hours |
| Change failed | The device refused the change, so the previous password still works. MyPortal tries again the next day |
| Account disabled | The password is set, but Windows has the account disabled |
| Not set yet | The device hasn't had its first password |
| No longer managed | MyPortal stopped changing this password. The last one is still here |

## Who can see a password

* The list needs access to **RMM scripts**. It never contains a password.
* Showing a password, and changing the settings, also needs edit access to the **Credential vault**.
  Showing isn't available while you're signed in as someone else.
* Each view is recorded in the audit log as `rmm.admin_password.reveal`. The list shows who viewed each
  password last.
* One person can show up to 20 passwords in 10 minutes.

Look passwords up here, not in the credential vault. The vault shows the newest password, which the
device may not have yet, and viewing it there doesn't bring the next change forward.

## How passwords are protected

* MyPortal saves a new password in the vault before it sends it, so a device never has a password that
  MyPortal doesn't.
* The password travels over the RMM agent's encrypted connection. It isn't written to the device's
  disk, PowerShell's logs or MyPortal's script output.

## Hiding the account

MyPortal hides the account it creates each time it sets the password, so an account made by an earlier
version is hidden at its next change. Windows may keep showing it until the device restarts.

* So the account still works with **Run as administrator**, MyPortal also turns off the Windows policy
  **Enumerate administrator accounts on elevation**. Windows then asks for a user name and password
  instead of listing administrators. If the policy is already set on the device, MyPortal doesn't change it.
* Some security software reports hidden accounts. If yours does, allow this one.
* The built-in Administrator isn't hidden, because MyPortal didn't create it.

## Limits

* Windows only.
* Turning it off doesn't remove accounts or change passwords.
* If you restore a device from a backup, it also gets back the password it had then. Earlier passwords
  aren't shown here. When the device reconnects, choose **Change now** on its asset page.

## API

* `GET /api/rmm/admin-passwords` returns the list, without passwords.
* `POST /api/rmm/admin-passwords/{account_id}/reveal` returns the password and is recorded like a view.
