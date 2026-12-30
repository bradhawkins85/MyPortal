# Recovery key storage: design

**Why:** MyPortal reports when BitLocker is off, but nobody can get into a locked drive without its
recovery key. Technicians need the key while the person reads them the key ID from the blue screen.

## Goals

* Save the BitLocker recovery keys of every Windows device in a company, without per-device work.
* Find a key by the ID shown on the recovery screen, and show it with every view recorded.
* Point out encrypted drives with no recovery key, and drives that aren't encrypted.

## Decisions

* **Off until turned on for a company.** It collects secrets, so an administrator chooses it. It
  needs the company's credential vault, which holds the keys.
* **Keys live in the credential vault**, encrypted with the vault's own keys, one credential per
  key. `rmm_recovery_keys` holds what the lists need and never the key.
* **A built-in PowerShell scan** once a day, like printers, so no new agent version is needed. It
  uses the `Win32_EncryptableVolume` class, which doesn't depend on the Windows language or edition.
* **A key leaves the device once.** The scan is told which key IDs are saved and leaves those out.
* **Run output never holds a key.** The line is removed from live and final output before storing.
  Only MyPortal's own scan runs may report keys, and each is checked against BitLocker's checksum.
* **Viewing needs the vault's write permission** (`menu.credentials`), as revealing any vault
  secret does. RMM access alone shows the list. Not available while impersonating. Rate limited.
* **Old keys are kept.** A key that's no longer on the device can still open a disk image or a
  removed disk. Keys also survive the device being deleted.

## Approaches considered

1. Built-in scan and vault (chosen).
2. Read keys from Microsoft Entra: misses devices that aren't joined and needs a broad permission.
3. A custom script writing to an asset field: readable by everyone who can see the asset.

## Not included

FileVault and LUKS: neither lets the system read an existing recovery key. Adding a recovery key to
a drive or replacing one after it's used.
