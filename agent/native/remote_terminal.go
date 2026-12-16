package main

import (
	"bufio"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os/exec"
	"runtime"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/gorilla/websocket"
)

// startRemoteTerminal connects to the backend session WebSocket and streams a local shell.
// Protocol mirrors agent/streaming_session.py (terminal path).
func startRemoteTerminal(serverURL, agentID, agentToken string, command map[string]any) map[string]any {
	payload, _ := command["payload"].(map[string]any)
	if payload == nil {
		payload = map[string]any{}
	}
	sessionID := strVal(payload["session_id"])
	if sessionID == "" {
		return resultErr("session_id is required for interactive terminal")
	}

	shellName := strVal(payload["shell"])
	cwd := strVal(payload["working_directory"])

	wsURL, err := sessionWSURL(serverURL, sessionID, agentID)
	if err != nil {
		return resultErr(err.Error())
	}

	go runTerminalSession(wsURL, sessionID, shellName, cwd, agentToken)

	return map[string]any{
		"exit_code": 0,
		"stdout":    "started remote terminal session " + sessionID,
		"stderr":    "",
		"metadata": map[string]any{
			"session_id":   sessionID,
			"streaming":    true,
			"stream_path":  "/api/v1/remote-access/sessions/" + sessionID + "/dashboard",
			"session_type": "terminal",
		},
	}
}

func sessionWSURL(serverURL, sessionID, agentID string) (string, error) {
	u, err := url.Parse(strings.TrimRight(serverURL, "/"))
	if err != nil {
		return "", err
	}
	scheme := "wss"
	if u.Scheme == "http" {
		scheme = "ws"
	}
	host := u.Host
	if host == "" {
		host = u.Path
	}
	return fmt.Sprintf("%s://%s/api/v1/remote-access/sessions/%s/agent/%s", scheme, host, sessionID, agentID), nil
}

