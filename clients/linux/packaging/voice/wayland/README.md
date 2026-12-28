# Freefall Wayland pointer helper

Build with Bash, a C compiler, pkg-config, wayland-scanner and the Wayland client development package. Pass an absolute destination inside the installation staging directory to `./build.sh`. The helper reads commands on stdin and writes acknowledgements on stdout. The parent process owns user consent, screen capture, focus checks and visual verification.

- `freefall-gesture --probe` only reads the Wayland registry. It writes `pointer=2` when the compositor advertises version 2 or later of the virtual pointer protocol. Binding and dispatch can still fail.
- `freefall-gesture --pointer OUTPUT WIDTH HEIGHT` selects exactly one named output. The parent supplies logical dimensions and output-local integer coordinates based on its verified current layout. The helper writes `ready` after the compositor acknowledges setup.
- Commands are `move X Y`, `click`, `down`, `up`, `scroll DETENTS` and `quit`. Scroll is vertical, with positive values going down. Replies are `ok` after a compositor round trip or `error` followed by process exit. Compositor acknowledgement alone cannot establish an application outcome.

The helper quits on stale output metadata, timeout, EOF, SIGTERM or parent death. It sends a release for a held button when the Wayland connection allows it, and disconnects to destroy the virtual device. The process supports the left pointer button and contains no keyboard transport.

The unmodified protocol XML is from the [wlroots protocol repository](https://github.com/swaywm/wlr-protocols/blob/master/unstable/wlr-virtual-pointer-unstable-v1.xml). Its MIT license notice is inside the XML. Generated bindings are built into a temporary directory and excluded from source control.
