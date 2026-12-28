//! A voice daemon's live Wayland stop portal, shared by sequential commands.
//! The abstract Unix socket disappears when its owner exits. Every command
//! holds an authenticated connection to that owner for the duration of its run.

use std::io::{self, Read, Write};
use std::os::fd::AsRawFd;
use std::os::linux::net::SocketAddrExt;
use std::os::unix::fs::MetadataExt;
use std::os::unix::net::{SocketAddr, UnixListener, UnixStream};
use std::sync::mpsc::{self, Receiver, Sender, TryRecvError};
use std::thread;
use std::time::{Duration, Instant};

use crate::monitor::{self, Signal};

const ID_ENV: &str = "FREEFALL_VOICE_STOP_ID";
const POLL: Duration = Duration::from_millis(10);
const IDLE_POLL: Duration = Duration::from_millis(150);
const CONNECT_TIMEOUT: Duration = Duration::from_secs(3);
const HANDSHAKE_TIMEOUT: Duration = Duration::from_secs(120);

fn address(id: &str) -> Result<SocketAddr, String> {
    if id.len() != 32
        || !id
            .bytes()
            .all(|byte| byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte))
    {
        return Err("invalid voice stop monitor id".into());
    }
    SocketAddr::from_abstract_name(format!("freefall-{id}")).map_err(|err| err.to_string())
}

#[repr(C)]
struct Credentials {
    pid: i32,
    uid: u32,
    gid: u32,
}

// Linux ucred from SO_PEERCRED is populated by the kernel at connection time.
unsafe extern "C" {
    fn getsockopt(fd: i32, level: i32, option: i32, value: *mut Credentials, len: *mut u32) -> i32;
    fn geteuid() -> u32;
}

fn authenticate(stream: &UnixStream) -> Result<(), String> {
    let mut peer = Credentials { pid: 0, uid: 0, gid: 0 };
    let mut len = std::mem::size_of::<Credentials>() as u32;
    // SOL_SOCKET = 1, SO_PEERCRED = 17 on Linux.
    let result = unsafe { getsockopt(stream.as_raw_fd(), 1, 17, &mut peer, &mut len) };
    if result != 0
        || len != std::mem::size_of::<Credentials>() as u32
        || peer.pid <= 0
        || peer.uid != unsafe { geteuid() }
    {
        return Err("voice stop monitor peer credentials differ".into());
    }
    let own = std::fs::metadata("/proc/self/exe").map_err(|err| err.to_string())?;
    let other = std::fs::metadata(format!("/proc/{}/exe", peer.pid))
        .map_err(|_| "cannot authenticate voice stop monitor executable")?;
    if (own.dev(), own.ino()) != (other.dev(), other.ino()) {
        return Err("voice stop monitor peer executable differs".into());
    }
    Ok(())
}

fn connect(address: &SocketAddr) -> Result<UnixStream, String> {
    let deadline = Instant::now() + CONNECT_TIMEOUT;
    loop {
        match UnixStream::connect_addr(address) {
            Ok(stream) => return Ok(stream),
            Err(err) if err.kind() == io::ErrorKind::ConnectionRefused && Instant::now() < deadline => {
                thread::sleep(POLL);
            }
            Err(err) => return Err(format!("voice stop monitor unavailable: {err}")),
        }
    }
}

