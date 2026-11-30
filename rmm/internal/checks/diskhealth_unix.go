//go:build !windows

package checks

import (
	"context"

	"github.com/bradhawkins85/myportal-rmm/internal/client"
)

func readDiskHealth(ctx context.Context) []client.DiskHealth {
	return smartctlDisks(ctx)
}
