# Smaller Windows tray installer — design

Date: 2026-12-22
Status: Approved

## Goal

`myportal-tray.msi` is 144 MB, and nearly all of it is the Electron chat app.
Every install and every tray self-update downloads it, whether or not the
company uses chat. Ship the installer without the chat app, and let the tray
service fetch the chat app from MyPortal when chat is enabled.

## Approaches

| Approach | Trade-off |
|---|---|
| **MSI without chat, chat app fetched by the service (chosen)** | Removes the bulk; reuses the release signature check; installs still work without reaching the server. |
| Tiny stub that downloads the whole tray | Saves only the remaining 20–30 MB (estimate) and every install fails when the server is unreachable. |
| Keep a full MSI beside the small one | A second installer to build, sign and test. Dropped: chat needs the server anyway. |

## Behaviour

- One Windows installer, without chat, for release and company-specific builds.
- `myportal-tray-chat-windows.zip` is a signed release asset. MyPortal caches
  it with the installers and describes it at `GET /api/tray/chat-app`.
- The service downloads it when chat is enabled, after a random delay of up to
  15 minutes, checks the release signature, and installs it under
  `%ProgramFiles%\MyPortalTray\chat-app`. Failures retry with a growing delay.
- `build-id.txt` in the zip is a hash of the chat app's sources and lock file.
  A release that did not change the chat app has the same build ID, so devices
  keep the copy they have. An older release never replaces a newer one.
- Until it is installed, chat opens in the Edge/Chrome app window, including
  when the chat mode is `shell`. Devices in `browser` mode never fetch it.
- Turning chat off leaves the app in place and it still gets updates, because
  an administrator can still start a chat. Uninstalling removes it.

## Not included

The health check sensor bundle built into the service.

## macOS (added 2026-12-22)

The pkg and DMG (150 MB) get the same treatment, with these differences:

- One signed zip per processor type (`myportal-tray-chat-darwin-arm64.zip` and
  `-amd64.zip`). The package used to bundle only one of the two builds.
- `GET /api/tray/chat-app` takes `os` and `arch`, defaulting to Windows for
  tray versions that do not send them.
- The zip holds an app bundle, so links inside it are unpacked, but only when
  they lead to something inside the download.
- A chat app left by an older package is used until the download replaces it,
  and removed if chat is off. An app that is running is never deleted.
- The released menu-bar app now opens the same browser windows as a fallback.
  It used to open a window of its own off the main thread, which macOS does not
  allow, and it ignored the `browser` chat mode.
