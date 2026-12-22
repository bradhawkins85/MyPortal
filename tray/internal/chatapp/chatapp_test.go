package chatapp

import (
	"archive/zip"
	"bytes"
	"context"
	"crypto/ed25519"
	"crypto/rand"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"errors"
	"io"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/bradhawkins85/myportal-tray/internal/api"
	"github.com/bradhawkins85/myportal-tray/internal/release"
)

var (
	buildA = strings.Repeat("a", 64)
	buildB = strings.Repeat("b", 64)
)

type fakeSource struct {
	pkg       *api.ChatAppPackage
	body      []byte
	err       error
	downloads int
}

func (f *fakeSource) GetChatApp(context.Context) (*api.ChatAppPackage, error) { return f.pkg, nil }

func (f *fakeSource) DownloadChatApp(_ context.Context, _ string, w io.Writer) error {
	f.downloads++
	_, _ = w.Write(f.body)
	return f.err
}

func signingKey(t *testing.T) ed25519.PrivateKey {
	t.Helper()
	pub, priv, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(release.UseKeyForTesting(pub))
	return priv
}

func zipOf(t *testing.T, files map[string]string) []byte {
	t.Helper()
	var buf bytes.Buffer
	zw := zip.NewWriter(&buf)
	for name, body := range files {
		w, err := zw.Create(name)
		if err != nil {
			t.Fatal(err)
		}
		_, _ = w.Write([]byte(body))
	}
	if err := zw.Close(); err != nil {
		t.Fatal(err)
	}
	return buf.Bytes()
}

func offer(priv ed25519.PrivateKey, version, buildID string, body []byte) *fakeSource {
	sum := sha256.Sum256(body)
	digest := hex.EncodeToString(sum[:])
	return &fakeSource{body: body, pkg: &api.ChatAppPackage{
		Version: version, BuildID: buildID, Sha256: digest,
		Signature: base64.StdEncoding.EncodeToString(ed25519.Sign(priv, release.Manifest(AssetName, version, digest))),
	}}
}

func chatZip(t *testing.T, buildID string) []byte {
	return zipOf(t, map[string]string{
		buildIDFile: buildID + "\n", executableName: "exe " + buildID, "resources/app.asar": "app",
	})
}

func assertNoLeftovers(t *testing.T, dir string, want ...string) {
	t.Helper()
	entries, _ := os.ReadDir(filepath.Join(dir, folderName))
	var got []string
	for _, e := range entries {
		got = append(got, e.Name())
	}
	if strings.Join(got, ",") != strings.Join(want, ",") {
		t.Errorf("chat app folder holds %v, want %v", got, want)
	}
}

func TestInstallUpdateAndRemove(t *testing.T) {
	priv := signingKey(t)
	dir := t.TempDir()
	src := offer(priv, "1.0.0", buildA, chatZip(t, buildA))
	in := &Installer{Source: src, InstallDir: dir}

	if changed, err := in.Sync(context.Background()); err != nil || !changed {
		t.Fatalf("changed=%v err=%v", changed, err)
	}
	if got := Executable(dir); got != filepath.Join(dir, folderName, buildA[:16], executableName) {
		t.Fatalf("executable = %q", got)
	}

	// A later release with the same chat app is not downloaded again.
	src.pkg.Version = "1.1.0"
	if changed, err := in.Sync(context.Background()); err != nil || changed || src.downloads != 1 {
		t.Fatalf("changed=%v err=%v downloads=%d", changed, err, src.downloads)
	}

	in.Source = offer(priv, "1.2.0", buildB, chatZip(t, buildB))
	if changed, err := in.Sync(context.Background()); err != nil || !changed {
		t.Fatalf("changed=%v err=%v", changed, err)
	}
	assertNoLeftovers(t, dir, buildB[:16], currentFile)

	// Going back to an older signed release is refused.
	in.Source = offer(priv, "1.0.0", buildA, chatZip(t, buildA))
	if _, err := in.Sync(context.Background()); err == nil || Current(dir).BuildID != buildB {
		t.Fatalf("downgrade: err=%v current=%+v", err, Current(dir))
	}

	if err := Remove(dir); err != nil || Executable(dir) != "" {
		t.Fatalf("remove: err=%v executable=%q", err, Executable(dir))
	}
	assertNoLeftovers(t, dir)
}

