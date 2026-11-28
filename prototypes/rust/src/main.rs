//! crashcartd: Rust prototype of the CrashCart core service (see api/CONTRACT.md).
mod audit;
mod hid;
mod keymap;
mod ws;

use axum::body::Bytes;
use axum::extract::{FromRequestParts, Request, State};
use axum::http::{header, HeaderMap, StatusCode, Uri};
use axum::response::{IntoResponse, Response};
use axum::routing::{get, post};
use axum::Router;
use hid::{logical, rel_chunks, wheel_chunks, Hid, Report};
use keymap::{Key, Keymap};
use serde_json::{json, Map, Value};
use std::sync::Arc;
use std::time::Duration;

pub type Obj = Map<String, Value>;

pub struct App {
    /// SHA-256 of every accepted bearer token (CRASHCART_TOKEN and/or CRASHCART_TOKENS_FILE). Plaintext is never kept.
    token_hashes: Vec<[u8; 32]>,
    pub keymap: Keymap,
    /// Held for the whole action (including delay/hold sleeps and the audit append) so reports from
    /// concurrent requests never interleave and audit order matches HID order.
    pub hid: tokio::sync::Mutex<Hid>,
    audit: Arc<std::sync::Mutex<audit::Audit>>,
    snapshot_file: Option<String>,
    snapshot_url: Uri,
}

/// Upper bound on |dx|, |dy| and wheel amounts so a single request can't queue millions of reports.
pub const MAX_DELTA: i64 = 32767; // CONTRACT [v0.2]

// ------------------------------------------------------------------ errors / responses

pub struct ApiErr(StatusCode, String);

impl ApiErr {
    pub fn bad(msg: impl Into<String>) -> ApiErr {
        ApiErr(StatusCode::BAD_REQUEST, msg.into())
    }
    pub fn msg(&self) -> &str {
        &self.1
    }
}

impl From<hid::HidErr> for ApiErr {
    fn from(e: hid::HidErr) -> ApiErr {
        let msg = match e {
            hid::HidErr::Unavailable => "hid unavailable",
            hid::HidErr::NotReady => "hid device not ready",
        };
        ApiErr(StatusCode::SERVICE_UNAVAILABLE, msg.into())
    }
}

fn json_resp(status: StatusCode, v: Value) -> Response {
    (status, [(header::CONTENT_TYPE, "application/json")], v.to_string()).into_response()
}

impl IntoResponse for ApiErr {
    fn into_response(self) -> Response {
        json_resp(self.0, json!({ "error": self.1 }))
    }
}

type Res = Result<Response, ApiErr>;

fn ok_reports(n: usize) -> Res {
    Ok(json_resp(StatusCode::OK, json!({ "ok": true, "reports": n })))
}

// ------------------------------------------------------------------ validation helpers

/// Optional integer field (JSON integers only; floats and bools are rejected).
pub fn int(o: &Obj, k: &str) -> Result<Option<i64>, ApiErr> {
    match o.get(k) {
        None | Some(Value::Null) => Ok(None),
        Some(v) => v.as_i64().map(Some).ok_or_else(|| ApiErr::bad(format!("{k} must be an integer"))),
    }
}

pub fn int_in(o: &Obj, k: &str, default: Option<i64>, lo: i64, hi: i64) -> Result<i64, ApiErr> {
    let v = int(o, k)?.or(default).ok_or_else(|| ApiErr::bad(format!("{k} is required")))?;
    if v < lo || v > hi {
        return Err(ApiErr::bad(format!("{k} out of range")));
    }
    Ok(v)
}

/// Optional number field (int or float).
pub fn num(o: &Obj, k: &str) -> Result<Option<f64>, ApiErr> {
    match o.get(k) {
        None | Some(Value::Null) => Ok(None),
        Some(v) => v.as_f64().map(Some).ok_or_else(|| ApiErr::bad(format!("{k} must be a number"))),
    }
}

/// Required normalized coordinate in 0..1, converted to logical units.
pub fn coord(o: &Obj, k: &str) -> Result<u16, ApiErr> {
    let v = num(o, k)?.ok_or_else(|| ApiErr::bad(format!("{k} is required")))?;
    if !(0.0..=1.0).contains(&v) {
        return Err(ApiErr::bad(format!("{k} out of range")));
    }
    Ok(logical(v))
}

