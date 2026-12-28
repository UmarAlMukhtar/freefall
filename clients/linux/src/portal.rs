//! xdg-desktop-portal rules for Wayland, pure so they are tested on any OS.
//! The D-Bus calls are in `portal_dbus` (Linux only).
//!
//! - ScreenCast: full screen is a monitor source; Private mode a window
//!   source, so the compositor streams that one window and nothing else.
//!   The user picks the source in the compositor's dialog.
//! - RemoteDesktop (drive mode): keyboard and pointer, in the same session
//!   as the screencast so absolute pointer positions map to the stream.
//! - GlobalShortcuts: the stop shortcut (see `monitor`).

use std::path::PathBuf;
use std::sync::{Mutex, mpsc};
use std::time::Duration;

use freefall_client_core::privacy::{TargetBinding, WindowInfo};

pub const DESTINATION: &str = "org.freedesktop.portal.Desktop";
pub const OBJECT: &str = "/org/freedesktop/portal/desktop";

/// ScreenCast source types.
pub const SOURCE_MONITOR: u32 = 1;
pub const SOURCE_WINDOW: u32 = 2;
/// RemoteDesktop device types.
pub const DEVICE_KEYBOARD: u32 = 1;
pub const DEVICE_POINTER: u32 = 2;
/// ScreenCast cursor mode: drawn into the frames (so the model sees it).
pub const CURSOR_EMBEDDED: u32 = 2;
/// ScreenCast persist_mode: remember the choice until the user revokes it.
pub const PERSIST_UNTIL_REVOKED: u32 = 2;
/// Status lines emitted by opt-in voice ScreenCast sessions.
pub const VOICE_RESTORING: &str = "Freefall voice screen: restoring";
pub const VOICE_CHOOSE: &str = "Freefall voice screen: choose";
pub const VOICE_REMEMBERED: &str = "Freefall voice screen: remembered";
pub const VOICE_ONCE: &str = "Freefall voice screen: once";

/// Upper bound for a saved portal restore token.
pub const MAX_RESTORE_TOKEN_LEN: usize = 4096;
/// How long a started stream may take to deliver its first frame.
pub const FIRST_FRAME_TIMEOUT: Duration = Duration::from_secs(5);
/// How long an active capture may wait for a replacement frame after a resize.
pub const REFRESH_FRAME_TIMEOUT: Duration = Duration::from_secs(2);

pub fn source_type(private: bool) -> u32 {
    if private { SOURCE_WINDOW } else { SOURCE_MONITOR }
}

/// Only full-screen non-drive sessions may persist or reuse a portal restore
/// token. Private mode must never silently restore another app's window, and
/// Drive mode always requires fresh interactive consent.
pub fn allow_restore_token(private: bool, remote: bool) -> bool {
    !private && !remote
}

/// ScreenCast v4 added `persist_mode` and `restore_token` to SelectSources.
pub fn supports_persist_mode(version: u32) -> bool {
    version >= 4
}

/// ScreenCast v2 added `AvailableCursorModes`; check the embedded cursor bit.
pub fn supports_embedded_cursor(cursor_modes: u32) -> bool {
    (cursor_modes & CURSOR_EMBEDDED) != 0
}

/// Clean a restore token read from disk or returned by the portal. Rejects
/// empty values, control characters, and oversized strings.
pub fn sanitize_restore_token(raw: &str) -> Option<String> {
    let token = raw.trim();
    if token.is_empty() || token.len() > MAX_RESTORE_TOKEN_LEN || token.chars().any(char::is_control) {
        return None;
    }
    Some(token.to_string())
}

