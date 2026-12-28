import QtQuick
import Quickshell.Io

// Mount as a child of the existing Glyph Launcher's contentItem.
Item {
    id: bridge
    required property var launcher
    anchors.fill: parent
    z: 1000

    property bool engaged: false
    property bool interrupted: false
    property bool writing: false
    property bool wasReady: false
    property string expected: ""
    property Item field: null
    property int markerX: -1
    property int markerY: -1
    readonly property int appendLimit: 8

    function enqueue(pending, parentItem) {
        for (let i = parentItem.children.length - 1; i >= 0; --i)
            pending.push(parentItem.children[i]);
    }

    function textInput() {
        const pending = [];
        enqueue(pending, launcher.contentItem);
        for (let seen = 0; pending.length && seen < 4096; ++seen) {
            const item = pending.pop();
            if (item === bridge || !item.visible) continue;
            if (typeof item.insert === "function" && typeof item.cursorPosition === "number"
                    && typeof item.selectionStart === "number" && item.activeFocus && !item.readOnly)
                return item;
            enqueue(pending, item);
        }
        return null;
    }

    function inside(inner, outer) {
        return inner[0] >= outer[0] - 0.5 && inner[1] >= outer[1] - 0.5
            && inner[0] + inner[2] <= outer[0] + outer[2] + 0.5
            && inner[1] + inner[3] <= outer[1] + outer[3] + 0.5;
    }

    function bounds(item) {
        const area = launcher.contentItem;
        const rect = item.mapToItem(area, Qt.rect(0, 0, item.width, item.height));
        const dims = [rect.x, rect.y, rect.width, rect.height];
        if (!dims.every(Number.isFinite) || rect.width < 1 || rect.height < 1
                || !inside(dims, [0, 0, area.width, area.height]))
            return null;
        for (let outer = item.parent; outer && outer !== area; outer = outer.parent) {
            if (!outer.visible || outer.opacity <= 0) return null;
            if (!outer.clip) continue;
            const clip = outer.mapToItem(area, Qt.rect(0, 0, outer.width, outer.height));
            if (!inside(dims, [clip.x, clip.y, clip.width, clip.height])) return null;
        }
        return dims;
    }

    function discs() {
        const results = [];
        const pending = [];
        enqueue(pending, launcher.contentItem);
        for (let seen = 0; pending.length && seen < 4096; ++seen) {
            const item = pending.pop();
            if (item === bridge || !item.visible || item.opacity <= 0) continue;
            const entry = item.modelData;
            // The Glyph Cell exposes its app and whether it is near the viewport.
            if (item.near === true && entry
                    && typeof entry.id === "string" && entry.id.length > 0 && entry.id.length <= 180
                    && typeof entry.name === "string" && entry.name.length > 0 && entry.name.length <= 200) {
                let disc = null;
                for (let i = 0; i < item.children.length; ++i) {
                    const child = item.children[i];
                    if (!child.visible || child.width !== 88 || child.height !== 88 || child.radius !== 44)
                        continue;
                    if (disc) return [];
                    disc = child;
                }
                const rect = disc && bounds(disc);
                if (rect) results.push({ id: entry.id, name: entry.name, rect: rect });
                continue;
            }
            enqueue(pending, item);
        }
        return pending.length || results.length > 80 ? [] : results;
    }

    function interrupt() {
        if (engaged && !writing) {
            interrupted = true;
            markerX = -1;
            markerY = -1;
        }
    }

    function ready() {
        // Field and result coordinates are still moving until the last animation frame.
        if (!engaged || interrupted || !launcher.shown || !launcher.visible || launcher.t !== 1
                || launcher.mode !== 0) return false;
        if (!field) field = textInput();
        const usable = field && field.activeFocus && field.text === expected && launcher.query === expected
            && !field.inputMethodComposing && field.cursorPosition === expected.length
            && field.selectionStart === field.selectionEnd && bounds(field);
        if (!usable && wasReady) interrupt();
        if (usable) wasReady = true;
        return Boolean(usable);
    }

    function snapshot() {
        if (!engaged) return JSON.stringify({ shown: Boolean(launcher.shown), engaged: false });
        const settled = ready();
        return JSON.stringify({
            shown: Boolean(launcher.shown),
            engaged: true,
            ready: settled,
            query: settled ? field.text : "",
            caret: settled ? field.cursorPosition : -1,
            appendLimit: bridge.appendLimit,
            field: settled ? bounds(field) : [],
            width: launcher.contentItem.width,
            height: launcher.contentItem.height,
            results: settled && expected.trim() ? discs() : [],
            interrupted: interrupted
        });
    }

    function clear() {
        const close = engaged && !interrupted && launcher.shown && launcher.mode === 0
            && launcher.query === expected && (!wasReady || ready());
        engaged = false;
        lease.stop();
        field = null;
        markerX = -1;
        markerY = -1;
        if (close) launcher.close();
        return snapshot();
    }

    Timer { id: lease; interval: 20000; onTriggered: bridge.clear() }

    Connections {
        target: bridge.engaged ? bridge.launcher : null
        function onModeChanged() { bridge.interrupt(); }
        function onSelChanged() { bridge.interrupt(); }
        function onShownChanged() { if (!bridge.launcher.shown) bridge.interrupt(); }
        function onQueryChanged() {
            if (bridge.launcher.query !== bridge.expected) bridge.interrupt();
        }
    }

    Connections {
        target: bridge.field
        ignoreUnknownSignals: true
        function onTextEdited() { bridge.interrupt(); }
        function onSelectionStartChanged() { bridge.interrupt(); }
        function onSelectionEndChanged() { bridge.interrupt(); }
        function onCursorPositionChanged() { bridge.interrupt(); }
        function onActiveFocusChanged() { if (!bridge.field.activeFocus) bridge.interrupt(); }
        function onInputMethodComposingChanged() { if (bridge.field.inputMethodComposing) bridge.interrupt(); }
    }

    IpcHandler {
        target: "freefallGlyph"

        function inspect(): string { return bridge.snapshot(); }

        function begin(): string {
            if (bridge.engaged || bridge.launcher.shown || bridge.launcher.visible || bridge.launcher.t > 0)
                return JSON.stringify({ ok: false, reason: "launcher already open" });
            bridge.interrupted = false;
            bridge.wasReady = false;
            bridge.expected = "";
            bridge.engaged = true;
            bridge.writing = true;
            try {
                bridge.launcher.open();
            } finally {
                bridge.writing = false;
            }
            lease.restart();
            return bridge.snapshot();
        }

        function append(prefix: string, chunk: string): string {
            if (!bridge.ready() || prefix !== bridge.expected || prefix.length + chunk.length > 64
                    || chunk.length < 1 || chunk.length > bridge.appendLimit || /[^A-Za-z0-9 ._+&()'-]/.test(chunk))
                return JSON.stringify({ ok: false, reason: "field or prefix changed" });
            bridge.writing = true;
            try {
                bridge.expected = prefix + chunk;
                bridge.field.insert(prefix.length, chunk);
                bridge.field.cursorPosition = bridge.expected.length;
            } finally {
                bridge.writing = false;
            }
            return bridge.snapshot();
        }

        function mark(x: int, y: int): string {
            if (!bridge.ready() || x < 0 || y < 0 || x >= bridge.width || y >= bridge.height)
                return JSON.stringify({ ok: false, reason: "pointer outside the active launcher" });
            bridge.markerX = x;
            bridge.markerY = y;
            return JSON.stringify({ ok: true });
        }

        function release(): string { return bridge.clear(); }
    }

    // Purely visual. Glyph's own TapHandler handles a real click.
    Rectangle {
        visible: bridge.engaged && !bridge.interrupted && bridge.markerX >= 0
        x: bridge.markerX - width / 2
        y: bridge.markerY - height / 2
        width: 19
        height: 19
        radius: 10
        color: "transparent"
        border { color: "#9ce4dd"; width: 2 }

        Rectangle {
            width: 5
            height: 5
            radius: 3
            x: 14
            y: 14
            color: "#f1faf9"
            border.color: "#101818"
        }
    }
}
