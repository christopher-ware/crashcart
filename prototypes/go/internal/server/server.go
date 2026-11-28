// Package server implements the crashcartd HTTP + WebSocket API (api/CONTRACT.md §4-5).
package server

import (
	"crypto/sha256"
	"crypto/subtle"
	"encoding/hex"
	"errors"
	"io"
	"log"
	"math"
	"net/http"
	"os"
	"strconv"
	"strings"
	"time"
	"unicode/utf8"

	"crashcartd/internal/audit"
	"crashcartd/internal/cjson"
	"crashcartd/internal/hid"
	"crashcartd/internal/keymap"
)

const maxBody = 64 << 10

type Config struct {
	Token        string
	SnapshotURL  string
	SnapshotFile string
}

type Server struct {
	cfg       Config
	tokenHash [32]byte
	actor     string
	km        *keymap.Keymap
	hid       *hid.Device
	audit     *audit.Log
	client    *http.Client
}

func New(cfg Config, km *keymap.Keymap, dev *hid.Device, al *audit.Log) *Server {
	h := sha256.Sum256([]byte(cfg.Token))
	return &Server{
		cfg: cfg, tokenHash: h, actor: "token:" + hex.EncodeToString(h[:])[:8],
		km: km, hid: dev, audit: al,
		client: &http.Client{Timeout: 2 * time.Second},
	}
}

func (s *Server) Handler() http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("GET /api/v1/health", func(w http.ResponseWriter, _ *http.Request) {
		writeRaw(w, 200, []byte(`{"impl":"go","status":"ok","version":"0.1.0"}`))
	})
	mux.HandleFunc("GET /api/v1/screen/snapshot", s.auth(s.snapshot, false))
	mux.HandleFunc("POST /api/v1/hid/keyboard/type", s.auth(s.json(s.kbdType), false))
	mux.HandleFunc("POST /api/v1/hid/keyboard/press", s.auth(s.json(s.kbdPress), false))
	mux.HandleFunc("POST /api/v1/hid/mouse/move", s.auth(s.json(s.mouseMove), false))
	mux.HandleFunc("POST /api/v1/hid/mouse/click", s.auth(s.json(s.mouseClick), false))
	mux.HandleFunc("POST /api/v1/hid/mouse/scroll", s.auth(s.json(s.mouseScroll), false))
	mux.HandleFunc("POST /api/v1/hid/release_all", s.auth(s.json(s.releaseAll), false))
	mux.HandleFunc("GET /api/v1/ws", s.auth(s.ws, true))
	mux.HandleFunc("/", s.auth(func(w http.ResponseWriter, _ *http.Request) {
		writeErr(w, 404, "not found")
	}, false))
	return mux
}

// ---------------------------------------------------------------- helpers

func writeRaw(w http.ResponseWriter, code int, body []byte) {
	h := w.Header()
	h.Set("Content-Type", "application/json")
	h.Set("Content-Length", strconv.Itoa(len(body)))
	w.WriteHeader(code)
	w.Write(body)
}

func writeErr(w http.ResponseWriter, code int, msg string) {
	b := append([]byte(`{"error":`), cjson.AppendString(nil, msg)...)
	writeRaw(w, code, append(b, '}'))
}

func writeOK(w http.ResponseWriter, reports int) {
	b := strconv.AppendInt([]byte(`{"ok":true,"reports":`), int64(reports), 10)
	writeRaw(w, 200, append(b, '}'))
}

func (s *Server) tokenOK(tok string) bool {
	h := sha256.Sum256([]byte(tok))
	return subtle.ConstantTimeCompare(h[:], s.tokenHash[:]) == 1
}

func (s *Server) auth(next http.HandlerFunc, allowQuery bool) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		tok, ok := strings.CutPrefix(r.Header.Get("Authorization"), "Bearer ")
		if !ok && allowQuery {
			tok, ok = r.URL.Query().Get("token"), r.URL.Query().Has("token")
		}
		if !ok || !s.tokenOK(tok) {
			writeErr(w, 401, "unauthorized")
			return
		}
		next(w, r)
	}
}

// result of a validated + executed HID action.
type result struct {
	reports int
	action  string
	params  map[string]any
}

type httpErr struct {
	code int
	msg  string
}

