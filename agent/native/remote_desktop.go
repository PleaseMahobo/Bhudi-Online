package main

import (
	"bytes"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"image"
	"image/jpeg"
	"net"
	"net/http"
	"net/url"
	"os"
	"runtime"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/gorilla/websocket"
)

// Interactive remote desktop defaults tuned for low latency over WebSocket JPEG.
// Keep FPS moderate: too high fills the TCP/WebSocket buffer and freezes the stream.
const (
	desktopFrameIntervalMin = 80 * time.Millisecond  // ~12.5 FPS ceiling
	desktopFrameIntervalMax = 250 * time.Millisecond // ~4 FPS under backpressure
	desktopFrameInterval    = 100 * time.Millisecond // ~10 FPS default
	desktopMaxWidth         = 1280
	desktopJPEGQuality      = 40
	desktopWriteTimeout     = 1500 * time.Millisecond
)

type desktopInputTiming struct {
	mu                 sync.RWMutex
	lastEventID        string
	lastWindowsInputAt int64
}

func (t *desktopInputTiming) set(eventID string, windowsInputAt int64) {
	t.mu.Lock()
	t.lastEventID = eventID
	t.lastWindowsInputAt = windowsInputAt
	t.mu.Unlock()
}

func (t *desktopInputTiming) get() (string, int64) {
	t.mu.RLock()
	defer t.mu.RUnlock()
	return t.lastEventID, t.lastWindowsInputAt
}

func startRemoteDesktop(serverURL, agentID, agentToken string, command map[string]any) map[string]any {
	payload, _ := command["payload"].(map[string]any)
	if payload == nil {
		payload = map[string]any{}
	}
	sessionID := strVal(payload["session_id"])
	if sessionID == "" {
		return resultErr("session_id is required for screen sharing")
	}
	sessionMode := strings.ToLower(strVal(payload["session_mode"]))
	if sessionMode == "" {
		sessionMode = "control"
	}
	displayProtocol := strVal(payload["display_protocol"])
	if displayProtocol == "" {
		displayProtocol = "native"
	}
	inputToken := strVal(payload["input_token"])
	if sessionMode == "control" && inputToken == "" {
		return resultErr("input_token is required for interactive remote desktop")
	}
	monitorIndex := -1
	if v, ok := payload["monitor_index"]; ok {
		switch n := v.(type) {
		case float64:
			monitorIndex = int(n)
		case int:
			monitorIndex = n
		}
	}
	wsURL, err := sessionWSURL(serverURL, sessionID, agentID)
	if err != nil {
		return resultErr(err.Error())
	}

	if runtime.GOOS == "windows" && isWindowsServiceProcess() {
		if err := launchDesktopWorker(serverURL, sessionID, sessionMode, displayProtocol, monitorIndex, inputToken); err != nil {
			return resultErr("failed to launch interactive desktop worker: " + err.Error())
		}
		return map[string]any{
			"exit_code": 0,
			"stdout":    "launched interactive remote desktop worker " + sessionID,
			"stderr":    "",
			"metadata": map[string]any{
				"session_id": sessionID, "streaming": true,
				"stream_path": "/api/v1/remote-access/sessions/" + sessionID + "/dashboard",
				"input_stream_path": "/api/v1/remote-access/sessions/" + sessionID + "/dashboard?channel=input",
				"session_type": "desktop", "session_mode": sessionMode,
				"display_protocol": displayProtocol, "monitor_index": monitorIndex,
				"frame_interval_ms": int(desktopFrameInterval / time.Millisecond),
				"max_width":         desktopMaxWidth,
				"jpeg_quality":      desktopJPEGQuality,
			},
		}
	}

	go runDesktopSession(wsURL, sessionID, sessionMode, displayProtocol, monitorIndex, inputToken, agentToken)
	return map[string]any{
		"exit_code": 0,
		"stdout":    "started remote desktop session " + sessionID,
		"stderr":    "",
		"metadata": map[string]any{
			"session_id": sessionID, "streaming": true,
			"stream_path": "/api/v1/remote-access/sessions/" + sessionID + "/dashboard",
			"input_stream_path": "/api/v1/remote-access/sessions/" + sessionID + "/dashboard?channel=input",
			"session_type": "desktop", "session_mode": sessionMode,
			"display_protocol": displayProtocol, "monitor_index": monitorIndex,
			"frame_interval_ms": int(desktopFrameInterval / time.Millisecond),
			"max_width":         desktopMaxWidth,
			"jpeg_quality":      desktopJPEGQuality,
		},
	}
}

