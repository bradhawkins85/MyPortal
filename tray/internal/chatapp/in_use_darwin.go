package chatapp

import (
	"os/exec"
	"path/filepath"
)

// inUse reports whether a program inside path is running. macOS lets a running
// app be deleted, but its window then breaks when it next loads a file.
func inUse(path string) bool {
	return exec.Command("/usr/bin/pgrep", "-f", path+string(filepath.Separator)).Run() == nil
}
