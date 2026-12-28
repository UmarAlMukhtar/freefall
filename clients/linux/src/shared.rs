//! Explicit monitor sharing with accessibility confined to one foreground app.
use freefall_client_core::protocol::Mode;
use freefall_client_core::runner::{self, Args};

pub const USAGE: &str = "       [--shared-app pid:N]  share a monitor and act on one foreground app (Hyprland only)";

pub fn parse(args: &[String]) -> Result<(Args, Option<String>), String> {
    let mut rest = Vec::new();
    let mut shared = None;
    let mut private = false;
    let mut it = args.iter();
    while let Some(flag) = it.next() {
        match flag.as_str() {
            "--shared-app" => {
                if shared.is_some() {
                    return Err("--shared-app may only be specified once".into());
                }
                let value = it.next().ok_or("--shared-app needs pid:N")?;
                if !value.strip_prefix("pid:").is_some_and(|pid| {
                    !pid.is_empty()
                        && pid.bytes().all(|b| b.is_ascii_digit())
                        && pid.parse::<u32>().is_ok_and(|n| n > 0)
                }) {
                    return Err("--shared-app needs pid:N (a positive process id)".into());
                }
                shared = Some(value.clone());
                rest.extend(["--private".into(), value.clone()]);
            }
            "--private" | "--text" | "--brain" | "--mode" | "--seconds" => {
                private |= flag == "--private";
                rest.push(flag.clone());
                rest.push(it.next().ok_or_else(|| format!("{flag} needs a value"))?.clone());
            }
            _ => rest.push(flag.clone()),
        }
    }
    if shared.is_some() && private {
        return Err("--shared-app and --private cannot be combined".into());
    }
    let mut args = runner::parse_args(&rest)?;
    if shared.is_some() {
        if args.fake || args.mode != Mode::Background || args.text.is_none() {
            return Err("--shared-app requires real background mode and --text".into());
        }
        args.private = None;
    }
    Ok((args, shared))
}

#[cfg(target_os = "linux")]
pub mod hyprland {
    use crate::proc::ProcProbe;
    use freefall_client_core::backend::{Accessibility, AxAction};
    use freefall_client_core::privacy::{AxNode, ProcessProbe, TargetBinding};
    use freefall_client_core::protocol::AxElement;
    use serde_json::Value;
    use std::cell::Cell;
    use std::os::unix::fs::MetadataExt;
    use std::process::{Command, Stdio};
    use std::rc::Rc;
    use std::time::{Duration, Instant};

    // Bound both execution time and output. hyprctl writes to a pipe which we
    // drain on a separate thread; a timeout kills and reaps the child.
    fn query(name: &str) -> Option<Value> {
        use std::io::Read;
        let mut child = Command::new("/usr/bin/hyprctl")
            .args(["-j", name])
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .spawn()
            .ok()?;
        let stdout = child.stdout.take()?;
        let read = std::thread::spawn(move || {
            let mut bytes = Vec::new();
            stdout.take(1_048_577).read_to_end(&mut bytes).ok()?;
            (bytes.len() <= 1_048_576).then_some(bytes)
        });
        let deadline = Instant::now() + Duration::from_secs(1);
        loop {
            match child.try_wait() {
                Ok(Some(status)) if status.success() && read.is_finished() => {
                    return serde_json::from_slice(&read.join().ok()??).ok();
                }
                Ok(Some(status)) if !status.success() => return None,
                Ok(_) if Instant::now() < deadline => std::thread::sleep(Duration::from_millis(10)),
                _ => {
                    let _ = child.kill();
                    let _ = child.wait();
                    return None;
                }
            }
        }
    }

    fn same_user(pid: u32) -> bool {
        let Ok(current) = std::fs::metadata("/proc/self") else {
            return false;
        };
        std::fs::metadata(format!("/proc/{pid}")).is_ok_and(|target| target.uid() == current.uid())
    }

    fn window(active: &Value, clients: &Value, pid: u32) -> Option<(String, [f64; 4])> {
        let address = active.get("address")?.as_str()?;
        if !address.starts_with("0x") || address == "0x0" || active.get("pid")?.as_u64()? != u64::from(pid) {
            return None;
        }
        let mut matches = clients.as_array()?.iter().filter(|c| {
            c.get("pid").and_then(Value::as_u64) == Some(u64::from(pid))
                && c.get("mapped").and_then(Value::as_bool) == Some(true)
                && c.get("hidden").and_then(Value::as_bool) == Some(false)
        });
        if matches.next()?.get("address")?.as_str()? != address || matches.next().is_some() {
            return None;
        }
        let at = active.get("at")?.as_array()?;
        let size = active.get("size")?.as_array()?;
        let rect = [
            at.first()?.as_i64()? as f64,
            at.get(1)?.as_i64()? as f64,
            size.first()?.as_i64()? as f64,
            size.get(1)?.as_i64()? as f64,
        ];
        (rect[2] > 0.0 && rect[3] > 0.0).then(|| (address.into(), rect))
    }

