package main

// Command lines for osascript, used by the macOS builds. Text from the portal
// is passed as script arguments, never inside the script, so nothing in it can
// run. osascript reads leading "-" arguments as options, which would let text
// such as "-e…" add a script line, so a fixed word always comes first; option
// parsing stops there.
const osascriptArgsStart = "text"

func notificationScriptArgs(title, body string) []string {
	return []string{
		"-e", "on run argv",
		"-e", "display notification (item 2 of argv) with title (item 3 of argv)",
		"-e", "end run",
		osascriptArgsStart, body, title,
	}
}

func confirmScriptArgs(title, question string) []string {
	return []string{
		"-e", "on run argv",
		"-e", `display dialog (item 2 of argv) with title (item 3 of argv) buttons {"Cancel", "Run"} default button "Run" cancel button "Cancel" with icon note`,
		"-e", "end run",
		osascriptArgsStart, question, title,
	}
}