func TestRejectedPackagesKeepTheInstalledApp(t *testing.T) {
	priv := signingKey(t)
	_, otherKey, _ := ed25519.GenerateKey(rand.Reader)
	good := chatZip(t, buildB)
	unsigned := offer(priv, "2.0.0", buildB, good)
	unsigned.pkg.Signature = ""
	tampered := offer(priv, "2.0.0", buildB, good)
	tampered.body = append([]byte("x"), good...)
	interrupted := offer(priv, "2.0.0", buildB, good)
	interrupted.err = errors.New("connection reset")
	traversal := map[string]string{buildIDFile: buildB, executableName: "x", "../../escaped.txt": "x"}

	for name, src := range map[string]*fakeSource{
		"unsigned":       unsigned,
		"wrong key":      offer(otherKey, "2.0.0", buildB, good),
		"tampered":       tampered,
		"interrupted":    interrupted,
		"wrong build":    offer(priv, "2.0.0", buildB, chatZip(t, buildA)),
		"no executable":  offer(priv, "2.0.0", buildB, zipOf(t, map[string]string{buildIDFile: buildB})),
		"path traversal": offer(priv, "2.0.0", buildB, zipOf(t, traversal)),
		"not a zip":      offer(priv, "2.0.0", buildB, []byte("nope")),
		"bad build id":   offer(priv, "2.0.0", "../x", good),
	} {
		t.Run(name, func(t *testing.T) {
			dir := t.TempDir()
			in := &Installer{Source: offer(priv, "1.0.0", buildA, chatZip(t, buildA)), InstallDir: dir}
			if _, err := in.Sync(context.Background()); err != nil {
				t.Fatal(err)
			}
			in.Source = src
			if changed, err := in.Sync(context.Background()); err == nil || changed {
				t.Fatalf("changed=%v err=%v", changed, err)
			}
			if c := Current(dir); c == nil || c.BuildID != buildA {
				t.Fatalf("current = %+v", c)
			}
			assertNoLeftovers(t, dir, buildA[:16], currentFile)
		})
	}
}

func TestUnavailableAndDamagedInstalls(t *testing.T) {
	priv := signingKey(t)
	dir := t.TempDir()
	in := &Installer{Source: &fakeSource{}, InstallDir: dir}
	if _, err := in.Sync(context.Background()); !errors.Is(err, ErrUnavailable) {
		t.Fatalf("err = %v", err)
	}

	in.Source = offer(priv, "1.0.0", buildA, chatZip(t, buildA))
	if _, err := in.Sync(context.Background()); err != nil {
		t.Fatal(err)
	}
	if err := os.Remove(Executable(dir)); err != nil {
		t.Fatal(err)
	}
	if Executable(dir) != "" {
		t.Fatal("a missing executable must not be offered to the UI")
	}
	if changed, err := in.Sync(context.Background()); err != nil || !changed || Executable(dir) == "" {
		t.Fatalf("repair: changed=%v err=%v", changed, err)
	}

	if err := os.WriteFile(filepath.Join(dir, folderName, currentFile), []byte(`{"build_id":"../../x"}`), 0o644); err != nil {
		t.Fatal(err)
	}
	if Current(dir) != nil {
		t.Fatal("accepted an invalid build ID from disk")
	}
}

// TestInstallsTheReleasePackage installs the real zip that the Tray Windows
// check workflow built with chat-shell/package-windows.ps1.
func TestInstallsTheReleasePackage(t *testing.T) {
	path := os.Getenv("CHAT_APP_ZIP")
	if path == "" {
		t.Skip("CHAT_APP_ZIP is not set")
	}
	body, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	zr, err := zip.NewReader(bytes.NewReader(body), int64(len(body)))
	if err != nil {
		t.Fatal(err)
	}
	f, err := zr.Open(buildIDFile)
	if err != nil {
		t.Fatal(err)
	}
	id, _ := io.ReadAll(f)
	dir := t.TempDir()
	in := &Installer{Source: offer(signingKey(t), "1.0.0", strings.TrimSpace(string(id)), body), InstallDir: dir}
	if changed, err := in.Sync(context.Background()); err != nil || !changed || Executable(dir) == "" {
		t.Fatalf("changed=%v err=%v executable=%q", changed, err, Executable(dir))
	}
}
