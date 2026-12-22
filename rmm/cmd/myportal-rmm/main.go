// myportal-rmm is MyPortal's RMM agent. It is a separate program from the
// tray app: the tray app installs it, and it runs scripts MyPortal pushes.
//
// Usage:
//
//	myportal-rmm enrol --url https://portal.example.com   (tray token in MYPORTAL_TRAY_TOKEN)
//	myportal-rmm install      install and start the background service
//	myportal-rmm uninstall    stop and remove the background service
//	myportal-rmm run          run in the foreground (the service runs this)
//	myportal-rmm version
//
// Enrolment uses the tray device's own token so the agent joins the same
// company and asset as the tray app. The token is read from the
// MYPORTAL_TRAY_TOKEN environment variable or --tray-token-file, never the
// command line, so it does not show up in process listings.
package main

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"errors"
	"flag"
	"fmt"
	"log"
	mrand "math/rand/v2"
	"os"
	"os/signal"
	"path/filepath"
	"runtime"
	"runtime/debug"
	"strings"
	"sync"
	"syscall"
	"time"

	"github.com/kardianos/service"

	"github.com/bradhawkins85/myportal-rmm/internal/agentkey"
	"github.com/bradhawkins85/myportal-rmm/internal/checks"
	"github.com/bradhawkins85/myportal-rmm/internal/client"
	"github.com/bradhawkins85/myportal-rmm/internal/eventlog"
	"github.com/bradhawkins85/myportal-rmm/internal/runner"
	"github.com/bradhawkins85/myportal-rmm/internal/state"
	"github.com/bradhawkins85/myportal-rmm/internal/thermal"
)

// Version is set at build time with -ldflags "-X main.Version=...".
var Version = "0.0.0-dev"

const (
	pollWait      = 25 * time.Second
	maxConcurrent = 4
	checkinEvery  = 2 * time.Hour
	// A result is retried for this long (MyPortal may be restarting) before
	// the run is given up; MyPortal then marks it failed on the next poll.
	reportFor      = 30 * time.Minute
	reportMaxDelay = time.Minute

	eventLogStartDelay = 30 * time.Second
	eventLogsOffWait   = 15 * time.Minute

	checksStartDelay = 45 * time.Second
	checksOffWait    = 5 * time.Minute
)

// jobStartDelay holds scripts after the service starts. Application control
// such as ThreatLocker may still be starting with Windows, and a script file
// written before it is ready is seen without its creating process, so rules
// that allow files created by myportal-rmm.exe do not match and it is blocked.
// Jobs are still collected meanwhile, so the device stays connected.
var jobStartDelay = 3 * time.Minute

func main() {
	log.SetFlags(log.LstdFlags | log.LUTC)
	if len(os.Args) < 2 {
		usage()
		os.Exit(2)
	}
	var err error
	switch os.Args[1] {
	case "enrol", "enroll":
		err = enrol(os.Args[2:])
	case "install":
		err = control("install")
	case "uninstall":
		err = control("uninstall")
	case "verify":
		err = verifyConnection()
	case "run":
		err = runService()
	case "version", "--version":
		fmt.Println(Version)
	default:
		usage()
		os.Exit(2)
	}
	if err != nil {
		log.Fatalf("myportal-rmm %s: %v", os.Args[1], err)
	}
}

func usage() {
	fmt.Fprintln(os.Stderr, "usage: myportal-rmm enrol --url URL | install | uninstall | verify | run | version")
}

func details(r *runner.Runner) client.Details {
	hostname, _ := os.Hostname()
	return client.Details{
		Hostname:             hostname,
		OS:                   runtime.GOOS,
		OSVersion:            osVersion(),
		Arch:                 runtime.GOARCH,
		AgentVersion:         Version,
		Shells:               r.AvailableShells(),
		ScriptFilesSupported: true,
		RunAnywaySupported:   true,
		RunAsUserSupported:   true,
		LiveToolsSupported:   true,
	}
}

func newUID() string {
	buf := make([]byte, 16)
	if _, err := rand.Read(buf); err != nil {
		panic(err)
	}
	return hex.EncodeToString(buf)
}

