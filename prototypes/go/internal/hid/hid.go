// Package hid owns the three HID report sinks and the shared input state.
//
// Every report is emitted with exactly one write(2) on a raw fd (no Go
// buffering, no netpoller). Each sink has its own mutex, held for the whole
// action, so reports from concurrent requests never interleave on a device.
// Lock order (when several are needed): kbd, abs, rel.
package hid

import (
	"errors"
	"fmt"
	"sync"
	"syscall"
	"time"
)

// ErrUnavailable means a sink could not be opened (maps to HTTP 503).
var ErrUnavailable = errors.New("hid device unavailable")

type sink struct {
	path string
	fd   int // -1 when closed
}

func (s *sink) open() error {
	if s.fd >= 0 {
		return nil
	}
	fd, err := syscall.Open(s.path, syscall.O_WRONLY|syscall.O_APPEND|syscall.O_CREAT|syscall.O_CLOEXEC, 0o644)
	if err != nil {
		return fmt.Errorf("%w: %s: %v", ErrUnavailable, s.path, err)
	}
	s.fd = fd
	return nil
}

// write emits one report in a single write() call.
func (s *sink) write(b []byte) error {
	for {
		n, err := syscall.Write(s.fd, b)
		if err == syscall.EINTR {
			continue
		}
		if err == nil && n != len(b) {
			err = fmt.Errorf("short write %d/%d", n, len(b))
		}
		if err != nil {
			syscall.Close(s.fd) // reopen next time (e.g. gadget re-enumerated)
			s.fd = -1
			return fmt.Errorf("%w: write %s: %v", ErrUnavailable, s.path, err)
		}
		return nil
	}
}

// Device holds sinks and state.
type Device struct {
	kmu  sync.Mutex
	kbd  sink
	mods byte
	keys []byte // pressed non-modifier usages, insertion order, max 6

	amu  sync.Mutex
	abs  sink
	x, y uint16

	rmu sync.Mutex
	rel sink
}

func New(kbd, rel, abs string) *Device {
	d := &Device{kbd: sink{kbd, -1}, rel: sink{rel, -1}, abs: sink{abs, -1}, keys: make([]byte, 0, 6)}
	// Open eagerly; failures are retried lazily per request.
	d.kbd.open()
	d.rel.open()
	d.abs.open()
	return d
}

var zero8 [8]byte
var zero4 [4]byte

func kbdReport(mods byte, keys []byte) [8]byte {
	r := [8]byte{mods}
	copy(r[2:], keys)
	return r
}

func absReport(buttons byte, x, y uint16, wheel int8) [6]byte {
	return [6]byte{buttons, byte(x), byte(x >> 8), byte(y), byte(y >> 8), byte(wheel)}
}

func clamp127(v int64) int64 {
	if v > 127 {
		return 127
	}
	if v < -127 {
		return -127
	}
	return v
}

// TypeText presses and releases each [mod, usage] pair.
func (d *Device) TypeText(seq [][2]byte, delay time.Duration) (int, error) {
	d.kmu.Lock()
	defer d.kmu.Unlock()
	if err := d.kbd.open(); err != nil {
		return 0, err
	}
	n := 0
	for _, c := range seq {
		r := [8]byte{c[0], 0, c[1]}
		if err := d.kbd.write(r[:]); err != nil {
			return n, err
		}
		if err := d.kbd.write(zero8[:]); err != nil {
			return n + 1, err
		}
		n += 2
		if delay > 0 {
			time.Sleep(delay)
		}
	}
	return n, nil
}

// Press writes a chord, holds it, then releases all keys.
func (d *Device) Press(mods byte, keys []byte, hold time.Duration) error {
	d.kmu.Lock()
	defer d.kmu.Unlock()
	if err := d.kbd.open(); err != nil {
		return err
	}
	r := kbdReport(mods, keys)
	if err := d.kbd.write(r[:]); err != nil {
		return err
	}
	if hold > 0 {
		time.Sleep(hold)
	}
	return d.kbd.write(zero8[:])
}

