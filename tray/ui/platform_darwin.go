//go:build darwin && !nowebview

package main

import (
	"os/exec"

	"github.com/webview/webview_go"
)

func launchURL(url string) {
	_ = exec.Command("open", url).Start()
}

func showTextWindow(title, text string) {
	w := webview.New(false)
	defer w.Destroy()
	w.SetTitle(title)
	w.SetSize(500, 400, webview.HintNone)
	w.SetHtml("<html><body style='font-family:sans-serif;padding:1rem'>" + text + "</body></html>")
	w.Run()
}

func showOSNotification(title, body string) {
	script := `display notification "` + body + `" with title "` + title + `"`
	_ = exec.Command("osascript", "-e", script).Start()
}
