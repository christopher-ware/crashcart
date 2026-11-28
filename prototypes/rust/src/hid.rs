//! HID report sinks and shared device state (CONTRACT §1, §2).
use crate::audit::Audit;
use serde_json::json;
use std::fs::{File, OpenOptions};
use std::io::{ErrorKind, Write};
use std::os::unix::fs::OpenOptionsExt;
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

/// O_NONBLOCK on Linux (x86_64 and aarch64). A real /dev/hidgN returns EAGAIN when the host isn't polling.
const O_NONBLOCK: i32 = 0o4000;
/// CONTRACT §1 [v0.2]: give up on a report after this long.
const WRITE_DEADLINE: Duration = Duration::from_millis(100);

#[derive(Clone, Copy, PartialEq, Eq)]
pub enum Dev {
    Kbd,
    Rel,
    Abs,
}

/// One HID report: at most 8 bytes, written with exactly one write().
#[derive(Clone, Copy)]
pub struct Report {
    pub dev: Dev,
    len: u8,
    buf: [u8; 8],
}

impl Report {
    pub fn kbd(mods: u8, keys: &[u8]) -> Report {
        let mut buf = [0u8; 8];
        buf[0] = mods;
        buf[2..2 + keys.len()].copy_from_slice(keys);
        Report { dev: Dev::Kbd, len: 8, buf }
    }
    pub fn rel(buttons: u8, dx: i8, dy: i8) -> Report {
        Report { dev: Dev::Rel, len: 4, buf: [buttons, dx as u8, dy as u8, 0, 0, 0, 0, 0] }
    }
    pub fn abs(buttons: u8, x: u16, y: u16, wheel: i8) -> Report {
        let (x, y) = (x.to_le_bytes(), y.to_le_bytes());
        Report { dev: Dev::Abs, len: 6, buf: [buttons, x[0], x[1], y[0], y[1], wheel as u8, 0, 0] }
    }
    pub fn bytes(&self) -> &[u8] {
        &self.buf[..self.len as usize]
    }
}

/// A lazily (re)opened report sink. On any error the handle is dropped so the next request retries the open.
pub struct Sink {
    path: String,
    file: Option<File>,
}

impl Sink {
    pub fn new(path: String) -> Sink {
        let mut s = Sink { path, file: None };
        s.ensure();
        s
    }
    pub fn ensure(&mut self) -> bool {
        if self.file.is_none() {
            self.file = OpenOptions::new().append(true).create(true).custom_flags(O_NONBLOCK).open(&self.path).ok();
        }
        self.file.is_some()
    }
    /// One non-blocking write() attempt. `Ok(false)` = device not ready (EAGAIN); `Err` = device gone.
    fn try_write(&mut self, data: &[u8]) -> Result<bool, ()> {
        let r = match self.file.as_mut() {
            Some(f) => f.write(data),
            None => return Err(()),
        };
        match r {
            Ok(n) if n == data.len() => Ok(true),
            Err(e) if e.kind() == ErrorKind::WouldBlock => Ok(false),
            _ => {
                self.file = None;
                Err(())
            }
        }
    }
}

pub struct Hid {
    audit: Arc<Mutex<Audit>>,
    /// Current action (for `hid.write_failed`), reports written so far and devices touched.
    action: &'static str,
    written: u64,
    touched: [bool; 3],
    kbd: Sink,
    rel: Sink,
    abs: Sink,
    /// Last absolute position (logical 0..32767).
    pub x: u16,
    pub y: u16,
    /// WS keyboard state: modifier byte + up to 6 usages in insertion order.
    pub mods: u8,
    pub keys: Vec<u8>,
}

#[derive(Debug)]
pub enum HidErr {
    /// Sink couldn't be opened or the write failed hard.
    Unavailable,
    /// Host stopped accepting reports (EAGAIN past the deadline). Already audited as `hid.write_failed`.
    NotReady,
}

fn idx(d: Dev) -> usize {
    match d {
        Dev::Kbd => 0,
        Dev::Rel => 1,
        Dev::Abs => 2,
    }
}

impl Hid {
    pub fn new(kbd: String, rel: String, abs: String, audit: Arc<Mutex<Audit>>) -> Hid {
        Hid {
            audit,
            action: "",
            written: 0,
            touched: [false; 3],
            kbd: Sink::new(kbd),
            rel: Sink::new(rel),
            abs: Sink::new(abs),
            x: 0,
            y: 0,
            mods: 0,
            keys: Vec::with_capacity(6),
        }
    }

