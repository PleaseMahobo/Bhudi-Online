package main

import (
	"crypto/rand"
	_ "embed"
	"encoding/base64"
	"encoding/json"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"time"
	"unsafe"

	"github.com/getlantern/systray"
)

//go:embed page.html
var pageHTML string

const appName = "Bhudi Support"

const trayIconBase64 = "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"

type identity struct {
	AgentID    string `json:"agent_id"`
	AgentToken string `json:"agent_token"`
}

type config struct {
	ServerURL string `json:"server_url"`
}

type client struct {
	identity identity
	server   string
	session  string
	baseURL  string
	mu       sync.Mutex
	online   bool
}

type createTicket struct {
	Title       string `json:"title"`
	Description string `json:"description"`
	Priority    string `json:"priority"`
	Category    string `json:"category,omitempty"`
	Requester   string `json:"requester,omitempty"`
}

var logMu sync.Mutex

func main() {
	logf("startup pid=%d", os.Getpid())
	if alreadyRunning() {
		logf("exit: already running (lock held by another process)")
		// Second instance: try to tell the user instead of exiting silently.
		messageBox(appName, "Bhudi Support is already running.\n\nLook for the tray icon (notification area).\nRight-click it and choose Open ticket.\n\nIf nothing happens, delete:\n%ProgramData%\\Bhudi\\Agent\\support-client.lock\nand restart bhudi-support.exe")
		os.Exit(0)
	}
	defer removeLock()

	c, err := loadClient()
	if err != nil {
		logf("loadClient error: %v", err)
		messageBox(appName, "Cannot start: "+err.Error())
		os.Exit(1)
	}
	logf("identity agent_id=%s server=%s", c.identity.AgentID, c.server)

	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		logf("listen error: %v", err)
		messageBox(appName, "Cannot listen on localhost: "+err.Error())
		os.Exit(1)
	}
	c.baseURL = "http://" + ln.Addr().String()
	logf("local UI listening at %s", c.baseURL)
	writeLastURL(c.baseURL + "/?session=" + c.session)

	mux := http.NewServeMux()
	mux.HandleFunc("/", c.page)
	mux.HandleFunc("/api/tickets", c.ticketAPI)
	mux.HandleFunc("/api/status", c.statusAPI)
	// Debug endpoint: no session required — confirms the listener is alive.
	mux.HandleFunc("/debug/ping", func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/plain")
		fmt.Fprintf(w, "ok pid=%d agent=%s\n", os.Getpid(), c.identity.AgentID)
	})
	go func() {
		if err := http.Serve(ln, mux); err != nil {
			logf("http.Serve ended: %v", err)
		}
	}()
	go c.probeLoop()

	// Self-check: can we hit our own listener?
	go func() {
		time.Sleep(300 * time.Millisecond)
		res, err := http.Get(c.baseURL + "/debug/ping")
		if err != nil {
			logf("self-check FAILED: %v", err)
			return
		}
		_ = res.Body.Close()
		logf("self-check OK status=%d", res.StatusCode)
	}()

	systray.Run(c.ready, func() {
		logf("systray exit")
		_ = ln.Close()
		removeLock()
	})
}

func logPath() string {
	return filepath.Join(dataDir(), "support-client.log")
}

func logf(format string, args ...any) {
	msg := fmt.Sprintf(format, args...)
	line := time.Now().Format("2006-01-02 15:04:05") + " " + msg + "\n"
	logMu.Lock()
	defer logMu.Unlock()
	_ = os.MkdirAll(dataDir(), 0755)
	f, err := os.OpenFile(logPath(), os.O_CREATE|os.O_APPEND|os.O_WRONLY, 0644)
	if err != nil {
		return
	}
	_, _ = f.WriteString(line)
	_ = f.Close()
	// Also try stderr for non-GUI builds.
	fmt.Fprint(os.Stderr, line)
}

func writeLastURL(target string) {
	_ = os.MkdirAll(dataDir(), 0755)
	_ = os.WriteFile(filepath.Join(dataDir(), "last-support-url.txt"), []byte(target+"\n"), 0600)
}

func lockPath() string { return filepath.Join(dataDir(), "support-client.lock") }
func removeLock()      { _ = os.Remove(lockPath()); logf("lock removed") }

func processAlive(pid int) bool {
	if pid <= 0 {
		return false
	}
	if runtime.GOOS != "windows" {
		p, err := os.FindProcess(pid)
		if err != nil {
			return false
		}
		return p.Signal(syscall.Signal(0)) == nil
	}
	kernel32 := syscall.NewLazyDLL("kernel32.dll")
	openProcess := kernel32.NewProc("OpenProcess")
	closeHandle := kernel32.NewProc("CloseHandle")
	const processQueryLimited = 0x1000
	h, _, _ := openProcess.Call(uintptr(processQueryLimited), 0, uintptr(pid))
	if h == 0 {
		return false
	}
	closeHandle.Call(h)
	return true
}