/// WS variant: out-of-range values are clamped to 0..1 instead of rejected (CONTRACT [v0.2]).
pub fn coord_clamped(o: &Obj, k: &str) -> Result<u16, ApiErr> {
    let v = num(o, k)?.ok_or_else(|| ApiErr::bad(format!("{k} is required")))?;
    if !v.is_finite() {
        return Err(ApiErr::bad(format!("{k} must be finite")));
    }
    Ok(logical(v))
}

pub fn delta(o: &Obj, k: &str) -> Result<i64, ApiErr> {
    int_in(o, k, None, -MAX_DELTA, MAX_DELTA)
}

fn body_obj(body: &[u8]) -> Result<Obj, ApiErr> {
    if body.iter().all(u8::is_ascii_whitespace) {
        return Ok(Obj::new());
    }
    match serde_json::from_slice(body) {
        Ok(Value::Object(o)) => Ok(o),
        Ok(_) => Err(ApiErr::bad("body must be a JSON object")),
        Err(_) => Err(ApiErr::bad("invalid json")),
    }
}

/// Python-style repr() of a single character, used in the "unmappable character" error.
fn py_repr(c: char) -> String {
    match c {
        '\'' => "\"'\"".into(),
        '\\' => "'\\\\'".into(),
        '\n' => "'\\n'".into(),
        '\r' => "'\\r'".into(),
        '\t' => "'\\t'".into(),
        c if (c as u32) < 0x100 && c.is_control() => format!("'\\x{:02x}'", c as u32),
        c if c.is_control() || c == '\u{2028}' || c == '\u{2029}' => format!("'\\u{:04x}'", c as u32),
        c => format!("'{c}'"),
    }
}

// ------------------------------------------------------------------ auth

fn ct_eq(a: &[u8; 32], b: &[u8; 32]) -> bool {
    a.iter().zip(b).fold(0u8, |acc, (x, y)| acc | (x ^ y)) == 0
}

fn hash32(s: &[u8]) -> [u8; 32] {
    use sha2::Digest;
    sha2::Sha256::digest(s).into()
}

fn percent_decode(s: &str) -> Vec<u8> {
    let b = s.as_bytes();
    let mut out = Vec::with_capacity(b.len());
    let hex = |c: u8| (c as char).to_digit(16);
    let mut i = 0;
    while i < b.len() {
        if b[i] == b'%' && i + 2 < b.len() {
            if let (Some(h), Some(l)) = (hex(b[i + 1]), hex(b[i + 2])) {
                out.push((h * 16 + l) as u8);
                i += 3;
                continue;
            }
        }
        out.push(if b[i] == b'+' { b' ' } else { b[i] });
        i += 1;
    }
    out
}

impl App {
    fn token_ok(&self, tok: &[u8]) -> bool {
        let h = hash32(tok);
        // Compare against every entry (no early exit) so timing doesn't reveal which one matched.
        self.token_hashes.iter().fold(false, |ok, t| ok | ct_eq(&h, t))
    }

    fn authed(&self, headers: &HeaderMap, query: Option<&str>) -> bool {
        if let Some(v) = headers.get(header::AUTHORIZATION).map(|v| v.as_bytes()) {
            if v.len() > 7 && v[..7].eq_ignore_ascii_case(b"bearer ") && self.token_ok(&v[7..]) {
                return true;
            }
        }
        query.is_some_and(|q| {
            q.split('&').filter_map(|kv| kv.strip_prefix("token=")).any(|t| self.token_ok(&percent_decode(t)))
        })
    }

    fn require(&self, headers: &HeaderMap) -> Result<(), ApiErr> {
        if self.authed(headers, None) { Ok(()) } else { Err(unauthorized()) }
    }

