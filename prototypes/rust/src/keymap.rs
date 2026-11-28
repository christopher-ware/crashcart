//! Keymap loading (CONTRACT §3). Loaded once at startup from CRASHCART_KEYMAP.
use serde_json::Value;
use std::collections::HashMap;

/// Copy of common/keymap/us.json taken at build time (build.sh refreshes it); used only as a last resort.
const EMBEDDED: &str = include_str!("../assets/us.json");

pub struct Keymap {
    pub modifiers: HashMap<String, u8>,
    pub keys: HashMap<String, u8>,
    pub chars: HashMap<char, (u8, u8)>,
}

/// A resolved key name: either a modifier bit or a usage code.
#[derive(Clone, Copy)]
pub enum Key {
    Mod(u8),
    Usage(u8),
}

impl Keymap {
    pub fn load(explicit: Option<String>) -> Result<Keymap, String> {
        let text = match explicit {
            Some(p) => std::fs::read_to_string(&p).map_err(|e| format!("keymap {p}: {e}"))?,
            None => default_text(),
        };
        let v: Value = serde_json::from_str(&text).map_err(|e| format!("keymap parse: {e}"))?;
        let byte = |v: &Value| v.as_u64().filter(|n| *n <= 255).map(|n| n as u8);
        let table = |name: &str| -> Result<HashMap<String, u8>, String> {
            let obj = v.get(name).and_then(Value::as_object).ok_or(format!("keymap: missing {name}"))?;
            obj.iter()
                .map(|(k, n)| byte(n).map(|b| (k.to_lowercase(), b)).ok_or(format!("keymap: bad {name}.{k}")))
                .collect()
        };
        let modifiers = table("modifiers")?;
        let keys = table("keys")?;
        let mut chars = HashMap::new();
        for (k, pair) in v.get("chars").and_then(Value::as_object).ok_or("keymap: missing chars")? {
            let mut it = k.chars();
            let (Some(c), None) = (it.next(), it.next()) else { return Err(format!("keymap: bad char {k:?}")) };
            let arr = pair.as_array().filter(|a| a.len() == 2).ok_or(format!("keymap: bad chars.{k}"))?;
            match (byte(&arr[0]), byte(&arr[1])) {
                (Some(m), Some(u)) => chars.insert(c, (m, u)),
                _ => return Err(format!("keymap: bad chars.{k}")),
            };
        }
        Ok(Keymap { modifiers, keys, chars })
    }

    /// Case-insensitive lookup; modifiers take precedence over keys.
    pub fn key(&self, lower: &str) -> Option<Key> {
        if let Some(b) = self.modifiers.get(lower) {
            return Some(Key::Mod(*b));
        }
        self.keys.get(lower).map(|u| Key::Usage(*u))
    }
}

/// Default: `common/keymap/us.json` relative to the repo (cwd, or the binary's location inside
/// prototypes/rust/bin), then the system location, then the embedded copy.
fn default_text() -> String {
    let mut candidates = vec![std::path::PathBuf::from("common/keymap/us.json")];
    if let Ok(exe) = std::env::current_exe() {
        if let Some(dir) = exe.parent() {
            candidates.push(dir.join("../../../common/keymap/us.json"));
        }
    }
    candidates.push("/usr/share/crashcart/keymap/us.json".into());
    candidates
        .iter()
        .find_map(|p| std::fs::read_to_string(p).ok())
        .unwrap_or_else(|| EMBEDDED.to_string())
}
