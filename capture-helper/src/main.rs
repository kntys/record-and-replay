//! rr-capture — resident capture helper for Record & Replay.
//!
//! The Python recorder (app.py) spawns this binary once and talks to it over
//! stdin/stdout with one JSON object per line. All screen capture happens
//! in-process through ScreenCaptureKit: no `screencapture` subprocess per
//! frame, and unchanged frames cost no encode and no disk write at all —
//! the frame stays in this process's memory until the recorder decides to
//! keep it and asks for a render.
//!
//! Protocol (request -> response, one line each):
//!   {"cmd":"ping"}                                  -> {"ok":true,...}
//!   {"cmd":"capture"}                               -> {"ok":true,"width":W,"height":H,
//!                                                        "fingerprint":[144 ints],
//!                                                        "capture_ms":F,"fingerprint_ms":F}
//!   {"cmd":"render","path":"/abs/file.png",
//!      "max_edge":2560}                             -> {"ok":true,"width":W,"height":H,
//!                                                        "bytes":N,"render_ms":F}
//!   {"cmd":"discard"}                               -> {"ok":true} (drop the stashed frame)
//!   {"cmd":"synth","width":W,"height":H,"seed":N}   -> like capture, but a synthetic
//!                                                      frame (tests/bench without TCC)
//!   {"cmd":"stats"}                                 -> {"ok":true,"captures":N,
//!                                                        "user_ms":F,"sys_ms":F}
//!   {"cmd":"quit"}                                  -> {"ok":true} and exit
//! Any failure is {"ok":false,"error":"..."}; the helper never panics on a
//! bad request and never writes anything but responses to stdout.

use std::io::{BufRead, Write};
use std::time::Instant;

use core_video_rs::cv_pixel_buffer::lock::LockTrait;
use screencapturekit::shareable_content::SCShareableContent;
use screencapturekit::stream::configuration::{pixel_format::PixelFormat, SCStreamConfiguration};
use screencapturekit::stream::content_filter::SCContentFilter;
use screencapturekit::stream::screenshot_manager;
use serde_json::{json, Value};

#[link(name = "CoreGraphics", kind = "framework")]
extern "C" {
    fn CGMainDisplayID() -> u32;
    fn CGDisplayPixelsWide(display: u32) -> usize;
    fn CGDisplayPixelsHigh(display: u32) -> usize;
}

// Change fingerprint geometry: must match app.py's frame_fingerprint
// semantics (16x9 grid of area-averaged luminance, each cell quantized by 3)
// so fingerprints from the two engines stay comparable within a session.
const GRID_X: usize = 16;
const GRID_Y: usize = 9;
const QUANTUM: f64 = 3.0;

struct Frame {
    width: u32,
    height: u32,
    /// Tightly packed BGRA, width * height * 4 bytes.
    bgra: Vec<u8>,
}

struct Capturer {
    cached: Option<(SCContentFilter, SCStreamConfiguration)>,
}

impl Capturer {
    fn new() -> Self {
        Capturer { cached: None }
    }

    fn build(&mut self) -> Result<(), String> {
        let content = SCShareableContent::get()
            .map_err(|e| format!("共有コンテンツを取得できません: {e:?}"))?;
        let displays = content.displays();
        if displays.is_empty() {
            return Err("ディスプレイが見つかりません".to_string());
        }
        let main_id = unsafe { CGMainDisplayID() };
        let display = displays
            .iter()
            .find(|d| d.display_id() == main_id)
            .unwrap_or(&displays[0]);
        let display_id = display.display_id();
        let (pw, ph) = unsafe {
            (
                CGDisplayPixelsWide(display_id) as u32,
                CGDisplayPixelsHigh(display_id) as u32,
            )
        };
        if pw == 0 || ph == 0 {
            return Err("ディスプレイのピクセル寸法を取得できません".to_string());
        }
        let filter = SCContentFilter::new().with_display_excluding_windows(display, &[]);
        let config = SCStreamConfiguration::new()
            .set_width(pw)
            .and_then(|c| c.set_height(ph))
            .and_then(|c| c.set_pixel_format(PixelFormat::BGRA))
            .and_then(|c| c.set_shows_cursor(false))
            .map_err(|e| format!("撮影設定を作成できません: {e:?}"))?;
        self.cached = Some((filter, config));
        Ok(())
    }