func inputWSURL(wsURL, token string) string {
	if token == "" {
		return wsURL
	}
	return wsURL + "?channel=input&token=" + url.QueryEscape(token)
}

func isTimeoutErr(err error) bool {
	if err == nil {
		return false
	}
	if errors.Is(err, os.ErrDeadlineExceeded) {
		return true
	}
	var ne net.Error
	if errors.As(err, &ne) && ne.Timeout() {
		return true
	}
	// gorilla often wraps deadline messages as plain errors
	s := strings.ToLower(err.Error())
	return strings.Contains(s, "timeout") || strings.Contains(s, "deadline exceeded") || strings.Contains(s, "i/o timeout")
}

func runDesktopSession(wsURL, sessionID, sessionMode, displayProtocol string, monitorIndex int, inputToken, agentToken string) {
	runtime.LockOSThread()
	defer runtime.UnlockOSThread()

	fmt.Println("[remote-desktop] connecting", wsURL, "monitor", monitorIndex, "console", activeConsoleSessionID())
	dialer := websocket.Dialer{HandshakeTimeout: 20 * time.Second}
	headers := http.Header{"Authorization": []string{"Bearer " + agentToken}}
	conn, resp, err := dialer.Dial(wsURL, headers)
	if err != nil {
		status := 0
		if resp != nil {
			status = resp.StatusCode
		}
		fmt.Printf("[remote-desktop] dial failed status=%d err=%v\n", status, err)
		return
	}
	defer conn.Close()

	// Keepalive so middleboxes don't idle-kill the video socket.
	conn.SetPongHandler(func(string) error {
		_ = conn.SetReadDeadline(time.Now().Add(60 * time.Second))
		return nil
	})

	_ = conn.SetReadDeadline(time.Now().Add(30 * time.Second))
	_, msg, err := conn.ReadMessage()
	if err != nil {
		fmt.Println("[remote-desktop] read attach:", err)
		return
	}
	fmt.Println("[remote-desktop] attached:", string(msg)[:min(120, len(msg))])
	_ = conn.SetReadDeadline(time.Now().Add(60 * time.Second))

	if err := ensureInteractiveDesktop(); err != nil {
		_ = writeJSON(conn, map[string]any{
			"type": "error", "session_id": sessionID,
			"message": "screen capture unavailable: " + err.Error() + " (" + desktopStatusNote() + "). Log a user onto the console of this PC, then reconnect.",
		})
		fmt.Println("[remote-desktop] interactive desktop:", err, desktopStatusNote())
		return
	}
	fmt.Println("[remote-desktop] desktop status:", desktopStatusNote())

	ox, oy, fw, fh, err := monitorRect(monitorIndex)
	if err != nil {
		_ = writeJSON(conn, map[string]any{
			"type": "error", "session_id": sessionID,
			"message": "screen capture unavailable: " + err.Error(),
		})
		fmt.Println("[remote-desktop] capture unavailable:", err)
		return
	}
	mons := listMonitors()

	_ = writeJSON(conn, map[string]any{
		"type": "desktop_ready", "session_id": sessionID,
		"platform": runtime.GOOS, "display_protocol": displayProtocol,
		"session_mode": sessionMode, "width": fw, "height": fh,
		"native_w": fw, "native_h": fh,
		"monitor_index": monitorIndex, "origin_x": ox, "origin_y": oy,
		"encoding": "jpeg", "monitors": mons,
		"agent_version": agentVersion,
		"protocol_version": 2,
		"capabilities": []string{"keyboard_physical_v1", "clipboard_text_v1"},
		"console_session": activeConsoleSessionID(),
		"frame_interval_ms": int(desktopFrameInterval / time.Millisecond),
		"max_width":         desktopMaxWidth,
		"jpeg_quality":      desktopJPEGQuality,
	})
	fmt.Printf("[remote-desktop] monitor=%d origin=(%d,%d) size=%dx%d count=%d version=%s fps~%d maxw=%d q=%d\n",
		monitorIndex, ox, oy, fw, fh, len(mons), agentVersion,
		int(time.Second/desktopFrameInterval), desktopMaxWidth, desktopJPEGQuality)

	stop := make(chan struct{})
	var once sync.Once
	closeStop := func() { once.Do(func() { close(stop) }) }

	nativeW, nativeH := fw, fh
	inputTiming := &desktopInputTiming{}

	if sessionMode == "control" {
		go runDesktopInputChannel(inputWSURL(wsURL, inputToken), sessionID, inputToken, agentToken, nativeW, nativeH, ox, oy, stop, inputTiming, closeStop)
	}

	// Gorilla WebSocket permits one concurrent writer; clipboard acknowledgements and frames share this lock.
	var writeMu sync.Mutex

	// Ping ticker keeps the link alive through proxies.
	go func() {
		t := time.NewTicker(20 * time.Second)
		defer t.Stop()
		for {
			select {
			case <-stop:
				return
			case <-t.C:
				_ = conn.SetWriteDeadline(time.Now().Add(5 * time.Second))
				err := conn.WriteControl(websocket.PingMessage, []byte("bhudi"), time.Now().Add(5*time.Second))
				_ = conn.SetWriteDeadline(time.Time{})
				if err != nil {
					fmt.Println("[remote-desktop] ping:", err)
					closeStop()
					return
				}
			}
		}
	}()

	go func() {
		defer closeStop()
		for {
			_ = conn.SetReadDeadline(time.Now().Add(60 * time.Second))
			_, raw, err := conn.ReadMessage()
			if err != nil {
				return
			}
			var message map[string]any
			if json.Unmarshal(raw, &message) != nil {
				continue
			}
			msgType := strVal(message["type"])
			if msgType == "session_attached" || msgType == "input_channel_ready" {
				continue
			}
			// Clipboard may also arrive on the main desktop socket (portal flexibility).
			if reply := handleClipboardMessage(sessionID, message); reply != nil {
				writeMu.Lock()
				_ = conn.SetWriteDeadline(time.Now().Add(3 * time.Second))
				_ = writeJSON(conn, reply)
				_ = conn.SetWriteDeadline(time.Time{})
				writeMu.Unlock()
				continue
			}
			if msgType == "close" {
				return
			}
		}
	}()

	var writeBusy atomic.Bool

	interval := desktopFrameInterval
	ticker := time.NewTicker(interval)
	defer ticker.Stop()
	seq := 0
	failStreak := 0
	skipped := 0
	slowStreak := 0
	for {
		select {
		case <-stop:
			fmt.Println("[remote-desktop] session ended", sessionID, "skipped_frames", skipped)
			return
		case <-ticker.C:
			if writeBusy.Load() {
				skipped++
				// If stuck busy longer than write timeout, force-clear so we can recover.
				continue
			}
			img, err := captureScreenRegion(monitorIndex)
			if err != nil {
				failStreak++
				if failStreak == 1 || failStreak%25 == 0 {
					fmt.Println("[remote-desktop] capture:", err, desktopStatusNote())
				}
				continue
			}
			failStreak = 0
			img = maybeScale(img, desktopMaxWidth)
			var buf bytes.Buffer
			if err := jpeg.Encode(&buf, img, &jpeg.Options{Quality: desktopJPEGQuality}); err != nil {
				continue
			}
			bw, bh := img.Bounds().Dx(), img.Bounds().Dy()
			seq++
			frame := map[string]any{
				"type": "frame", "session_id": sessionID, "encoding": "jpeg", "seq": seq,
				"width": bw, "height": bh, "native_w": nativeW, "native_h": nativeH,
				"origin_x": ox, "origin_y": oy,
				"frame_sent_at_ms": time.Now().UnixMilli(),
				"data": base64.StdEncoding.EncodeToString(buf.Bytes()),
			}
			if eventID, windowsInputAt := inputTiming.get(); eventID != "" {
				frame["input_event_id"] = eventID
				frame["windows_input_at_ms"] = windowsInputAt
			}

			writeBusy.Store(true)
			writeMu.Lock()
			startWrite := time.Now()
			_ = conn.SetWriteDeadline(time.Now().Add(desktopWriteTimeout))
			err = writeJSON(conn, frame)
			_ = conn.SetWriteDeadline(time.Time{})
			writeMu.Unlock()
			writeBusy.Store(false)
			writeDur := time.Since(startWrite)

			if err != nil {
				if isTimeoutErr(err) {
					slowStreak++
					skipped++
					// Back off FPS under congestion instead of ending the session.
					if interval < desktopFrameIntervalMax {
						interval += 40 * time.Millisecond
						if interval > desktopFrameIntervalMax {
							interval = desktopFrameIntervalMax
						}
						ticker.Reset(interval)
						fmt.Println("[remote-desktop] write timeout — adaptive interval", interval)
					}
					continue
				}
				fmt.Println("[remote-desktop] write frame:", err)
				closeStop()
				return
			}

			// Adaptive: slow writes → lower FPS; healthy writes → climb back toward default.
			if writeDur > 400*time.Millisecond {
				slowStreak++
				if interval < desktopFrameIntervalMax {
					interval += 20 * time.Millisecond
					if interval > desktopFrameIntervalMax {
						interval = desktopFrameIntervalMax
					}
					ticker.Reset(interval)
				}
			} else if writeDur < 80*time.Millisecond && slowStreak > 0 {
				slowStreak--
				if interval > desktopFrameIntervalMin && slowStreak == 0 {
					interval -= 10 * time.Millisecond
					if interval < desktopFrameIntervalMin {
						interval = desktopFrameIntervalMin
					}
					ticker.Reset(interval)
				}
			}
		}
	}
}

