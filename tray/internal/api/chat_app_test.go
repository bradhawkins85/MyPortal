package api

import (
	"bytes"
	"context"
	"net/http"
	"net/http/httptest"
	"testing"
)

func TestGetAndDownloadChatApp(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/api/tray/chat-app":
			if r.Header.Get("Authorization") != "Bearer token" {
				t.Error("chat app lookup must be authenticated")
			}
			_, _ = w.Write([]byte(`{"version":"1.2.3","build_id":"ab","sha256":"cd","signature":"ef","download_path":"` + chatAppDownloadPath + `"}`))
		case chatAppDownloadPath:
			if r.Header.Get("Authorization") != "" {
				t.Error("device token sent for a public file")
			}
			_, _ = w.Write([]byte("zip"))
		default:
			http.NotFound(w, r)
		}
	}))
	defer server.Close()
	c := New(server.URL)
	c.SetAuth("uid", "token")

	pkg, err := c.GetChatApp(context.Background())
	if err != nil || pkg == nil || pkg.Version != "1.2.3" || pkg.BuildID != "ab" {
		t.Fatalf("pkg=%+v err=%v", pkg, err)
	}
	var out bytes.Buffer
	if err := c.DownloadChatApp(context.Background(), pkg.DownloadPath, &out); err != nil || out.String() != "zip" {
		t.Fatalf("body=%q err=%v", out.String(), err)
	}
	for _, path := range []string{"", "@evil.example/x.zip", "/static/tray/other.zip"} {
		if err := c.DownloadChatApp(context.Background(), path, &out); err == nil {
			t.Errorf("accepted download path %q", path)
		}
	}
}

func TestGetChatAppReturnsNothingFromOlderPortal(t *testing.T) {
	server := httptest.NewServer(http.NotFoundHandler())
	defer server.Close()
	pkg, err := New(server.URL).GetChatApp(context.Background())
	if pkg != nil || err != nil {
		t.Fatalf("pkg=%+v err=%v", pkg, err)
	}
}
