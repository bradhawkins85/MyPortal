// Package chatapp installs the chat app (myportal-tray-chat and its Electron
// runtime) on Windows and macOS, whose installers leave it out because of its
// size.
//
// The tray service downloads it from MyPortal when chat is enabled, checks
// the project's release signature and unpacks it next to the tray binaries, in
// %ProgramFiles%\MyPortalTray or /Library/MyPortal/Tray:
//
//	chat-app/<build>/myportal-tray-chat.exe (or .app)
//	chat-app/current.json
//
// Those folders are writable by administrators only, so the tray UI can trust
// what it finds there. Each build has its own folder and current.json is
// written last, so an open chat window never blocks an update and a
// half-finished install is never launched.
package chatapp

import (
	"archive/zip"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"regexp"
	"runtime"
	"strings"
	"time"

	"github.com/bradhawkins85/myportal-tray/internal/api"
	"github.com/bradhawkins85/myportal-tray/internal/release"
	"github.com/bradhawkins85/myportal-tray/internal/updater"
)

const (
	folderName      = "chat-app"
	macBundleName   = "myportal-tray-chat.app"
	buildIDFile     = "build-id.txt"
	currentFile     = "current.json"
	downloadPattern = "download-*.zip"

	maxUnpackedBytes = 2 << 30
	maxEntries       = 10000
)

// executableName is the chat app's program, relative to its build folder.
var executableName = executableFor(runtime.GOOS)

func executableFor(goos string) string {
	if goos == "darwin" {
		return filepath.Join(macBundleName, "Contents", "MacOS", "myportal-tray-chat")
	}
	return "myportal-tray-chat.exe"
}

// AssetName is the signed release asset for this device.
func AssetName() string { return api.ChatAppAssetName(runtime.GOOS, runtime.GOARCH) }

var buildIDPattern = regexp.MustCompile(`^[0-9a-f]{64}$`)

// ErrUnavailable means the portal has no chat app to offer yet.
var ErrUnavailable = errors.New("MyPortal has no signed chat app to offer yet")

// Source is the part of the MyPortal client the installer uses.
type Source interface {
	GetChatApp(ctx context.Context, goos, goarch string) (*api.ChatAppPackage, error)
	DownloadChatApp(ctx context.Context, assetName, downloadPath string, w io.Writer) error
}

// Installed describes the chat app build in use on this device.
type Installed struct {
	BuildID string `json:"build_id"`
	Version string `json:"version"`
}

// Installer keeps the chat app under InstallDir up to date.
type Installer struct {
	Source     Source
	InstallDir string
}

// Current returns the installed build, or nil when there is none that works.
func Current(installDir string) *Installed {
	data, err := os.ReadFile(filepath.Join(installDir, folderName, currentFile))
	if err != nil {
		return nil
	}
	var in Installed
	if json.Unmarshal(data, &in) != nil || !buildIDPattern.MatchString(in.BuildID) {
		return nil
	}
	info, err := os.Stat(filepath.Join(buildDir(installDir, in.BuildID), executableName))
	if err != nil || !info.Mode().IsRegular() {
		return nil
	}
	return &in
}

// Executable returns the installed chat app's path, or "" when there is none.
func Executable(installDir string) string {
	in := Current(installDir)
	if in == nil {
		return ""
	}
	return filepath.Join(buildDir(installDir, in.BuildID), executableName)
}

// Remove deletes the chat app, for an uninstall.
func Remove(installDir string) error {
	return os.RemoveAll(filepath.Join(installDir, folderName))
}

// RemoveBundled deletes the chat app that macOS packages used to include, once
// it is no longer needed. It reports whether it removed one.
func RemoveBundled(installDir string) bool {
	path := filepath.Join(installDir, macBundleName)
	if _, err := os.Lstat(path); err != nil || inUse(path) {
		return false
	}
	return os.RemoveAll(path) == nil
}

// buildDir shortens the build ID to keep Electron's paths well under the
// Windows path limit.
func buildDir(installDir, buildID string) string {
	return filepath.Join(installDir, folderName, buildID[:16])
}