func alreadyRunning() bool {
	if runtime.GOOS != "windows" {
		return false
	}
	lock := lockPath()
	f, err := os.OpenFile(lock, os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0600)
	if err == nil {
		_, _ = fmt.Fprintf(f, "%d\n", os.Getpid())
		_ = f.Close()
		return false
	}
	b, readErr := os.ReadFile(lock)
	if readErr == nil {
		pid, _ := strconv.Atoi(strings.TrimSpace(string(b)))
		if pid > 0 && !processAlive(pid) {
			logf("stale lock for dead pid=%d — reclaiming", pid)
			_ = os.Remove(lock)
			f, err = os.OpenFile(lock, os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0600)
			if err == nil {
				_, _ = fmt.Fprintf(f, "%d\n", os.Getpid())
				_ = f.Close()
				return false
			}
		} else if pid > 0 {
			logf("lock held by live pid=%d", pid)
		}
	}
	if st, e := os.Stat(lock); e == nil && time.Since(st.ModTime()) > 24*time.Hour {
		logf("lock older than 24h — reclaiming")
		_ = os.Remove(lock)
		f, err = os.OpenFile(lock, os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0600)
		if err == nil {
			_, _ = fmt.Fprintf(f, "%d\n", os.Getpid())
			_ = f.Close()
			return false
		}
	}
	return true
}

func loadClient() (*client, error) {
	dir := dataDir()
	deadline := time.Now().Add(90 * time.Second)
	for time.Now().Before(deadline) {
		ib, e := os.ReadFile(filepath.Join(dir, "agent_identity.json"))
		if e == nil {
			var id identity
			if json.Unmarshal(ib, &id) == nil && id.AgentID != "" && id.AgentToken != "" {
				cb, e := os.ReadFile(filepath.Join(dir, "agent_config.json"))
				if e == nil {
					var cfg config
					if json.Unmarshal(cb, &cfg) == nil && strings.TrimSpace(cfg.ServerURL) != "" {
						b := make([]byte, 32)
						if _, e = rand.Read(b); e != nil {
							return nil, e
						}
						return &client{
							identity: id,
							server:   strings.TrimRight(cfg.ServerURL, "/"),
							session:  base64.RawURLEncoding.EncodeToString(b),
							online:   true,
						}, nil
					}
				}
			}
		}
		time.Sleep(2 * time.Second)
	}
	return nil, fmt.Errorf("agent enrollment files were not available within 90 seconds (install/run bhudi-agent first)")
}

func dataDir() string {
	b := os.Getenv("ProgramData")
	if b == "" {
		b = os.Getenv("LOCALAPPDATA")
	}
	if b == "" {
		b = "."
	}
	return filepath.Join(b, "Bhudi", "Agent")
}

func messageBox(title, text string) {
	if runtime.GOOS != "windows" {
		return
	}
	user32 := syscall.NewLazyDLL("user32.dll")
	proc := user32.NewProc("MessageBoxW")
	_, _, _ = proc.Call(0,
		uintptr(unsafe.Pointer(syscall.StringToUTF16Ptr(text))),
		uintptr(unsafe.Pointer(syscall.StringToUTF16Ptr(title))),
		0x00000040,
	)
}