func runDesktopInputChannel(wsURL, sessionID, inputToken, agentToken string, frameW, frameH, originX, originY int, stop <-chan struct{}, timing *desktopInputTiming, closeSession func()) {
	runtime.LockOSThread()
	defer runtime.UnlockOSThread()

	dialer := websocket.Dialer{HandshakeTimeout: 20 * time.Second}
	headers := http.Header{"Authorization": []string{"Bearer " + agentToken}}
	conn, resp, err := dialer.Dial(wsURL, headers)
	if err != nil {
		status := 0
		if resp != nil {
			status = resp.StatusCode
		}
		fmt.Printf("[remote-desktop-input] dial failed status=%d err=%v\n", status, err)
		closeSession()
		return
	}
	defer conn.Close()
	inputDone := make(chan struct{})
	defer close(inputDone)
	go func() {
		select {
		case <-stop:
			_ = conn.Close()
		case <-inputDone:
		}
	}()
	_ = conn.SetReadDeadline(time.Now().Add(30 * time.Second))
	_, attach, err := conn.ReadMessage()
	if err != nil {
		fmt.Println("[remote-desktop-input] read attach:", err)
		closeSession()
		return
	}
	fmt.Println("[remote-desktop-input] authenticated attach:", string(attach)[:min(160, len(attach))])
	_ = conn.SetReadDeadline(time.Time{})

	if err := ensureInteractiveDesktop(); err != nil {
		_ = writeJSON(conn, map[string]any{
			"type": "input_error", "session_id": sessionID,
			"message": "interactive desktop unavailable: " + err.Error(),
			"agent_received_at_ms": time.Now().UnixMilli(),
		})
		closeSession()
		return
	}

	pressedKeys := make(map[string]map[string]any)
	defer func() {
		for _, keyEvent := range pressedKeys {
			keyEvent["type"] = "keyup"
			keyEvent["synthetic_release"] = true
			applyDesktopInputAt(keyEvent, frameW, frameH, originX, originY)
		}
	}()
	for {
		_, raw, err := conn.ReadMessage()
		if err != nil {
			closeSession()
			return
		}
		var envelope map[string]any
		if json.Unmarshal(raw, &envelope) != nil {
			continue
		}
		msgType := strVal(envelope["type"])
		if msgType == "close" {
			closeSession()
			return
		}

		// Clipboard / paste — always produce an ack (no silent failure).
		if reply := handleClipboardMessage(sessionID, envelope); reply != nil {
			_ = conn.SetWriteDeadline(time.Now().Add(3 * time.Second))
			_ = writeJSON(conn, reply)
			_ = conn.SetWriteDeadline(time.Time{})
			continue
		}

		if msgType != "input" {
			continue
		}
		ev, _ := envelope["payload"].(map[string]any)
		if ev == nil {
			continue
		}
		// Nested clipboard inside input payload
		if reply := handleClipboardMessage(sessionID, ev); reply != nil {
			_ = conn.SetWriteDeadline(time.Now().Add(3 * time.Second))
			_ = writeJSON(conn, reply)
			_ = conn.SetWriteDeadline(time.Time{})
			continue
		}

		eventID := strVal(ev["event_id"])
		inputType := strVal(ev["type"])
		validTypes := map[string]bool{"mousemove": true, "mouse": true, "mousedown": true, "mouseup": true, "click": true, "wheel": true, "keydown": true, "keyup": true, "keypress": true, "keyboard": true}
		if eventID == "" || !validTypes[inputType] {
			_ = writeJSON(conn, map[string]any{"type": "input_error", "session_id": sessionID, "event_id": eventID, "message": "input event is missing an identifier or has an unsupported type"})
			continue
		}
		if inputType == "keydown" || inputType == "keyup" || inputType == "keypress" || inputType == "keyboard" {
			if vk, _ := keyboardVirtualKey(strVal(ev["code"]), strVal(ev["key"])); vk == 0 {
				_ = writeJSON(conn, map[string]any{"type": "input_error", "session_id": sessionID, "event_id": eventID, "message": "keyboard key is not supported by this agent build"})
				continue
			}
		}
		agentReceivedAt := time.Now().UnixMilli()
		ev["agent_received_at_ms"] = agentReceivedAt
		ev["_nw"] = float64(frameW)
		ev["_nh"] = float64(frameH)
		ev["_ox"] = float64(originX)
		ev["_oy"] = float64(originY)
		keyCode := strVal(ev["code"])
		if keyCode == "" { keyCode = strVal(ev["key"]) }
		if strVal(ev["type"]) == "keydown" && keyCode != "" { pressedKeys[keyCode] = map[string]any{"type": "keyup", "key": ev["key"], "code": ev["code"]} }
		if strVal(ev["type"]) == "keyup" { delete(pressedKeys, keyCode) }
		applyDesktopInputAt(ev, frameW, frameH, originX, originY)
		windowsInputAt := time.Now().UnixMilli()
		timing.set(eventID, windowsInputAt)
		ack := map[string]any{
			"type":                   "input_ack",
			"session_id":             sessionID,
			"event_id":               eventID,
			"browser_sent_at_ms":     ev["browser_sent_at_ms"],
			"backend_received_at_ms": ev["backend_received_at_ms"],
			"agent_received_at_ms":   agentReceivedAt,
			"windows_input_at_ms":    windowsInputAt,
			"ack_sent_at_ms":         time.Now().UnixMilli(),
			"input_type":             strVal(ev["type"]),
		}
		_ = conn.SetWriteDeadline(time.Now().Add(3 * time.Second))
		err = writeJSON(conn, ack)
		_ = conn.SetWriteDeadline(time.Time{})
		if err != nil {
			closeSession()
			return
		}
		_ = inputToken
	}
}