// Sync installs the build MyPortal offers unless this device already has it.
// It reports whether anything was installed.
func (i *Installer) Sync(ctx context.Context) (bool, error) {
	pkg, err := i.Source.GetChatApp(ctx, runtime.GOOS, runtime.GOARCH)
	if err != nil {
		return false, err
	}
	if pkg == nil {
		return false, ErrUnavailable
	}
	if !buildIDPattern.MatchString(pkg.BuildID) {
		return false, errors.New("chat app: invalid build ID")
	}
	current := Current(i.InstallDir)
	if current != nil {
		if current.BuildID == pkg.BuildID {
			i.cleanUp(current.BuildID)
			return false, nil
		}
		// An old release is still correctly signed, so refuse to go back to
		// one: it could carry a browser engine with known holes.
		if release.CanonicalVersion(pkg.Version) != release.CanonicalVersion(current.Version) &&
			!updater.IsNewer(pkg.Version, current.Version) {
			return false, fmt.Errorf("chat app: refusing %s, which is older than the installed %s", pkg.Version, current.Version)
		}
	}
	root := filepath.Join(i.InstallDir, folderName)
	if err := os.MkdirAll(root, 0o755); err != nil {
		return false, err
	}
	i.cleanUp(buildIDOf(current))

	archive, err := i.download(ctx, root, pkg)
	if err != nil {
		return false, err
	}
	defer os.Remove(archive)
	dir := buildDir(i.InstallDir, pkg.BuildID)
	if err := os.RemoveAll(dir); err != nil {
		return false, fmt.Errorf("chat app: clear unfinished install: %w", err)
	}
	if err := unpack(ctx, archive, dir, pkg.BuildID); err != nil {
		_ = os.RemoveAll(dir)
		return false, err
	}
	if err := writeCurrent(root, Installed{BuildID: pkg.BuildID, Version: pkg.Version}); err != nil {
		return false, err
	}
	i.cleanUp(pkg.BuildID)
	return true, nil
}

func buildIDOf(in *Installed) string {
	if in == nil {
		return ""
	}
	return in.BuildID
}

// download fetches the zip and verifies it before anything is unpacked.
func (i *Installer) download(ctx context.Context, root string, pkg *api.ChatAppPackage) (path string, err error) {
	f, err := os.CreateTemp(root, downloadPattern)
	if err != nil {
		return "", err
	}
	defer func() {
		if err != nil {
			_ = os.Remove(f.Name())
		}
	}()
	digest := sha256.New()
	err = i.Source.DownloadChatApp(ctx, AssetName(), pkg.DownloadPath, io.MultiWriter(f, digest))
	if closeErr := f.Close(); err == nil {
		err = closeErr
	}
	if err != nil {
		return "", err
	}
	actual := hex.EncodeToString(digest.Sum(nil))
	if !strings.EqualFold(actual, strings.TrimSpace(pkg.Sha256)) {
		return "", fmt.Errorf("chat app: SHA-256 mismatch: got %s want %s", actual, pkg.Sha256)
	}
	if err := release.Verify(AssetName(), pkg.Version, actual, pkg.Signature); err != nil {
		return "", fmt.Errorf("chat app: %w", err)
	}
	return f.Name(), nil
}

func unpack(ctx context.Context, archive, dir, buildID string) error {
	zr, err := zip.OpenReader(archive)
	if err != nil {
		return fmt.Errorf("chat app: open download: %w", err)
	}
	defer zr.Close()
	if len(zr.File) > maxEntries {
		return errors.New("chat app: too many files in the download")
	}
	if err := os.MkdirAll(dir, 0o755); err != nil {
		return err
	}
	remaining := int64(maxUnpackedBytes)
	var links []*zip.File
	for _, entry := range zr.File {
		if err := ctx.Err(); err != nil {
			return err
		}
		name := filepath.FromSlash(entry.Name)
		if !filepath.IsLocal(name) {
			return fmt.Errorf("chat app: unsafe path %q in the download", entry.Name)
		}
		target := filepath.Join(dir, name)
		if entry.FileInfo().IsDir() {
			if err := os.MkdirAll(target, 0o755); err != nil {
				return err
			}
			continue
		}
		if entry.Mode()&os.ModeSymlink != 0 {
			links = append(links, entry)
			continue
		}
		if !entry.Mode().IsRegular() {
			return fmt.Errorf("chat app: %q in the download is not a file", entry.Name)
		}
		n, err := unpackFile(entry, target, remaining)
		if err != nil {
			return fmt.Errorf("chat app: unpack %s: %w", entry.Name, err)
		}
		remaining -= n
	}
	if err := unpackLinks(links, dir); err != nil {
		return err
	}
	got, err := os.ReadFile(filepath.Join(dir, buildIDFile))
	if err != nil {
		return fmt.Errorf("chat app: %w", err)
	}
	if strings.TrimSpace(string(got)) != buildID {
		return errors.New("chat app: the download is a different build from the one offered")
	}
	if _, err := os.Stat(filepath.Join(dir, executableName)); err != nil {
		return fmt.Errorf("chat app: %w", err)
	}
	return nil
}