func (e *httpErr) Error() string { return e.msg }

func bad(err error) error { return &httpErr{400, err.Error()} }

// json reads the body, runs fn, maps errors and writes the audit record.
func (s *Server) json(fn func(obj) (result, error)) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		body, err := io.ReadAll(http.MaxBytesReader(w, r.Body, maxBody))
		if err != nil {
			writeErr(w, 400, "body too large or unreadable")
			return
		}
		o, err := parseObj(body)
		if err != nil {
			writeErr(w, 400, err.Error())
			return
		}
		res, err := fn(o)
		if err != nil {
			var he *httpErr
			switch {
			case errors.As(err, &he):
				writeErr(w, he.code, he.msg)
			case errors.Is(err, hid.ErrUnavailable):
				log.Printf("hid: %v", err)
				writeErr(w, 503, "hid device unavailable")
			default:
				writeErr(w, 500, err.Error())
			}
			return
		}
		if !s.record(res.action, res.params) {
			writeErr(w, 500, "audit write failed")
			return
		}
		writeOK(w, res.reports)
	}
}

func (s *Server) record(action string, params map[string]any) bool {
	if err := s.audit.Append(action, s.actor, params); err != nil {
		log.Printf("audit: %v", err)
		return false
	}
	return true
}

// ---------------------------------------------------------------- snapshot

func (s *Server) snapshot(w http.ResponseWriter, r *http.Request) {
	var img []byte
	var err error
	if s.cfg.SnapshotFile != "" {
		img, err = os.ReadFile(s.cfg.SnapshotFile)
	} else {
		img, err = s.fetchUpstream(r)
	}
	if err != nil {
		writeErr(w, 502, "snapshot unavailable")
		return
	}
	if !s.record("screen.snapshot", map[string]any{"bytes": len(img)}) {
		writeErr(w, 500, "audit write failed")
		return
	}
	w.Header().Set("Content-Type", "image/jpeg")
	w.Header().Set("Content-Length", strconv.Itoa(len(img)))
	w.Header().Set("Cache-Control", "no-store")
	w.WriteHeader(200)
	w.Write(img)
}

func (s *Server) fetchUpstream(r *http.Request) ([]byte, error) {
	req, err := http.NewRequestWithContext(r.Context(), "GET", s.cfg.SnapshotURL, nil)
	if err != nil {
		return nil, err
	}
	resp, err := s.client.Do(req)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	if resp.StatusCode != 200 {
		return nil, errors.New("upstream status " + resp.Status)
	}
	return io.ReadAll(io.LimitReader(resp.Body, 32<<20))
}

// ---------------------------------------------------------------- keyboard

func (s *Server) kbdType(o obj) (result, error) {
	text, ok, err := o.str("text")
	if err != nil {
		return result{}, bad(err)
	}
	n := utf8.RuneCountInString(text)
	if !ok || n < 1 || n > 4096 {
		return result{}, bad(errors.New("text must be a string of 1..4096 characters"))
	}
	delay, err := o.int("delay_ms", 0, 0, 1000)
	if err != nil {
		return result{}, bad(err)
	}
	seq := make([][2]byte, 0, n)
	for _, c := range text {
		v, ok := s.km.Char(c)
		if !ok {
			return result{}, bad(errors.New("unmappable character: " + strconv.QuoteRune(c)))
		}
		seq = append(seq, v)
	}
	reports, err := s.hid.TypeText(seq, time.Duration(delay)*time.Millisecond)
	if err != nil {
		return result{}, err
	}
	return result{reports, "keyboard.type", map[string]any{"len": n, "text": text}}, nil
}

// resolveKeys lower-cases names and builds (modifier byte, usages).
func (s *Server) parseKeys(o obj) ([]string, byte, []byte, error) {
	raw, ok := o.raw("keys")
	if !ok {
		return nil, 0, nil, errors.New("keys is required")
	}
	var names []string
	if raw[0] != '[' || jsonUnmarshal(raw, &names) != nil {
		return nil, 0, nil, errors.New("keys must be an array of strings")
	}
	if len(names) < 1 || len(names) > 10 {
		return nil, 0, nil, errors.New("keys must have 1..10 entries")
	}
	var mods byte
	usages := make([]byte, 0, 6)
	for i, n := range names {
		n = strings.ToLower(n)
		names[i] = n
		code, isMod, ok := s.km.Key(n)
		if !ok {
			return nil, 0, nil, errors.New("unknown key: " + n)
		}
		if isMod {
			mods |= code
			continue
		}
		if len(usages) == 6 {
			return nil, 0, nil, errors.New("at most 6 non-modifier keys")
		}
		usages = append(usages, code)
	}
	return names, mods, usages, nil
}