    fn capture(&mut self) -> Result<Frame, String> {
        if self.cached.is_none() {
            self.build()?;
        }
        let (filter, config) = self.cached.as_ref().unwrap();
        let sample = match screenshot_manager::capture(filter, config) {
            Ok(s) => s,
            Err(e) => {
                // The cached filter may be stale (display set changed);
                // drop it so the next request rebuilds, and report honestly.
                self.cached = None;
                return Err(format!(
                    "ScreenCaptureKit で撮影できません（画面収録の許可を確認）: {e:?}"
                ));
            }
        };
        let pb = sample
            .get_pixel_buffer()
            .map_err(|e| format!("ピクセルバッファを取得できません: {e:?}"))?;
        let (w, h) = (pb.get_width(), pb.get_height());
        if w == 0 || h == 0 {
            return Err("撮影画像の寸法が 0 です".to_string());
        }
        let bpr = pb.get_bytes_per_row() as usize;
        let row_bytes = (w * 4) as usize;
        let guard = pb
            .lock()
            .map_err(|e| format!("ピクセルバッファをロックできません: {e:?}"))?;
        let slice = guard.as_slice();
        if bpr < row_bytes || slice.len() < bpr * (h as usize - 1) + row_bytes {
            return Err(format!(
                "ピクセルバッファの形式が想定外です（bytes_per_row={bpr}）"
            ));
        }
        let mut bgra = vec![0u8; row_bytes * h as usize];
        for y in 0..h as usize {
            let src = &slice[y * bpr..y * bpr + row_bytes];
            bgra[y * row_bytes..(y + 1) * row_bytes].copy_from_slice(src);
        }
        drop(guard);
        Ok(Frame {
            width: w,
            height: h,
            bgra,
        })
    }
}

/// Quantized 16x9 grid luminance — same values app.py's frame_fingerprint
/// produces from a sips-resampled copy of the same frame.
fn fingerprint(frame: &Frame) -> Vec<i64> {
    let (w, h) = (frame.width as usize, frame.height as usize);
    let mut out = Vec::with_capacity(GRID_X * GRID_Y);
    for cy in 0..GRID_Y {
        let y0 = cy * h / GRID_Y;
        let y1 = ((cy + 1) * h / GRID_Y).max(y0 + 1).min(h);
        for cx in 0..GRID_X {
            let x0 = cx * w / GRID_X;
            let x1 = ((cx + 1) * w / GRID_X).max(x0 + 1).min(w);
            let mut sum = 0.0f64;
            let mut count = 0usize;
            // Sample every 2nd pixel in both axes: a cell is ~320x320 px, so
            // ~26k samples per cell still average out dithering noise, while
            // real edits (typing, dialogs, window moves) move the average
            // far beyond one quantum. Cuts the fingerprint cost ~4x.
            for y in (y0..y1).step_by(2) {
                let row = &frame.bgra[y * w * 4..(y + 1) * w * 4];
                for px in row[x0 * 4..x1 * 4].chunks_exact(8) {
                    // BGRA byte order; luminance weights as in app.py.
                    sum += 0.299 * px[2] as f64 + 0.587 * px[1] as f64 + 0.114 * px[0] as f64;
                    count += 1;
                }
            }
            let avg = if count > 0 { sum / count as f64 } else { 0.0 };
            out.push((avg / QUANTUM) as i64);
        }
    }
    out
}

/// Scale (down only) to max_edge on the long side and write a PNG.
/// Returns (width, height, file bytes written).
fn render(frame: &Frame, path: &str, max_edge: u32) -> Result<(u32, u32, u64), String> {
    let (w, h) = (frame.width, frame.height);
    // BGRA -> RGBA
    let mut rgba = vec![0u8; frame.bgra.len()];
    for (src, dst) in frame
        .bgra
        .chunks_exact(4)
        .zip(rgba.chunks_exact_mut(4))
    {
        dst[0] = src[2];
        dst[1] = src[1];
        dst[2] = src[0];
        dst[3] = src[3];
    }
    let img = image::ImageBuffer::<image::Rgba<u8>, _>::from_raw(w, h, rgba)
        .ok_or("画像バッファを作成できません")?;
    let long = w.max(h);
    let out = if long > max_edge && max_edge > 0 {
        let scale = max_edge as f64 / long as f64;
        let nw = ((w as f64 * scale).round() as u32).max(1);
        let nh = ((h as f64 * scale).round() as u32).max(1);
        image::imageops::resize(&img, nw, nh, image::imageops::FilterType::Triangle)
    } else {
        img
    };
    let (ow, oh) = (out.width(), out.height());
    let mut file = std::fs::File::create(path).map_err(|e| format!("書き出し先を作成できません: {e}"))?;
    let encoder = image::codecs::png::PngEncoder::new(&mut file);
    out.write_with_encoder(encoder)
        .map_err(|e| format!("PNG を書き出せません: {e}"))?;
    let bytes = file
        .metadata()
        .map(|m| m.len())
        .map_err(|e| format!("書き出し結果を確認できません: {e}"))?;
    Ok((ow, oh, bytes))
}

/// Deterministic synthetic frame for tests/benchmarks (no TCC needed):
/// a gradient plus a white box whose position depends on the seed, so
/// different seeds produce different fingerprints.
fn synth_frame(width: u32, height: u32, seed: u32) -> Frame {
    let (w, h) = (width.max(64), height.max(64));
    let mut bgra = vec![0u8; (w * h * 4) as usize];
    let box_w = w / 5;
    let box_h = h / 5;
    let bx = (seed.wrapping_mul(37) % (w - box_w).max(1)) as usize;
    let by = (seed.wrapping_mul(53) % (h - box_h).max(1)) as usize;
    for y in 0..h as usize {
        for x in 0..w as usize {
            let i = (y * w as usize + x) * 4;
            let in_box = x >= bx && x < bx + box_w as usize && y >= by && y < by + box_h as usize;
            if in_box {
                bgra[i] = 240;
                bgra[i + 1] = 240;
                bgra[i + 2] = 240;
            } else {
                bgra[i] = (x * 255 / w as usize) as u8; // B
                bgra[i + 1] = (y * 255 / h as usize) as u8; // G
                bgra[i + 2] = 96; // R
            }
            bgra[i + 3] = 255;
        }
    }
    Frame {
        width: w,
        height: h,
        bgra,
    }
}