// KeyEvent updates the shared pressed-key state and writes the new report.
// Returns whether a report was written.
func (d *Device) KeyEvent(code byte, isMod, down bool) (bool, error) {
	d.kmu.Lock()
	defer d.kmu.Unlock()
	if err := d.kbd.open(); err != nil {
		return false, err
	}
	if isMod {
		if !down && d.mods&code == 0 {
			return false, nil
		}
		if down {
			d.mods |= code
		} else {
			d.mods &^= code
		}
	} else {
		idx := -1
		for i, k := range d.keys {
			if k == code {
				idx = i
				break
			}
		}
		switch {
		case down && idx < 0:
			if len(d.keys) >= 6 {
				return false, nil // 7th key ignored
			}
			d.keys = append(d.keys, code)
		case !down && idx < 0:
			return false, nil // not pressed
		case !down:
			d.keys = append(d.keys[:idx], d.keys[idx+1:]...)
		}
	}
	r := kbdReport(d.mods, d.keys)
	return true, d.kbd.write(r[:])
}

// MoveAbs writes one abs report with the given buttons and stores the position.
func (d *Device) MoveAbs(x, y uint16, buttons byte) error {
	d.amu.Lock()
	defer d.amu.Unlock()
	if err := d.abs.open(); err != nil {
		return err
	}
	r := absReport(buttons, x, y, 0)
	if err := d.abs.write(r[:]); err != nil {
		return err
	}
	d.x, d.y = x, y
	return nil
}

// MoveRel chunks (dx, dy) into ±127 steps on the rel sink.
func (d *Device) MoveRel(dx, dy int64, buttons byte) (int, error) {
	d.rmu.Lock()
	defer d.rmu.Unlock()
	if err := d.rel.open(); err != nil {
		return 0, err
	}
	n := 0
	for dx != 0 || dy != 0 {
		cx, cy := clamp127(dx), clamp127(dy)
		r := [4]byte{buttons, byte(int8(cx)), byte(int8(cy)), 0}
		if err := d.rel.write(r[:]); err != nil {
			return n, err
		}
		dx, dy = dx-cx, dy-cy
		n++
	}
	return n, nil
}

// Click optionally moves (pos != nil), then clicks count times. Returns the
// report count and the position used.
func (d *Device) Click(bit byte, pos *[2]uint16, count int) (int, uint16, uint16, error) {
	d.amu.Lock()
	defer d.amu.Unlock()
	if err := d.abs.open(); err != nil {
		return 0, 0, 0, err
	}
	n := 0
	if pos != nil {
		r := absReport(0, pos[0], pos[1], 0)
		if err := d.abs.write(r[:]); err != nil {
			return n, 0, 0, err
		}
		d.x, d.y = pos[0], pos[1]
		n++
	}
	down, up := absReport(bit, d.x, d.y, 0), absReport(0, d.x, d.y, 0)
	for i := 0; i < count; i++ {
		if err := d.abs.write(down[:]); err != nil {
			return n, 0, 0, err
		}
		if err := d.abs.write(up[:]); err != nil {
			return n + 1, 0, 0, err
		}
		n += 2
	}
	return n, d.x, d.y, nil
}

// Wheel chunks dy into ±127 abs wheel reports at the current position.
func (d *Device) Wheel(dy int64) (int, error) {
	d.amu.Lock()
	defer d.amu.Unlock()
	if err := d.abs.open(); err != nil {
		return 0, err
	}
	n := 0
	for dy != 0 {
		c := clamp127(dy)
		r := absReport(0, d.x, d.y, int8(c))
		if err := d.abs.write(r[:]); err != nil {
			return n, err
		}
		dy -= c
		n++
	}
	return n, nil
}

// ReleaseAll writes kbd zeros, abs [0,x,y,0], rel zeros and clears key state.
func (d *Device) ReleaseAll() error {
	d.kmu.Lock()
	defer d.kmu.Unlock()
	d.amu.Lock()
	defer d.amu.Unlock()
	d.rmu.Lock()
	defer d.rmu.Unlock()
	d.mods, d.keys = 0, d.keys[:0]
	for _, s := range []*sink{&d.kbd, &d.abs, &d.rel} {
		if err := s.open(); err != nil {
			return err
		}
	}
	if err := d.kbd.write(zero8[:]); err != nil {
		return err
	}
	r := absReport(0, d.x, d.y, 0)
	if err := d.abs.write(r[:]); err != nil {
		return err
	}
	return d.rel.write(zero4[:])
}
