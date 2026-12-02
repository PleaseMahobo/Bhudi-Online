package main

import (
	"bytes"
	"context"
	"crypto/sha256"
	"net/url"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"io"
	"net"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"time"
)

const defaultServerURL = "https://bhudi-online-production.up.railway.app"

type runConfig struct {
	Server   string
	Interval int
}

type identity struct {
	AgentID    string `json:"agent_id"`
	AgentToken string `json:"agent_token"`
}

type enrollReq struct {
	Hostname         string  `json:"hostname"`
	AgentVersion     string  `json:"agent_version"`
	Platform         string  `json:"platform"`
	EnrollmentSecret *string `json:"enrollment_secret,omitempty"`
}

type enrollResp struct {
	AgentID           string `json:"agent_id"`
	AgentToken        string `json:"agent_token"`
	HeartbeatInterval int    `json:"heartbeat_interval"`
	PollInterval      int    `json:"poll_interval"`
}

type heartbeatReq struct {
	AgentID       string   `json:"agent_id"`
	AgentToken    string   `json:"-"`
	Status        string   `json:"status"`
	CPUPercent    *float64 `json:"cpu_percent"`
	MemoryPercent *float64 `json:"memory_percent"`
	DiskPercent   *float64 `json:"disk_percent"`
	IPAddress     *string  `json:"ip_address"`
	Hostname      *string  `json:"hostname"`
}

type commandItem struct {
	CommandID   string         `json:"command_id"`
	Command     string         `json:"command"`
	Shell       bool           `json:"shell"`
	CommandType    string         `json:"command_type"`
	TimeoutSeconds int            `json:"timeout_seconds"`
	Payload        map[string]any `json:"payload"`
}

func runAgent(cfg runConfig) {
	if cfg.Server == "" {
		cfg.Server = defaultServerURL
	}
	if cfg.Interval < 5 {
		cfg.Interval = 5
	}
	fmt.Printf("[bhudi-agent] version=%s server=%s os=%s/%s\n", agentVersion, cfg.Server, runtime.GOOS, runtime.GOARCH)

	ident, err := loadOrEnroll(cfg.Server)
	if err != nil {
		fatal(fmt.Errorf("enroll: %w", err))
	}
	fmt.Printf("[bhudi-agent] agent_id=%s host=%s\n", ident.AgentID, hostname())

	client := &http.Client{Timeout: 30 * time.Second}
	for {
		if err := cycle(client, cfg.Server, &ident); err != nil {
			fmt.Println("[error]", err)
			// A heartbeat can succeed while an optional command poll fails. Do not
			// destroy a healthy enrollment or attempt bootstrap re-enrollment for a
			// poll-only 401. Re-enrollment is reserved for failures that explicitly
			// identify the stored agent credentials as invalid.
			if isInvalidAgentCredential(err) {
				secret := enrollmentSecret()
				if secret == "" {
					fmt.Println("[bhudi-agent] agent credentials invalid — keeping identity (no enrollment secret)")
				} else {
					fmt.Println("[bhudi-agent] agent credentials invalid — re-enrolling with bootstrap secret…")
					clearIdentity()
					newID, e2 := enroll(cfg.Server)
					if e2 != nil {
						fmt.Println("[error] re-enroll:", e2)
					} else {
						ident = newID
						fmt.Printf("[bhudi-agent] re-enrolled agent_id=%s\n", ident.AgentID)
					}
				}
			}
		}
		time.Sleep(time.Duration(cfg.Interval) * time.Second)
	}
}

var commandSlots = make(chan struct{}, 4)