/// Where the full-screen ScreenCast restore token is stored on Linux:
/// `$XDG_STATE_HOME/freefall/screencast-restore-token`, or
/// `$HOME/.local/state/freefall/screencast-restore-token`.
/// Disabled when `FREEFALL_NO_RESTORE_TOKEN` is `1` or `true`.
pub fn restore_token_path(env: &dyn Fn(&str) -> Option<String>) -> Option<PathBuf> {
    if let Some(v) = env("FREEFALL_NO_RESTORE_TOKEN")
        && matches!(v.trim().to_ascii_lowercase().as_str(), "1" | "true")
    {
        return None;
    }
    if let Some(state_home) = env("XDG_STATE_HOME") {
        let p = PathBuf::from(&state_home);
        if !state_home.is_empty() && p.is_absolute() {
            return Some(p.join("freefall").join("screencast-restore-token"));
        }
    }
    if let Some(home) = env("HOME") {
        let p = PathBuf::from(&home);
        if !home.is_empty() && p.is_absolute() {
            return Some(
                p.join(".local")
                    .join("state")
                    .join("freefall")
                    .join("screencast-restore-token"),
            );
        }
    }
    None
}

/// Voice capture is opt-in and restricted to a full monitor without remote input.
pub fn voice_portal(private: bool, remote: bool, env: &dyn Fn(&str) -> Option<String>) -> bool {
    allow_restore_token(private, remote) && env("FREEFALL_VOICE_PORTAL").as_deref() == Some("1")
}

pub fn voice_restore_token_path(env: &dyn Fn(&str) -> Option<String>) -> Option<PathBuf> {
    restore_token_path(env).map(|p| p.with_file_name("voice-screencast-restore-token"))
}

pub fn validate_voice_streams(streams: &[Stream]) -> Result<(), String> {
    match streams {
        [stream] if stream.source_type == Some(SOURCE_MONITOR) => Ok(()),
        _ => Err("Voice screen sharing requires exactly one confirmed monitor stream".into()),
    }
}

/// The Request object a portal call will answer on: the sender's unique
/// name without ':' and with '.' as '_', then the handle token.
pub fn request_path(unique_name: &str, token: &str) -> String {
    let sender = unique_name.trim_start_matches(':').replace('.', "_");
    format!("{OBJECT}/request/{sender}/{token}")
}

/// Request.Response codes.
pub fn response(code: u32) -> Result<(), String> {
    match code {
        0 => Ok(()),
        1 => Err("the user cancelled the portal dialog (permission denied)".into()),
        other => Err(format!(
            "the portal request failed (code {other}); check portal permissions and try again"
        )),
    }
}

/// Private mode requires a confirmed window stream. Never accept a monitor
/// source or an unidentified source.
pub fn validate_private_source(stream: &Stream) -> Result<(), String> {
    match stream.source_type {
        Some(SOURCE_WINDOW) => Ok(()),
        Some(SOURCE_MONITOR) => Err("Private mode needs a window, and a whole screen was picked".into()),
        Some(other) => Err(format!(
            "Private mode needs a window, and the portal returned source type {other}"
        )),
        None => {
            Err("Private mode requires a confirmed window stream, but the portal did not identify the source".into())
        }
    }
}

/// One PipeWire stream the portal started.
#[derive(Debug, Clone, PartialEq, Default)]
pub struct Stream {
    pub node: u32,
    /// Position in the compositor's logical space (monitor sources).
    pub position: Option<[i32; 2]>,
    pub size: Option<[i32; 2]>,
    pub source_type: Option<u32>,
    /// Portal-provided identifier for mapping a stream to its physical output.
    pub mapping_id: Option<String>,
    /// `pipewire-serial` (ScreenCast v6). Unlike `node`, which can name
    /// another node in the client's own PipeWire connection, a serial is
    /// never reused. Older portals send none.
    pub serial: Option<u64>,
}

impl Stream {
    /// `[x, y, w, h]` in logical points, from the stream properties (or the
    /// frame size when the compositor omits the size or reports an empty one).
    pub fn bounds(&self, frame: Option<[u32; 2]>) -> Option<[f64; 4]> {
        let [x, y] = self.position.unwrap_or([0, 0]);
        let [w, h] = match self.size {
            Some([w, h]) if w > 0 && h > 0 => [f64::from(w), f64::from(h)],
            _ => frame?.map(f64::from),
        };
        (w > 0.0 && h > 0.0).then_some([x as f64, y as f64, w, h])
    }
}

