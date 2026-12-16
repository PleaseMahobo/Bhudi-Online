package main

import "testing"

func TestClipboardHandlerIgnoresUnrelatedSessionMessages(t *testing.T) {
    for _, kind := range []string{"session_attached", "desktop_ready", "close", "agent_connected"} {
        if reply := handleClipboardMessage("session-test", map[string]any{"type": kind}); reply != nil {
            t.Fatalf("clipboard handler responded to unrelated message %q: %#v", kind, reply)
        }
    }
}
