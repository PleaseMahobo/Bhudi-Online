package main

import (
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"

	"github.com/gorilla/websocket"
)

func TestTerminalInputText(t *testing.T) {
	tests := []struct {
		name string
		message map[string]any
		want string
		ok bool
	}{
		{name: "interactive input", message: map[string]any{"type": "input", "data": "whoami\n"}, want: "whoami\n", ok: true},
		{name: "command", message: map[string]any{"type": "command", "command": "hostname"}, want: "hostname\n", ok: true},
		{name: "legacy terminal input", message: map[string]any{"type": "terminal_input", "data": "ipconfig\n"}, want: "ipconfig\n", ok: true},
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

func TestTerminalSocketWriterSerializesConcurrentOutput(t *testing.T) {
	const writes = 64
	upgrader := websocket.Upgrader{CheckOrigin: func(*http.Request) bool { return true }}
	received := make(chan error, 1)
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		conn, err := upgrader.Upgrade(w, r, nil)
		if err != nil {
			received <- err
			return
		}
		defer conn.Close()
		for i := 0; i < writes; i++ {
			if _, _, err := conn.ReadMessage(); err != nil {
				received <- err
				return
			}
		}
		received <- nil
	}))
	defer server.Close()

	conn, _, err := websocket.DefaultDialer.Dial("ws"+strings.TrimPrefix(server.URL, "http"), nil)
	if err != nil {
		t.Fatal(err)
	}
	defer conn.Close()
	writer := &terminalSocketWriter{conn: conn}

	var wg sync.WaitGroup
	errs := make(chan error, writes)
	for i := 0; i < writes; i++ {
		wg.Add(1)
		go func(n int) {
			defer wg.Done()
			errs <- writer.writeJSON(map[string]any{"type": "output", "data": fmt.Sprint(n)})
		}(i)
	}
	wg.Wait()
	close(errs)
	for err := range errs {
		if err != nil {
			t.Fatalf("concurrent terminal write failed: %v", err)
		}
	}
	if err := <-received; err != nil {
		t.Fatalf("server could not read all serialized output messages: %v", err)
	}
}