/// The window list a Wayland session can offer: in Private mode the one
/// window the user picked for the target, filling the stream. Wayland does
/// not say which process owns that window; the binding is the user's pick.
pub fn private_window(stream: &Stream, target: TargetBinding, frame: Option<[u32; 2]>) -> Vec<WindowInfo> {
    match (stream.source_type, stream.bounds(frame)) {
        (Some(SOURCE_WINDOW), Some(b)) => vec![WindowInfo {
            owner: target,
            rect: [0.0, 0.0, b[2], b[3]],
            on_screen: true,
        }],
        _ => Vec::new(),
    }
}

/// A node the portal's PipeWire remote lists: its global id and the
/// `object.serial` it carries, if any.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct RemoteNode {
    pub id: u32,
    pub serial: Option<u64>,
}

/// What the capture stream links to (`target.object`).
#[derive(Debug, Clone, Copy, PartialEq)]
pub enum Link {
    /// A node serial: the portal's own (ScreenCast v6), or the one the
    /// remote lists for the node id that same portal session returned.
    Serial(u64),
    /// The portal session's node id, listed by the remote without a serial.
    Node(u32),
}

/// Picks the one node the capture may link to, from the portal session's
/// stream and the nodes its PipeWire remote lists. Never guesses: the
/// stream's serial, else its node id, must be listed, or this refuses
/// (public #1185, #1222).
pub fn link_target(stream: &Stream, remote: &[RemoteNode]) -> Result<Link, String> {
    if let Some(serial) = stream.serial {
        return match remote.iter().any(|n| n.serial == Some(serial)) {
            true => Ok(Link::Serial(serial)),
            false => Err(format!(
                "pipewire: the portal's stream (serial {serial}) is not in its PipeWire remote; \
                 refusing to capture, so no other camera or screen is linked"
            )),
        };
    }
    match remote.iter().find(|n| n.id == stream.node) {
        Some(RemoteNode { serial: Some(s), .. }) => Ok(Link::Serial(*s)),
        Some(n) => Ok(Link::Node(n.id)),
        None => Err(format!(
            "pipewire: the portal gave no stream serial (ScreenCast older than v6) and its node {} \
             is not in its PipeWire remote; refusing to capture, so no other camera or screen is linked",
            stream.node
        )),
    }
}

/// Stores the newest frame; the first one also says the stream is ready.
/// The portal starts the stream before the compositor has drawn into it,
/// and until then there is nothing to send and (KDE window streams) no
/// size, so readiness waits for a frame (public #801, #398).
pub fn publish_frame<T>(latest: &Mutex<Option<T>>, frame: T, ready: &mpsc::Sender<Result<(), String>>) {
    let Ok(mut slot) = latest.lock() else { return };
    if slot.replace(frame).is_none() {
        let _ = ready.send(Ok(()));
    }
}

/// The error for a capture stream PipeWire put in its error state, sent at
/// once so the client stops instead of waiting out `FIRST_FRAME_TIMEOUT`.
/// "no more input formats" means the compositor and the client found no
/// video format in common (public #1495: niri requires a DMA-BUF modifier,
/// and Freefall can only read linear ones).
pub fn stream_failed(error: &str) -> String {
    if error.contains("no more input formats") {
        format!(
            "pipewire: the compositor offers no video format Freefall can read ({error}): it shares \
             only shared-memory or linear DMA-BUF frames in 32-bit RGB, and this compositor or GPU \
             offered neither; capture stopped"
        )
    } else {
        format!("pipewire: the capture stream failed ({error}); capture stopped")
    }
}

