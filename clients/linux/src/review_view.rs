//! Read-only foreground capture over anonymous pipes for a reviewed gesture.

use std::io::{self, Read, Write};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, mpsc};
use std::thread;
use std::time::{Duration, Instant};

use freefall_client_core::privacy::{ProcessProbe, TargetBinding};

use crate::frames::RawFrame;
use crate::monitor::Signal;
use crate::pixels::{Canvas, to_rgb};
use crate::portal_dbus::{Portal, review_grant_available, review_token_path};
use crate::proc::ProcProbe;
use crate::shared::hyprland::{Foreground, Monitor};

const POLL: Duration = Duration::from_millis(20);
const MAX_BYTES: usize = 8 * 1024 * 1024;
const MAX_PIXELS: u32 = 16 * 1024 * 1024;
const STOP_ID: &str = "FREEFALL_VOICE_STOP_ID";

fn target_args(args: &[String]) -> Option<(u32, &str)> {
    let [pid, address] = args else { return None };
    let pid = pid.strip_prefix("pid:")?;
    let hex = address.strip_prefix("0x")?;
    if !pid.is_empty()
        && pid.bytes().all(|byte| byte.is_ascii_digit())
        && (1..=16).contains(&hex.len())
        && hex.bytes().all(|byte| byte.is_ascii_hexdigit())
        && u64::from_str_radix(hex, 16).ok()? > 0
    {
        return Some((pid.parse::<u32>().ok().filter(|pid| *pid > 1)?, address));
    }
    None
}

pub(crate) fn run(args: &[String]) -> Result<(), String> {
    let (pid, address) = target_args(args).ok_or("--review-view requires pid:N and a window address")?;
    let pipes = [0, 1].into_iter().all(|fd| {
        std::fs::read_link(format!("/proc/self/fd/{fd}"))
            .is_ok_and(|target| target.to_str().is_some_and(|name| name.starts_with("pipe:[")))
    });
    if !pipes {
        return Err("Reviewed capture requires anonymous input and output pipes.".into());
    }
    if !std::env::var("HYPRLAND_INSTANCE_SIGNATURE").is_ok_and(|value| !value.is_empty())
        || !std::env::var("WAYLAND_DISPLAY").is_ok_and(|value| !value.is_empty())
        || std::env::var("FREEFALL_ASSISTANT_BACKEND").as_deref() != Ok("local")
        || review_token_path().is_none()
        || !std::env::var(STOP_ID).is_ok_and(|value| !value.is_empty())
    {
        return Err(
            "Reviewed capture requires local mode, enabled voice screen access and a live stop monitor.".into(),
        );
    }
    if !review_grant_available() {
        return Err("Remember screen access in Freefall settings first.".into());
    }
    let start_time = ProcProbe
        .start_time(pid)
        .ok_or("No supported foreground application.")?;
    let target = TargetBinding { pid, start_time };
    let foreground = Foreground::bind_review(target, address)?;
    let (stop_tx, stop_rx) = mpsc::channel();
    crate::voice_stop::start(stop_tx)?;

    // Also stop stalled portal calls and blocked response pipes. The process
    // owns no input and disconnecting closes its D-Bus grant.
    let stopped = Arc::new(AtomicBool::new(false));
    let stop_now = stopped.clone();
    thread::Builder::new()
        .name("review-stop".into())
        .spawn(move || {
            let deadline = Instant::now() + Duration::from_secs(135);
            while let Ok(Signal::User(_)) = stop_rx.recv_timeout(deadline.saturating_duration_since(Instant::now())) {}
            stop_now.store(true, Ordering::Release);
            {
                let mut stderr = io::stderr().lock();
                let _ = stderr.write_all(b"Freefall input interrupted\n");
                let _ = stderr.flush();
            }
            thread::sleep(Duration::from_millis(250));
            std::process::exit(1);
        })
        .map_err(|err| err.to_string())?;

    let check_stop = || {
        if stopped.load(Ordering::Acquire) {
            Err("Freefall input interrupted".to_string())
        } else {
            Ok(())
        }
    };
    let mut session = Portal::connect()?.start_review()?;
    let monitor = Monitor::resolve(session.stream.mapping_id.as_deref())?;
    let check_target = || -> Result<[f64; 4], String> {
        check_stop()?;
        if review_token_path().is_none() {
            return Err("Reviewed screen access was disabled.".into());
        }
        foreground
            .review_rect(address, &monitor)
            .ok_or_else(|| "The foreground view changed, is obstructed, or cannot be captured safely.".into())
    };
    session.stream.position = Some(monitor.position);
    session.stream.size = Some(monitor.size);
    let frames = crate::pw::PipeWireFrames::start(session.fd.take().ok_or("No PipeWire remote.")?, &session.stream)?;

    let (request_tx, requests) = mpsc::sync_channel(0);
    thread::Builder::new()
        .name("review-requests".into())
        .spawn(move || {
            let mut input = io::stdin().lock();
            loop {
                let mut line = [0; 6];
                match input.read_exact(&mut line) {
                    Ok(()) if &line == b"frame\n" => {
                        if request_tx.send(true).is_err() {
                            return;
                        }
                    }
                    Ok(()) => {
                        let _ = request_tx.send(false);
                        return;
                    }
                    Err(_) => return,
                }
            }
        })
        .map_err(|err| err.to_string())?;
    let mut output = io::stdout().lock();
    check_stop()?;
    output
        .write_all(b"ready\n")
        .and_then(|_| output.flush())
        .map_err(|err| err.to_string())?;
    let mut original_rect = None;
    for _ in 0..8 {
        let deadline = Instant::now() + Duration::from_secs(100);
        loop {
            check_stop()?;
            match requests.recv_timeout(POLL) {
                Ok(true) => break,
                Ok(false) => return Err("Invalid reviewed capture request.".into()),
                Err(mpsc::RecvTimeoutError::Disconnected) => return Ok(()),
                Err(mpsc::RecvTimeoutError::Timeout) if Instant::now() < deadline => continue,
                Err(_) => return Err("Reviewed capture timed out.".into()),
            }
        }
        let rect = check_target()?;
        if original_rect.is_some_and(|original| original != rect) {
            return Err("The foreground geometry changed.".into());
        }
        original_rect = Some(rect);
        let since = Instant::now();
        let deadline = since + Duration::from_secs(3);
        let (seq, frame) = loop {
            check_stop()?;
            if let Some(next) = frames.newer_than(since)? {
                break next;
            }
            if Instant::now() >= deadline {
                return Err("No new pixels arrived from the selected monitor.".into());
            }
            thread::sleep(POLL);
        };
        let jpeg = app_crop(&frame, rect, monitor.bounds())?;
        if check_target()? != rect {
            return Err("The foreground geometry changed.".into());
        }
        check_stop()?;
        let header = serde_json::json!({
            "seq": seq, "length": jpeg.len(), "rect": rect.map(|value| value as i32),
            "monitor": monitor.name()
        });
        writeln!(output, "{header}")
            .and_then(|_| output.write_all(&jpeg))
            .and_then(|_| output.flush())
            .map_err(|err| err.to_string())?;
    }
    Ok(())
}

