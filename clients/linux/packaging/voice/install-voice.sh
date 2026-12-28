#!/usr/bin/bash
# Install the hands-free frontend alongside an existing Fedora deployment.
set -euo pipefail
umask 077

source_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
freefall_root="$HOME/.local/opt/freefall"
voice_dir="$freefall_root/gui/voice"
launcher="$HOME/.local/bin/freefall"
desktop="$HOME/.local/share/applications/ai.freefall.app.desktop"
unit="$HOME/.config/systemd/user/freefall-voice.service"
backup_root="${XDG_STATE_HOME:-$HOME/.local/state}/freefall/deployments"
service=freefall-voice.service

restore_path() {
    local snapshot=$1 destination=$2
    if [[ -e "$snapshot" || -L "$snapshot" ]]; then
        rm -rf -- "$destination"
        cp -a -- "$snapshot" "$destination"
    else
        rm -rf -- "$destination"
    fi
}

rollback() {
    local backup=$1
    if [[ ! -f "$backup/freefall-voice-backup" ]]; then
        printf 'Invalid Freefall deployment backup: %s\n' "$backup" >&2
        return 1
    fi
    systemctl --user disable --now "$service" || true
    restore_path "$backup/voice" "$voice_dir"
    restore_path "$backup/freefall" "$launcher"
    restore_path "$backup/ai.freefall.app.desktop" "$desktop"
    restore_path "$backup/freefall-voice.service" "$unit"
    systemctl --user daemon-reload
    if [[ $(cat "$backup/enabled") == yes ]]; then
        systemctl --user enable "$service"
    fi
    if [[ $(cat "$backup/active") == yes ]]; then
        systemctl --user start "$service"
    fi
}