    #[derive(Debug, PartialEq, Clone)]
    pub struct Monitor {
        name: String,
        pub position: [i32; 2],
        pub size: [i32; 2],
        scale: f64,
        transform: u64,
        source_size: [f64; 2],
    }

    impl Monitor {
        pub fn resolve(mapping_id: Option<&str>) -> Result<Self, String> {
            let monitors = query("monitors").ok_or("could not query Hyprland monitors")?;
            selected_monitor(&monitors, mapping_id)
                .ok_or_else(|| "could not identify the selected Hyprland monitor".into())
        }

        pub fn bounds(&self) -> [f64; 4] {
            [
                f64::from(self.position[0]),
                f64::from(self.position[1]),
                f64::from(self.size[0]),
                f64::from(self.size[1]),
            ]
        }

        #[cfg(feature = "pipewire")]
        pub(crate) fn name(&self) -> &str {
            &self.name
        }

        pub(crate) fn still_current(&self) -> bool {
            Self::resolve(Some(&self.name)).is_ok_and(|m| &m == self)
        }
    }

    fn selected_monitor(monitors: &Value, mapping_id: Option<&str>) -> Option<Monitor> {
        let mut enabled = monitors.as_array()?.iter().filter(|m| {
            m.get("disabled").and_then(Value::as_bool) == Some(false)
                && mapping_id.is_none_or(|name| m.get("name").and_then(Value::as_str) == Some(name))
        });
        let monitor = enabled.next()?;
        if enabled.next().is_some() {
            return None;
        }
        let name = monitor.get("name")?.as_str()?;
        if name.is_empty() {
            return None;
        }
        let position = [
            i32::try_from(monitor.get("x")?.as_i64()?).ok()?,
            i32::try_from(monitor.get("y")?.as_i64()?).ok()?,
        ];
        let mut width = monitor.get("width")?.as_f64()?;
        let mut height = monitor.get("height")?.as_f64()?;
        let scale = monitor.get("scale")?.as_f64()?;
        let transform = monitor.get("transform")?.as_u64()?;
        if transform > 7 || !scale.is_finite() || scale <= 0.0 {
            return None;
        }
        if transform % 2 == 1 {
            std::mem::swap(&mut width, &mut height);
        }
        // Hyprland computes logical output dimensions from transformed pixel
        // dimensions and scale. Reject invalid or unrepresentable geometry.
        let size = [(width / scale).round(), (height / scale).round()];
        if size
            .iter()
            .any(|n| !n.is_finite() || *n < 1.0 || *n > f64::from(i32::MAX))
        {
            return None;
        }
        Some(Monitor {
            name: name.into(),
            position,
            size: size.map(|n| n as i32),
            scale,
            transform,
            source_size: [width, height],
        })
    }

    pub struct Foreground {
        target: TargetBinding,
        address: String,
    }

    impl Foreground {
        pub fn bind(target: TargetBinding) -> Result<Self, String> {
            let (address, _) = Self::current(target).ok_or("shared app must own one visible active Hyprland window")?;
            Ok(Self { target, address })
        }

        #[cfg(feature = "pipewire")]
        pub(crate) fn bind_review(target: TargetBinding, address: &str) -> Result<Self, String> {
            let bound = Self::bind(target)?;
            let active = query("activewindow").ok_or("Could not recheck the foreground view.")?;
            if bound.address != address
                || active.get("address").and_then(Value::as_str) != Some(address)
                || active.get("pid").and_then(Value::as_u64) != Some(u64::from(target.pid))
                || ProcProbe.start_time(target.pid) != Some(target.start_time)
                || private_window(&active, target.pid)
            {
                return Err("The foreground changed or cannot be captured safely.".into());
            }
            Ok(bound)
        }

