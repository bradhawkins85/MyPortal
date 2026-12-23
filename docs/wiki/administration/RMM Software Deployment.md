# RMM Software Deployment

**RMM → Software** (`/rmm/software`) installs, upgrades and removes applications on Windows, Linux
and Mac devices with each platform's own package manager. Chocolatey packages stay under
**Patch management**; use this page for winget, apt, dnf/yum and Homebrew.

## The catalog

Add an application with **+ Add software** and enter its package for each platform you deploy it
to. Leave a platform empty to skip its devices.

| Field | Used on | Example |
| --- | --- | --- |
| **winget ID** | Windows | `Mozilla.Firefox` (find it with `winget search firefox`) |
| **apt package** | Debian, Ubuntu, Proxmox VE | `firefox` |
| **dnf / yum package** | Fedora, RHEL, Rocky, Alma Linux | `firefox` |
| **Homebrew formula or cask** | macOS | `firefox`, with **is a cask** ticked for apps |

IDs must match exactly and may only contain letters, numbers and `. + _ - @ /`. Applications belong
to the selected company; super admins can also add ones every company can deploy. Deleting an
application keeps its earlier deployments in the history.

## Deploying

Choose **Deploy** on an application, pick **Install**, **Upgrade** (installs it if missing) or
**Uninstall**, and tick the devices. The summary says how many devices will run it and how many will
be skipped because there is no package for their platform. Each device then runs a built-in script
as soon as its agent is free:

* **Windows** uses winget (App Installer) for the whole machine (`--scope machine`, falling back to
  the package's default scope when it has no machine-wide installer). A device without winget
  reports that and fails; "already installed" and "no newer version" count as success.
* **Linux** uses `apt-get` when present, otherwise `dnf` or `yum`, non-interactively.
* **macOS** uses Homebrew as the user who owns it, since Homebrew will not run as root. Homebrew
  must already be installed.

When you tick more than one device, you may need to [confirm it's you](../compliance/Security%20Configuration.md#confirming-risky-device-actions) first.

**Recent deployments** lists the last 20 deployments with how each device got on (Waiting,
Running, Done, Failed with its exit code, Timed out, Skipped with the reason). Each run also shows in
the device's run history as **Software deployment**, with the full output.

## API

* `GET`/`POST /api/rmm/software-packages`, `GET`/`PUT`/`DELETE /api/rmm/software-packages/{id}`
* `POST /api/rmm/software-packages/{id}/deploy` with `{"action": "install", "asset_ids": [10, 11]}`
  returns the deployment ID and how many devices were queued and skipped
* `GET /api/rmm/software-deployments` recent deployments and each device's result

Changing the catalog and deploying need write access to RMM scripts. Every action is audited
(`rmm.software.save`, `rmm.software.delete`, `rmm.software.deploy`).