func enrol(args []string) error {
	fs := flag.NewFlagSet("enrol", flag.ContinueOnError)
	portal := fs.String("url", "", "MyPortal address, e.g. https://portal.example.com")
	tokenFile := fs.String("tray-token-file", "", "file holding the tray device's token")
	if err := fs.Parse(args); err != nil {
		return err
	}
	token := strings.TrimSpace(os.Getenv("MYPORTAL_TRAY_TOKEN"))
	if *tokenFile != "" {
		data, err := os.ReadFile(*tokenFile)
		if err != nil {
			return err
		}
		token = strings.TrimSpace(string(data))
	}
	if *portal == "" || token == "" {
		return errors.New("--url and the tray token (MYPORTAL_TRAY_TOKEN or --tray-token-file) are required")
	}
	if !strings.HasPrefix(strings.ToLower(*portal), "https://") && os.Getenv("MYPORTAL_RMM_ALLOW_HTTP") != "1" {
		return errors.New("--url must use https://")
	}
	prepareStateDir()
	existing, err := state.Load()
	uid := existing.AgentUID
	currentToken := ""
	if existing.PortalURL == strings.TrimRight(*portal, "/") {
		currentToken = existing.AuthToken
	}
	if err != nil || uid == "" {
		uid = newUID()
		currentToken = ""
	}
	encodedKey, enrolKey, err := enrolmentKey(existing, uid, currentToken)
	if err != nil {
		return err
	}
	r := runner.New(os.TempDir())
	ctx, cancel := context.WithTimeout(context.Background(), time.Minute)
	defer cancel()
	result, err := client.Enrol(ctx, *portal, token, uid, currentToken, enrolKey, details(r))
	if err != nil {
		return err
	}
	if err := state.Save(state.State{
		PortalURL:  strings.TrimRight(*portal, "/"),
		AgentUID:   result.AgentUID,
		AuthToken:  result.AuthToken,
		PrivateKey: encodedKey,
	}); err != nil {
		return err
	}
	log.Printf("enrolled as %s; state saved to %s", result.AgentUID, state.Path())
	return nil
}

// enrolmentKey keeps the agent's existing key (or makes one) and, when
// re-keying with the current token, signs the request with that key so
// MyPortal knows this is the agent's own installation.
func enrolmentKey(existing state.State, uid, currentToken string) (string, client.EnrolKey, error) {
	key, err := agentkey.Parse(existing.PrivateKey)
	encoded := existing.PrivateKey
	if err != nil || existing.AgentUID != uid {
		if key, encoded, err = agentkey.New(); err != nil {
			return "", client.EnrolKey{}, err
		}
		// A new key cannot prove anything about an earlier enrolment.
		return encoded, client.EnrolKey{PublicKey: agentkey.PublicKey(key)}, nil
	}
	public := agentkey.PublicKey(key)
	enrolKey := client.EnrolKey{PublicKey: public}
	if currentToken != "" {
		enrolKey.Proof = agentkey.Sign(key, agentkey.EnrolMessage(uid, currentToken, public))
	}
	return encoded, enrolKey, nil
}

// ensureAgentKey gives an agent enrolled by an older release its own key and
// registers it with MyPortal. MyPortal keeps the first key it receives, so
// later starts just confirm it.
func ensureAgentKey(ctx context.Context, api *client.Client, st *state.State) {
	if _, err := agentkey.Parse(st.PrivateKey); err != nil {
		_, encoded, err := agentkey.New()
		if err != nil {
			log.Printf("could not make the agent key: %v", err)
			return
		}
		updated := *st
		updated.PrivateKey = encoded
		if err := state.Save(updated); err != nil {
			log.Printf("could not save the agent key: %v", err)
			return
		}
		*st = updated
	}
	key, _ := agentkey.Parse(st.PrivateKey)
	regCtx, cancel := context.WithTimeout(ctx, 30*time.Second)
	defer cancel()
	switch err := api.RegisterKey(regCtx, agentkey.PublicKey(key)); {
	case err == nil:
	case errors.Is(err, client.ErrKeyUnsupported):
	case errors.Is(err, client.ErrKeyConflict):
		log.Printf("MyPortal holds a different key for this agent; live sessions will be refused until it is re-enrolled")
	default:
		log.Printf("could not register the agent key: %v", err)
	}
}

