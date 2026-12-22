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
	"runtime"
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

func (f *fakeSource) GetChatApp(context.Context, string, string) (*api.ChatAppPackage, error) {
	return f.pkg, nil
}

func (f *fakeSource) DownloadChatApp(_ context.Context, _, _ string, w io.Writer) error {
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
		Signature: base64.StdEncoding.EncodeToString(ed25519.Sign(priv, release.Manifest(AssetName(), version, digest))),
	}}
}

func chatZip(t *testing.T, buildID string) []byte {
	return zipOf(t, map[string]string{
		buildIDFile: buildID + "\n", filepath.ToSlash(executableName): "exe " + buildID, "resources/app.asar": "app",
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
	traversal := map[string]string{buildIDFile: buildB, filepath.ToSlash(executableName): "x", "../../escaped.txt": "x"}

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

// TestInstallsTheReleasePackage installs the real zip that the tray check
// workflows built, into CHAT_APP_INSTALL_DIR when that is set.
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
	dir := os.Getenv("CHAT_APP_INSTALL_DIR")
	if dir == "" {
		dir = t.TempDir()
	}
	in := &Installer{Source: offer(signingKey(t), "1.0.0", strings.TrimSpace(string(id)), body), InstallDir: dir}
	if changed, err := in.Sync(context.Background()); err != nil || !changed || Executable(dir) == "" {
		t.Fatalf("changed=%v err=%v executable=%q", changed, err, Executable(dir))
	}
}

type link struct{ name, target string }

func zipWithLinks(t *testing.T, links ...link) []byte {
	t.Helper()
	var buf bytes.Buffer
	zw := zip.NewWriter(&buf)
	add := func(name, body string, mode os.FileMode) {
		h := &zip.FileHeader{Name: name}
		h.SetMode(mode)
		w, err := zw.CreateHeader(h)
		if err != nil {
			t.Fatal(err)
		}
		_, _ = w.Write([]byte(body))
	}
	// Links come first, to prove files are never written through them.
	for _, l := range links {
		add(l.name, l.target, os.ModeSymlink|0o777)
	}
	add(buildIDFile, buildA, 0o644)
	add(filepath.ToSlash(executableName), "exe", 0o755)
	add("Framework/Versions/A/lib", "lib", 0o755)
	if err := zw.Close(); err != nil {
		t.Fatal(err)
	}
	return buf.Bytes()
}

func TestAppBundleLinksAndPermissions(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("the Windows chat app has no links")
	}
	priv := signingKey(t)
	dir := t.TempDir()
	body := zipWithLinks(t, link{"Framework/Versions/Current", "A"}, link{"Framework/lib", "Versions/Current/lib"})
	in := &Installer{Source: offer(priv, "1.0.0", buildA, body), InstallDir: dir}
	if _, err := in.Sync(context.Background()); err != nil {
		t.Fatal(err)
	}
	root := buildDir(dir, buildA)
	if data, err := os.ReadFile(filepath.Join(root, "Framework", "lib")); err != nil || string(data) != "lib" {
		t.Fatalf("link: %q %v", data, err)
	}
	for name, want := range map[string]os.FileMode{executableName: 0o755, buildIDFile: 0o644} {
		if info, err := os.Stat(filepath.Join(root, name)); err != nil || info.Mode().Perm() != want {
			t.Errorf("%s: %v %v", name, info.Mode(), err)
		}
	}

	for name, links := range map[string][]link{
		"absolute":      {{"x", "/etc/passwd"}},
		"parent":        {{"x", "../../.."}},
		"through links": {{"Framework/Versions/d", "../../Framework"}, {"Framework/Versions/x", "d/../../.."}},
		"broken":        {{"x", "missing"}},
	} {
		in := &Installer{Source: offer(priv, "1.0.0", buildA, zipWithLinks(t, links...)), InstallDir: t.TempDir()}
		if changed, err := in.Sync(context.Background()); err == nil || changed {
			t.Errorf("%s link accepted: changed=%v err=%v", name, changed, err)
		}
	}
}

func TestRemoveBundled(t *testing.T) {
	dir := t.TempDir()
	if RemoveBundled(dir) {
		t.Fatal("reported removing an app that was not there")
	}
	if err := os.MkdirAll(filepath.Join(dir, macBundleName, "Contents"), 0o755); err != nil {
		t.Fatal(err)
	}
	if !RemoveBundled(dir) {
		t.Fatal("the bundled app was not removed")
	}
	assertNoLeftovers(t, dir)
}

func TestMacExecutableIsInsideTheBundle(t *testing.T) {
	want := filepath.Join("myportal-tray-chat.app", "Contents", "MacOS", "myportal-tray-chat")
	if got := executableFor("darwin"); got != want {
		t.Fatalf("got %q want %q", got, want)
	}
}