        fn current(target: TargetBinding) -> Option<(String, [f64; 4])> {
            if !same_user(target.pid) || ProcProbe.start_time(target.pid) != Some(target.start_time) {
                return None;
            }
            let clients = query("clients")?;
            let active = query("activewindow")?;
            let result = window(&active, &clients, target.pid)?;
            if !same_user(target.pid) || ProcProbe.start_time(target.pid) != Some(target.start_time) {
                return None;
            }
            Some(result)
        }

        pub fn rect(&self, target: TargetBinding, region: [f64; 4]) -> Option<[f64; 4]> {
            if target != self.target {
                return None;
            }
            let (address, rect) = Self::current(target)?;
            if self.address != address || !contains(region, rect) {
                return None;
            }
            Some(rect)
        }

        /// A cropped monitor frame may include an overlapping surface. For
        /// reviewed capture, require an ordinary active workspace and refuse
        /// intersections with unrelated windows or visible layer surfaces.
        #[cfg(feature = "pipewire")]
        pub(crate) fn review_rect(&self, expected_address: &str, monitor: &Monitor) -> Option<[f64; 4]> {
            if self.address != expected_address
                || !same_user(self.target.pid)
                || ProcProbe.start_time(self.target.pid) != Some(self.target.start_time)
            {
                return None;
            }
            let clients = query("clients")?;
            let active = query("activewindow")?;
            let (address, rect) = window(&active, &clients, self.target.pid)?;
            let workspace = active.get("workspace")?.get("id")?.as_i64()?;
            let monitor_id = active.get("monitor")?.as_i64()?;
            let monitors = query("monitors")?;
            let mut matching = monitors
                .as_array()?
                .iter()
                .filter(|m| m.get("name").and_then(Value::as_str) == Some(monitor.name()));
            let output = matching.next()?;
            if matching.next().is_some()
                || selected_monitor(&monitors, Some(monitor.name())).as_ref() != Some(monitor)
                || output.get("id")?.as_i64()? != monitor_id
                || !output.get("focused")?.as_bool()?
                || output.get("activeWorkspace")?.get("id")?.as_i64()? != workspace
                || !inactive_special_workspace(output.get("specialWorkspace")?)
                || output.get("transform")?.as_u64()? != 0
                || output
                    .get("mirrorOf")
                    .and_then(Value::as_str)
                    .is_some_and(|name| !matches!(name, "" | "none"))
                || workspace <= 0
                || !contains(monitor.bounds(), rect)
                || self.address != address
                || active.get("pinned")?.as_bool()?
                || private_window(&active, self.target.pid)
            {
                return None;
            }
            for other in clients.as_array()? {
                if other.get("address")?.as_str()? == address
                    || !other.get("mapped")?.as_bool()?
                    || other.get("hidden")?.as_bool()?
                {
                    continue;
                }
                if (other.get("workspace")?.get("id")?.as_i64()? == workspace || other.get("pinned")?.as_bool()?)
                    && intersects(rect, window_rect(other)?)
                    && !covered_fullscreen_tile(&active, other, monitor.bounds())
                {
                    return None;
                }
            }
            let layers = query("layers")?;
            let levels = layers.get(monitor.name())?.get("levels")?.as_object()?;
            for key in ["2", "3"] {
                for layer in levels.get(key)?.as_array()? {
                    let surface = ["x", "y", "w", "h"].map(|key| layer.get(key).and_then(Value::as_i64));
                    let [Some(x), Some(y), Some(w), Some(h)] = surface else {
                        return None;
                    };
                    let surface = [x as f64, y as f64, w as f64, h as f64];
                    // Do not depend on whether a backend reports a layer's
                    // position in global or output-local logical coordinates.
                    let global = [
                        surface[0] + f64::from(monitor.position[0]),
                        surface[1] + f64::from(monitor.position[1]),
                        surface[2],
                        surface[3],
                    ];
                    if intersects(rect, surface) || intersects(rect, global) {
                        return None;
                    }
                }
            }
            if query("activewindow")? != active
                || !same_user(self.target.pid)
                || ProcProbe.start_time(self.target.pid) != Some(self.target.start_time)
            {
                return None;
            }
            Some(rect)
        }
    }

    #[cfg(feature = "pipewire")]
    fn inactive_special_workspace(workspace: &Value) -> bool {
        let Some(fields) = workspace.as_object() else {
            return false;
        };
        let known_empty_strings = ["address", "type", "name"];
        if fields.iter().any(|(key, value)| {
            key != "id" && (!known_empty_strings.contains(&key.as_str()) || value.as_str() != Some(""))
        }) {
            return false;
        }
        match fields.get("id") {
            Some(id) => id.as_i64() == Some(0),
            None => known_empty_strings.iter().all(|key| fields.contains_key(*key)),
        }
    }