    /// Start a new action; called right after taking the lock.
    pub fn begin(&mut self, action: &'static str) {
        self.action = action;
        self.written = 0;
        self.touched = [false; 3];
    }

    fn sink(&mut self, d: Dev) -> &mut Sink {
        match d {
            Dev::Kbd => &mut self.kbd,
            Dev::Rel => &mut self.rel,
            Dev::Abs => &mut self.abs,
        }
    }

    /// Opens every sink the reports need *before* anything is written, so an unavailable device
    /// never leaves a half-written action behind.
    pub fn ready(&mut self, reports: &[Report]) -> Result<(), HidErr> {
        for d in [Dev::Kbd, Dev::Rel, Dev::Abs] {
            if reports.iter().any(|r| r.dev == d) && !self.sink(d).ensure() {
                return Err(HidErr::Unavailable);
            }
        }
        Ok(())
    }

    /// Write one report, retrying EAGAIN about every 1 ms (yielding to the runtime) for up to 100 ms (CONTRACT §1 [v0.2]).
    pub async fn write(&mut self, r: &Report) -> Result<(), HidErr> {
        self.touched[idx(r.dev)] = true;
        let start = Instant::now();
        loop {
            match self.sink(r.dev).try_write(r.bytes()) {
                Ok(true) => {
                    self.written += 1;
                    return Ok(());
                }
                Ok(false) if start.elapsed() < WRITE_DEADLINE => tokio::time::sleep(Duration::from_millis(1)).await,
                Ok(false) => return Err(self.fail(r.dev)),
                Err(()) => return Err(HidErr::Unavailable),
            }
        }
    }

    pub async fn write_all(&mut self, reports: &[Report]) -> Result<(), HidErr> {
        self.ready(reports)?;
        for r in reports {
            self.write(r).await?;
        }
        Ok(())
    }

    /// Host not polling: one best-effort release per touched sink, then audit `hid.write_failed`.
    fn fail(&mut self, dev: Dev) -> HidErr {
        let releases = [Report::kbd(0, &[]), Report::rel(0, 0, 0), Report::abs(0, self.x, self.y, 0)];
        for r in releases {
            if self.touched[idx(r.dev)] {
                let _ = self.sink(r.dev).try_write(r.bytes());
            }
        }
        let device = match dev {
            Dev::Kbd => "kbd",
            Dev::Rel => "rel",
            Dev::Abs => "abs",
        };
        let params = json!({ "action": self.action, "device": device, "written": self.written });
        let mut a = self.audit.lock().unwrap_or_else(|e| e.into_inner());
        if let Err(e) = a.record("hid.write_failed", params) {
            eprintln!("crashcartd: audit write failed: {e}");
        }
        HidErr::NotReady
    }

    pub fn kbd_state(&self) -> Report {
        Report::kbd(self.mods, &self.keys)
    }

    /// The three release_all reports; also clears the WS key state.
    pub fn release_all(&mut self) -> [Report; 3] {
        self.mods = 0;
        self.keys.clear();
        [Report::kbd(0, &[]), Report::abs(0, self.x, self.y, 0), Report::rel(0, 0, 0)]
    }
}

/// Normalized 0..1 → logical 0..32767, round half away from zero.
pub fn logical(v: f64) -> u16 {
    (v.clamp(0.0, 1.0) * 32767.0).round() as u16
}

/// Split a relative motion into chunks of at most ±127 per axis until both remainders are 0.
pub fn rel_chunks(mut dx: i64, mut dy: i64, buttons: u8, out: &mut Vec<Report>) {
    while dx != 0 || dy != 0 {
        let (cx, cy) = (dx.clamp(-127, 127), dy.clamp(-127, 127));
        out.push(Report::rel(buttons, cx as i8, cy as i8));
        dx -= cx;
        dy -= cy;
    }
}

/// Split a wheel amount into abs reports of at most ±127 at the current position.
pub fn wheel_chunks(mut dy: i64, x: u16, y: u16, out: &mut Vec<Report>) {
    while dy != 0 {
        let c = dy.clamp(-127, 127);
        out.push(Report::abs(0, x, y, c as i8));
        dy -= c;
    }
}
