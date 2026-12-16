//go:build windows

package main

import (
	"fmt"
	"strings"
	"syscall"
	"time"
	"unsafe"
)

var (
	procOpenClipboard              = user32.NewProc("OpenClipboard")
	procCloseClipboard             = user32.NewProc("CloseClipboard")
	procEmptyClipboard             = user32.NewProc("EmptyClipboard")
	procSetClipboardData           = user32.NewProc("SetClipboardData")
	procGetClipboardData           = user32.NewProc("GetClipboardData")
	procIsClipboardFormatAvailable = user32.NewProc("IsClipboardFormatAvailable")
	procGlobalAlloc                = kernel32.NewProc("GlobalAlloc")
	procGlobalLock                 = kernel32.NewProc("GlobalLock")
	procGlobalUnlock               = kernel32.NewProc("GlobalUnlock")
	procGlobalFree                 = kernel32.NewProc("GlobalFree")
)

const (
	cfUnicodeText = 13
	gmemMoveable  = 0x0002
	vkControl     = 0x11
	vkV           = 0x56
)

// setClipboardText places UTF-16 text on the Windows clipboard.
// Requires an interactive desktop (ensureInteractiveDesktop).
func setClipboardText(s string) error {
	if err := ensureInteractiveDesktop(); err != nil {
		return fmt.Errorf("clipboard set: %w", err)
	}
	utf16, err := syscall.UTF16FromString(s)
	if err != nil {
		return fmt.Errorf("clipboard encode: %w", err)
	}
	size := len(utf16) * 2

	if r, _, e := procOpenClipboard.Call(0); r == 0 {
		return fmt.Errorf("OpenClipboard: %v", e)
	}
	defer procCloseClipboard.Call()

	if r, _, e := procEmptyClipboard.Call(); r == 0 {
		return fmt.Errorf("EmptyClipboard: %v", e)
	}

	h, _, e := procGlobalAlloc.Call(gmemMoveable, uintptr(size))
	if h == 0 {
		return fmt.Errorf("GlobalAlloc: %v", e)
	}
	ptr, _, e := procGlobalLock.Call(h)
	if ptr == 0 {
		procGlobalFree.Call(h)
		return fmt.Errorf("GlobalLock: %v", e)
	}
	copy(unsafe.Slice((*byte)(unsafe.Pointer(ptr)), size), unsafe.Slice((*byte)(unsafe.Pointer(&utf16[0])), size))
	procGlobalUnlock.Call(h)

	if r, _, e := procSetClipboardData.Call(cfUnicodeText, h); r == 0 {
		procGlobalFree.Call(h)
		return fmt.Errorf("SetClipboardData: %v", e)
	}
	// Ownership of h transferred to the system on success.
	return nil
}

// getClipboardText reads Unicode text from the Windows clipboard.
// Empty clipboard returns ("", nil).
func getClipboardText() (string, error) {
	if err := ensureInteractiveDesktop(); err != nil {
		return "", fmt.Errorf("clipboard get: %w", err)
	}
	if r, _, e := procOpenClipboard.Call(0); r == 0 {
		return "", fmt.Errorf("OpenClipboard: %v", e)
	}
	defer procCloseClipboard.Call()

	if r, _, _ := procIsClipboardFormatAvailable.Call(cfUnicodeText); r == 0 {
		return "", nil
	}
	h, _, e := procGetClipboardData.Call(cfUnicodeText)
	if h == 0 {
		return "", fmt.Errorf("GetClipboardData: %v", e)
	}
	ptr, _, e := procGlobalLock.Call(h)
	if ptr == 0 {
		return "", fmt.Errorf("GlobalLock: %v", e)
	}
	defer procGlobalUnlock.Call(h)
	return syscall.UTF16ToString((*[1 << 20]uint16)(unsafe.Pointer(ptr))[:]), nil
}