    #[cfg(feature = "pipewire")]
    fn covered_fullscreen_tile(active: &Value, lower: &Value, bounds: [f64; 4]) -> bool {
        let (Some(active_rect), Some(lower_rect), Some(monitor), Some(workspace)) = (
            window_rect(active),
            window_rect(lower),
            active.get("monitor").and_then(Value::as_i64),
            active
                .get("workspace")
                .and_then(|value| value.get("id"))
                .and_then(Value::as_i64),
        ) else {
            return false;
        };
        active_rect == bounds
            && intersects(bounds, lower_rect)
            && contains(bounds, lower_rect)
            && monitor >= 0
            && lower.get("monitor").and_then(Value::as_i64) == Some(monitor)
            && workspace > 0
            && lower
                .get("workspace")
                .and_then(|value| value.get("id"))
                .and_then(Value::as_i64)
                == Some(workspace)
            && ["fullscreen", "fullscreenClient"].iter().all(|field| {
                active.get(*field).and_then(Value::as_i64) == Some(2)
                    && lower.get(*field).and_then(Value::as_i64) == Some(0)
            })
            && ["mapped", "visible", "acceptsInput", "allowedOverFullscreen"]
                .iter()
                .all(|field| active.get(*field).and_then(Value::as_bool) == Some(true))
            && ["hidden", "floating", "pinned", "pinFullscreened"]
                .iter()
                .all(|field| active.get(*field).and_then(Value::as_bool) == Some(false))
            && lower.get("mapped").and_then(Value::as_bool) == Some(true)
            && [
                "hidden",
                "floating",
                "pinned",
                "pinFullscreened",
                "visible",
                "acceptsInput",
                "allowedOverFullscreen",
            ]
            .iter()
            .all(|field| lower.get(*field).and_then(Value::as_bool) == Some(false))
    }

    #[cfg(feature = "pipewire")]
    fn window_rect(window: &Value) -> Option<[f64; 4]> {
        let at = window.get("at")?.as_array()?;
        let size = window.get("size")?.as_array()?;
        Some([
            at.first()?.as_i64()? as f64,
            at.get(1)?.as_i64()? as f64,
            size.first()?.as_i64()? as f64,
            size.get(1)?.as_i64()? as f64,
        ])
    }

    #[cfg(feature = "pipewire")]
    fn intersects(a: [f64; 4], b: [f64; 4]) -> bool {
        a[2] > 0.0
            && a[3] > 0.0
            && b[2] > 0.0
            && b[3] > 0.0
            && a[0] < b[0] + b[2]
            && b[0] < a[0] + a[2]
            && a[1] < b[1] + b[3]
            && b[1] < a[1] + a[3]
    }

    #[cfg(feature = "pipewire")]
    fn private_window(active: &Value, pid: u32) -> bool {
        let (Some(app), Some(initial), Some(title)) = (
            active.get("class").and_then(Value::as_str),
            active.get("initialClass").and_then(Value::as_str),
            active.get("title").and_then(Value::as_str),
        ) else {
            return true;
        };
        if app.trim().is_empty() {
            return true;
        }
        let mut names = crate::proc::names(pid);
        names.extend([app.into(), initial.into(), title.into()]);
        names.iter().any(|name| {
            let lower = name.to_ascii_lowercase();
            freefall_client_core::privacy::is_password_manager(name, title)
                || [
                    "terminal",
                    "konsole",
                    "kitty",
                    "alacritty",
                    "wezterm",
                    "xterm",
                    "ghostty",
                    "password",
                    "passphrase",
                    "passcode",
                    "bitwarden",
                    "keyring",
                    "wallet",
                    "polkit",
                    "pinentry",
                    "freefall",
                    "hyprlock",
                    "swaylock",
                    "gtklock",
                    "greeter",
                    "authenticator",
                    "sign in",
                    "log in",
                    "payment",
                    "checkout",
                    "authentication",
                ]
                .iter()
                .any(|label| lower.contains(label))
        })
    }

    fn contains(region: [f64; 4], rect: [f64; 4]) -> bool {
        rect[0] >= region[0]
            && rect[1] >= region[1]
            && rect[0] + rect[2] <= region[0] + region[2]
            && rect[1] + rect[3] <= region[1] + region[3]
    }

