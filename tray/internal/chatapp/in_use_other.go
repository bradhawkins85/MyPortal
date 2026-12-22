//go:build !darwin

package chatapp

// inUse is only needed on macOS: Windows refuses to delete a running program.
func inUse(string) bool { return false }
