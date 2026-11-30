package checks

import (
	"context"
	"crypto/sha1" //nolint:gosec // a thumbprint identifies a certificate; it is not used for security
	"crypto/tls"
	"crypto/x509"
	"encoding/hex"
	"encoding/pem"
	"errors"
	"net"
	"os"
	"strings"
	"time"

	"github.com/bradhawkins85/myportal-rmm/internal/client"
)

// maxCertificateFile is the largest certificate file the agent reads.
const maxCertificateFile = 1 << 20

// maxCertificatesPerTarget caps how many certificates one target reports.
const maxCertificatesPerTarget = 50

// CheckCertificates reads the certificates at each target. The Windows
// store is read once for every store target.
func CheckCertificates(ctx context.Context, targets []client.CertificateTarget) []client.CertificateStatus {
	results := make([]client.CertificateStatus, 0, len(targets))
	var store []client.CertificateInfo
	var storeErr error
	storeRead := false
	for _, target := range targets {
		result := client.CertificateStatus{Source: target.Source, Target: target.Target, Certificates: []client.CertificateInfo{}}
		switch target.Source {
		case "endpoint":
			cert, err := endpointCertificate(ctx, target.Target)
			if err != nil {
				result.Error = err.Error()
			} else {
				result.Certificates = append(result.Certificates, cert)
			}
		case "file":
			certs, err := fileCertificates(target.Target)
			if err != nil {
				result.Error = err.Error()
			} else {
				result.Certificates = certs
			}
		case "store":
			if !storeRead {
				store, storeErr = storeCertificates(ctx)
				storeRead = true
			}
			if storeErr != nil {
				result.Error = storeErr.Error()
			} else {
				result.Certificates = FilterBySubject(store, target.Target)
			}
		default:
			result.Error = "unknown certificate source"
		}
		results = append(results, result)
	}
	return results
}

// FilterBySubject keeps certificates whose subject contains filter, ignoring
// case; an empty filter or * keeps them all.
func FilterBySubject(certs []client.CertificateInfo, filter string) []client.CertificateInfo {
	filter = strings.ToLower(strings.TrimSpace(filter))
	kept := []client.CertificateInfo{}
	for _, cert := range certs {
		if filter == "" || filter == "*" || strings.Contains(strings.ToLower(cert.Subject), filter) {
			kept = append(kept, cert)
			if len(kept) >= maxCertificatesPerTarget {
				break
			}
		}
	}
	return kept
}

func info(cert *x509.Certificate) client.CertificateInfo {
	sum := sha1.Sum(cert.Raw) //nolint:gosec // thumbprint, as Windows shows it
	return client.CertificateInfo{
		Subject:     cert.Subject.String(),
		Issuer:      cert.Issuer.String(),
		NotAfterUTC: cert.NotAfter.UTC().Format(time.RFC3339),
		Thumbprint:  strings.ToUpper(hex.EncodeToString(sum[:])),
	}
}

// endpointCertificate connects to host:port and returns the certificate the
// server presents. Verification is left on: when it fails (an expired,
// self-signed or internally issued certificate) the presented certificate
// is still read from the verification error, so its expiry is reported.
func endpointCertificate(ctx context.Context, target string) (client.CertificateInfo, error) {
	host, port, err := net.SplitHostPort(target)
	if err != nil || host == "" || port == "" || !validName(host) {
		return client.CertificateInfo{}, errors.New("enter the endpoint as host:port")
	}
	dialer := &tls.Dialer{
		NetDialer: &net.Dialer{Timeout: 10 * time.Second},
		Config:    &tls.Config{ServerName: host, MinVersion: tls.VersionTLS10},
	}
	ctx, cancel := context.WithTimeout(ctx, 15*time.Second)
	defer cancel()
	conn, err := dialer.DialContext(ctx, "tcp", target)
	if err != nil {
		var verify *tls.CertificateVerificationError
		if errors.As(err, &verify) && len(verify.UnverifiedCertificates) > 0 {
			return info(verify.UnverifiedCertificates[0]), nil
		}
		return client.CertificateInfo{}, err
	}
	defer conn.Close()
	state := conn.(*tls.Conn).ConnectionState()
	if len(state.PeerCertificates) == 0 {
		return client.CertificateInfo{}, errors.New("the server presented no certificate")
	}
	return info(state.PeerCertificates[0]), nil
}

// fileCertificates reads a PEM file (every CERTIFICATE block) or a DER file.
func fileCertificates(path string) ([]client.CertificateInfo, error) {
	stat, err := os.Stat(path)
	if err != nil {
		return nil, err
	}
	if stat.IsDir() || stat.Size() > maxCertificateFile {
		return nil, errors.New("not a certificate file")
	}
	raw, err := os.ReadFile(path)
	if err != nil {
		return nil, err
	}
	return ParseCertificates(raw)
}

// ParseCertificates reads every certificate in PEM or DER bytes.
func ParseCertificates(raw []byte) ([]client.CertificateInfo, error) {
	certs := []client.CertificateInfo{}
	rest := raw
	for len(certs) < maxCertificatesPerTarget {
		var block *pem.Block
		block, rest = pem.Decode(rest)
		if block == nil {
			break
		}
		if block.Type != "CERTIFICATE" {
			continue
		}
		cert, err := x509.ParseCertificate(block.Bytes)
		if err == nil {
			certs = append(certs, info(cert))
		}
	}
	if len(certs) == 0 {
		parsed, err := x509.ParseCertificates(raw)
		if err != nil || len(parsed) == 0 {
			return nil, errors.New("no certificate found in the file")
		}
		for _, cert := range parsed {
			if len(certs) >= maxCertificatesPerTarget {
				break
			}
			certs = append(certs, info(cert))
		}
	}
	return certs, nil
}
