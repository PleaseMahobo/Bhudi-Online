package main

import "testing"

func TestTerminalInputText(t *testing.T) {
	tests := []struct {
		name string
		message map[string]any
		want string
		ok bool
	}{
		{name: "interactive input", message: map[string]any{"type": "input", "data": "whoami\\n"}, want: "whoami\\n", ok: true},
		{name: "command", message: map[string]any{"type": "command", "command": "hostname"}, want: "hostname\\n", ok: true},
		{name: "legacy terminal input", message: map[string]any{"type": "terminal_input", "data": "ipconfig\\n"}, want: "ipconfig\\n", ok: true},
		{name: "unrelated event", message: map[string]any{"type": "resize"}, want: "", ok: false},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			got, ok := terminalInputText(tt.message)
			if got != tt.want || ok != tt.ok {
				t.Fatalf("terminalInputText() = (%q, %v), want (%q, %v)", got, ok, tt.want, tt.ok)
			}
		})
	}
}