// shellOpenURL tries several Windows strategies. Built with -H windowsgui so
// failures must never depend on a console — everything is logged to disk.
func shellOpenURL(target string) error {
	logf("shellOpenURL target=%s", target)
	if runtime.GOOS != "windows" {
		return exec.Command("xdg-open", target).Start()
	}

	var attempts []string

	// 1) ShellExecuteW — preferred
	shell32 := syscall.NewLazyDLL("shell32.dll")
	proc := shell32.NewProc("ShellExecuteW")
	ret, _, callErr := proc.Call(
		0,
		uintptr(unsafe.Pointer(syscall.StringToUTF16Ptr("open"))),
		uintptr(unsafe.Pointer(syscall.StringToUTF16Ptr(target))),
		0,
		0,
		1,
	)
	logf("ShellExecuteW ret=%d err=%v", ret, callErr)
	if ret > 32 {
		return nil
	}
	attempts = append(attempts, fmt.Sprintf("ShellExecuteW code=%d", ret))

	// 2) cmd /c start "" <url>  (empty title is required)
	if err := exec.Command("cmd", "/c", "start", "", target).Start(); err == nil {
		logf("cmd start succeeded")
		return nil
	} else {
		logf("cmd start failed: %v", err)
		attempts = append(attempts, "cmd start: "+err.Error())
	}

	// 3) Explicit browsers
	for _, browser := range []string{
		"msedge",
		"chrome",
		"firefox",
		filepath.Join(os.Getenv("ProgramFiles"), "Microsoft", "Edge", "Application", "msedge.exe"),
		filepath.Join(os.Getenv("ProgramFiles(x86)"), "Microsoft", "Edge", "Application", "msedge.exe"),
		filepath.Join(os.Getenv("ProgramFiles"), "Google", "Chrome", "Application", "chrome.exe"),
	} {
		if browser == "" {
			continue
		}
		cmd := exec.Command(browser, target)
		if err := cmd.Start(); err == nil {
			logf("browser launch succeeded: %s", browser)
			return nil
		} else {
			logf("browser launch failed %s: %v", browser, err)
		}
	}

	// 4) rundll32 / explorer
	if err := exec.Command("rundll32", "url.dll,FileProtocolHandler", target).Start(); err == nil {
		logf("rundll32 succeeded")
		return nil
	} else {
		logf("rundll32 failed: %v", err)
		attempts = append(attempts, "rundll32: "+err.Error())
	}
	if err := exec.Command("explorer", target).Start(); err == nil {
		logf("explorer succeeded")
		return nil
	} else {
		logf("explorer failed: %v", err)
		attempts = append(attempts, "explorer: "+err.Error())
	}

	return fmt.Errorf("all open methods failed: %s", strings.Join(attempts, "; "))
}

func (c *client) ready() {
	logf("systray ready()")
	if icon, err := base64.StdEncoding.DecodeString(trayIconBase64); err == nil {
		systray.SetIcon(icon)
	} else {
		logf("icon decode failed: %v", err)
	}
	systray.SetTitle("Bhudi")
	systray.SetTooltip("Bhudi Support — log a ticket with IT")

	// ASCII-only menu labels avoid rare font/encoding issues on older shells.
	open := systray.AddMenuItem("Open ticket", "Create a support ticket")
	tickets := systray.AddMenuItem("My tickets", "View tickets from this PC")
	copyURL := systray.AddMenuItem("Copy ticket URL", "Copy local ticket URL to clipboard")
	systray.AddSeparator()
	statusItem := systray.AddMenuItem("Status: checking...", "Agent / portal status")
	statusItem.Disable()
	showLog := systray.AddMenuItem("Open debug log", "Open support-client.log")
	systray.AddSeparator()
	quit := systray.AddMenuItem("Exit", "Exit Bhudi Support")

	// Left-click tray icon → open ticket (supported on modern getlantern/systray).
	systray.SetOnClick(func(menu systray.IMenu) {
		_ = menu
		logf("tray left-click")
		c.handleOpen("", "left-click")
	})

	go func() {
		for {
			c.mu.Lock()
			on := c.online
			c.mu.Unlock()
			if on {
				statusItem.SetTitle("Status: connected")
				systray.SetTooltip("Bhudi Support — connected (click to open ticket)")
			} else {
				statusItem.SetTitle("Status: offline / unreachable")
				systray.SetTooltip("Bhudi Support — offline")
			}
			time.Sleep(15 * time.Second)
		}
	}()

	go func() {
		for {
			select {
			case <-open.ClickedCh:
				logf("menu: Open ticket")
				c.handleOpen("", "menu-open")
			case <-tickets.ClickedCh:
				logf("menu: My tickets")
				c.handleOpen("#tickets", "menu-tickets")
			case <-copyURL.ClickedCh:
				logf("menu: Copy ticket URL")
				target := c.baseURL + "/?session=" + url.QueryEscape(c.session)
				writeLastURL(target)
				if err := copyToClipboard(target); err != nil {
					logf("clipboard failed: %v", err)
					messageBox(appName, "Could not copy to clipboard.\n\nURL saved to:\n"+filepath.Join(dataDir(), "last-support-url.txt")+"\n\n"+target)
				} else {
					messageBox(appName, "Ticket URL copied to clipboard.\n\nPaste into your browser if the window did not open.")
				}
			case <-showLog.ClickedCh:
				logf("menu: Open debug log")
				_ = shellOpenURL(logPath())
			case <-quit.ClickedCh:
				logf("menu: Exit")
				systray.Quit()
				return
			}
		}
	}()
}

func (c *client) handleOpen(hash, source string) {
	defer func() {
		if r := recover(); r != nil {
			logf("PANIC in handleOpen(%s): %v", source, r)
			messageBox(appName, fmt.Sprintf("Internal error opening ticket UI:\n%v", r))
		}
	}()
	if err := c.open(hash); err != nil {
		logf("open FAILED source=%s err=%v", source, err)
		messageBox(appName, "Could not open ticket window.\n\n"+err.Error()+"\n\n1) Tray menu → Copy ticket URL\n2) Or open last-support-url.txt\n3) See support-client.log")
		return
	}
	logf("open OK source=%s", source)
}

