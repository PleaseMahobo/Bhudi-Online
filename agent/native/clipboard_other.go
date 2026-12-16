//go:build !windows

package main

import "fmt"

func setClipboardText(s string) error {
	return fmt.Errorf("clipboard set not supported on this platform")
}

func getClipboardText() (string, error) {
	return "", fmt.Errorf("clipboard get not supported on this platform")
}

func pasteText(s string) error {
	return fmt.Errorf("paste not supported on this platform")
}

// handleClipboardMessage returns a mandatory error ack on non-Windows builds.
func handleClipboardMessage(sessionID string, envelope map[string]any) map[string]any {
	msgType := strVal(envelope["type"])
	requestID := strVal(envelope["request_id"])
	if requestID == "" {
		requestID = strVal(envelope["event_id"])
	}
	switch msgType {
	case "clipboard_set", "clipboard_get", "paste":
		return map[string]any{
			"type": "clipboard_ack", "session_id": sessionID, "request_id": requestID,
			"status": "error", "message": "clipboard operations require Windows agent",
			"op": msgType,
		}
	default:
		return nil
	}
}