func cycle(client *http.Client, server string, ident *identity) error {
	if err := sendHeartbeat(client, server, *ident); err != nil {
		return err
	}
	// Polling and execution are decoupled: a long patch/script/install must not
	// block the next heartbeat. The server leaves work queued until we ACK it.
	cmds, err := pollCommands(client, server, *ident)
	if err != nil {
		return err
	}
	for _, item := range cmds {
		select {
		case commandSlots <- struct{}{}:
		default:
			// Leave this command queued on the server; another heartbeat will
			// poll it after an execution slot becomes available.
			continue
		}
		if err := acknowledgeCommand(client, server, *ident, item.CommandID); err != nil {
			<-commandSlots
			continue
		}
		go func(c commandItem) {
			defer func() { <-commandSlots }()
			result := executeEnterpriseCommand(server, *ident, map[string]any{
				"command_id": c.CommandID,
				"command": c.Command,
				"shell": c.Shell,
				"command_type": c.CommandType,
				"timeout_seconds": c.TimeoutSeconds,
				"payload": c.Payload,
			})
			code, _ := result["exit_code"].(int)
			out := str(result["stdout"])
			errOut := str(result["stderr"])
			if err := postResult(client, server, *ident, c.CommandID, code, out, errOut); err != nil {
				fmt.Printf("[command] result report failed id=%s: %v\n", c.CommandID, err)
			}
		}(item)
	}
	return nil
}

func acknowledgeCommand(client *http.Client, server string, ident identity, commandID string) error {
	url := fmt.Sprintf("%s/api/v1/runtime/agents/%s/commands/%s/ack", server, ident.AgentID, commandID)
	return postJSONAuthClient(client, url, map[string]any{"status": "running"}, ident.AgentToken, nil)
}

func str(v any) string {
	if v == nil {
		return ""
	}
	switch t := v.(type) {
	case string:
		return t
	default:
		return fmt.Sprint(t)
	}
}

func executeEnterpriseCommand(server string, ident identity, cmd map[string]any) map[string]any {
	ctype := strings.ToLower(str(cmd["command_type"]))
	payload, _ := cmd["payload"].(map[string]any)
	if payload == nil {
		payload = map[string]any{}
	}
	switch ctype {
	case "script.execute":
		return runScript(payload, intFromAny(cmd["timeout_seconds"], 300))
	case "software.install":
		return runSoftwareInstall(payload, intFromAny(cmd["timeout_seconds"], 300))
	case "patch_scan":
		return runPatchScan(payload)
	case "patch_install":
		return runPatchInstall(payload)
	case "remote.desktop.start":
		return startRemoteDesktop(server, ident.AgentID, ident.AgentToken, cmd)
	case "remote.terminal.start":
		return startRemoteTerminal(server, ident.AgentID, ident.AgentToken, cmd)
	default:
		command := str(cmd["command"])
		if command == "" {
			command = str(payload["command"])
		}
		shell := true
		if v, ok := cmd["shell"].(bool); ok {
			shell = v
		}
		code, out, errOut := runShell(command, shell)
		return map[string]any{"exit_code": code, "stdout": out, "stderr": errOut}
	}
}

func loadOrEnroll(server string) (identity, error) {
	path := identityPath()
	secret := enrollmentSecret()
	if data, err := os.ReadFile(path); err == nil {
		var id identity
		if json.Unmarshal(data, &id) == nil && id.AgentID != "" && id.AgentToken != "" {
			// A tenant-bound installer credential is authoritative. Re-enroll so
			// legacy identities created before tenant binding are migrated instead
			// of silently continuing to heartbeat outside the tenant portal.
			if secret == "" {
				return id, nil
			}
			fmt.Println("[bhudi-agent] tenant enrollment credential detected — migrating existing agent identity")
			clearIdentity()
			return enroll(server)
		}
	}
	return enroll(server)
}

func clearIdentity() {
	_ = os.Remove(identityPath())
}

func enrollmentSecret() string {
	secret := strings.TrimSpace(os.Getenv("BHUDI_ENROLLMENT_TOKEN"))
	if secret == "" {
		if b, err := os.ReadFile(filepath.Join(dataDir(), enrollmentSecretPathName)); err == nil {
			secret = strings.TrimSpace(string(b))
		}
	}
	return secret
}

func isInvalidAgentCredential(err error) bool {
	if err == nil {
		return false
	}
	// Only the runtime agent-authentication failure proves the stored identity
	// is bad. Generic HTTP 401 responses can come from optional portal routes.
	s := err.Error()
	return strings.Contains(s, "Invalid agent credentials")
}

