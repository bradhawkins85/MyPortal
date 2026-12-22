package main

import (
	"context"
	"errors"
	"math/rand"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"time"

	"github.com/bradhawkins85/myportal-tray/internal/api"
	"github.com/bradhawkins85/myportal-tray/internal/chatapp"
	"github.com/bradhawkins85/myportal-tray/internal/logger"
)

// removeChatAppCommand is the subcommand the MSI runs on uninstall, because
// Windows Installer only removes files it installed itself.
const removeChatAppCommand = "remove-chat-app"

const (
	// chatAppStagger spreads a fleet's first download after chat is turned on.
	chatAppStagger       = 15 * time.Minute
	chatAppCheckInterval = 6 * time.Hour
	chatAppFirstRetry    = 15 * time.Minute
)

// chatAppSchedule decides when to check for the chat app.
type chatAppSchedule struct {
	next    time.Time
	retry   time.Duration
	stagger func(time.Duration) time.Duration
}

// due reports whether to check now. The first check is staggered.
func (s *chatAppSchedule) due(now time.Time, wanted bool) bool {
	if !wanted {
		s.next, s.retry = time.Time{}, 0
		return false
	}
	if s.next.IsZero() {
		s.next = now.Add(s.stagger(chatAppStagger))
	}
	return !now.Before(s.next)
}

// done sets the next check: hours away after a success, and at growing
// intervals after a failure.
func (s *chatAppSchedule) done(now time.Time, err error) {
	wait := chatAppCheckInterval
	if err == nil {
		s.retry = 0
	} else {
		s.retry = min(max(2*s.retry, chatAppFirstRetry), chatAppCheckInterval)
		wait = s.retry
	}
	s.next = now.Add(wait + s.stagger(wait/5))
}

// chatAppWanted reports whether this device should hold the chat app. An
// installed copy is kept current even while chat is off, so an old browser
// engine is never left behind for the next time chat is used.
func chatAppWanted(cfg *api.ConfigResponse, installed bool) bool {
	if cfg == nil || cfg.ChatClientMode == "browser" {
		return false
	}
	return cfg.ChatEnabled || installed
}

func trayInstallDir() (string, error) {
	exe, err := os.Executable()
	if err != nil {
		return "", err
	}
	return filepath.Dir(exe), nil
}

// chatAppLoop downloads and updates the chat app, which the Windows and macOS
// installers do not include. Linux desktops use a browser window.
func (d *daemon) chatAppLoop(ctx context.Context) {
	if runtime.GOOS != "windows" && runtime.GOOS != "darwin" {
		return
	}
	dir, err := trayInstallDir()
	if err != nil {
		logger.Error("Chat app: cannot find the install folder: %v", err)
		return
	}
	installer := &chatapp.Installer{Source: d.client, InstallDir: dir}
	schedule := chatAppSchedule{stagger: func(limit time.Duration) time.Duration {
		return time.Duration(rand.Int63n(int64(limit) + 1))
	}}
	ticker := time.NewTicker(time.Minute)
	defer ticker.Stop()
	for {
		cfg := d.currentConfig()
		installed := chatapp.Current(dir) != nil
		wanted := chatAppWanted(cfg, installed)
		// A Mac upgraded from a release that bundled the chat app keeps using
		// that copy until the download has replaced it.
		if cfg != nil && (installed || !wanted) && chatapp.RemoveBundled(dir) {
			logger.Info("Removed the chat app bundled with an earlier release")
		}
		if schedule.due(time.Now(), wanted) {
			syncCtx, cancel := context.WithTimeout(ctx, 45*time.Minute)
			changed, err := installer.Sync(syncCtx)
			cancel()
			switch {
			case ctx.Err() != nil:
				return
			case errors.Is(err, chatapp.ErrUnavailable):
				logger.Info("Chat app: %v; chat opens in a browser window until then", err)
			case err != nil:
				logger.Warn("Chat app: %v; will retry", err)
			case changed:
				logger.Info("Chat app installed (release %s)", chatapp.Current(dir).Version)
			}
			schedule.done(time.Now(), err)
		}
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
		}
	}
}

// removeChatApp deletes the downloaded chat app. Any open chat window is
// closed first, because Windows cannot delete a running program.
func removeChatApp() error {
	dir, err := trayInstallDir()
	if err != nil {
		return err
	}
	if runtime.GOOS == "windows" {
		if root := os.Getenv("SystemRoot"); root != "" {
			_ = exec.Command(filepath.Join(root, "System32", "taskkill.exe"), "/F", "/T", "/IM", "myportal-tray-chat.exe").Run()
		}
	}
	for attempt := 0; ; attempt++ {
		err = chatapp.Remove(dir)
		if err == nil || attempt == 9 {
			return err
		}
		time.Sleep(500 * time.Millisecond)
	}
}