    pub struct GuardedAx {
        pub inner: Box<dyn Accessibility>,
        pub foreground: Rc<Foreground>,
        pub monitor: Monitor,
        pub geometry: Rc<Cell<Option<[f64; 4]>>>,
        pub last_rect: Option<[f64; 4]>,
    }

    impl GuardedAx {
        fn checked_rect(&self, target: TargetBinding) -> Result<[f64; 4], String> {
            if !self.monitor.still_current() {
                return Err("inactive_target".into());
            }
            self.foreground
                .rect(target, self.monitor.bounds())
                .ok_or_else(|| "inactive_target".into())
        }
    }

    impl Accessibility for GuardedAx {
        fn tree(&mut self, target: TargetBinding, region: [f64; 4], frame: [u32; 2]) -> Result<Vec<AxNode>, String> {
            self.last_rect = None;
            if region != self.monitor.bounds() {
                return Err("inactive_target".into());
            }
            let rect = self.checked_rect(target)?;
            self.geometry.set(Some(rect));
            let result = self.inner.tree(target, region, frame);
            self.geometry.set(None);
            if self.checked_rect(target)? != rect {
                return Err("inactive_target".into());
            }
            let nodes = result?;
            self.last_rect = Some(rect);
            Ok(nodes)
        }
        fn act(
            &mut self,
            target: TargetBinding,
            element: &AxElement,
            action: &AxAction,
        ) -> Result<&'static str, String> {
            if self.last_rect != Some(self.checked_rect(target)?) {
                return Err("inactive_target".into());
            }
            self.inner.act(target, element, action)
        }
    }

    #[cfg(test)]
    mod tests {
        use super::*;
        use serde_json::json;

        #[cfg(feature = "pipewire")]
        #[test]
        fn fullscreen_exception_requires_explicitly_occluded_lower_tile() {
            let bounds = [0., 0., 1280., 800.];
            let active = json!({
                "at": [0, 0], "size": [1280, 800], "workspace": {"id": 1}, "monitor": 0,
                "mapped": true, "hidden": false, "visible": true, "acceptsInput": true,
                "floating": false, "pinned": false, "pinFullscreened": false,
                "fullscreen": 2, "fullscreenClient": 2, "allowedOverFullscreen": true,
            });
            let lower = json!({
                "at": [21, 21], "size": [613, 758], "workspace": {"id": 1}, "monitor": 0,
                "mapped": true, "hidden": false, "visible": false, "acceptsInput": false,
                "floating": false, "pinned": false, "pinFullscreened": false,
                "fullscreen": 0, "fullscreenClient": 0, "allowedOverFullscreen": false,
            });
            assert!(covered_fullscreen_tile(&active, &lower, bounds));
            for (field, value) in [
                ("visible", json!(true)),
                ("visible", Value::Null),
                ("acceptsInput", json!(true)),
                ("allowedOverFullscreen", json!(true)),
                ("floating", json!(true)),
                ("pinned", json!(true)),
                ("pinFullscreened", json!(true)),
                ("fullscreenClient", json!(2)),
                ("monitor", json!(1)),
                ("workspace", json!({"id": 2})),
                ("size", json!([1290, 758])),
            ] {
                let mut changed = lower.clone();
                changed[field] = value;
                assert!(!covered_fullscreen_tile(&active, &changed, bounds), "{field}");
            }
            for (field, value) in [
                ("fullscreen", json!(0)),
                ("fullscreenClient", json!(1)),
                ("size", json!([1270, 800])),
                ("visible", json!(false)),
            ] {
                let mut changed = active.clone();
                changed[field] = value;
                assert!(!covered_fullscreen_tile(&changed, &lower, bounds), "{field}");
            }
        }

        #[cfg(feature = "pipewire")]
        #[test]
        fn reviewed_capture_recognizes_only_known_empty_special_workspaces() {
            for inactive in [
                json!({"address": "", "type": "", "name": ""}),
                json!({"id": 0}),
                json!({"id": 0, "name": ""}),
            ] {
                assert!(inactive_special_workspace(&inactive));
            }
            for unsupported in [
                json!(null),
                json!({}),
                json!({"name": ""}),
                json!({"id": "0"}),
                json!({"id": -99, "address": "", "type": "", "name": ""}),
                json!({"id": 0, "name": "special:music"}),
                json!({"id": 0, "unknown": ""}),
                json!({"address": "0xbeef", "type": "", "name": ""}),
            ] {
                assert!(!inactive_special_workspace(&unsupported));
            }
        }

        #[test]
        fn only_the_unique_visible_active_window_is_accepted() {
            let active = json!({"address":"0x123", "pid":42, "at":[-100, 20], "size":[80,100]});
            let visible = json!({"address":"0x123", "pid":42, "mapped":true, "hidden":false});
            assert_eq!(
                window(&active, &json!([visible.clone()]), 42),
                Some(("0x123".into(), [-100., 20., 80., 100.]))
            );
            for invalid in [
                json!([]),
                json!([{"address":"0x123","pid":43,"mapped":true,"hidden":false}]),
                json!([{"address":"0x456","pid":42,"mapped":true,"hidden":false}]),
                json!([{"address":"0x123","pid":42,"mapped":false,"hidden":false}]),
                json!([{"address":"0x123","pid":42,"mapped":true,"hidden":true}]),
                json!([visible.clone(), {"address":"0x456","pid":42,"mapped":true,"hidden":false}]),
            ] {
                assert!(window(&active, &invalid, 42).is_none());
            }
            assert!(window(&json!({}), &json!([visible.clone()]), 42).is_none());
            assert!(window(&json!({"address":"0x0","pid":42}), &json!([visible]), 42).is_none());
        }

        #[test]
        fn selected_monitor_is_named_or_the_only_enabled_output() {
            let left = json!({"name":"DP-1","disabled":false,"x":-1280,"y":0,
                "width":1920,"height":1080,"scale":1.5,"transform":0});
            let right = json!({"name":"DP-2","disabled":false,"x":0,"y":0,
                "width":1920,"height":1080,"scale":1.0,"transform":1});
            let both = json!([left.clone(), right.clone()]);
            assert_eq!(
                selected_monitor(&both, Some("DP-1")).unwrap().bounds(),
                [-1280., 0., 1280., 720.]
            );
            assert_eq!(
                selected_monitor(&both, Some("DP-2")).unwrap().bounds(),
                [0., 0., 1080., 1920.]
            );
            assert!(selected_monitor(&both, None).is_none());
            assert!(selected_monitor(&both, Some("DP-3")).is_none());
            assert!(selected_monitor(&json!([left.clone(), left.clone()]), Some("DP-1")).is_none());
            let mut disabled = right;
            disabled["disabled"] = json!(true);
            assert_eq!(
                selected_monitor(&json!([left.clone(), disabled]), None).unwrap().name,
                "DP-1"
            );
            let mut invalid = left;
            invalid["scale"] = json!(0);
            assert!(selected_monitor(&json!([invalid]), None).is_none());
        }

        #[test]
        fn window_must_fit_on_the_selected_monitor() {
            let region = [-100., 0., 100., 100.];
            assert!(contains(region, [-100., 0., 100., 100.]));
            assert!(contains(region, [-90., 10., 80., 80.]));
            assert!(!contains(region, [0., 0., 80., 80.]));
            assert!(!contains(region, [-110., 10., 80., 80.]));
            assert!(!contains(region, [-90., 10., 100., 80.]));
            assert!(!contains(region, [-90., 10., 80., 100.]));
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn args(values: &[&str]) -> Vec<String> {
        values.iter().map(|s| s.to_string()).collect()
    }

    #[test]
    fn explicit_shared_app_never_sets_private() {
        let (parsed, target) = parse(&args(&[
            "--mode",
            "background",
            "--shared-app",
            "pid:42",
            "--text",
            "--private",
        ]))
        .unwrap();
        assert!(parsed.private.is_none());
        assert_eq!(parsed.text.as_deref(), Some("--private"));
        assert_eq!(target.as_deref(), Some("pid:42"));
        let (parsed, target) = parse(&args(&["--text", "--shared-app"])).unwrap();
        assert_eq!(parsed.text.as_deref(), Some("--shared-app"));
        assert!(target.is_none());
    }

    #[test]
    fn shared_app_rejects_unsafe_or_malformed_arguments() {
        for tail in [
            &["--fake"][..],
            &["--private", "pid:42"],
            &["--shared-app", "pid:43"],
            &["--mode", "guide"],
        ] {
            let mut values = args(&["--mode", "background", "--text", "hi", "--shared-app", "pid:42"]);
            values.extend(args(tail));
            assert!(parse(&values).is_err());
        }
        for pid in ["42", "pid:0", "pid:-1", "pid:+1", "pid:", "pid:4294967296"] {
            assert!(parse(&args(&["--mode", "background", "--text", "hi", "--shared-app", pid])).is_err());
        }
    }
}