fn app_crop(frame: &RawFrame, rect: [f64; 4], region: [f64; 4]) -> Result<Vec<u8>, String> {
    if frame
        .width
        .checked_mul(frame.height)
        .is_none_or(|total| total == 0 || total > MAX_PIXELS)
        || region[2] <= 0.0
        || region[3] <= 0.0
    {
        return Err("Unsupported reviewed capture size.".into());
    }
    let sx = f64::from(frame.width) / region[2];
    let sy = f64::from(frame.height) / region[3];
    if (sx - sy).abs() > 0.015 {
        return Err("The capture does not match the selected monitor's geometry.".into());
    }
    let start_x = ((rect[0] - region[0]) * sx).ceil() as usize;
    let start_y = ((rect[1] - region[1]) * sy).ceil() as usize;
    let end_x = ((rect[0] - region[0] + rect[2]) * sx).floor() as usize;
    let end_y = ((rect[1] - region[1] + rect[3]) * sy).floor() as usize;
    if start_x >= end_x
        || start_y >= end_y
        || end_x > frame.width as usize
        || end_y > frame.height as usize
        || frame.format.bits_per_pixel != 32
        || frame.stride < frame.width as usize * 4
    {
        return Err("The reviewed crop is outside the selected monitor.".into());
    }
    let width = (end_x - start_x) as u32;
    let height = (end_y - start_y) as u32;
    let offset = start_y
        .checked_mul(frame.stride)
        .and_then(|offset| offset.checked_add(start_x * 4))
        .ok_or("Invalid reviewed crop offset.")?;
    let rows = frame.data.get(offset..).ok_or("Short reviewed frame.")?;
    let rgb = to_rgb(rows, width, height, frame.stride, frame.format)?;
    let jpeg = Canvas { width, height, rgb }.jpeg(85)?;
    if jpeg.len() > MAX_BYTES {
        return Err("The reviewed crop is too large.".into());
    }
    Ok(jpeg)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn only_exact_process_and_window_arguments_are_accepted() {
        let args = |parts: &[&str]| parts.iter().map(|item| item.to_string()).collect::<Vec<_>>();
        assert_eq!(target_args(&args(&["pid:42", "0x12"])), Some((42, "0x12")));
        assert!(target_args(&args(&["pid:1", "0x12"])).is_none());
        assert!(target_args(&args(&["pid:42", "0x0"])).is_none());
        assert!(target_args(&args(&["pid:42", "0x12", "--fake"])).is_none());
        assert!(target_args(&args(&["firefox", "0x12"])).is_none());
    }

    #[test]
    fn crop_uses_monitor_origin_stride_and_fails_closed_on_mismatch() {
        let frame = RawFrame {
            width: 160,
            height: 120,
            stride: 664,
            format: crate::pixels::PixelFormat::RGBX,
            data: vec![0; 664 * 120],
        };
        assert!(app_crop(&frame, [-60., 25., 50., 40.], [-80., 15., 80., 60.]).is_ok());
        assert!(app_crop(&frame, [-5., 25., 10., 40.], [-80., 15., 80., 60.]).is_err());
        assert!(app_crop(&frame, [-60., 25., 50., 40.], [-80., 15., 80., 120.]).is_err());
    }
}