// unpackLinks creates the links a macOS app bundle's frameworks use. They are
// made after every file is written, so no file is ever written through one, and
// each must lead to something inside dir.
func unpackLinks(links []*zip.File, dir string) error {
	if len(links) == 0 {
		return nil
	}
	root, err := filepath.EvalSymlinks(dir)
	if err != nil {
		return err
	}
	paths := make([]string, 0, len(links))
	for _, entry := range links {
		src, err := entry.Open()
		if err != nil {
			return err
		}
		target, err := io.ReadAll(io.LimitReader(src, 1024))
		src.Close()
		if err != nil {
			return err
		}
		path := filepath.Join(dir, filepath.FromSlash(entry.Name))
		if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
			return err
		}
		if err := os.Symlink(string(target), path); err != nil {
			return fmt.Errorf("chat app: link %s: %w", entry.Name, err)
		}
		paths = append(paths, path)
	}
	for _, path := range paths {
		resolved, err := filepath.EvalSymlinks(path)
		if err != nil {
			return fmt.Errorf("chat app: broken link in the download: %w", err)
		}
		if rel, err := filepath.Rel(root, resolved); err != nil || !filepath.IsLocal(rel) {
			return fmt.Errorf("chat app: unsafe link %s in the download", filepath.Base(path))
		}
	}
	return nil
}

func unpackFile(entry *zip.File, target string, limit int64) (int64, error) {
	if err := os.MkdirAll(filepath.Dir(target), 0o755); err != nil {
		return 0, err
	}
	src, err := entry.Open()
	if err != nil {
		return 0, err
	}
	defer src.Close()
	mode := os.FileMode(0o644)
	if entry.Mode()&0o111 != 0 {
		mode = 0o755
	}
	dst, err := os.OpenFile(target, os.O_CREATE|os.O_EXCL|os.O_WRONLY, mode)
	if err != nil {
		return 0, err
	}
	n, err := io.Copy(dst, io.LimitReader(src, limit+1))
	if closeErr := dst.Close(); err == nil {
		err = closeErr
	}
	if err == nil && n > limit {
		err = errors.New("the unpacked chat app is too large")
	}
	return n, err
}

// writeCurrent switches to a build. The rename is retried because Windows
// refuses it for the moment the tray UI has the file open.
func writeCurrent(root string, in Installed) error {
	data, err := json.Marshal(in)
	if err != nil {
		return err
	}
	tmp := filepath.Join(root, currentFile+".new")
	if err := os.WriteFile(tmp, data, 0o644); err != nil {
		return err
	}
	for attempt := 0; ; attempt++ {
		err = os.Rename(tmp, filepath.Join(root, currentFile))
		if err == nil || attempt == 9 {
			return err
		}
		time.Sleep(200 * time.Millisecond)
	}
}

// cleanUp removes interrupted downloads and every build but keep. A build
// whose chat window is still open cannot be deleted; a later sync removes it.
func (i *Installer) cleanUp(keep string) {
	root := filepath.Join(i.InstallDir, folderName)
	entries, err := os.ReadDir(root)
	if err != nil {
		return
	}
	for _, entry := range entries {
		if entry.Name() == currentFile || (keep != "" && entry.Name() == keep[:16]) {
			continue
		}
		path := filepath.Join(root, entry.Name())
		// Windows refuses to delete a running program. Try that first, so the
		// other files of a build that is still open are left alone.
		if inUse(path) {
			continue
		}
		if err := os.Remove(filepath.Join(path, executableName)); err != nil && entry.IsDir() && !errors.Is(err, os.ErrNotExist) {
			continue
		}
		_ = os.RemoveAll(path)
	}
}
