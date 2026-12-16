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
	fmt.Println("[remote-terminal] connecting", wsURL)
	dialer := websocket.Dialer{HandshakeTimeout: 20 * time.Second}
	headers := http.Header{"Authorization": []string{"Bearer " + agentToken}}
	conn, resp, err := dialer.Dial(wsURL, headers)
	if err != nil {
		status := 0
		if resp != nil {
			status = resp.StatusCode
		}
		fmt.Printf("[remote-terminal] dial failed status=%d err=%v\n", status, err)
		// Cannot write to a failed dial; caller already has start result.
		return
	}
	defer conn.Close()

	// Helper: always surface errors to the portal over the socket.
	sendErr := func(msg string) {
		fmt.Println("[remote-terminal] error:", msg)
		_ = writeJSON(conn, map[string]any{
			"type": "error", "session_id": sessionID, "message": msg,
		})
	}

	_ = conn.SetReadDeadline(time.Now().Add(30 * time.Second))
	_, msg, err := conn.ReadMessage()
	if err != nil {
		sendErr("read attach: " + err.Error())
		return
	}
	fmt.Println("[remote-terminal] attached:", string(msg)[:min(120, len(msg))])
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

	stdin, err := cmd.StdinPipe()
	if err != nil {
		sendErr("stdin pipe: " + err.Error())
		return
	}
	stdout, err := cmd.StdoutPipe()
	if err != nil {
		sendErr("stdout pipe: " + err.Error())
		return
	}
	stderr, err := cmd.StderrPipe()
	if err != nil {
		sendErr("stderr pipe: " + err.Error())
		return
	}
	if err := cmd.Start(); err != nil {
		sendErr("start shell: " + err.Error())
		return
	}

	if err := writeJSON(conn, map[string]any{
		"type":       "terminal_ready",
		"session_id": sessionID,
		"shell":      shellPath,
		"platform":   runtime.GOOS,
		"cwd":        cwd,
	}); err != nil {
		fmt.Println("[remote-terminal] write terminal_ready:", err)
	}

	var wg sync.WaitGroup
	stop := make(chan struct{})
	var once sync.Once
	closeStop := func() { once.Do(func() { close(stop) }) }

	pump := func(r io.Reader, stream string) {
		defer wg.Done()
		br := bufio.NewReader(r)
		buf := make([]byte, 4096)
		for {
			n, err := br.Read(buf)
			if n > 0 {
				_ = writeJSON(conn, map[string]any{
					"type":       "output",
					"session_id": sessionID,
					"stream":     stream,
					"data":       string(buf[:n]),
				})
			}
			if err != nil {
				return
			}
		}
	}
	wg.Add(2)
	go pump(stdout, "stdout")
	go pump(stderr, "stderr")

	go func() {
		defer closeStop()
		for {
			_, raw, err := conn.ReadMessage()
			if err != nil {
				return
			}
			var message map[string]any
			if json.Unmarshal(raw, &message) != nil {
				continue
			}
			msgType := strVal(message["type"])
			if msgType == "session_attached" {
				continue
			}
			if msgType == "dashboard_message" {
				inner, _ := message["payload"].(map[string]any)
				if inner == nil {
					continue
				}
				if input, ok := terminalInputText(inner); ok {
					if _, werr := io.WriteString(stdin, input); werr != nil {
						sendErr("stdin write: " + werr.Error())
					}
					continue
				}
				switch strVal(inner["type"]) {
				case "resize":
					_ = writeJSON(conn, map[string]any{
						"type":       "resize_ack",
						"session_id": sessionID,
						"rows":       inner["rows"],
						"cols":       inner["cols"],
					})
				case "close":
					_ = writeJSON(conn, map[string]any{
						"type":       "session_closed",
						"session_id": sessionID,
						"reason":     "closed_by_operator",
					})
					_ = stdin.Close()
					if cmd.Process != nil {
						_ = cmd.Process.Kill()
					}
					return
				}
			}
			// Direct (unwrapped) input forms
			if input, ok := terminalInputText(message); ok {
				if _, werr := io.WriteString(stdin, input); werr != nil {
					sendErr("stdin write: " + werr.Error())
				}
				continue
			}
			if msgType == "close" {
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
	waitErr := cmd.Wait()
	wg.Wait()
	if waitErr != nil {
		_ = writeJSON(conn, map[string]any{
			"type": "session_closed", "session_id": sessionID,
			"reason": "shell_exit", "message": waitErr.Error(),
		})
	} else {
		_ = writeJSON(conn, map[string]any{
			"type": "session_closed", "session_id": sessionID,
			"reason": "shell_exit",
		})
	}
	fmt.Println("[remote-terminal] session ended", sessionID)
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