    /// Append an audit record; failures are logged and reported as 500.
    /// Take the HID lock for one action (CONTRACT §1 [v0.2] serialization).
    pub async fn hid_begin(&self, action: &'static str) -> tokio::sync::MutexGuard<'_, Hid> {
        let mut g = self.hid.lock().await;
        g.begin(action);
        g
    }

    pub fn audit(&self, action: &str, params: Value) -> Result<(), ApiErr> {
        let mut a = self.audit.lock().unwrap_or_else(|e| e.into_inner());
        a.record(action, params).map_err(|e| {
            eprintln!("crashcartd: audit write failed: {e}");
            ApiErr(StatusCode::INTERNAL_SERVER_ERROR, "audit write failed".into())
        })
    }
}

fn unauthorized() -> ApiErr {
    ApiErr(StatusCode::UNAUTHORIZED, "unauthorized".into())
}

// ------------------------------------------------------------------ handlers

type St = State<Arc<App>>;

async fn health() -> Response {
    json_resp(StatusCode::OK, json!({ "status": "ok", "impl": "rust", "version": "0.1.0" }))
}

async fn snapshot(State(app): St, headers: HeaderMap) -> Res {
    app.require(&headers)?;
    let data = match &app.snapshot_file {
        Some(p) => std::fs::read(p).ok().map(Bytes::from),
        None => tokio::time::timeout(Duration::from_secs(2), fetch(&app.snapshot_url)).await.ok().flatten(),
    };
    let data = data.ok_or_else(|| ApiErr(StatusCode::BAD_GATEWAY, "snapshot unavailable".into()))?;
    app.audit("screen.snapshot", json!({ "bytes": data.len() }))?;
    Ok(([(header::CONTENT_TYPE, "image/jpeg")], data).into_response())
}

/// Minimal one-shot HTTP/1.1 GET (ustreamer is on localhost; no pool, no TLS, no redirects).
async fn fetch(url: &Uri) -> Option<Bytes> {
    use http_body_util::{BodyExt, Empty};
    if url.scheme_str() != Some("http") {
        return None;
    }
    let auth = url.authority()?.clone();
    let stream = tokio::net::TcpStream::connect((auth.host(), auth.port_u16().unwrap_or(80))).await.ok()?;
    let _ = stream.set_nodelay(true);
    let (mut tx, conn) = hyper::client::conn::http1::handshake(hyper_util::rt::TokioIo::new(stream)).await.ok()?;
    tokio::spawn(async move {
        let _ = conn.await;
    });
    let path = url.path_and_query().map_or("/", |p| p.as_str());
    let req = axum::http::Request::get(path).header(header::HOST, auth.as_str()).body(Empty::<Bytes>::new()).ok()?;
    let resp = tx.send_request(req).await.ok()?;
    if !resp.status().is_success() {
        return None;
    }
    Some(resp.into_body().collect().await.ok()?.to_bytes())
}

/// Runs an HID sequence that sleeps between reports as its own task, so a client disconnecting mid-sequence
/// (which drops the handler future) can never leave a key pressed on the target.
async fn detached(f: impl std::future::Future<Output = Result<(), ApiErr>> + Send + 'static) -> Result<(), ApiErr> {
    tokio::spawn(f).await.unwrap_or_else(|_| Err(ApiErr(StatusCode::INTERNAL_SERVER_ERROR, "internal error".into())))
}

async fn kb_type(State(app): St, headers: HeaderMap, body: Bytes) -> Res {
    app.require(&headers)?;
    let o = body_obj(&body)?;
    let text = match o.get("text") {
        Some(Value::String(s)) => s.as_str(),
        Some(_) => return Err(ApiErr::bad("text must be a string")),
        None => return Err(ApiErr::bad("text is required")),
    };
    let len = text.chars().count();
    if !(1..=4096).contains(&len) {
        return Err(ApiErr::bad("text must be 1..4096 characters"));
    }
    let delay = int_in(&o, "delay_ms", Some(0), 0, 1000)? as u64;
    let mut pairs = Vec::with_capacity(len);
    for c in text.chars() {
        let (m, u) = *app.keymap.chars.get(&c).ok_or_else(|| ApiErr::bad(format!("unmappable character: {}", py_repr(c))))?;
        pairs.push(Report::kbd(m, &[u]));
    }
    let text = text.to_string();
    detached(async move {
        let release = Report::kbd(0, &[]);
        let mut hid = app.hid_begin("keyboard.type").await;
        hid.ready(&[release])?;
        for press in &pairs {
            hid.write(press).await?;
            hid.write(&release).await?;
            if delay > 0 {
                tokio::time::sleep(Duration::from_millis(delay)).await;
            }
        }
        app.audit("keyboard.type", json!({ "len": len, "text": text }))
    })
    .await?;
    ok_reports(2 * len)
}

async fn kb_press(State(app): St, headers: HeaderMap, body: Bytes) -> Res {
    app.require(&headers)?;
    let o = body_obj(&body)?;
    let keys = match o.get("keys") {
        Some(Value::Array(a)) => a,
        Some(_) => return Err(ApiErr::bad("keys must be an array")),
        None => return Err(ApiErr::bad("keys is required")),
    };
    if !(1..=10).contains(&keys.len()) {
        return Err(ApiErr::bad("keys must have 1..10 entries"));
    }
    let hold = int_in(&o, "hold_ms", Some(50), 0, 10_000)? as u64;
    let (mut mods, mut usages, mut names) = (0u8, Vec::with_capacity(6), Vec::with_capacity(keys.len()));
    for k in keys {
        let name = k.as_str().ok_or_else(|| ApiErr::bad("keys must be strings"))?;
        let lower = name.to_lowercase();
        match app.keymap.key(&lower).ok_or_else(|| ApiErr::bad(format!("unknown key: {name}")))? {
            Key::Mod(b) => mods |= b,
            Key::Usage(u) => usages.push(u),
        }
        names.push(Value::String(lower));
    }
    if usages.len() > 6 {
        return Err(ApiErr::bad("too many keys (max 6 non-modifier keys)"));
    }
    let (press, release) = (Report::kbd(mods, &usages), Report::kbd(0, &[]));
    detached(async move {
        let mut hid = app.hid_begin("keyboard.press").await;
        hid.ready(&[press])?;
        hid.write(&press).await?;
        // tokio timers have 1 ms granularity: sleep(0) would still park until the next tick.
        if hold > 0 {
            tokio::time::sleep(Duration::from_millis(hold)).await;
        }
        hid.write(&release).await?;
        app.audit("keyboard.press", json!({ "keys": names, "hold_ms": hold }))
    })
    .await?;
    ok_reports(2)
}

async fn mouse_move(State(app): St, headers: HeaderMap, body: Bytes) -> Res {
    app.require(&headers)?;
    let o = body_obj(&body)?;
    let relative = match o.get("relative") {
        None | Some(Value::Null) => false,
        Some(Value::Bool(b)) => *b,
        Some(_) => return Err(ApiErr::bad("relative must be a boolean")),
    };
    if relative {
        let (dx, dy) = (delta(&o, "dx")?, delta(&o, "dy")?);
        let mut reps = Vec::new();
        rel_chunks(dx, dy, 0, &mut reps);
        let mut hid = app.hid_begin("mouse.move_rel").await;
        hid.write_all(&reps).await?;
        app.audit("mouse.move_rel", json!({ "dx": dx, "dy": dy }))?;
        drop(hid);
        ok_reports(reps.len())
    } else {
        let (x, y) = (coord(&o, "x")?, coord(&o, "y")?);
        let mut hid = app.hid_begin("mouse.move").await;
        hid.write_all(&[Report::abs(0, x, y, 0)]).await?;
        (hid.x, hid.y) = (x, y);
        app.audit("mouse.move", json!({ "x": x, "y": y }))?;
        drop(hid);
        ok_reports(1)
    }
}

async fn mouse_click(State(app): St, headers: HeaderMap, body: Bytes) -> Res {
    app.require(&headers)?;
    let o = body_obj(&body)?;
    let (button, bit) = match o.get("button") {
        None | Some(Value::Null) => ("left", 1u8),
        Some(Value::String(s)) => match s.as_str() {
            "left" => ("left", 1),
            "right" => ("right", 2),
            "middle" => ("middle", 4),
            _ => return Err(ApiErr::bad("button must be left, right or middle")),
        },
        Some(_) => return Err(ApiErr::bad("button must be a string")),
    };
    let has = |k| !matches!(o.get(k), None | Some(Value::Null));
    let pos = match (has("x"), has("y")) {
        (true, true) => Some((coord(&o, "x")?, coord(&o, "y")?)),
        (false, false) => None,
        _ => return Err(ApiErr::bad("x and y must be given together")),
    };
    let count = int_in(&o, "count", Some(1), 1, 3)?;
    let mut hid = app.hid_begin("mouse.click").await;
    let (x, y) = pos.unwrap_or((hid.x, hid.y));
    let mut reps = Vec::with_capacity(7);
    if pos.is_some() {
        reps.push(Report::abs(0, x, y, 0));
    }
    for _ in 0..count {
        reps.push(Report::abs(bit, x, y, 0));
        reps.push(Report::abs(0, x, y, 0));
    }
    hid.write_all(&reps).await?;
    (hid.x, hid.y) = (x, y);
    app.audit("mouse.click", json!({ "button": button, "count": count, "x": x, "y": y }))?;
    drop(hid);
    ok_reports(reps.len())
}

async fn mouse_scroll(State(app): St, headers: HeaderMap, body: Bytes) -> Res {
    app.require(&headers)?;
    let o = body_obj(&body)?;
    let dy = delta(&o, "dy")?;
    if dy == 0 {
        return Err(ApiErr::bad("dy must be non-zero"));
    }
    let mut hid = app.hid_begin("mouse.scroll").await;
    let mut reps = Vec::new();
    wheel_chunks(dy, hid.x, hid.y, &mut reps);
    hid.write_all(&reps).await?;
    app.audit("mouse.scroll", json!({ "dy": dy }))?;
    drop(hid);
    ok_reports(reps.len())
}

async fn release_all(State(app): St, headers: HeaderMap, body: Bytes) -> Res {
    app.require(&headers)?;
    body_obj(&body)?;
    let mut hid = app.hid_begin("hid.release_all").await;
    let reps = hid.release_all();
    hid.write_all(&reps).await?;
    app.audit("hid.release_all", json!({}))?;
    drop(hid);
    ok_reports(3)
}

async fn ws_upgrade(State(app): St, req: Request) -> Response {
    if !app.authed(req.headers(), req.uri().query()) {
        return unauthorized().into_response();
    }
    let (mut parts, _) = req.into_parts();
    match axum::extract::ws::WebSocketUpgrade::from_request_parts(&mut parts, &()).await {
        Ok(up) => up.on_upgrade(move |sock| ws::run(app, sock)),
        Err(e) => ApiErr::bad(e.body_text()).into_response(),
    }
}

// ------------------------------------------------------------------ startup

fn env(k: &str, default: &str) -> String {
    std::env::var(k).ok().filter(|v| !v.is_empty()).unwrap_or_else(|| default.to_string())
}

fn die(code: i32, msg: &str) -> ! {
    eprintln!("crashcartd: {msg}");
    std::process::exit(code)
}

/// Parses a tokens file (CONTRACT §1 [v0.3]): one `<sha256 hex of token> [role]` per line; blank and `#` lines skipped.
fn parse_tokens_file(text: &str) -> Result<Vec<[u8; 32]>, String> {
    let mut out = Vec::new();
    for (n, line) in text.lines().enumerate() {
        let line = line.trim();
        if line.is_empty() || line.starts_with('#') {
            continue;
        }
        let hex = line.split_whitespace().next().unwrap_or("");
        let bad = || format!("line {}: expected a 64-char hex SHA-256", n + 1);
        if hex.len() != 64 {
            return Err(bad());
        }
        let mut h = [0u8; 32];
        for (i, b) in h.iter_mut().enumerate() {
            *b = u8::from_str_radix(hex.get(2 * i..2 * i + 2).ok_or_else(bad)?, 16).map_err(|_| bad())?;
        }
        out.push(h);
    }
    Ok(out)
}

fn main() {
    // Tokens: CRASHCART_TOKEN (plaintext, dev/tests) and/or CRASHCART_TOKENS_FILE (hashes, written by first boot).
    let mut token_hashes = Vec::new();
    if let Some(t) = std::env::var("CRASHCART_TOKEN").ok().filter(|t| !t.is_empty()) {
        token_hashes.push(hash32(t.as_bytes()));
    }
    if let Some(path) = std::env::var("CRASHCART_TOKENS_FILE").ok().filter(|p| !p.is_empty()) {
        let text = std::fs::read_to_string(&path).unwrap_or_else(|e| die(2, &format!("CRASHCART_TOKENS_FILE {path}: {e}")));
        token_hashes.extend(parse_tokens_file(&text).unwrap_or_else(|e| die(2, &format!("CRASHCART_TOKENS_FILE {path}: {e}"))));
    }
    if token_hashes.is_empty() {
        die(2, "CRASHCART_TOKEN or CRASHCART_TOKENS_FILE is required");
    }
    let listen = env("CRASHCART_LISTEN", "127.0.0.1:8080");
    let addr: std::net::SocketAddr = listen.parse().unwrap_or_else(|_| die(2, &format!("bad CRASHCART_LISTEN {listen:?}")));
    let keymap = Keymap::load(std::env::var("CRASHCART_KEYMAP").ok().filter(|v| !v.is_empty())).unwrap_or_else(|e| die(1, &e));
    // sha256_hex(token)[0:8] is just the first 4 bytes of the stored hash, so no plaintext is needed.
    let actor = format!("token:{}", token_hashes[0][..4].iter().map(|b| format!("{b:02x}")).collect::<String>());
    let audit = audit::Audit::open(&env("CRASHCART_AUDIT_DIR", "/var/lib/crashcart/audit"), actor).unwrap_or_else(|e| die(1, &e));
    let url = env("CRASHCART_SNAPSHOT_URL", "http://127.0.0.1:8081/snapshot");
    let audit = Arc::new(std::sync::Mutex::new(audit));
    let app = Arc::new(App {
        token_hashes,
        keymap,
        hid: tokio::sync::Mutex::new(Hid::new(
            env("CRASHCART_HID_KEYBOARD", "/dev/hidg0"),
            env("CRASHCART_HID_MOUSE_REL", "/dev/hidg1"),
            env("CRASHCART_HID_MOUSE_ABS", "/dev/hidg2"),
            audit.clone(),
        )),
        audit,
        snapshot_file: std::env::var("CRASHCART_SNAPSHOT_FILE").ok().filter(|v| !v.is_empty()),
        snapshot_url: url.parse().unwrap_or_else(|_| die(2, &format!("bad CRASHCART_SNAPSHOT_URL {url:?}"))),
    });

    let router = Router::new()
        .route("/api/v1/health", get(health))
        .route("/api/v1/screen/snapshot", get(snapshot))
        .route("/api/v1/hid/keyboard/type", post(kb_type))
        .route("/api/v1/hid/keyboard/press", post(kb_press))
        .route("/api/v1/hid/mouse/move", post(mouse_move))
        .route("/api/v1/hid/mouse/click", post(mouse_click))
        .route("/api/v1/hid/mouse/scroll", post(mouse_scroll))
        .route("/api/v1/hid/release_all", post(release_all))
        .route("/api/v1/ws", get(ws_upgrade))
        .fallback(|| async { ApiErr(StatusCode::NOT_FOUND, "not found".into()) })
        .method_not_allowed_fallback(|| async { ApiErr(StatusCode::METHOD_NOT_ALLOWED, "method not allowed".into()) })
        .with_state(app);

    // current_thread: one OS thread, no worker pool. Every handler is I/O-light, so this minimizes RSS and
    // context switches on the Zero 2 W while keeping latency low.
    let rt = tokio::runtime::Builder::new_current_thread().enable_io().enable_time().build().unwrap_or_else(|e| die(1, &e.to_string()));
    rt.block_on(async move {
        use axum::serve::ListenerExt;
        let listener = tokio::net::TcpListener::bind(addr).await.unwrap_or_else(|e| die(1, &format!("bind {addr}: {e}")));
        let listener = listener.tap_io(|tcp| {
            let _ = tcp.set_nodelay(true);
        });
        eprintln!("crashcartd (rust) listening on {addr}");
        if let Err(e) = axum::serve(listener, router).await {
            die(1, &format!("serve: {e}"));
        }
    });
}