func runTerminalSession(wsURL, sessionID, shellName, cwd, agentToken string) {
	fmt.Printf("[remote-terminal] session=%s event=connecting\n", sessionID)
	dialer := websocket.Dialer{HandshakeTimeout: 20 * time.Second}
	headers := http.Header{"Authorization": []string{"Bearer " + agentToken}}
	conn, resp, err := dialer.Dial(wsURL, headers)
	if err != nil {
		status := 0
		if resp != nil {
			status = resp.StatusCode
		}
		fmt.Printf("[remote-terminal] session=%s event=websocket_dial_failed status=%d err=%v\n", sessionID, status, err)
		return
	}
	defer conn.Close()

	// gorilla/websocket supports one concurrent reader and one concurrent writer.
	// stdout, stderr and control acknowledgements all share this serialized writer.
	var writeMu sync.Mutex
	send := func(v any) error {
		writeMu.Lock()
		defer writeMu.Unlock()
		b, marshalErr := json.Marshal(v)
		if marshalErr != nil {
			return marshalErr
		}
		_ = conn.SetWriteDeadline(time.Now().Add(15 * time.Second))
		return conn.WriteMessage(websocket.TextMessage, b)
	}

	_ = conn.SetReadDeadline(time.Now().Add(30 * time.Second))
	_, _, err = conn.ReadMessage()
	if err != nil {
		fmt.Printf("[remote-terminal] session=%s event=attach_read_failed err=%v\n", sessionID, err)
		return
	}
	fmt.Printf("[remote-terminal] session=%s event=websocket_attached\n", sessionID)
	_ = conn.SetReadDeadline(time.Time{})

	shellPath := resolveShell(shellName)
	var cmd *exec.Cmd
	if runtime.GOOS == "windows" {
		if strings.Contains(strings.ToLower(shellPath), "powershell") {
			cmd = exec.Command(shellPath, "-NoLogo", "-NoExit")
		} else {
			cmd = exec.Command(shellPath)
		}
	} else {
		cmd = exec.Command(shellPath)
	}
	if cwd != "" {
		cmd.Dir = cwd
	}
	fmt.Printf("[remote-terminal] session=%s event=shell_configured shell=%q platform=%s cwd_set=%t\n", sessionID, shellPath, runtime.GOOS, cwd != "")

	stdin, err := cmd.StdinPipe()
	if err != nil {
		fmt.Printf("[remote-terminal] session=%s event=stdin_pipe_failed err=%v\n", sessionID, err)
		_ = send(map[string]any{"type": "error", "session_id": sessionID, "message": "terminal stdin pipe unavailable"})
		return
	}
	stdout, err := cmd.StdoutPipe()
	if err != nil {
		fmt.Printf("[remote-terminal] session=%s event=stdout_pipe_failed err=%v\n", sessionID, err)
		_ = send(map[string]any{"type": "error", "session_id": sessionID, "message": "terminal stdout pipe unavailable"})
		return
	}
	stderr, err := cmd.StderrPipe()
	if err != nil {
		fmt.Printf("[remote-terminal] session=%s event=stderr_pipe_failed err=%v\n", sessionID, err)
		_ = send(map[string]any{"type": "error", "session_id": sessionID, "message": "terminal stderr pipe unavailable"})
		return
	}
	if err := cmd.Start(); err != nil {
		fmt.Printf("[remote-terminal] session=%s event=shell_start_failed shell=%q err=%v\n", sessionID, shellPath, err)
		_ = send(map[string]any{"type": "error", "session_id": sessionID, "message": "terminal shell failed to start: " + err.Error()})
		return
	}
	fmt.Printf("[remote-terminal] session=%s event=shell_started pid=%d shell=%q\n", sessionID, cmd.Process.Pid, shellPath)

	if err := send(map[string]any{
		"type":         "terminal_ready",
		"session_id":   sessionID,
		"shell":        shellPath,
		"platform":     runtime.GOOS,
		"cwd":          cwd,
		"agent_version": agentVersion,
	}); err != nil {
		fmt.Printf("[remote-terminal] session=%s event=terminal_ready_send_failed err=%v\n", sessionID, err)
		_ = cmd.Process.Kill()
		_ = cmd.Wait()
		return
	}
	fmt.Printf("[remote-terminal] session=%s event=terminal_ready_sent agent_version=%s\n", sessionID, agentVersion)

	stop := make(chan struct{})
	var once sync.Once
	closeReason := atomic.Value{}
	closeReason.Store("shell_exited")
	closeStop := func() { once.Do(func() { close(stop) }) }

	var wg sync.WaitGroup
	var stdoutBytes, stderrBytes atomic.Int64
	pump := func(r io.Reader, stream string, counter *atomic.Int64) {
		defer wg.Done()
		br := bufio.NewReader(r)
		buf := make([]byte, 4096)
		firstChunk := true
		for {
			n, readErr := br.Read(buf)
			if n > 0 {
				counter.Add(int64(n))
				if firstChunk {
					fmt.Printf("[remote-terminal] session=%s event=first_output stream=%s bytes=%d\n", sessionID, stream, n)
					firstChunk = false
				}
				if writeErr := send(map[string]any{
					"type": "output", "session_id": sessionID,
					"stream": stream, "data": string(buf[:n]),
				}); writeErr != nil {
					fmt.Printf("[remote-terminal] session=%s event=output_forward_failed stream=%s bytes=%d err=%v\n", sessionID, stream, n, writeErr)
					closeStop()
					return
				}
			}
			if readErr != nil {
				if readErr != io.EOF {
					fmt.Printf("[remote-terminal] session=%s event=output_read_failed stream=%s err=%v\n", sessionID, stream, readErr)
				}
				fmt.Printf("[remote-terminal] session=%s event=output_stream_ended stream=%s total_bytes=%d\n", sessionID, stream, counter.Load())
				return
			}
		}
	}
	wg.Add(2)
	go pump(stdout, "stdout", &stdoutBytes)
	go pump(stderr, "stderr", &stderrBytes)

	// Wait for both output pipes to reach EOF before calling cmd.Wait.
	// os/exec documents that Wait must not run before StdoutPipe/StderrPipe
	// reads complete, otherwise trailing output can be lost.
	go func() {
		wg.Wait()
		closeStop()
	}()

	go func() {
		defer closeStop()
		for {
			_, raw, readErr := conn.ReadMessage()
			if readErr != nil {
				fmt.Printf("[remote-terminal] session=%s event=websocket_disconnected err=%v\n", sessionID, readErr)
				closeReason.Store("websocket_disconnected")
				return
			}
			var message map[string]any
			if json.Unmarshal(raw, &message) != nil {
				fmt.Printf("[remote-terminal] session=%s event=invalid_websocket_json bytes=%d\n", sessionID, len(raw))
				continue
			}
			msgType := strVal(message["type"])
			if msgType == "session_attached" {
				continue
			}
			if msgType == "dashboard_message" {
				inner, _ := message["payload"].(map[string]any)
				if inner == nil {
					fmt.Printf("[remote-terminal] session=%s event=invalid_dashboard_payload\n", sessionID)
					continue
				}
				input, ok := terminalInputText(inner)
				if ok {
					fmt.Printf("[remote-terminal] session=%s event=command_received type=%s bytes=%d\n", sessionID, strVal(inner["type"]), len(input))
					n, writeErr := io.WriteString(stdin, input)
					if writeErr != nil {
						fmt.Printf("[remote-terminal] session=%s event=stdin_write_failed bytes_written=%d bytes_expected=%d err=%v\n", sessionID, n, len(input), writeErr)
						closeReason.Store("stdin_write_failed")
						_ = send(map[string]any{"type": "error", "session_id": sessionID, "message": "terminal command could not be delivered to shell"})
						return
					}
					fmt.Printf("[remote-terminal] session=%s event=stdin_write_succeeded bytes=%d\n", sessionID, n)
					continue
				}
				switch strVal(inner["type"]) {
				case "resize":
					if err := send(map[string]any{"type": "resize_ack", "session_id": sessionID, "rows": inner["rows"], "cols": inner["cols"]}); err != nil {
						fmt.Printf("[remote-terminal] session=%s event=resize_ack_failed err=%v\n", sessionID, err)
					}
				case "close":
					fmt.Printf("[remote-terminal] session=%s event=close_requested source=dashboard_message\n", sessionID)
					closeReason.Store("closed_by_operator")
					_ = stdin.Close()
					if cmd.Process != nil {
						_ = cmd.Process.Kill()
					}
					return
				}
			}
			if msgType == "close" {
				fmt.Printf("[remote-terminal] session=%s event=close_requested source=control\n", sessionID)
				closeReason.Store("closed_by_operator")
				_ = stdin.Close()
				if cmd.Process != nil {
					_ = cmd.Process.Kill()
				}
				return
			}
		}
	}()

	<-stop
	_ = stdin.Close()
	if cmd.Process != nil && cmd.ProcessState == nil {
		_ = cmd.Process.Kill()
	}
	wg.Wait()
	waitErr := cmd.Wait()
	// Close the portal-side session explicitly when the shell exits naturally.
	// This prevents the relay from treating a completed shell as a reconnectable agent wait.
	reason, _ := closeReason.Load().(string)
	_ = send(map[string]any{"type": "session_closed", "session_id": sessionID, "reason": reason})
	fmt.Printf("[remote-terminal] session=%s event=shell_exited pid=%d stdout_bytes=%d stderr_bytes=%d err=%v\n", sessionID, cmd.Process.Pid, stdoutBytes.Load(), stderrBytes.Load(), waitErr)
	fmt.Printf("[remote-terminal] session=%s event=session_ended stdout_bytes=%d stderr_bytes=%d\n", sessionID, stdoutBytes.Load(), stderrBytes.Load())
}