if [[ ${1:-} == --rollback && $# == 2 ]]; then
    rollback "$2"
    exit
fi
if (( $# > 1 )) || [[ ${1:-} != "" && $1 != --activate ]]; then
    printf 'Usage: %s [--activate | --rollback BACKUP]\n' "$0" >&2
    exit 2
fi

for path in "$freefall_root/bin/freefall-linux" \
            "$freefall_root/venv/bin/python" \
            "$freefall_root/wake/venv/bin/python"; do
    if [[ ! -x "$path" ]]; then
        printf 'Missing existing Freefall runtime: %s\n' "$path" >&2
        exit 1
    fi
done
for name in freefall_voice overlay action calculator dictation local_actions hosted listener transcribe point wait_for_session \
            youtube youtube_channels youtube_lookup youtube_navigation youtube_view spotify media speech_names accent command_learning playlists understand preview app_goal \
            conversation personal_memory chat_history speaker speaker_setup memory_panel \
            session_tasks preferences ink gestures gesture_review visual_target desktop_turn native_view text_input \
            glyph_pointer glyph_launcher grounded draft_request; do
    [[ -s "$source_dir/$name.py" ]] || {
        printf 'Voice source missing: %s.py\n' "$name" >&2
        exit 1
    }
done
if [[ ! -s "$source_dir/FreefallGlyph.qml" ]]; then
    printf 'Voice source missing: FreefallGlyph.qml\n' >&2
    exit 1
fi
for name in encoder.onnx decoder.onnx joiner.onnx tokens.txt bpe.model keywords.txt; do
    [[ -s "$freefall_root/wake/model/$name" ]] || {
        printf 'Wake model missing: %s\n' "$name" >&2
        exit 1
    }
done

# Speaker personalization is optional. Verify a manually staged asset when present.
speaker_model="$freefall_root/wake/model/3dspeaker_speech_campplus_sv_en_voxceleb_16k.onnx"
if [[ -e "$speaker_model" || -L "$speaker_model" ]]; then
    if [[ ! -f "$speaker_model" || -L "$speaker_model" ]]; then
        printf 'Invalid optional speaker model: %s\n' "$speaker_model" >&2
        exit 1
    fi
    if ! printf '%s  %s\n' '98daf9bcf1c8abf3db374fec4c27a5eda7c58705bb3f180d057b085a72a88bb5' "$speaker_model" \
        | sha256sum --check --status; then
        printf 'Speaker model checksum mismatch: %s\n' "$speaker_model" >&2
        exit 1
    fi
fi

install -d -m 700 "$backup_root"
backup=$(mktemp -d "$backup_root/voice-XXXXXXXX")
printf 'Deployment backup: %s\n' "$backup"
for path in "$voice_dir" "$launcher" "$desktop" "$unit"; do
    if [[ -e "$path" || -L "$path" ]]; then
        cp -a -- "$path" "$backup/"
    fi
done
if systemctl --user is-enabled --quiet "$service"; then
    printf 'yes\n' > "$backup/enabled"
else
    printf 'no\n' > "$backup/enabled"
fi
if systemctl --user is-active --quiet "$service"; then
    printf 'yes\n' > "$backup/active"
else
    printf 'no\n' > "$backup/active"
fi
touch "$backup/freefall-voice-backup"

mkdir -p -- "$freefall_root/gui" "$(dirname "$launcher")" "$(dirname "$desktop")" "$(dirname "$unit")"
stage=$(mktemp -d "$freefall_root/gui/.voice-XXXXXXXX")
trap 'rm -rf -- "$stage"' EXIT
for file in "$source_dir"/*.py; do
    install -m 644 -- "$file" "$stage/"
done
install -m 644 -- "$source_dir/FreefallGlyph.qml" "$stage/"
if [[ -f "$source_dir/wayland/build.sh" ]]; then
    native_usage=$("$freefall_root/bin/freefall-linux" --help 2>&1 || true)
    if [[ "$native_usage" != *--review-view* ]]; then
        printf 'Wayland pointer helper requires a Freefall client with reviewed capture support.\n' >&2
    elif command -v "${CC:-cc}" >/dev/null && command -v pkg-config >/dev/null \
        && command -v wayland-scanner >/dev/null && pkg-config --exists wayland-client; then
        "$source_dir/wayland/build.sh" "$stage/freefall-gesture"
        [[ -x "$stage/freefall-gesture" ]]
        install -m 644 "$source_dir/wayland/wlr-virtual-pointer-unstable-v1.xml" \
            "$stage/freefall-gesture-protocol.xml"
    else
        printf 'Wayland pointer helper skipped. Its compiler and Wayland development tools are optional.\n' >&2
    fi
fi
# Literal text delivery is optional. The accessibility-only path remains
# available when the compositor or native build dependencies are unavailable.
if [[ -f "$source_dir/wayland/build-text.sh" ]]; then
    if command -v "${CC:-cc}" >/dev/null && command -v pkg-config >/dev/null \
        && command -v wayland-scanner >/dev/null && pkg-config --exists wayland-client glib-2.0; then
        "$source_dir/wayland/build-text.sh" "$stage/freefall-text"
        [[ -x "$stage/freefall-text" ]]
        install -m 644 "$source_dir/wayland/input-method-unstable-v2.xml" \
            "$stage/freefall-text-protocol.xml"
    else
        printf 'Wayland literal text helper skipped. Its compiler and development tools are optional.\n' >&2
    fi
fi
# Prepare the desktop file before replacing any installed files.
/usr/bin/python3 -I - "$source_dir/ai.freefall.app.desktop" "$launcher" "$stage/desktop" <<'PY'
import sys
from pathlib import Path

template, launcher, output = sys.argv[1:]
# Exec uses a quoted Desktop Entry argument, with %% for literal percent.
quoted = launcher.replace("\\", "\\\\\\\\").replace('"', '\\"').replace("`", "\\`").replace("$", "\\$").replace("%", "%%")
Path(output).write_text(Path(template).read_text().replace("@FREEFALL_BIN@", quoted))
PY
if [[ $(cat "$backup/active") == yes ]]; then
    systemctl --user stop "$service"
fi
rm -rf -- "$voice_dir"
mv -- "$stage" "$voice_dir"
install -m 644 -- "$voice_dir/desktop" "$desktop"
rm -- "$voice_dir/desktop"
install -m 755 -- "$source_dir/../freefall-fedora" "$launcher"
install -m 644 -- "$source_dir/freefall-voice.service" "$unit"
systemctl --user daemon-reload

if [[ ${1:-} == --activate ]]; then
    systemctl --user enable --now "$service"
fi
printf 'Rollback: %q --rollback %q\n' "$0" "$backup"
