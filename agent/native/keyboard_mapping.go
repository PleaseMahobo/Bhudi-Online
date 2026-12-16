package main

import ("strings"; "fmt")

// keyboardVirtualKey maps DOM KeyboardEvent.code (physical key identity) to a
// Windows virtual-key value. Logical key is only a fallback for layout-specific
// printable keys; physical codes keep modifiers and navigation keys stable.
func keyboardVirtualKey(code, key string) (byte, bool) {
    c := strings.ToLower(strings.TrimSpace(code))
    if strings.HasPrefix(c, "key") && len(c) == 4 { return c[3] - 32, false }
    if strings.HasPrefix(c, "digit") && len(c) == 6 { return c[5], false }
    if strings.HasPrefix(c, "numpad") && len(c) == 7 && c[6] >= '0' && c[6] <= '9' { return c[6], false }
    if strings.HasPrefix(c, "f") && len(c) <= 3 {
        var n int
        if _, err := fmt.Sscanf(c, "f%d", &n); err == nil && n >= 1 && n <= 24 { return byte(0x6F+n), false }
    }
    keys := map[string]struct{ vk byte; extended bool }{
        "enter": {0x0D,false}, "numpadenter": {0x0D,true}, "escape": {0x1B,false},
        "tab": {0x09,false}, "backspace": {0x08,false}, "space": {0x20,false},
        "shiftleft": {0xA0,false}, "shiftright": {0xA1,false},
        "controlleft": {0xA2,false}, "controlright": {0xA3,true},
        "altleft": {0xA4,false}, "altright": {0xA5,true},
        "metaleft": {0x5B,true}, "metaright": {0x5C,true},
        "capslock": {0x14,false}, "contextmenu": {0x5D,true},
        "insert": {0x2D,true}, "delete": {0x2E,true}, "home": {0x24,true},
        "end": {0x23,true}, "pageup": {0x21,true}, "pagedown": {0x22,true},
        "arrowup": {0x26,true}, "arrowdown": {0x28,true},
        "arrowleft": {0x25,true}, "arrowright": {0x27,true},
        "printscreen": {0x2C,true}, "pause": {0x13,false},
        "semicolon": {0xBA,false}, "equal": {0xBB,false}, "comma": {0xBC,false},
        "minus": {0xBD,false}, "period": {0xBE,false}, "slash": {0xBF,false},
        "backquote": {0xC0,false}, "bracketleft": {0xDB,false},
        "backslash": {0xDC,false}, "bracketright": {0xDD,false},
        "quote": {0xDE,false}, "intlbackslash": {0xE2,false},
        "numpadmultiply": {0x6A,false}, "numpadadd": {0x6B,false},
        "numpadsubtract": {0x6D,false}, "numpaddecimal": {0x6E,false},
        "numpaddivide": {0x6F,true},
    }
    if v, ok := keys[c]; ok { return v.vk, v.extended }
    if key != "" && len(key) == 1 {
        ch := key[0]
        if ch >= 'a' && ch <= 'z' { return ch - 32, false }
        if ch >= 'A' && ch <= 'Z' || ch >= '0' && ch <= '9' { return ch, false }
    }
    return 0, false
}