type program struct {
	cancel context.CancelFunc
	done   chan struct{}
}

func (p *program) Start(s service.Service) error {
	ctx, cancel := context.WithCancel(context.Background())
	p.cancel = cancel
	p.done = make(chan struct{})
	go func() {
		defer close(p.done)
		loop(ctx)
	}()
	return nil
}

func (p *program) Stop(s service.Service) error {
	if p.cancel != nil {
		p.cancel()
	}
	if p.done != nil {
		select {
		case <-p.done:
		case <-time.After(20 * time.Second):
		}
	}
	return nil
}

func serviceConfig() *service.Config {
	executable, _ := os.Executable()
	return &service.Config{
		Name:        "MyPortalRMMAgent",
		DisplayName: "MyPortal RMM Agent",
		Description: "Runs scripts pushed from MyPortal.",
		Executable:  executable,
		Arguments:   []string{"run"},
	}
}

func control(action string) error {
	svc, err := service.New(&program{}, serviceConfig())
	if err != nil {
		return err
	}
	if action == "install" {
		if _, err := state.Load(); err != nil {
			return fmt.Errorf("enrol before installing the service: %w", err)
		}
		if err := service.Control(svc, "install"); err != nil && !strings.Contains(err.Error(), "already exists") {
			return err
		}
		if err := configureServiceResilience(serviceConfig().Name); err != nil {
			return err
		}
		return service.Control(svc, "start")
	}
	if err := uninstallService(svc.Status, func(action string) error { return service.Control(svc, action) }); err != nil {
		return err
	}
	return removeSafeBootRegistration(serviceConfig().Name)
}

// Uninstall is idempotent, including when the service disappears between the
// status query and deletion. Some service backends return a wrapped native
// error or a named-service error rather than service.ErrNotInstalled.
func serviceNotInstalled(err error) bool {
	return errors.Is(err, service.ErrNotInstalled) || platformServiceNotInstalled(err)
}

func uninstallService(status func() (service.Status, error), control func(string) error) error {
	if _, err := status(); serviceNotInstalled(err) {
		return nil
	} else if err != nil {
		return fmt.Errorf("query agent service: %w", err)
	}
	_ = control("stop")
	err := control("uninstall")
	if serviceNotInstalled(err) {
		return nil
	}
	// The Windows backend replaces any OpenService error with this message,
	// including access denied. Confirm absence before treating it as success.
	if err != nil && strings.Contains(err.Error(), "service MyPortalRMMAgent is not installed") {
		if _, statusErr := status(); serviceNotInstalled(statusErr) {
			return nil
		}
	}
	return err
}

// verifyConnection checks the installed service and the saved agent credentials.
// It sends a real check-in so the portal sees the restored version immediately.
func verifyConnection() error {
	st, err := state.Load()
	if err != nil {
		return fmt.Errorf("load agent enrolment: %w", err)
	}
	svc, err := service.New(&program{}, serviceConfig())
	if err != nil {
		return err
	}
	ctx, cancel := context.WithTimeout(context.Background(), 45*time.Second)
	defer cancel()
	return verifyAgent(ctx, svc.Status, func(ctx context.Context) error {
		return client.New(st.PortalURL, st.AuthToken).Checkin(ctx, details(runner.New(os.TempDir())))
	})
}

func verifyAgent(ctx context.Context, serviceStatus func() (service.Status, error), checkin func(context.Context) error) error {
	// Service managers can take a moment to finish starting the process.
	for {
		status, err := serviceStatus()
		if err != nil {
			return fmt.Errorf("query agent service: %w", err)
		}
		if status == service.StatusRunning {
			if err := checkin(ctx); err != nil {
				return fmt.Errorf("agent portal check-in: %w", err)
			}
			return nil
		}
		select {
		case <-ctx.Done():
			return fmt.Errorf("agent service did not start: %w", ctx.Err())
		case <-time.After(time.Second):
		}
	}
}

