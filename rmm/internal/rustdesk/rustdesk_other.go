//go:build !linux && !darwin && !windows

package rustdesk

import "context"

// Supported is whether this operating system has a RustDesk watch.
const Supported = false

// Inspect is not supported here.
func Inspect(context.Context) (Probe, error) { return Probe{}, ErrUnsupported }

// Stop is not supported here.
func Stop(context.Context) (StopResult, error) { return StopResult{}, ErrUnsupported }
