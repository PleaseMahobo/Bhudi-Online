package main

import "testing"

func TestKeyboardVirtualKeyUsesPhysicalCodes(t *testing.T) {
    cases := []struct { code string; want byte; extended bool }{
        {"KeyA", 0x41, false}, {"Digit7", 0x37, false},
        {"ControlLeft", 0xA2, false}, {"ControlRight", 0xA3, true},
        {"AltRight", 0xA5, true}, {"MetaLeft", 0x5B, true},
        {"ArrowLeft", 0x25, true}, {"NumpadEnter", 0x0D, true},
        {"BracketLeft", 0xDB, false}, {"F12", 0x7B, false},
    }
    for _, tc := range cases {
        got, extended := keyboardVirtualKey(tc.code, "")
        if got != tc.want || extended != tc.extended {
            t.Errorf("keyboardVirtualKey(%q) = (%#x,%v), want (%#x,%v)", tc.code, got, extended, tc.want, tc.extended)
        }
    }
}

func TestKeyboardVirtualKeyFallsBackToLogicalCharacter(t *testing.T) {
    got, extended := keyboardVirtualKey("", "Q")
    if got != 0x51 || extended { t.Fatalf("got (%#x,%v), want (0x51,false)", got, extended) }
}