func runService() error {
	prg := &program{}
	svc, err := service.New(prg, serviceConfig())
	if err != nil {
		return err
	}
	if !service.Interactive() {
		// Repairs recovery and Safe Mode settings on agents installed before
		// they were applied at install time.
		if err := configureServiceResilience(serviceConfig().Name); err != nil {
			log.Printf("configure service recovery: %v", err)
		}
		return svc.Run()
	}
	if err := prg.Start(svc); err != nil {
		return err
	}
	stop := make(chan os.Signal, 1)
	signal.Notify(stop, os.Interrupt, syscall.SIGTERM)
	<-stop
	return prg.Stop(svc)
}

func sleep(ctx context.Context, d time.Duration) {
	select {
	case <-ctx.Done():
	case <-time.After(d):
	}
}

// jitter spreads d over 75-125% of its length. Waits after an error use it:
// every agent sees the same outage at the same moment, and with a fixed wait
// they would all come back together and overload MyPortal again, so a
// single outage would repeat itself every wait.
func jitter(d time.Duration) time.Duration {
	return d*3/4 + mrand.N(d/2+1)
}

// prepareStateDir locks the state folder down before anything is read from
// it, and logs anything removed because the service did not create it.
func prepareStateDir() {
	removed, err := state.Prepare()
	if err != nil {
		log.Printf("could not secure the state folder %s: %v", state.Dir(), err)
	}
	for _, p := range removed {
		log.Printf("removed %s from the state folder: it was a link or was not created by the service", p)
	}
}

// loop polls MyPortal for runs until ctx is cancelled.
func loop(ctx context.Context) {
	prepareStateDir()
	var st state.State
	for {
		var err error
		st, err = state.Load()
		if err == nil {
			break
		}
		log.Printf("waiting for enrolment: %v", err)
		sleep(ctx, time.Minute)
		if ctx.Err() != nil {
			return
		}
	}
	workDir := filepath.Join(state.Dir(), "work")
	_ = os.MkdirAll(workDir, 0o700)
	r := runner.New(workDir)
	api := client.New(st.PortalURL, st.AuthToken)
	ensureAgentKey(ctx, api, &st)
	r.DownloadFile = api.DownloadRunFile
	slots := make(chan struct{}, maxConcurrent)
	runs := newRunTracker()
	lives := &sync.Map{}
	var wg sync.WaitGroup
	defer wg.Wait()
	wg.Add(1)
	go func() {
		defer wg.Done()
		checkinLoop(ctx, api, r)
	}()
	wg.Add(1)
	go func() {
		defer wg.Done()
		if err := thermal.Prepare(ctx); err != nil {
			log.Printf("removing PawnIO failed: %v", err)
		}
	}()
	wg.Add(1)
	go func() {
		defer wg.Done()
		inventoryLoop(ctx, api)
	}()
	if eventlog.Supported {
		wg.Add(1)
		go func() {
			defer wg.Done()
			eventLogLoop(ctx, api)
		}()
	}
	wg.Add(1)
	go func() {
		defer wg.Done()
		checksLoop(ctx, api)
	}()

	wg.Add(1)
	go func() {
		defer wg.Done()
		chocolateySourcesLoop(ctx, api, r)
	}()
	wg.Add(1)
	go func() {
		defer wg.Done()
		rustdeskIdleLoop(ctx, api)
	}()

	jobsFrom := time.Now().Add(jobStartDelay)
	backoff := 5 * time.Second
	for ctx.Err() == nil {
		poll, err := api.Jobs(ctx, pollWait, runs.executing())
		if err != nil {
			if ctx.Err() != nil {
				return
			}
			log.Printf("collecting jobs failed: %v", err)
			if errors.Is(err, client.ErrUnauthorized) {
				backoff = 10 * time.Minute
			}
			sleep(ctx, jitter(backoff))
			if backoff < 5*time.Minute {
				backoff *= 2
			}
			continue
		}
		backoff = 5 * time.Second
		for _, session := range poll.Live {
			startLiveSession(ctx, &wg, lives, st, session.ID)
		}
		for _, id := range runs.stop(poll.Stop) {
			log.Printf("run %d: aborted in MyPortal; stopping the script", id)
		}
		for _, job := range poll.Jobs {
			// Registered before the next poll, so MyPortal never sees a
			// collected run missing from the executing list.
			runCtx, ok := runs.add(ctx, job.ID)
			if !ok {
				continue
			}
			if !startJob(ctx, slots, &wg, job, func(job client.Job) {
				defer runs.done(job.ID)
				waitForStartup(runCtx, jobsFrom, job)
				execute(runCtx, api, r, job)
			}) {
				return
			}
		}
	}
}