func enroll(server string) (identity, error) {
	body := enrollReq{
		Hostname:     hostname(),
		AgentVersion: agentVersion,
		Platform:     runtime.GOOS + "/" + runtime.GOARCH + " " + runtime.Version(),
	}
	// The customer-specific installer supplies the bootstrap credential via
	// BHUDI_ENROLLMENT_TOKEN. Include it in the enrollment request; previously
	// the native agent read the variable only during re-enrollment and silently
	// omitted it from the initial enrollment payload.
	secret := strings.TrimSpace(os.Getenv("BHUDI_ENROLLMENT_TOKEN"))
	if secret == "" {
		if b, err := os.ReadFile(filepath.Join(dataDir(), enrollmentSecretPathName)); err == nil {
			secret = strings.TrimSpace(string(b))
		}
	}
	if secret != "" {
		body.EnrollmentSecret = &secret
	}
	var resp enrollResp
	if err := postJSON(server+"/api/v1/runtime/enroll", body, &resp); err != nil {
		return identity{}, err
	}
	id := identity{AgentID: resp.AgentID, AgentToken: resp.AgentToken}
	_ = os.MkdirAll(filepath.Dir(identityPath()), 0755)
	data, _ := json.MarshalIndent(id, "", "  ")
	if err := os.WriteFile(identityPath(), data, 0600); err != nil {
		return identity{}, fmt.Errorf("write agent identity: %w", err)
	}
	if err := writeConfig(server); err != nil {
		return identity{}, fmt.Errorf("write agent config: %w", err)
	}
	return id, nil
}

func sendHeartbeat(client *http.Client, server string, ident identity) error {
	host := hostname()
	ip := localIP()
	cpu, mem, disk := sampleMetrics()
	req := heartbeatReq{
		AgentID:       ident.AgentID,
		AgentToken:    ident.AgentToken,
		Status:        "online",
		CPUPercent:    cpu,
		MemoryPercent: mem,
		DiskPercent:   disk,
		IPAddress:     &ip,
		Hostname:      &host,
	}
	var raw map[string]any
	if err := postJSONAuthClient(client, server+"/api/v1/runtime/heartbeat", req, ident.AgentToken, &raw); err != nil {
		return err
	}
	pending, _ := raw["pending_commands"].(float64)
	fmt.Printf("[heartbeat] ok pending=%.0f\n", pending)
	return nil
}

func pollCommands(client *http.Client, server string, ident identity) ([]commandItem, error) {
	url := fmt.Sprintf("%s/api/v1/runtime/agents/%s/commands/pending", server, ident.AgentID)
	req, err := http.NewRequest(http.MethodGet, url, nil)
	if err != nil {
		return nil, err
	}
	req.Header.Set("Authorization", "Bearer "+ident.AgentToken)
	res, err := client.Do(req)
	if err != nil {
		return nil, err
	}
	defer res.Body.Close()
	b, _ := io.ReadAll(res.Body)
	if res.StatusCode >= 300 {
		return nil, fmt.Errorf("poll HTTP %d: %s", res.StatusCode, string(b))
	}
	var out struct {
		Commands []commandItem `json:"commands"`
	}
	if err := json.Unmarshal(b, &out); err != nil {
		return nil, err
	}
	return out.Commands, nil
}

func postResult(client *http.Client, server string, ident identity, commandID string, exitCode int, stdout, stderr string) error {
	url := fmt.Sprintf("%s/api/v1/runtime/agents/%s/commands/%s/result", server, ident.AgentID, commandID)
	body := map[string]any{"exit_code": exitCode, "stdout": stdout, "stderr": stderr}
	return postJSONAuthClient(client, url, body, ident.AgentToken, nil)
}

