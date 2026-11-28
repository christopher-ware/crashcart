//! Hash-chained audit log (CONTRACT §6).
//!
//! Canonical JSON comes straight from serde_json: with default features its `Map` is a BTreeMap (keys sorted
//! bytewise, which equals UTF-16 order for ASCII keys), `to_string` emits no whitespace, writes non-ASCII,
//! U+2028/2029, U+007F and `<>&` raw, uses `\b \f \n \r \t` and lowercase `\u00xx` for other control chars,
//! i.e. exactly Python's `json.dumps(sort_keys=True, separators=(",",":"), ensure_ascii=False)`.
use serde_json::{Map, Value};
use sha2::{Digest, Sha256};
use std::fs::{File, OpenOptions};
use std::io::{Read, Seek, SeekFrom, Write};
use std::path::Path;
use std::time::{SystemTime, UNIX_EPOCH};

pub struct Audit {
    file: File,
    seq: u64,
    prev: String,
    actor: String,
}

pub fn sha256_hex(data: &[u8]) -> String {
    let d = Sha256::digest(data);
    let mut s = String::with_capacity(64);
    for b in d {
        s.push(char::from(b"0123456789abcdef"[(b >> 4) as usize]));
        s.push(char::from(b"0123456789abcdef"[(b & 15) as usize]));
    }
    s
}

impl Audit {
    pub fn open(dir: &str, actor: String) -> Result<Audit, String> {
        std::fs::create_dir_all(dir).map_err(|e| format!("audit dir {dir}: {e}"))?;
        let path = Path::new(dir).join("audit.jsonl");
        let mut file = OpenOptions::new()
            .read(true)
            .append(true)
            .create(true)
            .open(&path)
            .map_err(|e| format!("audit file {}: {e}", path.display()))?;
        let (seq, prev) = match last_line(&mut file).map_err(|e| format!("audit read: {e}"))? {
            None => (0, "0".repeat(64)),
            Some(line) => {
                let v: Value = serde_json::from_slice(&line).map_err(|e| format!("audit last line: {e}"))?;
                match (v.get("seq").and_then(Value::as_u64), v.get("hash").and_then(Value::as_str)) {
                    (Some(s), Some(h)) => (s, h.to_string()),
                    _ => return Err("audit last line lacks seq/hash".into()),
                }
            }
        };
        Ok(Audit { file, seq, prev, actor })
    }

    /// Append one record. One write() per line; File is unbuffered so each record is flushed immediately.
    pub fn record(&mut self, action: &str, params: Value) -> std::io::Result<()> {
        let mut m = Map::new();
        m.insert("action".into(), action.into());
        m.insert("actor".into(), self.actor.as_str().into());
        m.insert("params".into(), params);
        m.insert("prev_hash".into(), self.prev.as_str().into());
        m.insert("seq".into(), (self.seq + 1).into());
        m.insert("ts".into(), now_rfc3339_ms().into());
        let mut rec = Value::Object(m);
        let hash = sha256_hex(serde_json::to_string(&rec)?.as_bytes());
        rec.as_object_mut().unwrap().insert("hash".into(), hash.as_str().into());
        let mut line = serde_json::to_vec(&rec)?;
        line.push(b'\n');
        self.file.write_all(&line)?;
        self.seq += 1;
        self.prev = hash;
        Ok(())
    }
}

/// Returns the last non-empty line, scanning backwards from EOF so large logs aren't read whole.
fn last_line(f: &mut File) -> std::io::Result<Option<Vec<u8>>> {
    let len = f.seek(SeekFrom::End(0))?;
    let mut chunk = 4096u64;
    loop {
        let start = len.saturating_sub(chunk);
        let mut buf = vec![0; (len - start) as usize];
        f.seek(SeekFrom::Start(start))?;
        f.read_exact(&mut buf)?;
        while buf.last().is_some_and(|b| *b == b'\n' || *b == b'\r') {
            buf.pop();
        }
        if buf.is_empty() {
            if start == 0 {
                return Ok(None);
            }
        } else if let Some(i) = buf.iter().rposition(|b| *b == b'\n') {
            return Ok(Some(buf[i + 1..].to_vec()));
        } else if start == 0 {
            return Ok(Some(buf));
        }
        chunk *= 4;
    }
}

/// UTC RFC 3339 with exactly 3 fractional digits, e.g. 2026-11-27T12:00:00.123Z.
pub fn now_rfc3339_ms() -> String {
    let d = SystemTime::now().duration_since(UNIX_EPOCH).unwrap_or_default();
    let secs = d.as_secs() as i64;
    let (days, sod) = (secs.div_euclid(86400), secs.rem_euclid(86400));
    // Howard Hinnant's civil_from_days.
    let z = days + 719_468;
    let era = z.div_euclid(146_097);
    let doe = z - era * 146_097;
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let day = doy - (153 * mp + 2) / 5 + 1;
    let month = if mp < 10 { mp + 3 } else { mp - 9 };
    let year = yoe + era * 400 + i64::from(month <= 2);
    format!(
        "{year:04}-{month:02}-{day:02}T{:02}:{:02}:{:02}.{:03}Z",
        sod / 3600,
        sod / 60 % 60,
        sod % 60,
        d.subsec_millis()
    )
}