// Run Anyway jobs must start even when every ordinary slot is occupied.
func startJob(ctx context.Context, slots chan struct{}, wg *sync.WaitGroup, job client.Job, run func(client.Job)) bool {
	if ctx.Err() != nil {
		return false
	}
	if !job.RunAnyway {
		select {
		case slots <- struct{}{}:
		case <-ctx.Done():
			return false
		}
	}
	wg.Add(1)
	go func() {
		defer wg.Done()
		if !job.RunAnyway {
			defer func() { <-slots }()
		}
		run(job)
	}()
	return true
}

// waitForStartup holds a script until jobsFrom (see jobStartDelay). Check in
// now writes no script file, so it is not held.
func waitForStartup(ctx context.Context, jobsFrom time.Time, job client.Job) {
	if job.Path == "agent/checkin" || job.Path == "agent/checks" {
		return
	}
	if wait := time.Until(jobsFrom); wait > 0 {
		log.Printf("run %d: waiting %s for the device to finish starting up", job.ID, wait.Round(time.Second))
		sleep(ctx, wait)
	}
}

// execute runs a job and reports its result. ctx is cancelled when the service
// stops or MyPortal aborts the run.
func execute(ctx context.Context, api *client.Client, r *runner.Runner, job client.Job) {
	log.Printf("run %d: starting %s", job.ID, job.Path)
	result := runJob(ctx, api, r, job)
	if ctx.Err() != nil && result.Error == "" && !result.TimedOut {
		result.Error = "The script was stopped before it finished."
	}
	// Report even if the service is stopping, so the run is not left open.
	reportCtx, cancel := context.WithTimeout(context.Background(), reportFor)
	defer cancel()
	delay := 2 * time.Second
	for attempt := 1; ; attempt++ {
		err := api.Report(reportCtx, job.ID, result)
		if err == nil {
			log.Printf("run %d: reported", job.ID)
			return
		}
		log.Printf("run %d: report attempt %d failed: %v", job.ID, attempt, err)
		sleep(reportCtx, delay)
		if reportCtx.Err() != nil {
			log.Printf("run %d: giving up reporting the result", job.ID)
			return
		}
		delay = min(delay*2, reportMaxDelay)
	}
}

// runJob runs the script. A panic becomes a failed result, so the run is
// still reported rather than taking the service down with it.
func runJob(ctx context.Context, api *client.Client, r *runner.Runner, job client.Job) (result client.Result) {
	defer func() {
		if p := recover(); p != nil {
			log.Printf("run %d: agent error: %v\n%s", job.ID, p, debug.Stack())
			result = client.Result{Error: fmt.Sprintf("The RMM agent hit an internal error running the script: %v", p)}
		}
	}()
	if err := api.Started(ctx, job.ID); err != nil {
		log.Printf("run %d: could not mark as started: %v", job.ID, err)
	}
	if job.Path == "agent/checkin" {
		result = performFullCheckin(ctx, api, r)
	} else if job.Path == "agent/checks" {
		result = performChecksNow(ctx, api)
	} else if !refreshChocolateyPlan(ctx, api, &job) {
		result.Error = "Company Chocolatey sources could not be refreshed; app management was stopped."
	} else {
		result = r.RunStreaming(ctx, job, func(output client.Output) bool {
			outputCtx, cancel := context.WithTimeout(ctx, 5*time.Second)
			defer cancel()
			if err := api.ReportOutput(outputCtx, job.ID, output); err != nil {
				log.Printf("run %d: live output report failed: %v", job.ID, err)
				return false
			}
			return true
		})
	}
	return result
}