func maybeScale(img image.Image, maxWidth int) image.Image {
	b := img.Bounds()
	w, h := b.Dx(), b.Dy()
	if w <= maxWidth || maxWidth <= 0 {
		return img
	}
	nw := maxWidth
	nh := h * maxWidth / w
	if nh < 1 {
		nh = 1
	}

	if src, ok := img.(*image.RGBA); ok {
		dst := image.NewRGBA(image.Rect(0, 0, nw, nh))
		for y := 0; y < nh; y++ {
			sy := y * h / nh
			srcOff := sy * src.Stride
			dstOff := y * dst.Stride
			for x := 0; x < nw; x++ {
				sx := x * w / nw
				si := srcOff + sx*4
				di := dstOff + x*4
				dst.Pix[di] = src.Pix[si]
				dst.Pix[di+1] = src.Pix[si+1]
				dst.Pix[di+2] = src.Pix[si+2]
				dst.Pix[di+3] = src.Pix[si+3]
			}
		}
		return dst
	}

	dst := image.NewRGBA(image.Rect(0, 0, nw, nh))
	for y := 0; y < nh; y++ {
		sy := y * h / nh
		for x := 0; x < nw; x++ {
			sx := x * w / nw
			dst.Set(x, y, img.At(b.Min.X+sx, b.Min.Y+sy))
		}
	}
	return dst
}