func runSoftwareInstall(payload map[string]any, timeoutSeconds int) map[string]any {
	ctx, cancel := context.WithTimeout(context.Background(), time.Duration(timeoutSeconds)*time.Second)
	defer cancel()
	packageData, _ := payload["package"].(map[string]any)
	if packageData == nil {
		return map[string]any{"exit_code": 2, "stdout": "", "stderr": "deployment package metadata is missing"}
	}
	action := strings.ToLower(str(payload["action"]))
	wingetID := str(packageData["winget_id"])
	chocoID := str(packageData["choco_id"])
	installArgs := str(packageData["install_args"])
	uninstallArgs := str(packageData["uninstall_args"])
	uninstallCommand := str(packageData["uninstall_command"])

	if action == "rollback" || action == "uninstall" {
		if strings.TrimSpace(uninstallCommand) != "" {
			code, out, errOut := runShell(uninstallCommand, true)
			return map[string]any{"exit_code": code, "stdout": out, "stderr": errOut}
		}
		if runtime.GOOS == "windows" && wingetID != "" {
			args := []string{"uninstall", "--id", wingetID, "--exact", "--silent"}
			return runSoftwareCommand(ctx, "winget", append(args, strings.Fields(uninstallArgs)...))
		}
		if runtime.GOOS == "windows" && chocoID != "" {
			args := []string{"uninstall", chocoID, "-y", "--no-progress"}
			return runSoftwareCommand(ctx, "choco", append(args, strings.Fields(uninstallArgs)...))
		}
		return map[string]any{"exit_code": 2, "stdout": "", "stderr": "no supported uninstall command is configured"}
	}

	if runtime.GOOS == "windows" && wingetID != "" {
		args := []string{"install", "--id", wingetID, "--exact", "--silent", "--accept-package-agreements", "--accept-source-agreements"}
		return runSoftwareCommand(ctx, "winget", append(args, strings.Fields(installArgs)...))
	}
	if runtime.GOOS == "windows" && chocoID != "" {
		args := []string{"install", chocoID, "-y", "--no-progress"}
		return runSoftwareCommand(ctx, "choco", append(args, strings.Fields(installArgs)...))
	}

	sourceURL := str(packageData["source_url"])
	if sourceURL == "" {
		return map[string]any{"exit_code": 2, "stdout": "", "stderr": "package has no supported repository ID or download URL"}
	}
	fileName := str(packageData["file_name"])
	if fileName == "" {
		fileName = filepath.Base(sourceURL)
	}
	path, size, err := downloadDeploymentPackage(ctx, sourceURL, fileName, str(packageData["sha256"]))
	if err != nil {
		return map[string]any{"exit_code": 1, "stdout": "", "stderr": err.Error()}
	}
	defer os.Remove(path)

	var cmd *exec.Cmd
	switch {
	case runtime.GOOS == "windows" && strings.HasSuffix(strings.ToLower(path), ".msi"):
		args := []string{"/i", path, "/qn", "/norestart"}
		cmd = exec.CommandContext(ctx, "msiexec.exe", append(args, strings.Fields(installArgs)...)...)
	case runtime.GOOS == "windows":
		cmd = exec.CommandContext(ctx, path, strings.Fields(installArgs)...)
	case runtime.GOOS == "darwin" && strings.HasSuffix(strings.ToLower(path), ".pkg"):
		cmd = exec.CommandContext(ctx, "/usr/sbin/installer", "-pkg", path, "-target", "/")
	case runtime.GOOS == "linux" && strings.HasSuffix(strings.ToLower(path), ".deb"):
		cmd = exec.CommandContext(ctx, "dpkg", "-i", path)
	default:
		return map[string]any{"exit_code": 2, "stdout": "", "stderr": "downloaded package format is not supported on this platform", "download_bytes": size}
	}
	code, out, errOut := runSoftwareExec(cmd)
	return map[string]any{
		"exit_code": code, "stdout": out, "stderr": errOut,
		"download_bytes": size, "reboot_required": packageData["requires_reboot"],
	}
}

func runSoftwareCommand(ctx context.Context, binary string, args []string) map[string]any {
	cmd := exec.CommandContext(ctx, binary, args...)
	code, out, errOut := runSoftwareExec(cmd)
	return map[string]any{"exit_code": code, "stdout": out, "stderr": errOut}
}