func (c *client) open(hash string) error {
	target := c.baseURL + "/?session=" + url.QueryEscape(c.session) + hash
	writeLastURL(target)
	logf("open hash=%q url=%s", hash, target)
	return shellOpenURL(target)
}

func copyToClipboard(text string) error {
	if runtime.GOOS != "windows" {
		return fmt.Errorf("clipboard only implemented on windows")
	}
	// PowerShell Set-Clipboard is reliable without extra deps.
	cmd := exec.Command("powershell", "-NoProfile", "-Command", "Set-Clipboard -Value @'\n"+text+"\n'@")
	cmd.SysProcAttr = &syscall.SysProcAttr{HideWindow: true}
	out, err := cmd.CombinedOutput()
	if err != nil {
		return fmt.Errorf("%v: %s", err, string(out))
	}
	return nil
}

func (c *client) probeLoop() {
	for {
		ok := false
		req, err := http.NewRequest(http.MethodGet, c.server+"/health", nil)
		if err == nil {
			cli := &http.Client{Timeout: 5 * time.Second}
			res, err := cli.Do(req)
			if err == nil {
				_ = res.Body.Close()
				ok = res.StatusCode < 500
			} else {
				logf("probe error: %v", err)
			}
		}
		c.mu.Lock()
		c.online = ok
		c.mu.Unlock()
		time.Sleep(30 * time.Second)
	}
}

func (c *client) authorized(w http.ResponseWriter, r *http.Request) bool {
	if r.Header.Get("X-Bhudi-Session") != c.session {
		http.Error(w, "unauthorized", http.StatusUnauthorized)
		return false
	}
	return true
}

func (c *client) statusAPI(w http.ResponseWriter, r *http.Request) {
	if !c.authorized(w, r) {
		return
	}
	c.mu.Lock()
	on := c.online
	c.mu.Unlock()
	w.Header().Set("Content-Type", "application/json")
	_ = json.NewEncoder(w).Encode(map[string]any{
		"online":   on,
		"agent_id": c.identity.AgentID,
		"server":   c.server,
	})
}

func (c *client) page(w http.ResponseWriter, r *http.Request) {
	sess := r.URL.Query().Get("session")
	if sess != c.session && r.Header.Get("X-Bhudi-Session") != c.session {
		logf("page unauthorized from %s", r.RemoteAddr)
		http.Error(w, "unauthorized — reopen from the Bhudi tray icon", http.StatusUnauthorized)
		return
	}
	logf("page served to %s", r.RemoteAddr)
	w.Header().Set("Cache-Control", "no-store")
	w.Header().Set("Content-Type", "text/html; charset=utf-8")
	fmt.Fprint(w, pageHTML)
}

func (c *client) ticketAPI(w http.ResponseWriter, r *http.Request) {
	if !c.authorized(w, r) {
		return
	}
	logf("ticketAPI %s", r.Method)
	endpoint := c.server + "/api/v1/agent-support/tickets?agent_id=" + url.QueryEscape(c.identity.AgentID)
	var req *http.Request
	var err error
	switch r.Method {
	case http.MethodPost:
		var p createTicket
		if err = json.NewDecoder(r.Body).Decode(&p); err != nil {
			http.Error(w, err.Error(), http.StatusBadRequest)
			return
		}
		p.Title = strings.TrimSpace(p.Title)
		if p.Title == "" {
			http.Error(w, "title required", http.StatusBadRequest)
			return
		}
		if p.Priority == "" {
			p.Priority = "medium"
		}
		body, _ := json.Marshal(p)
		req, err = http.NewRequest(http.MethodPost, endpoint, strings.NewReader(string(body)))
		if err == nil {
			req.Header.Set("Content-Type", "application/json")
		}
	case http.MethodGet:
		req, err = http.NewRequest(http.MethodGet, endpoint, nil)
	default:
		http.Error(w, "method not allowed", http.StatusMethodNotAllowed)
		return
	}
	if err != nil {
		http.Error(w, err.Error(), http.StatusInternalServerError)
		return
	}
	req.Header.Set("X-Bhudi-Agent-Token", c.identity.AgentToken)
	res, err := http.DefaultClient.Do(req)
	if err != nil {
		logf("ticketAPI upstream error: %v", err)
		http.Error(w, err.Error(), http.StatusBadGateway)
		return
	}
	defer res.Body.Close()
	logf("ticketAPI upstream status=%d", res.StatusCode)
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(res.StatusCode)
	_, _ = io.Copy(w, res.Body)
}