/// Waits for `publish_frame`'s first signal, a setup error from the
/// PipeWire thread, or `timeout`.
pub fn wait_for_first_frame(ready: &mpsc::Receiver<Result<(), String>>, timeout: Duration) -> Result<(), String> {
    match ready.recv_timeout(timeout) {
        Ok(result) => result,
        Err(mpsc::RecvTimeoutError::Timeout) => Err(format!(
            "pipewire: timed out waiting for the first frame: no frame from the compositor in {} s",
            timeout.as_secs()
        )),
        Err(mpsc::RecvTimeoutError::Disconnected) => Err("pipewire thread ended".into()),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn voice_requires_opt_in_and_a_single_explicit_monitor() {
        let env = |key: &str| (key == "FREEFALL_VOICE_PORTAL").then(|| "1".to_string());
        assert!(voice_portal(false, false, &env));
        assert!(!voice_portal(true, false, &env));
        assert!(!voice_portal(false, true, &env));
        let monitor = Stream {
            source_type: Some(SOURCE_MONITOR),
            ..Default::default()
        };
        assert!(validate_voice_streams(std::slice::from_ref(&monitor)).is_ok());
        assert!(validate_voice_streams(&[monitor.clone(), monitor]).is_err());
        assert!(validate_voice_streams(&[Stream::default()]).is_err());
        assert!(
            validate_voice_streams(&[Stream {
                source_type: Some(SOURCE_WINDOW),
                ..Default::default()
            }])
            .is_err()
        );
        assert!(validate_voice_streams(&[]).is_err());
    }

    #[test]
    fn voice_token_has_a_separate_path_and_honors_the_disable_flag() {
        let env = |key: &str| match key {
            "XDG_STATE_HOME" => Some("/state".into()),
            _ => None,
        };
        assert_eq!(
            voice_restore_token_path(&env),
            Some(PathBuf::from("/state/freefall/voice-screencast-restore-token"))
        );
        assert_eq!(
            voice_restore_token_path(&|key| if key == "FREEFALL_NO_RESTORE_TOKEN" {
                Some("true".into())
            } else {
                env(key)
            }),
            None
        );
    }

    fn node(id: u32, serial: Option<u64>) -> RemoteNode {
        RemoteNode { id, serial }
    }

    #[test]
    fn a_portal_serial_is_linked_by_serial_even_when_its_node_id_names_another_node() {
        // The portal said node 42, serial 900; in this connection id 42 is
        // a camera (serial 7). The link goes to serial 900 only.
        let stream = Stream {
            node: 42,
            serial: Some(900),
            ..Stream::default()
        };
        let remote = [node(42, Some(7)), node(57, Some(900))];
        assert_eq!(link_target(&stream, &remote), Ok(Link::Serial(900)));
    }

    #[test]
    fn a_portal_serial_the_remote_does_not_list_is_refused() {
        let stream = Stream {
            node: 42,
            serial: Some(900),
            ..Stream::default()
        };
        // Same id, other serial: still refused, never matched by id.
        let err = link_target(&stream, &[node(42, Some(7))]).unwrap_err();
        assert!(err.contains("serial 900") && err.contains("refusing"), "{err}");
        assert!(link_target(&stream, &[]).is_err());
    }

    #[test]
    fn without_a_serial_only_the_sessions_own_node_id_is_linked() {
        let stream = Stream {
            node: 42,
            ..Stream::default()
        };
        // The remote's serial for that id pins the link to that node.
        assert_eq!(
            link_target(&stream, &[node(7, Some(1)), node(42, Some(900))]),
            Ok(Link::Serial(900))
        );
        // A remote with no serials: the id itself.
        assert_eq!(
            link_target(&stream, &[node(7, None), node(42, None)]),
            Ok(Link::Node(42))
        );
    }

    #[test]
    fn without_a_serial_an_unlisted_node_id_is_refused() {
        let stream = Stream {
            node: 42,
            ..Stream::default()
        };
        // Another node is listed (a camera, say); it is never picked.
        for remote in [vec![node(7, Some(1))], vec![node(43, None)], Vec::new()] {
            let err = link_target(&stream, &remote).unwrap_err();
            assert!(
                err.contains("no stream serial") && err.contains("node 42") && err.contains("refusing"),
                "{err}"
            );
        }
    }

    #[test]
    fn only_use_frame_dimensions_when_portal_size_is_unavailable() {
        let mut stream = Stream {
            position: Some([-800, 10]),
            ..Stream::default()
        };
        let frame = Some([1600, 1200]);
        for size in [None, Some([0, 0]), Some([800, 0]), Some([-1, 600])] {
            stream.size = size;
            assert_eq!(stream.bounds(None), None);
            assert_eq!(stream.bounds(Some([0, 600])), None);
            assert_eq!(stream.bounds(frame), Some([-800.0, 10.0, 1600.0, 1200.0]));
        }

        // Keep logical dimensions on a scaled display.
        stream.size = Some([800, 600]);
        assert_eq!(stream.bounds(frame), Some([-800.0, 10.0, 800.0, 600.0]));
    }

    #[test]
    fn first_frame_supplies_missing_portal_bounds_before_ready() {
        let stream = Stream::default();
        let latest: Mutex<Option<[u32; 2]>> = Mutex::new(None);
        let (tx, rx) = mpsc::channel();
        let bounds = || stream.bounds(*latest.lock().unwrap());
        assert_eq!(bounds(), None);
        assert!(
            wait_for_first_frame(&rx, Duration::ZERO)
                .unwrap_err()
                .contains("timed out")
        );

        publish_frame(&latest, [2, 1], &tx);
        wait_for_first_frame(&rx, Duration::ZERO).unwrap();
        assert_eq!(bounds(), Some([0.0, 0.0, 2.0, 1.0]));

        // Later frames replace the newest one and never signal again.
        publish_frame(&latest, [3, 1], &tx);
        assert_eq!(bounds(), Some([0.0, 0.0, 3.0, 1.0]));
        assert_eq!(rx.try_recv(), Err(mpsc::TryRecvError::Empty));
    }

    #[test]
    fn startup_preserves_setup_errors_and_detects_worker_exit() {
        let (tx, rx) = mpsc::channel();
        tx.send(Err("pipewire: setup failed".into())).unwrap();
        drop(tx);
        assert_eq!(
            wait_for_first_frame(&rx, Duration::ZERO).unwrap_err(),
            "pipewire: setup failed"
        );
        assert_eq!(
            wait_for_first_frame(&rx, Duration::ZERO).unwrap_err(),
            "pipewire thread ended"
        );
    }

    #[test]
    fn a_failed_format_negotiation_stops_at_once_with_a_clear_error() {
        // public #1495: the link fails with "no more input formats"; the
        // stream's error state is sent on the ready channel and ends the
        // wait right away, not after FIRST_FRAME_TIMEOUT.
        let (tx, rx) = mpsc::channel();
        let worker = std::thread::spawn(move || {
            std::thread::sleep(Duration::from_millis(20));
            let _ = tx.send(Err(stream_failed("no more input formats")));
        });
        let start = std::time::Instant::now();
        let err = wait_for_first_frame(&rx, FIRST_FRAME_TIMEOUT).unwrap_err();
        worker.join().unwrap();
        assert!(start.elapsed() < Duration::from_secs(2), "{:?}", start.elapsed());
        assert!(!err.contains("timed out"), "{err}");
        assert!(err.contains("no video format Freefall can read"), "{err}");
        assert!(err.contains("no more input formats"), "{err}");
        assert!(err.contains("capture stopped"), "{err}");
    }

    #[test]
    fn other_stream_errors_keep_pipewires_message() {
        let err = stream_failed("error alloc buffers: Invalid argument");
        assert_eq!(
            err,
            "pipewire: the capture stream failed (error alloc buffers: Invalid argument); capture stopped"
        );
    }

    #[test]
    fn first_frame_wait_times_out_with_a_clear_error() {
        let (_tx, rx) = mpsc::channel::<Result<(), String>>();
        let start = std::time::Instant::now();
        let err = wait_for_first_frame(&rx, Duration::from_millis(50)).unwrap_err();
        assert!(start.elapsed() >= Duration::from_millis(50));
        assert!(err.contains("no frame from the compositor"), "{err}");
    }

    /// KDE Plasma on Wayland: a window stream's portal properties carry no
    /// size (or 0 x 0). Private mode has no window until the first frame,
    /// and then the window fills the frame.
    #[test]
    fn kde_window_stream_without_a_size_gets_its_window_from_the_first_frame() {
        let t = TargetBinding { pid: 7, start_time: 8 };
        for size in [None, Some([0, 0])] {
            let kde = Stream {
                node: 52,
                position: None,
                size,
                source_type: Some(SOURCE_WINDOW),
                mapping_id: None,
                serial: None,
            };
            assert!(private_window(&kde, t, None).is_empty());
            assert_eq!(
                private_window(&kde, t, Some([750, 444])),
                vec![WindowInfo {
                    owner: t,
                    rect: [0.0, 0.0, 750.0, 444.0],
                    on_screen: true
                }]
            );
        }
    }

    #[test]
    fn paths_codes_and_streams() {
        assert_eq!(
            request_path(":1.42", "ff_1"),
            "/org/freedesktop/portal/desktop/request/1_42/ff_1"
        );
        assert!(response(0).is_ok());
        assert!(response(1).unwrap_err().contains("cancelled"));
        assert!(response(2).is_err());
        assert_eq!(source_type(true), SOURCE_WINDOW);
        let monitor = Stream {
            node: 40,
            position: Some([1920, 0]),
            size: Some([2560, 1440]),
            source_type: Some(SOURCE_MONITOR),
            mapping_id: None,
            serial: None,
        };
        assert_eq!(monitor.bounds(None), Some([1920.0, 0.0, 2560.0, 1440.0]));
        let t = TargetBinding { pid: 5, start_time: 6 };
        assert!(
            private_window(&monitor, t, None).is_empty(),
            "a monitor stream is never a Private-mode window"
        );
        let window = Stream {
            node: 41,
            position: None,
            size: None,
            source_type: Some(SOURCE_WINDOW),
            mapping_id: None,
            serial: None,
        };
        assert_eq!(window.bounds(None), None);
        let empty = Stream {
            size: Some([0, 0]),
            ..window.clone()
        };
        assert_eq!(empty.bounds(None), None, "a 0x0 stream size is empty");
        assert_eq!(empty.bounds(Some([800, 600])), Some([0.0, 0.0, 800.0, 600.0]));
        assert!(validate_private_source(&window).is_ok());
        assert!(validate_private_source(&monitor).unwrap_err().contains("whole screen"));
        let unknown = Stream {
            source_type: None,
            ..window.clone()
        };
        assert!(
            validate_private_source(&unknown)
                .unwrap_err()
                .contains("did not identify")
        );
        let w = private_window(&window, t, Some([800, 600]));
        assert_eq!(
            w,
            vec![WindowInfo {
                owner: t,
                rect: [0.0, 0.0, 800.0, 600.0],
                on_screen: true
            }]
        );
    }

    #[test]
    fn restore_token_rules_and_paths() {
        assert!(allow_restore_token(false, false));
        assert!(!allow_restore_token(true, false));
        assert!(!allow_restore_token(false, true));
        assert!(!allow_restore_token(true, true));
        assert!(!supports_persist_mode(0));
        assert!(!supports_persist_mode(3));
        assert!(supports_persist_mode(4));
        assert!(supports_persist_mode(6));
        assert!(!supports_embedded_cursor(0));
        assert!(!supports_embedded_cursor(1));
        assert!(supports_embedded_cursor(2));
        assert!(supports_embedded_cursor(3));

        assert_eq!(sanitize_restore_token("  tok-123\n"), Some("tok-123".into()));
        assert_eq!(sanitize_restore_token("   "), None);
        assert_eq!(sanitize_restore_token("tok\nline2"), None);
        assert_eq!(sanitize_restore_token("tok\0null"), None);
        assert_eq!(sanitize_restore_token(&"a".repeat(MAX_RESTORE_TOKEN_LEN + 1)), None);

        let from = |pairs: &'static [(&'static str, &'static str)]| {
            move |k: &str| pairs.iter().find(|(n, _)| *n == k).map(|(_, v)| (*v).to_string())
        };
        let xdg_root = std::env::temp_dir().join("freefall-xdg-state");
        let xdg_str = xdg_root.to_string_lossy().into_owned();
        let xdg_env = |k: &str| (k == "XDG_STATE_HOME").then(|| xdg_str.clone());
        assert_eq!(
            restore_token_path(&xdg_env),
            Some(xdg_root.join("freefall").join("screencast-restore-token"))
        );
        assert_eq!(restore_token_path(&from(&[("XDG_STATE_HOME", "relative/path")])), None);
        let opt_out = |k: &str| match k {
            "FREEFALL_NO_RESTORE_TOKEN" => Some("1".into()),
            "XDG_STATE_HOME" => Some(xdg_str.clone()),
            _ => None,
        };
        assert_eq!(restore_token_path(&opt_out), None);
    }
}
