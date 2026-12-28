#!/usr/bin/bash
set -euo pipefail
if [[ $# != 1 || $1 != /* ]]; then
    printf 'Usage: %s /absolute/staging/path/freefall-gesture\n' "$0" >&2
    exit 2
fi
source_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
stage=$(mktemp -d)
trap 'rm -rf -- "$stage"' EXIT
output=$1
xml="$source_dir/wlr-virtual-pointer-unstable-v1.xml"
wayland-scanner client-header "$xml" "$stage/virtual-pointer.h"
wayland-scanner private-code "$xml" "$stage/virtual-pointer.c"
read -r -a flags <<< "$(pkg-config --cflags --libs wayland-client)"
"${CC:-cc}" -std=c11 -O2 -Wall -Wextra -Werror -D_FORTIFY_SOURCE=3 \
    -fstack-protector-strong -fPIE -pie -Wl,-z,relro,-z,now \
    -I"$stage" "$source_dir/pointer.c" "$stage/virtual-pointer.c" "${flags[@]}" \
    -o "$stage/freefall-gesture"
install -m 0755 "$stage/freefall-gesture" "$output"
