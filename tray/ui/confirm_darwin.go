//go:build darwin

package main

import (
	"os/exec"
)

// confirmAction asks the user a yes/no question and reports whether they
// chose Run.
func confirmAction(title, question string) bool {
	cmd := exec.Command("osascript", confirmScriptArgs(title, question)...)
	// osascript exits non-zero when the user presses Cancel.
	return cmd.Run() == nil
}
