package api

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"time"
)

// maxChatAppBytes bounds the chat app download; it carries the Electron
// runtime, so it is well over 100 MB.
const maxChatAppBytes = 1 << 30

// ChatAppAssetName is the signed release asset holding the chat app for a
// platform. The Windows build is x64 only.
func ChatAppAssetName(goos, goarch string) string {
	if goos == "darwin" {
		return "myportal-tray-chat-darwin-" + goarch + ".zip"
	}
	return "myportal-tray-chat-windows.zip"
}

// ChatAppPackage mirrors GET /api/tray/chat-app: the chat app build MyPortal
// holds for this platform.
type ChatAppPackage struct {
	Version string `json:"version"`
	// BuildID changes only when the chat app itself changes, so a device can
	// keep its copy across releases that did not touch it.
	BuildID      string `json:"build_id"`
	Sha256       string `json:"sha256"`
	Signature    string `json:"signature"`
	DownloadPath string `json:"download_path"`
}

// GetChatApp asks which chat app build to install on goos/goarch. It returns nil without an
// error when the portal has none to offer (or predates this endpoint).
func (c *Client) GetChatApp(ctx context.Context, goos, goarch string) (*ChatAppPackage, error) {
	resp, err := c.get(ctx, "/api/tray/chat-app?"+url.Values{"os": {goos}, "arch": {goarch}}.Encode())
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	if resp.StatusCode == http.StatusNotFound {
		return nil, nil
	}
	if resp.StatusCode != http.StatusOK {
		return nil, fmt.Errorf("chat app: HTTP %d", resp.StatusCode)
	}
	var out ChatAppPackage
	if err := json.NewDecoder(resp.Body).Decode(&out); err != nil {
		return nil, err
	}
	return &out, nil
}

// DownloadChatApp writes the zip for assetName to w. downloadPath must be this
// portal's own copy of that asset.
func (c *Client) DownloadChatApp(ctx context.Context, assetName, downloadPath string, w io.Writer) error {
	if downloadPath != "/static/tray/"+assetName {
		return fmt.Errorf("chat app download: unexpected path %q", downloadPath)
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, c.baseURL+downloadPath, nil)
	if err != nil {
		return err
	}
	// The shared client's 30 s limit is too short for slow links. The file is
	// public, so the device token is not sent.
	resp, err := (&http.Client{Timeout: 30 * time.Minute}).Do(req)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return fmt.Errorf("chat app download: HTTP %d", resp.StatusCode)
	}
	n, err := io.Copy(w, io.LimitReader(resp.Body, maxChatAppBytes+1))
	if err != nil {
		return err
	}
	if n > maxChatAppBytes {
		return fmt.Errorf("chat app download: larger than %d bytes", maxChatAppBytes)
	}
	return nil
}