// eventLogLoop sends the Windows event logs MyPortal asks for, once a
// minute. While MyPortal has event log collection off it asks again every
// eventLogsOffWait.
func eventLogLoop(ctx context.Context, api *client.Client) {
	path := filepath.Join(state.Dir(), "eventlog-cursors.json")
	collector := &eventlog.Collector{
		Source:  eventlog.NewSource(),
		Send:    api.SendEventLogs,
		Cursors: eventlog.LoadCursors(path),
		Path:    path,
	}
	lastErrors := map[string]string{}
	sleep(ctx, eventLogStartDelay)
	for ctx.Err() == nil {
		cfg, err := api.EventLogConfig(ctx)
		if err != nil || !cfg.Enabled {
			if err != nil && ctx.Err() == nil {
				log.Printf("event logs: could not get settings: %v", err)
			}
			sleep(ctx, jitter(eventLogsOffWait))
			continue
		}
		lookback := time.Duration(cfg.InitialLookbackHours) * time.Hour
		off := false
		eventCollectionMu.Lock()
		collector.Cursors = eventlog.LoadCursors(path)
		collector.MaxLevel = cfg.MaxLevel
		for _, name := range cfg.Logs {
			err := collector.SyncLog(ctx, name, cfg.MaxBatch, lookback)
			if errors.Is(err, client.ErrUnavailable) {
				off = true
				break
			}
			// Log each failure once until it changes, not every minute.
			message := ""
			if err != nil {
				message = err.Error()
			}
			if message != lastErrors[name] && ctx.Err() == nil {
				if message == "" {
					log.Printf("event logs: %s is being collected again", name)
				} else {
					log.Printf("event logs: %s: %s", name, message)
				}
				lastErrors[name] = message
			}
		}
		eventCollectionMu.Unlock()
		if off {
			sleep(ctx, jitter(eventLogsOffWait))
			continue
		}
		interval := time.Duration(cfg.IntervalSeconds) * time.Second
		if interval < 30*time.Second {
			interval = 30 * time.Second
		}
		sleep(ctx, interval)
	}
}

// checksLoop measures what MyPortal's checks need (disk space, CPU, memory,
// network, pings, services, files and processes) and reports it, once a
// minute while the device has such checks. It asks again what to measure every few minutes.
func checksLoop(ctx context.Context, api *client.Client) {
	collector := checks.NewCollector()
	sleep(ctx, checksStartDelay)
	collector.Prime()
	var cfg client.CheckConfig
	var fetched time.Time
	lastError := ""
	for ctx.Err() == nil {
		refresh := time.Duration(cfg.ConfigSeconds) * time.Second
		if refresh < time.Minute {
			refresh = checksOffWait
		}
		if fetched.IsZero() || time.Since(fetched) >= refresh {
			next, err := api.GetCheckConfig(ctx)
			if err != nil {
				if ctx.Err() == nil && err.Error() != lastError {
					log.Printf("checks: could not get settings: %v", err)
					lastError = err.Error()
				}
				sleep(ctx, jitter(checksOffWait))
				continue
			}
			cfg, fetched = next, time.Now()
		}
		interval := time.Duration(cfg.IntervalSeconds) * time.Second
		if interval < 30*time.Second {
			interval = time.Minute
		}
		if !cfg.Enabled {
			sleep(ctx, checksOffWait)
			fetched = time.Time{}
			continue
		}
		report := collector.Collect(ctx, cfg)
		message := ""
		if err := api.SendCheckReport(ctx, report); err != nil {
			message = err.Error()
		}
		if message != lastError && ctx.Err() == nil {
			if message == "" {
				log.Printf("checks: reporting again")
			} else {
				log.Printf("checks: could not report: %s", message)
			}
			lastError = message
		}
		sleep(ctx, interval)
	}
}
