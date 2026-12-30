# BitLocker Recovery Keys

**Monitoring → Recovery keys** (`/rmm/recovery-keys`) keeps the BitLocker recovery key of every drive
on the selected company's Windows devices, so you can unlock a drive when Windows asks for the key.

## Unlock a device

1. On the device's blue recovery screen, find the **Recovery key ID**.
2. In **Recovery keys**, search for the first 8 characters of that ID.
3. Choose **Show key** and check that the drive matches.
4. Type or read out the 48 digits.

## How keys are saved

MyPortal saves the keys of every company's Windows devices automatically, including new companies.
Each connected device is scanned soon after its RMM agent connects, then once a day. **Scan now** on
the asset page's **Recovery keys** section scans one device.

The server needs `VAULT_KEYS` and `VAULT_ACTIVE_KEY_ID` set. Until then nothing is scanned, and the
page says so.

To leave a company out, choose **Stop saving keys** in the page's **Actions** menu. Keys already saved
are kept, and the button on the page turns it back on. Turning off the company's vault, in **Edit
company → Credential vault**, also stops new keys and hides the saved ones until it's back on.

> Back up your vault keys (`VAULT_KEYS`). Without them, nobody can read the saved recovery keys.

## What each status means

| Status | Meaning |
| --- | --- |
| Key saved | MyPortal has this drive's recovery key |
| Key not saved yet | The drive has a key, but it couldn't be read, usually because the drive is locked |
| No recovery key | The drive is encrypted without one. Add a recovery password in Windows |
| Protection off | The drive is encrypted, but BitLocker is suspended or not set up yet, so anyone can read it |
| Not encrypted | BitLocker is off on this drive |
| Old key | The drive or key is no longer on the device. The key still opens a removed disk or an old copy of it |

Keys are kept when a device is removed.

## Who can see a key

* The list needs access to **RMM scripts**. It never contains a key.
* Showing a key also needs edit access to the **Credential vault**. It isn't available while you're
  signed in as someone else.
* Each view is recorded in the audit log as `rmm.recovery_key.reveal`, with who, when, and which
  device. The list shows who viewed each key last.
* One person can show up to 20 keys in 10 minutes.

## How keys are protected

A key is sent once, over the RMM agent's encrypted connection, and removed from the scan's output
before the output is stored. It's then encrypted in the credential vault with the vault's own keys.

## Limits

* Windows only. macOS (FileVault) and Linux (LUKS) don't let the system read an existing recovery key.
* MyPortal doesn't replace a key after you've used it. If someone outside your team saw it, add a
  new recovery password in Windows and remove the old one. The next scan saves the new key.

## API

* `GET /api/rmm/recovery-keys` returns the list, without keys.
* `POST /api/rmm/recovery-keys/{key_id}/reveal` returns one key and is recorded like a view.
