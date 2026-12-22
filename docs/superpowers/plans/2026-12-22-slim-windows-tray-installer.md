# Smaller Windows Tray Installer Implementation Plan

**Goal:** Ship the Windows tray MSI without the chat app and have the service fetch it from MyPortal when chat is enabled.

**Architecture:** The release workflow publishes a signed chat zip; `tray_installer` caches it; `GET /api/tray/chat-app` describes it; the Go package `internal/chatapp` verifies and installs it.

**Spec:** docs/superpowers/specs/2026-12-22-slim-windows-tray-installer-design.md

## Global Constraints

- Asset name `myportal-tray-chat-windows.zip`; `build-id.txt` holds 64 lower-case hex characters.
- Nothing is unpacked before `release.Verify` passes.
- `current.json` is written last, so a half-finished install is never launched.

## Review Focus

- Portal older than the tray: 404, keep using the browser window.
- Portal offers an older signed build: refused.
- Chat window open during an update: new build goes in its own folder.
- Release published but not signed yet: not offered to devices.
- Company build server building an older tag: still bundles that tag's chat app.

## Tasks

- [x] `internal/chatapp`: `Installer.Sync`, `Executable`, `Remove`, with tests
- [x] `api.Client.GetChatApp` / `DownloadChatApp`, with tests
- [x] Service loop and `remove-chat-app` command; UI lookup and `shell` fallback
- [x] Portal: cache the asset, read its build ID, add the endpoint, with tests
- [x] MSI, release, signing and build server changes, with tests
- [x] Docs and change log
