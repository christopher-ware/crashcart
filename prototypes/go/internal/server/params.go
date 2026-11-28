package server

import (
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"strconv"
)

// obj is a decoded JSON object whose values are typed on access, so that we
// can enforce Python-like strictness (ints must be integer literals, bools
// are not ints, null == absent).
type obj map[string]json.RawMessage

var errNotObject = errors.New("body must be a JSON object")

func parseObj(b []byte) (obj, error) {
	if len(b) == 0 {
		return obj{}, nil
	}
	var o obj
	if err := json.Unmarshal(b, &o); err != nil {
		return nil, errors.New("invalid json")
	}
	if o == nil {
		return nil, errNotObject
	}
	return o, nil
}

func (o obj) raw(k string) (json.RawMessage, bool) {
	v, ok := o[k]
	if !ok || string(v) == "null" {
		return nil, false
	}
	return v, true
}

func (o obj) has(k string) bool { _, ok := o.raw(k); return ok }

func isIntLiteral(v []byte) bool {
	if len(v) == 0 {
		return false
	}
	for i, c := range v {
		if c == '-' && i == 0 {
			continue
		}
		if c < '0' || c > '9' {
			return false
		}
	}
	return true
}

// int returns the integer field k (or def if absent), validated to [lo, hi].
func (o obj) int(k string, def, lo, hi int64) (int64, error) {
	v, ok := o.raw(k)
	if !ok {
		return def, nil
	}
	n, err := strconv.ParseInt(string(v), 10, 64)
	if !isIntLiteral(v) || err != nil || n < lo || n > hi {
		if hi == math.MaxInt64 && lo == math.MinInt64 {
			return 0, fmt.Errorf("%s must be an integer", k)
		}
		return 0, fmt.Errorf("%s must be an integer in %d..%d", k, lo, hi)
	}
	return n, nil
}

// reqInt is int() for a required field.
func (o obj) reqInt(k string, lo, hi int64) (int64, error) {
	if !o.has(k) {
		return 0, fmt.Errorf("%s is required", k)
	}
	return o.int(k, 0, lo, hi)
}

func (o obj) num(k string) (float64, error) {
	v, ok := o.raw(k)
	if !ok {
		return 0, fmt.Errorf("%s is required", k)
	}
	if len(v) == 0 || !(v[0] == '-' || (v[0] >= '0' && v[0] <= '9')) {
		return 0, fmt.Errorf("%s must be a number", k)
	}
	f, err := strconv.ParseFloat(string(v), 64)
	if err != nil || math.IsInf(f, 0) {
		return 0, fmt.Errorf("%s must be a number", k)
	}
	return f, nil
}

func (o obj) str(k string) (string, bool, error) {
	v, ok := o.raw(k)
	if !ok {
		return "", false, nil
	}
	var s string
	if v[0] != '"' || json.Unmarshal(v, &s) != nil {
		return "", true, fmt.Errorf("%s must be a string", k)
	}
	return s, true, nil
}

func (o obj) boolean(k string) (bool, bool, error) {
	v, ok := o.raw(k)
	if !ok {
		return false, false, nil
	}
	switch string(v) {
	case "true":
		return true, true, nil
	case "false":
		return false, true, nil
	}
	return false, true, fmt.Errorf("%s must be a boolean", k)
}

// logical maps normalized [0,1] to 0..32767, rounding half away from zero.
func logical(v float64) uint16 {
	v = math.Min(math.Max(v, 0), 1)
	return uint16(math.Round(v * 32767))
}