// terminalInputText accepts command envelopes from current and older portals.
func terminalInputText(message map[string]any) (string, bool) {
	switch strVal(message["type"]) {
	case "input":
		return strVal(message["data"]), true
	case "command":
		return strVal(message["command"]) + "\n", true
	case "terminal_input":
		return strVal(message["data"]), true
	default:
		return "", false
	}
}

func resolveShell(name string) string {
	n := strings.ToLower(strings.TrimSpace(name))
	if runtime.GOOS == "windows" {
		switch n {
		case "cmd":
			return "cmd.exe"
		case "powershell", "pwsh", "":
			return "powershell.exe"
		default:
			return name
		}
	}
	switch n {
	case "zsh":
		return "/bin/zsh"
	case "sh":
		return "/bin/sh"
	case "bash", "":
		return "/bin/bash"
	default:
		if strings.HasPrefix(name, "/") {
			return name
		}
		return "/bin/bash"
	}
}

func writeJSON(conn *websocket.Conn, v any) error {
	b, err := json.Marshal(v)
	if err != nil {
		return err
	}
	_ = conn.SetWriteDeadline(time.Now().Add(15 * time.Second))
	return conn.WriteMessage(websocket.TextMessage, b)
}

func strVal(v any) string {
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

func resultErr(msg string) map[string]any {
	return map[string]any{"exit_code": 1, "stdout": "", "stderr": msg}
}

func min(a, b int) int {
	if a < b {
		return a
	}
	return b
}

var _ = http.StatusOK