// pasteText sets the clipboard then synthesizes Ctrl+V so the focused app receives paste.
func pasteText(s string) error {
	if err := setClipboardText(s); err != nil {
		return err
	}
	// Small delay so the target app observes a stable clipboard before Ctrl+V.
	time.Sleep(30 * time.Millisecond)
	procKeybdEvent.Call(vkControl, 0, 0, 0)
	procKeybdEvent.Call(vkV, 0, 0, 0)
	procKeybdEvent.Call(vkV, 0, keyeventfKeyup, 0)
	procKeybdEvent.Call(vkControl, 0, keyeventfKeyup, 0)
	return nil
}

// handleClipboardMessage processes clipboard_set / clipboard_get / paste and
// always returns a reply map that must be written to the WebSocket (mandatory ack).
func handleClipboardMessage(sessionID string, envelope map[string]any) map[string]any {
	msgType := strVal(envelope["type"])
	requestID := strVal(envelope["request_id"])
	if requestID == "" {
		requestID = strVal(envelope["event_id"])
	}
	data := strVal(envelope["data"])
	if data == "" {
		if p, ok := envelope["payload"].(map[string]any); ok {
			if requestID == "" {
				requestID = strVal(p["request_id"])
			}
			if data == "" {
				data = strVal(p["data"])
			}
			if msgType == "input" || msgType == "dashboard_message" || msgType == "" {
				msgType = strVal(p["type"])
			}
		}
	}

	if msgType == "clipboard_set" && len([]byte(data)) > 65536 {
		return map[string]any{"type": "clipboard_ack", "session_id": sessionID, "request_id": requestID, "status": "error", "message": "clipboard text exceeds 64 KiB", "op": "clipboard_set"}
	}
	switch strings.ToLower(msgType) {
	case "clipboard_set":
		if requestID == "" { return map[string]any{"type": "clipboard_ack", "session_id": sessionID, "status": "error", "message": "clipboard request_id is required", "op": "clipboard_set"} }
		err := setClipboardText(data)
		if err != nil {
			return map[string]any{
				"type": "clipboard_ack", "session_id": sessionID, "request_id": requestID,
				"status": "error", "message": err.Error(), "op": "clipboard_set",
			}
		}
		return map[string]any{
			"type": "clipboard_ack", "session_id": sessionID, "request_id": requestID,
			"status": "ok", "message": "", "op": "clipboard_set", "bytes": len(data),
		}

	case "clipboard_get":
		if requestID == "" { return map[string]any{"type": "clipboard_ack", "session_id": sessionID, "status": "error", "message": "clipboard request_id is required", "op": "clipboard_get"} }
		text, err := getClipboardText()
		if err != nil {
			return map[string]any{
				"type": "clipboard_ack", "session_id": sessionID, "request_id": requestID,
				"status": "error", "message": err.Error(), "op": "clipboard_get",
			}
		}
		if len([]byte(text)) > 65536 {
			return map[string]any{"type": "clipboard_ack", "session_id": sessionID, "request_id": requestID, "status": "error", "message": "remote clipboard text exceeds 64 KiB", "op": "clipboard_get"}
		}
		return map[string]any{
			"type": "clipboard_data", "session_id": sessionID, "request_id": requestID,
			"status": "ok", "format": "text", "data": text, "bytes": len(text),
		}

	case "paste":
		if requestID == "" { return map[string]any{"type": "clipboard_ack", "session_id": sessionID, "status": "error", "message": "clipboard request_id is required", "op": "paste"} }
		method := strings.ToLower(strVal(envelope["method"]))
		if method == "" {
			if p, ok := envelope["payload"].(map[string]any); ok {
				method = strings.ToLower(strVal(p["method"]))
			}
		}
		var err error
		switch method {
		case "type":
			// Character-by-character via key events (limited; full Unicode later).
			err = setClipboardText(data)
			if err == nil {
				err = pasteText(data) // still use paste path until Unicode SendInput lands
			}
		default: // "clipboard" or empty
			err = pasteText(data)
		}
		if err != nil {
			return map[string]any{
				"type": "clipboard_ack", "session_id": sessionID, "request_id": requestID,
				"status": "error", "message": err.Error(), "op": "paste",
			}
		}
		return map[string]any{
			"type": "clipboard_ack", "session_id": sessionID, "request_id": requestID,
			"status": "ok", "message": "", "op": "paste", "bytes": len(data),
		}

	default:
		return nil
	}
}
