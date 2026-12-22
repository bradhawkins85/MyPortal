//go:build nowebview && darwin

// platform_nowebview_darwin.go provides macOS-specific UI helpers for the
// CGO=0 (nowebview) build. Chat windows are in chat_window_darwin.go.
package main

import (
	"os/exec"

	"github.com/bradhawkins85/myportal-tray/internal/logger"
)

func launchURL(url string) {
	if err := exec.Command("open", url).Start(); err != nil {
		logger.Warn("openBrowser: failed to open %s: %v", url, err)
	}
}

func showTextWindow(title, text string) {
	// macOS nowebview: log to stdout.  A native dialog via osascript would
	// require quoting the text carefully; that can be a future improvement.
	logger.Info("[%s] %s", title, text)
}

func showOSNotification(title, body string) {
	script := `display notification "` + body + `" with title "` + title + `"`
	if err := exec.Command("osascript", "-e", script).Start(); err != nil {
		logger.Debug("showOSNotification: osascript failed: %v", err)
	}
}