func runSoftwareExec(cmd *exec.Cmd) (int, string, string) {
	var stdout, stderr bytes.Buffer
	cmd.Stdout, cmd.Stderr = &stdout, &stderr
	err := cmd.Run()
	code := 0
	if err != nil {
		if exitErr, ok := err.(*exec.ExitError); ok {
			code = exitErr.ExitCode()
		} else {
			code = 1
			stderr.WriteString(err.Error())
		}
	}
	return code, stdout.String(), stderr.String()
}

func downloadDeploymentPackage(ctx context.Context, sourceURL, fileName, expectedSHA256 string) (string, int64, error) {
	parsed, err := url.Parse(sourceURL)
	if err != nil || parsed.Scheme != "https" || parsed.Host == "" {
		return "", 0, fmt.Errorf("package source URL must use HTTPS")
	}
	if strings.TrimSpace(expectedSHA256) == "" {
		return "", 0, fmt.Errorf("custom package downloads require a SHA-256 checksum")
	}
	client := &http.Client{Timeout: 20 * time.Minute}
	request, err := http.NewRequestWithContext(ctx, http.MethodGet, sourceURL, nil)
	if err != nil {
		return "", 0, err
	}
	response, err := client.Do(request)
	if err != nil {
		return "", 0, err
	}
	defer response.Body.Close()
	if response.StatusCode < 200 || response.StatusCode >= 300 {
		return "", 0, fmt.Errorf("package download returned HTTP %d", response.StatusCode)
	}
	ext := filepath.Ext(filepath.Base(fileName))
	file, err := os.CreateTemp("", "bhudi-deploy-*"+ext)
	if err != nil {
		return "", 0, err
	}
	path := file.Name()
	hasher := sha256.New()
	size, copyErr := io.Copy(io.MultiWriter(file, hasher), io.LimitReader(response.Body, 1<<30+1))
	closeErr := file.Close()
	if copyErr != nil || closeErr != nil {
		_ = os.Remove(path)
		if copyErr != nil { return "", 0, copyErr }
		return "", 0, closeErr
	}
	if size > 1<<30 {
		_ = os.Remove(path)
		return "", 0, fmt.Errorf("package exceeds 1 GiB safety limit")
	}
	if expectedSHA256 != "" && !strings.EqualFold(hex.EncodeToString(hasher.Sum(nil)), expectedSHA256) {
		_ = os.Remove(path)
		return "", 0, fmt.Errorf("package SHA-256 verification failed")
	}
	return path, size, nil
}

func intFromAny(value any, fallback int) int {
	switch v := value.(type) {
	case int:
		if v > 0 { return v }
	case int64:
		if v > 0 { return int(v) }
	case float64:
		if v > 0 { return int(v) }
	}
	return fallback
}

func runScript(payload map[string]any, timeoutSeconds int) map[string]any {
	ctx, cancel := context.WithTimeout(context.Background(), time.Duration(timeoutSeconds)*time.Second)
	defer cancel()
	script := str(payload["script_content"])
	shellName := strings.ToLower(str(payload["script_shell"]))
	if strings.TrimSpace(script) == "" {
		return map[string]any{"exit_code": 2, "stdout": "", "stderr": "script content is empty"}
	}
	var cmd *exec.Cmd
	switch runtime.GOOS {
	case "windows":
		if shellName == "cmd" {
			cmd = exec.CommandContext(ctx, "cmd.exe", "/C", script)
		} else {
			cmd = exec.CommandContext(ctx, "powershell.exe", "-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", script)
		}
	case "darwin":
		if shellName == "bash" {
			cmd = exec.CommandContext(ctx, "/bin/bash", "-lc", script)
		} else {
			cmd = exec.CommandContext(ctx, "/bin/zsh", "-lc", script)
		}
	default:
		if shellName == "sh" {
			cmd = exec.CommandContext(ctx, "/bin/sh", "-c", script)
		} else {
			cmd = exec.CommandContext(ctx, "/bin/bash", "-lc", script)
		}
	}
	var stdout, stderr bytes.Buffer
	cmd.Stdout = &stdout
	cmd.Stderr = &stderr
	err := cmd.Run()
	code := 0
	if err != nil {
		if exitErr, ok := err.(*exec.ExitError); ok {
			code = exitErr.ExitCode()
		} else {
			code = 1
			stderr.WriteString(err.Error())
		}
	}
	return map[string]any{"exit_code": code, "stdout": stdout.String(), "stderr": stderr.String()}
}