pub fn start(tx: Sender<Signal>) -> Result<(), String> {
    let id = match std::env::var(ID_ENV) {
        Ok(id) => id,
        Err(std::env::VarError::NotPresent) => return crate::portal_dbus::start_shortcut_monitor(tx, true).map(|_| ()),
        Err(std::env::VarError::NotUnicode(_)) => return Err("invalid voice stop monitor id".into()),
    };
    let mut stream = connect(&address(&id)?)?;
    authenticate(&stream)?;
    stream
        .set_read_timeout(Some(HANDSHAKE_TIMEOUT))
        .map_err(|err| err.to_string())?;
    let mut code = [0];
    let mut waiting_since = None;
    loop {
        stream.read_exact(&mut code).map_err(|err| {
            if waiting_since
                .is_some_and(|since: Instant| since.elapsed() >= Duration::from_secs(monitor::CONFIRM_SECONDS - 1))
                && matches!(
                    err.kind(),
                    io::ErrorKind::UnexpectedEof | io::ErrorKind::WouldBlock | io::ErrorKind::TimedOut
                )
            {
                format!(
                    "the stop shortcut was not pressed within {} s",
                    monitor::CONFIRM_SECONDS
                )
            } else {
                format!("voice stop monitor handshake failed: {err}")
            }
        })?;
        match code[0] {
            b'W' if waiting_since.is_none() => {
                waiting_since = Some(Instant::now());
                let app_id = monitor::app_id(std::env::var("FREEFALL_APP_ID").ok());
                eprintln!("{}", monitor::confirm_prompt(&app_id));
                stream
                    .set_read_timeout(Some(Duration::from_secs(monitor::CONFIRM_SECONDS + 5)))
                    .map_err(|err| err.to_string())?;
            }
            b'R' => break,
            _ => return Err("invalid voice stop monitor reply".into()),
        }
    }
    if waiting_since.is_some() {
        eprintln!("stop shortcut confirmed");
    }
    stream.set_read_timeout(None).map_err(|err| err.to_string())?;
    thread::Builder::new()
        .name("voice-stop".into())
        .spawn(move || {
            // No further messages are needed. EOF or any unexpected data is a stop.
            let _ = stream.read(&mut [0]);
            let _ = tx.send(Signal::Stop);
        })
        .map_err(|err| err.to_string())?;
    Ok(())
}

/// Reject queued commands while another command owns the stop connection.
fn reject_pending(listener: &UnixListener) -> Result<(), String> {
    // Keep work per iteration bounded even if new connections continuously arrive.
    for _ in 0..128 {
        match listener.accept() {
            Ok((stream, _)) => drop(stream),
            Err(err) if err.kind() == io::ErrorKind::WouldBlock => return Ok(()),
            Err(err) => return Err(err.to_string()),
        }
    }
    Err("too many concurrent voice stop monitor connections".into())
}

fn poll_stop(rx: &Receiver<Signal>) -> Result<bool, String> {
    let mut stop = false;
    loop {
        match rx.try_recv() {
            Ok(Signal::Stop) => stop = true,
            Ok(Signal::User(_)) => (),
            Err(TryRecvError::Empty) => return Ok(stop),
            Err(TryRecvError::Disconnected) => return Err("voice stop portal disconnected".into()),
        }
    }
}

/// The portal stays subscribed across commands. A stop pressed while idle is
/// consumed here; it cannot become an event for a later unrelated command.
pub fn serve() -> Result<(), String> {
    let id = std::env::var(ID_ENV).map_err(|_| "missing voice stop monitor id")?;
    let listener = UnixListener::bind_addr(&address(&id)?).map_err(|err| err.to_string())?;
    let (tx, rx) = mpsc::channel();
    // Moving the single sender into the portal is also our liveness check.
    let mut portal = Some(tx);
    loop {
        if portal.is_none() {
            poll_stop(&rx)?;
        }
        let mut stream = match listener.accept() {
            Ok((stream, _)) => stream,
            Err(err) if err.kind() == io::ErrorKind::WouldBlock => {
                thread::sleep(IDLE_POLL);
                continue;
            }
            Err(err) => return Err(err.to_string()),
        };
        if authenticate(&stream).is_err() {
            continue;
        }
        stream
            .set_write_timeout(Some(CONNECT_TIMEOUT))
            .map_err(|err| err.to_string())?;
        if let Some(tx) = portal.take() {
            // Until the first authenticated request, accept blocks without polling.
            listener.set_nonblocking(true).map_err(|err| err.to_string())?;
            let mut prompt = Ok(());
            crate::portal_dbus::start_voice_shortcut_monitor(tx, || {
                prompt = stream.write_all(b"W");
            })?;
            prompt.map_err(|err| err.to_string())?;
        }
        reject_pending(&listener)?;
        if poll_stop(&rx)? {
            return Err("voice stop activated before command started".into());
        }
        stream.write_all(b"R").map_err(|err| err.to_string())?;
        stream.set_nonblocking(true).map_err(|err| err.to_string())?;
        loop {
            if poll_stop(&rx)? {
                // Closing the connection delivers Stop to the active command.
                return Ok(());
            }
            reject_pending(&listener)?;
            match stream.read(&mut [0]) {
                Ok(0) => break, // Normal completion of an acting command.
                Ok(_) => return Err("unexpected voice stop monitor message".into()),
                Err(err) if err.kind() == io::ErrorKind::WouldBlock => thread::sleep(POLL),
                Err(err) => return Err(err.to_string()),
            }
        }
    }
}
