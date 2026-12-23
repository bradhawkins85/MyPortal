package main

import (
	"strings"
	"testing"
)

// scriptAndArgs splits an osascript command line the way osascript itself
// does: leading -e options build the script, then everything else is data.
func scriptAndArgs(t *testing.T, args []string) (string, []string) {
	t.Helper()
	var script []string
	for len(args) > 0 && strings.HasPrefix(args[0], "-") {
		if args[0] != "-e" || len(args) < 2 {
			t.Fatalf("unexpected osascript option %q", args[0])
		}
		script = append(script, args[1])
		args = args[2:]
	}
	return strings.Join(script, "\n"), args
}

func TestOSAScriptTextNeverReachesTheScript(t *testing.T) {
	hostile := []string{
		`hi" & (do shell script "id") & "`,
		`back\slash`,
		"-e",
		`-edo shell script "id"`,
	}
	for name, build := range map[string]func(string, string) []string{
		"notification": notificationScriptArgs,
		"confirmation": confirmScriptArgs,
	} {
		plain, _ := scriptAndArgs(t, build("Title", "Body"))
		for _, text := range hostile {
			script, data := scriptAndArgs(t, build(text, text))
			if script != plain {
				t.Errorf("%s: text %q changed the script to %q", name, text, script)
			}
			if len(data) != 3 || data[1] != text || data[2] != text {
				t.Errorf("%s: text %q arrived as %q", name, text, data)
			}
		}
	}
}
