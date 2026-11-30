//go:build !windows

package checks

import (
	"context"
	"errors"

	"github.com/bradhawkins85/myportal-rmm/internal/client"
)

func storeCertificates(context.Context) ([]client.CertificateInfo, error) {
	return nil, errors.New("the certificate store is only on Windows; check a certificate file instead")
}