fn rusage_ms() -> (f64, f64) {
    unsafe {
        let mut ru: libc::rusage = std::mem::zeroed();
        if libc::getrusage(libc::RUSAGE_SELF, &mut ru) != 0 {
            return (0.0, 0.0);
        }
        let to_ms = |tv: libc::timeval| tv.tv_sec as f64 * 1000.0 + tv.tv_usec as f64 / 1000.0;
        (to_ms(ru.ru_utime), to_ms(ru.ru_stime))
    }
}

struct State {
    capturer: Capturer,
    frame: Option<Frame>,
    captures: u64,
}

fn handle(state: &mut State, req: &Value) -> (Value, bool) {
    let cmd = req.get("cmd").and_then(Value::as_str).unwrap_or("");
    match cmd {
        "ping" => (
            json!({"ok": true, "version": env!("CARGO_PKG_VERSION"), "pid": std::process::id()}),
            false,
        ),
        "stats" => {
            let (user, sys) = rusage_ms();
            (
                json!({"ok": true, "captures": state.captures, "user_ms": user, "sys_ms": sys}),
                false,
            )
        }
        "capture" => {
            let t0 = Instant::now();
            match state.capturer.capture() {
                Ok(frame) => {
                    let capture_ms = t0.elapsed().as_secs_f64() * 1000.0;
                    let t1 = Instant::now();
                    let fp = fingerprint(&frame);
                    let fingerprint_ms = t1.elapsed().as_secs_f64() * 1000.0;
                    let (w, h) = (frame.width, frame.height);
                    state.frame = Some(frame);
                    state.captures += 1;
                    (
                        json!({"ok": true, "width": w, "height": h,
                               "fingerprint": fp,
                               "capture_ms": capture_ms, "fingerprint_ms": fingerprint_ms}),
                        false,
                    )
                }
                Err(e) => (json!({"ok": false, "error": e}), false),
            }
        }
        "synth" => {
            let w = req.get("width").and_then(Value::as_u64).unwrap_or(2560) as u32;
            let h = req.get("height").and_then(Value::as_u64).unwrap_or(1440) as u32;
            let seed = req.get("seed").and_then(Value::as_u64).unwrap_or(0) as u32;
            let frame = synth_frame(w, h, seed);
            let fp = fingerprint(&frame);
            let (fw, fh) = (frame.width, frame.height);
            state.frame = Some(frame);
            state.captures += 1;
            (
                json!({"ok": true, "width": fw, "height": fh, "fingerprint": fp,
                       "capture_ms": 0.0, "fingerprint_ms": 0.0}),
                false,
            )
        }
        "render" => {
            let path = req.get("path").and_then(Value::as_str).unwrap_or("");
            let max_edge = req.get("max_edge").and_then(Value::as_u64).unwrap_or(2560) as u32;
            match (&state.frame, path.is_empty()) {
                (Some(frame), false) => {
                    let t0 = Instant::now();
                    match render(frame, path, max_edge) {
                        Ok((w, h, bytes)) => (
                            json!({"ok": true, "width": w, "height": h, "bytes": bytes,
                                   "render_ms": t0.elapsed().as_secs_f64() * 1000.0}),
                            false,
                        ),
                        Err(e) => (json!({"ok": false, "error": e}), false),
                    }
                }
                (None, _) => (json!({"ok": false, "error": "撮影済みのフレームがありません"}), false),
                (_, true) => (json!({"ok": false, "error": "path が空です"}), false),
            }
        }
        "discard" => {
            state.frame = None;
            (json!({"ok": true}), false)
        }
        "quit" => (json!({"ok": true}), true),
        _ => (json!({"ok": false, "error": format!("未知のコマンドです: {cmd}")}), false),
    }
}

fn main() {
    let stdin = std::io::stdin();
    let stdout = std::io::stdout();
    let mut state = State {
        capturer: Capturer::new(),
        frame: None,
        captures: 0,
    };
    let mut reader = stdin.lock();
    let mut line = String::new();
    loop {
        line.clear();
        match reader.read_line(&mut line) {
            Ok(0) | Err(_) => break, // stdin closed: parent is gone
            Ok(_) => {}
        }
        let trimmed = line.trim();
        if trimmed.is_empty() {
            continue;
        }
        let (resp, quit) = match serde_json::from_str::<Value>(trimmed) {
            Ok(req) => handle(&mut state, &req),
            Err(e) => (json!({"ok": false, "error": format!("リクエストを解釈できません: {e}")}), false),
        };
        {
            let mut out = stdout.lock();
            let _ = writeln!(out, "{resp}");
            let _ = out.flush();
        }
        if quit {
            break;
        }
    }
}
