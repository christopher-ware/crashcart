// Package audit implements the hash-chained append-only audit log (CONTRACT §6).
package audit

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"sync"
	"time"

	"crashcartd/internal/cjson"
)

var genesis = string(bytes.Repeat([]byte("0"), 64))

// Log is a single serialized writer. Each record is written with one write()
// on an O_APPEND fd (unbuffered, so it is flushed per record).
type Log struct {
	mu   sync.Mutex
	f    *os.File
	seq  int64
	prev string
	buf  []byte
}

func Open(dir string) (*Log, error) {
	if err := os.MkdirAll(dir, 0o750); err != nil {
		return nil, err
	}
	path := filepath.Join(dir, "audit.jsonl")
	f, err := os.OpenFile(path, os.O_RDWR|os.O_APPEND|os.O_CREATE, 0o640)
	if err != nil {
		return nil, err
	}
	l := &Log{f: f, prev: genesis}
	if err := l.resume(); err != nil {
		f.Close()
		return nil, fmt.Errorf("audit resume: %w", err)
	}
	return l, nil
}

// resume reads the file backwards to find the last complete record.
func (l *Log) resume() error {
	st, err := l.f.Stat()
	if err != nil {
		return err
	}
	size := st.Size()
	if size == 0 {
		return nil
	}
	// Read growing tails until we hold at least one complete line.
	for chunk := int64(4096); ; chunk *= 4 {
		off := size - chunk
		if off < 0 {
			off = 0
		}
		tail := make([]byte, size-off)
		if _, err := l.f.ReadAt(tail, off); err != nil && err != io.EOF {
			return err
		}
		torn := tail[len(tail)-1] != '\n'
		lines := bytes.Split(bytes.TrimRight(tail, "\n"), []byte("\n"))
		if off > 0 {
			lines = lines[1:] // first line may be partial
		}
		for i := len(lines) - 1; i >= 0; i-- {
			var rec struct {
				Seq  int64  `json:"seq"`
				Hash string `json:"hash"`
			}
			if len(bytes.TrimSpace(lines[i])) == 0 || json.Unmarshal(lines[i], &rec) != nil || rec.Hash == "" {
				continue // torn or garbage line: skip back to last good one
			}
			l.seq, l.prev = rec.Seq, rec.Hash
			if torn { // terminate the torn line so the next record starts cleanly
				_, err = l.f.Write([]byte("\n"))
			}
			return err
		}
		if off == 0 {
			return errors.New("no valid record found in non-empty audit file")
		}
	}
}

// Append writes one record. params must contain only canonical-safe types.
func (l *Log) Append(action, actor string, params map[string]any) error {
	ts := time.Now().UTC().Format("2006-01-02T15:04:05.000Z")
	l.mu.Lock()
	defer l.mu.Unlock()
	seq := l.seq + 1

	// Body without hash, keys in sorted order: action, actor, params, prev_hash, seq, ts.
	b := l.buf[:0]
	b = append(b, `{"action":`...)
	b = cjson.AppendString(b, action)
	b = append(b, `,"actor":`...)
	b = cjson.AppendString(b, actor)
	mark := len(b) // "hash" sorts between "actor" and "params"
	b = append(b, `,"params":`...)
	b = cjson.Append(b, params)
	b = append(b, `,"prev_hash":"`...)
	b = append(b, l.prev...)
	b = append(b, `","seq":`...)
	b = fmt.Appendf(b, "%d", seq)
	b = append(b, `,"ts":"`...)
	b = append(b, ts...)
	b = append(b, `"}`...)
	sum := sha256.Sum256(b)
	hash := hex.EncodeToString(sum[:])

	// Full line: splice ,"hash":"..." in at mark.
	line := make([]byte, 0, len(b)+80)
	line = append(line, b[:mark]...)
	line = append(line, `,"hash":"`...)
	line = append(line, hash...)
	line = append(line, '"')
	line = append(line, b[mark:]...)
	line = append(line, '\n')
	l.buf = b

	if _, err := l.f.Write(line); err != nil {
		return err
	}
	l.seq, l.prev = seq, hash
	return nil
}
