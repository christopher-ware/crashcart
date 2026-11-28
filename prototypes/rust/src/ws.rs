//! WS /api/v1/ws input channel (CONTRACT §5, WS). Messages on one socket are handled strictly in order.
use crate::hid::{rel_chunks, wheel_chunks, Report};
use crate::keymap::Key;
use crate::{coord_clamped, delta, int, int_in, ApiErr, App, Obj};
use axum::extract::ws::{Message, WebSocket};
use serde_json::{json, Value};
use std::sync::Arc;

pub async fn run(app: Arc<App>, mut sock: WebSocket) {
    let _ = app.audit("ws.open", json!({}));
    while let Some(Ok(msg)) = sock.recv().await {
        let reply = match msg {
            Message::Text(t) => handle(&app, t.as_str()).await,
            Message::Binary(_) => Some(error(None, "binary frames are not supported")),
            Message::Close(_) => break,
            _ => None, // ping/pong are answered by the protocol layer
        };
        if let Some(r) = reply {
            if sock.send(Message::Text(r.into())).await.is_err() {
                break;
            }
        }
    }
    // On close for any reason: release everything, clear key state, then audit ws.close.
    let mut hid = app.hid_begin("ws.close").await;
    let reps = hid.release_all();
    let _ = hid.write_all(&reps).await;
    let _ = app.audit("ws.close", json!({}));
}

fn error(seq: Option<i64>, msg: &str) -> String {
    let mut v = json!({ "type": "error", "error": msg });
    if let Some(s) = seq {
        v["seq"] = s.into();
    }
    v.to_string()
}

/// Returns the reply frame, if any: ack when `seq` was given, error for invalid messages.
async fn handle(app: &App, text: &str) -> Option<String> {
    let o = match serde_json::from_str(text) {
        Ok(Value::Object(o)) => o,
        Ok(_) => return Some(error(None, "message must be a JSON object")),
        Err(_) => return Some(error(None, "invalid json")),
    };
    let seq = match int(&o, "seq") {
        Ok(s) => s,
        Err(e) => return Some(error(None, e.msg())),
    };
    match apply(app, &o).await {
        Ok(()) => seq.map(|s| format!("{{\"type\":\"ack\",\"seq\":{s}}}")),
        Err(e) => Some(error(seq, e.msg())),
    }
}

async fn apply(app: &App, o: &Obj) -> Result<(), ApiErr> {
    let kind = o.get("type").and_then(Value::as_str).ok_or_else(|| ApiErr::bad("type is required"))?;
    let mut reps: Vec<Report> = Vec::new();
    match kind {
        "key" => {
            let name = o.get("key").and_then(Value::as_str).ok_or_else(|| ApiErr::bad("key must be a string"))?;
            let down = o.get("down").and_then(Value::as_bool).ok_or_else(|| ApiErr::bad("down must be a boolean"))?;
            let lower = name.to_lowercase();
            let key = app.keymap.key(&lower).ok_or_else(|| ApiErr::bad(format!("unknown key: {name}")))?;
            let mut hid = app.hid_begin("ws.key").await;
            let (mut mods, mut keys) = (hid.mods, hid.keys.clone());
            let changed = match (key, down) {
                (Key::Mod(b), true) => {
                    mods |= b;
                    true
                }
                (Key::Mod(b), false) => {
                    let was = mods & b != 0;
                    mods &= !b;
                    was
                }
                (Key::Usage(u), true) if keys.contains(&u) => true,
                (Key::Usage(u), true) if keys.len() < 6 => {
                    keys.push(u);
                    true
                }
                (Key::Usage(_), true) => false, // 7th non-modifier key: ignored
                (Key::Usage(u), false) => match keys.iter().position(|k| *k == u) {
                    Some(i) => {
                        keys.remove(i);
                        true
                    }
                    None => false, // not pressed: no report
                },
            };
            if changed {
                hid.write_all(&[Report::kbd(mods, &keys)]).await?;
                (hid.mods, hid.keys) = (mods, keys);
            }
            app.audit("ws.key", json!({ "down": down, "key": lower }))
        }
        "mouse_abs" => {
            let (x, y) = (coord_clamped(o, "x")?, coord_clamped(o, "y")?); // [v0.2] clamp on WS
            let buttons = int_in(o, "buttons", Some(0), 0, 7)?;
            let mut hid = app.hid_begin("ws.mouse_abs").await;
            hid.write_all(&[Report::abs(buttons as u8, x, y, 0)]).await?;
            (hid.x, hid.y) = (x, y);
            app.audit("ws.mouse_abs", json!({ "buttons": buttons, "x": x, "y": y }))
        }
        "mouse_rel" => {
            let (dx, dy) = (delta(o, "dx")?, delta(o, "dy")?);
            let buttons = int_in(o, "buttons", Some(0), 0, 7)?;
            rel_chunks(dx, dy, buttons as u8, &mut reps);
            if reps.is_empty() {
                reps.push(Report::rel(buttons as u8, 0, 0)); // [v0.2] button-only change
            }
            let mut hid = app.hid_begin("ws.mouse_rel").await;
            hid.write_all(&reps).await?;
            app.audit("ws.mouse_rel", json!({ "buttons": buttons, "dx": dx, "dy": dy }))
        }
        "wheel" => {
            let dy = delta(o, "dy")?;
            let mut hid = app.hid_begin("ws.wheel").await;
            wheel_chunks(dy, hid.x, hid.y, &mut reps);
            hid.write_all(&reps).await?;
            app.audit("ws.wheel", json!({ "dy": dy }))
        }
        other => Err(ApiErr::bad(format!("unknown type: {other}"))),
    }
}
