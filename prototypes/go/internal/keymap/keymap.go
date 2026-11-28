// Package keymap loads common/keymap/us.json.
package keymap

import (
	"encoding/json"
	"fmt"
	"os"
	"strings"
	"unicode/utf8"
)

type Keymap struct {
	Modifiers map[string]byte
	Keys      map[string]byte
	ascii     [128][2]byte // fast path: [mod, usage]; usage 0 = unmapped
	chars     map[rune][2]byte
}

func Load(path string) (*Keymap, error) {
	raw, err := os.ReadFile(path)
	if err != nil {
		return nil, err
	}
	var f struct {
		Modifiers map[string]byte    `json:"modifiers"`
		Keys      map[string]byte    `json:"keys"`
		Chars     map[string][2]byte `json:"chars"`
	}
	if err := json.Unmarshal(raw, &f); err != nil {
		return nil, fmt.Errorf("%s: %w", path, err)
	}
	km := &Keymap{Modifiers: map[string]byte{}, Keys: map[string]byte{}, chars: map[rune][2]byte{}}
	for k, v := range f.Modifiers {
		km.Modifiers[strings.ToLower(k)] = v
	}
	for k, v := range f.Keys {
		km.Keys[strings.ToLower(k)] = v
	}
	for k, v := range f.Chars {
		r, n := utf8.DecodeRuneInString(k)
		if n != len(k) {
			return nil, fmt.Errorf("%s: chars key %q is not a single character", path, k)
		}
		if r < 128 {
			km.ascii[r] = v
		} else {
			km.chars[r] = v
		}
	}
	return km, nil
}

// Char returns [modbits, usage] for a character.
func (k *Keymap) Char(r rune) ([2]byte, bool) {
	if r >= 0 && r < 128 {
		v := k.ascii[r]
		return v, v[1] != 0
	}
	v, ok := k.chars[r]
	return v, ok
}

// Key resolves an already lower-cased name: (bits, isModifier, ok).
func (k *Keymap) Key(name string) (byte, bool, bool) {
	if m, ok := k.Modifiers[name]; ok {
		return m, true, true
	}
	u, ok := k.Keys[name]
	return u, false, ok
}
