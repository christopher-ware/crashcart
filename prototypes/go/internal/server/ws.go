package server

import (
	"encoding/json"
	"errors"
	"log"
	"math"
	"net/http"
	"strconv"
	"strings"

	"github.com/coder/websocket"

	"crashcartd/internal/cjson"
)

var jsonUnmarshal = json.Unmarshal

func (s *Server) ws(w http.ResponseWriter, r *http.Request) {
	c, err := websocket.Accept(w, r, nil)
	if err != nil {
		return // Accept already wrote an HTTP error
	}
	c.SetReadLimit(16 << 10)
	ctx := r.Context()
	s.record("ws.open", map[string]any{})
	defer func() {
		if err := s.hid.ReleaseAll(); err != nil {
			log.Printf("ws close release_all: %v", err)
		}
		s.record("ws.close", map[string]any{})
		c.CloseNow()
	}()

	reply := make([]byte, 0, 128)
	for {
		typ, msg, err := c.Read(ctx)
		if err != nil {
			return
		}
		seq, hasSeq, err := s.wsHandle(typ, msg)
		reply = reply[:0]
		if err != nil {
			reply = append(reply, `{"error":`...)
			reply = cjson.AppendString(reply, err.Error())
			reply = append(reply, `,"type":"error"`...)
		} else if hasSeq {
			reply = append(reply, `{"type":"ack"`...)
		} else {
			continue
		}
		if hasSeq {
			reply = append(reply, `,"seq":`...)
			reply = strconv.AppendInt(reply, seq, 10)
		}
		reply = append(reply, '}')
		if err := c.Write(ctx, websocket.MessageText, reply); err != nil {
			return
		}
	}
}

// wsHandle validates and executes one message; reports are written and the
// audit record appended before it returns (so the ack follows both).
func (s *Server) wsHandle(typ websocket.MessageType, msg []byte) (seq int64, hasSeq bool, err error) {
	if typ != websocket.MessageText {
		return 0, false, errors.New("expected a text frame")
	}
	o, err := parseObj(msg)
	if err != nil {
		return 0, false, err
	}
	if o.has("seq") {
		if seq, err = o.int("seq", 0, math.MinInt64, math.MaxInt64); err != nil {
			return 0, false, err
		}
		hasSeq = true
	}
	t, _, err := o.str("type")
	if err != nil {
		return seq, hasSeq, err
	}
	var action string
	var params map[string]any
	switch t {
	case "key":
		name, ok, err := o.str("key")
		if err == nil && !ok {
			err = errors.New("key is required")
		}
		if err != nil {
			return seq, hasSeq, err
		}
		down, ok, err := o.boolean("down")
		if err == nil && !ok {
			err = errors.New("down is required")
		}
		if err != nil {
			return seq, hasSeq, err
		}
		name = strings.ToLower(name)
		code, isMod, known := s.km.Key(name)
		if !known {
			return seq, hasSeq, errors.New("unknown key: " + name)
		}
		if _, err := s.hid.KeyEvent(code, isMod, down); err != nil {
			return seq, hasSeq, err
		}
		action, params = "ws.key", map[string]any{"key": name, "down": down}
	case "mouse_abs":
		x, y, err := normXY(o, false)
		if err != nil {
			return seq, hasSeq, err
		}
		b, err := o.int("buttons", 0, 0, 255)
		if err != nil {
			return seq, hasSeq, err
		}
		if err := s.hid.MoveAbs(x, y, byte(b)); err != nil {
			return seq, hasSeq, err
		}
		action, params = "ws.mouse_abs", map[string]any{"buttons": b, "x": x, "y": y}
	case "mouse_rel":
		dx, err := o.int("dx", 0, math.MinInt32, math.MaxInt32)
		if err != nil {
			return seq, hasSeq, err
		}
		dy, err := o.int("dy", 0, math.MinInt32, math.MaxInt32)
		if err != nil {
			return seq, hasSeq, err
		}
		b, err := o.int("buttons", 0, 0, 255)
		if err != nil {
			return seq, hasSeq, err
		}
		if _, err := s.hid.MoveRel(dx, dy, byte(b)); err != nil {
			return seq, hasSeq, err
		}
		action, params = "ws.mouse_rel", map[string]any{"buttons": b, "dx": dx, "dy": dy}
	case "wheel":
		dy, err := o.reqInt("dy", math.MinInt32, math.MaxInt32)
		if err != nil {
			return seq, hasSeq, err
		}
		if _, err := s.hid.Wheel(dy); err != nil {
			return seq, hasSeq, err
		}
		action, params = "ws.wheel", map[string]any{"dy": dy}
	default:
		return seq, hasSeq, errors.New("unknown message type: " + strconv.Quote(t))
	}
	if !s.record(action, params) {
		return seq, hasSeq, errors.New("audit write failed")
	}
	return seq, hasSeq, nil
}

