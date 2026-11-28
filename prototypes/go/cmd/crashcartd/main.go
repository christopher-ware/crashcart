// crashcartd: CrashCart core service (Go bake-off prototype). Configured
// purely from CRASHCART_* environment variables; see api/CONTRACT.md §1.
package main

import (
	"context"
	"errors"
	"log"
	"net"
	"net/http"
	"os"
	"os/signal"
	"path/filepath"
	"syscall"
	"time"

	"crashcartd/internal/audit"
	"crashcartd/internal/hid"
	"crashcartd/internal/keymap"
	"crashcartd/internal/server"
)

func env(k, def string) string {
	if v, ok := os.LookupEnv(k); ok && v != "" {
		return v
	}
	return def
}

// keymapPath: CRASHCART_KEYMAP, else common/keymap/us.json found relative to
// the executable (prototypes/go/bin -> repo root), the cwd, or /usr/share.
func keymapPath() string {
	if p := os.Getenv("CRASHCART_KEYMAP"); p != "" {
		return p
	}
	cands := []string{"common/keymap/us.json", "../../common/keymap/us.json"}
	if exe, err := os.Executable(); err == nil {
		cands = append([]string{filepath.Join(filepath.Dir(exe), "../../../common/keymap/us.json")}, cands...)
	}
	cands = append(cands, "/usr/share/crashcart/keymap/us.json")
	for _, c := range cands {
		if _, err := os.Stat(c); err == nil {
			return c
		}
	}
	return cands[0]
}

func main() {
	log.SetFlags(0)
	log.SetPrefix("crashcartd: ")
	token := os.Getenv("CRASHCART_TOKEN")
	if token == "" {
		log.Print("CRASHCART_TOKEN is required")
		os.Exit(2)
	}
	km, err := keymap.Load(keymapPath())
	if err != nil {
		log.Fatalf("keymap: %v", err)
	}
	al, err := audit.Open(env("CRASHCART_AUDIT_DIR", "/var/lib/crashcart/audit"))
	if err != nil {
		log.Fatalf("audit: %v", err)
	}
	dev := hid.New(
		env("CRASHCART_HID_KEYBOARD", "/dev/hidg0"),
		env("CRASHCART_HID_MOUSE_REL", "/dev/hidg1"),
		env("CRASHCART_HID_MOUSE_ABS", "/dev/hidg2"),
	)
	srv := server.New(server.Config{
		Token:        token,
		SnapshotURL:  env("CRASHCART_SNAPSHOT_URL", "http://127.0.0.1:8081/snapshot"),
		SnapshotFile: os.Getenv("CRASHCART_SNAPSHOT_FILE"),
	}, km, dev, al)

	addr := env("CRASHCART_LISTEN", "127.0.0.1:8080")
	ln, err := net.Listen("tcp", addr)
	if err != nil {
		log.Fatalf("listen %s: %v", addr, err)
	}
	hs := &http.Server{
		Handler:           srv.Handler(),
		ReadHeaderTimeout: 5 * time.Second,
		IdleTimeout:       120 * time.Second,
	}
	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGTERM, syscall.SIGINT)
	defer stop()
	go func() {
		<-ctx.Done()
		sctx, cancel := context.WithTimeout(context.Background(), time.Second)
		defer cancel()
		hs.Shutdown(sctx)
	}()
	log.Printf("listening on %s", ln.Addr())
	if err := hs.Serve(ln); err != nil && !errors.Is(err, http.ErrServerClosed) {
		log.Fatal(err)
	}
}
