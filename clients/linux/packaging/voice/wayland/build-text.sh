#!/usr/bin/bash
set -euo pipefail
if [[ $# != 1 || $1 != /* ]]; then
    printf 'Usage: %s /absolute/staging/path/freefall-text\n' "$0" >&2
    exit 2
fi
source_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
stage=$(mktemp -d)
trap 'rm -rf -- "$stage"' EXIT
# Unmodified MIT protocol from Hyprland commit 8bcccf9f0f0f69986e315d4288dfdbf119dd19db.
xml="$source_dir/input-method-unstable-v2.xml"
wayland-scanner client-header "$xml" "$stage/input-method.h"
wayland-scanner private-code "$xml" "$stage/input-method.c"
flags=$(pkg-config --cflags --libs wayland-client glib-2.0)
read -r -a flags <<< "$flags"
"${CC:-cc}" -std=c11 -O2 -Wall -Wextra -Werror -D_FORTIFY_SOURCE=3 \
    -fstack-protector-strong -fPIE -pie -Wl,-z,relro,-z,now \
    -I"$stage" "$source_dir/freefall-text.c" "$stage/input-method.c" "${flags[@]}" \
    -o "$stage/freefall-text"
install -m 0755 "$stage/freefall-text" "$1"