func (s *Server) kbdPress(o obj) (result, error) {
	names, mods, usages, err := s.parseKeys(o)
	if err != nil {
		return result{}, bad(err)
	}
	hold, err := o.int("hold_ms", 50, 0, 10000)
	if err != nil {
		return result{}, bad(err)
	}
	if err := s.hid.Press(mods, usages, time.Duration(hold)*time.Millisecond); err != nil {
		return result{}, err
	}
	return result{2, "keyboard.press", map[string]any{"keys": names, "hold_ms": hold}}, nil
}

// ---------------------------------------------------------------- mouse

func normXY(o obj, strict bool) (uint16, uint16, error) {
	x, err := o.num("x")
	if err != nil {
		return 0, 0, err
	}
	y, err := o.num("y")
	if err != nil {
		return 0, 0, err
	}
	if strict && (x < 0 || x > 1 || y < 0 || y > 1) {
		return 0, 0, errors.New("x and y must be in 0..1")
	}
	return logical(x), logical(y), nil
}

func (s *Server) mouseMove(o obj) (result, error) {
	rel, _, err := o.boolean("relative")
	if err != nil {
		return result{}, bad(err)
	}
	if rel {
		dx, err := o.int("dx", 0, math.MinInt32, math.MaxInt32)
		if err != nil {
			return result{}, bad(err)
		}
		dy, err := o.int("dy", 0, math.MinInt32, math.MaxInt32)
		if err != nil {
			return result{}, bad(err)
		}
		n, err := s.hid.MoveRel(dx, dy, 0)
		if err != nil {
			return result{}, err
		}
		return result{n, "mouse.move_rel", map[string]any{"dx": dx, "dy": dy}}, nil
	}
	x, y, err := normXY(o, true)
	if err != nil {
		return result{}, bad(err)
	}
	if err := s.hid.MoveAbs(x, y, 0); err != nil {
		return result{}, err
	}
	return result{1, "mouse.move", map[string]any{"x": x, "y": y}}, nil
}

var buttonBits = map[string]byte{"left": 1, "right": 2, "middle": 4}

func (s *Server) mouseClick(o obj) (result, error) {
	button, ok, err := o.str("button")
	if err != nil {
		return result{}, bad(err)
	}
	if !ok {
		button = "left"
	}
	bit, known := buttonBits[button]
	if !known {
		return result{}, bad(errors.New("button must be left, right or middle"))
	}
	count, err := o.int("count", 1, 1, 3)
	if err != nil {
		return result{}, bad(err)
	}
	var pos *[2]uint16
	switch hx, hy := o.has("x"), o.has("y"); {
	case hx != hy:
		return result{}, bad(errors.New("x and y must both be present or both absent"))
	case hx:
		x, y, err := normXY(o, true)
		if err != nil {
			return result{}, bad(err)
		}
		pos = &[2]uint16{x, y}
	}
	n, x, y, err := s.hid.Click(bit, pos, int(count))
	if err != nil {
		return result{}, err
	}
	return result{n, "mouse.click", map[string]any{"button": button, "count": count, "x": x, "y": y}}, nil
}

func (s *Server) mouseScroll(o obj) (result, error) {
	dy, err := o.reqInt("dy", math.MinInt32, math.MaxInt32)
	if err == nil && dy == 0 {
		err = errors.New("dy must be non-zero")
	}
	if err != nil {
		return result{}, bad(err)
	}
	n, err := s.hid.Wheel(dy)
	if err != nil {
		return result{}, err
	}
	return result{n, "mouse.scroll", map[string]any{"dy": dy}}, nil
}

func (s *Server) releaseAll(obj) (result, error) {
	if err := s.hid.ReleaseAll(); err != nil {
		return result{}, err
	}
	return result{3, "hid.release_all", map[string]any{}}, nil
}
