//go:build windows

package checks

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"time"

	"github.com/bradhawkins85/myportal-rmm/internal/client"
)

const certStoreScript = `$ErrorActionPreference = 'Stop'
$certs = @(Get-ChildItem -Path Cert:\LocalMachine\My | ForEach-Object {
  [pscustomobject]@{
    subject = [string]$_.Subject
    issuer = [string]$_.Issuer
    not_after_utc = $_.NotAfter.ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ')
    thumbprint = [string]$_.Thumbprint
  }
})
ConvertTo-Json -InputObject $certs -Compress -Depth 3`

// storeCertificates lists the local computer's personal certificates.
func storeCertificates(ctx context.Context) ([]client.CertificateInfo, error) {
	raw, err := powershell(ctx, time.Minute, certStoreScript)
	if err != nil {
		return nil, err
	}
	raw = bytes.TrimSpace(raw)
	if len(raw) == 0 {
		return []client.CertificateInfo{}, nil
	}
	if raw[0] == '{' {
		raw = append(append([]byte{'['}, raw...), ']')
	}
	var certs []client.CertificateInfo
	if err := json.Unmarshal(raw, &certs); err != nil {
		return nil, errors.New("could not read the certificate store")
	}
	return certs, nil
}