func runShell(command string, shell bool) (int, string, string) {
	var cmd *exec.Cmd
	if runtime.GOOS == "windows" {
		cmd = exec.Command("cmd", "/C", command)
	} else if shell {
		cmd = exec.Command("bash", "-lc", command)
	} else {
		cmd = exec.Command("sh", "-c", command)
	}
	var stdout, stderr bytes.Buffer
	cmd.Stdout = &stdout
	cmd.Stderr = &stderr
	err := cmd.Run()
	code := 0
	if err != nil {
		if ee, ok := err.(*exec.ExitError); ok {
			code = ee.ExitCode()
		} else {
			code = 1
			stderr.WriteString(err.Error())
		}
	}
	return code, stdout.String(), stderr.String()
}

func postJSONAuthClient(client *http.Client, url string, in any, token string, out any) error {
	b, err := json.Marshal(in)
	if err != nil {
		return err
	}
	req, err := http.NewRequest(http.MethodPost, url, bytes.NewReader(b))
	if err != nil {
		return err
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Authorization", "Bearer "+token)
	res, err := client.Do(req)
	if err != nil {
		return err
	}
	defer res.Body.Close()
	body, _ := io.ReadAll(res.Body)
	if res.StatusCode >= 300 {
		return fmt.Errorf("HTTP %d: %s", res.StatusCode, string(body))
	}
	if out == nil || len(body) == 0 {
		return nil
	}
	return json.Unmarshal(body, out)
}

func postJSON(url string, in any, out any) error {
	return postJSONClient(&http.Client{Timeout: 30 * time.Second}, url, in, out)
}

func postJSONClient(client *http.Client, url string, in any, out any) error {
	b, err := json.Marshal(in)
	if err != nil {
		return err
	}
	res, err := client.Post(url, "application/json", bytes.NewReader(b))
	if err != nil {
		return err
	}
	defer res.Body.Close()
	body, _ := io.ReadAll(res.Body)
	if res.StatusCode >= 300 {
		return fmt.Errorf("HTTP %d: %s", res.StatusCode, string(body))
	}
	if out == nil || len(body) == 0 {
		return nil
	}
	return json.Unmarshal(body, out)
}

func hostname() string {
	if h := os.Getenv("BHUDI_HOSTNAME"); h != "" {
		return h
	}
	h, err := os.Hostname()
	if err != nil {
		return "unknown"
	}
	return h
}

func localIP() string {
	addrs, err := net.InterfaceAddrs()
	if err != nil {
		return ""
	}
	for _, a := range addrs {
		if ipnet, ok := a.(*net.IPNet); ok && !ipnet.IP.IsLoopback() && ipnet.IP.To4() != nil {
			return ipnet.IP.String()
		}
	}
	return ""
}

func dataDir() string {
	if runtime.GOOS == "windows" {
		base := os.Getenv("ProgramData")
		if base == "" {
			base = os.Getenv("LOCALAPPDATA")
		}
		if base == "" {
			base = "."
		}
		return filepath.Join(base, "Bhudi", "Agent")
	}
	if runtime.GOOS == "darwin" {
		return filepath.Join(os.Getenv("HOME"), "Library", "Application Support", "Bhudi", "Agent")
	}
	if xdg := os.Getenv("XDG_STATE_HOME"); xdg != "" {
		return filepath.Join(xdg, "bhudi-agent")
	}
	home, _ := os.UserHomeDir()
	return filepath.Join(home, ".local", "state", "bhudi-agent")
}

func identityPath() string {
	return filepath.Join(dataDir(), "agent_identity.json")
}

func writeConfig(server string) error {
	_ = os.MkdirAll(dataDir(), 0755)
	cfg := map[string]any{"server_url": server, "agent_version": agentVersion}
	b, _ := json.MarshalIndent(cfg, "", "  ")
	return os.WriteFile(filepath.Join(dataDir(), "agent_config.json"), b, 0644)
}
