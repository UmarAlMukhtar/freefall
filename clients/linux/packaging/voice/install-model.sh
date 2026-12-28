#!/usr/bin/bash
# Install the service for a previously staged and verified local model bundle.
set -euo pipefail
umask 077
source_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
root="$HOME/.local/opt/freefall/local"
unit_dir="$HOME/.config/systemd/user"
config_dir="$HOME/.config/freefall"
if [[ $# != 0 ]]; then
    printf 'Usage: install-model.sh\n' >&2
    exit 2
fi
test -x "$root/runtime/llama-server"
cd -- "$root/models"
sha256sum --check <<'HASHES'
089d75c52f4b7ffc56ba998ffc50aae89fcafc755f9e7208aacca281dca6c2ae  Qwen3VL-2B-Instruct-Q4_K_M.gguf
f9a68fabba69c3b81e153367b2c7521030b0fa8bb0de400c9599c8e6725f9c82  mmproj-Qwen3VL-2B-Instruct-Q8_0.gguf
HASHES
install -d -m 700 "$unit_dir" "$config_dir"
install -m 644 "$source_dir/freefall-model.service" "$unit_dir/freefall-model.service"
if [[ ! -e "$config_dir/backend.env" && ! -L "$config_dir/backend.env" ]]; then
    (set -o noclobber; printf 'FREEFALL_ASSISTANT_BACKEND=local\n' > "$config_dir/backend.env")
fi
systemctl --user daemon-reload
printf 'Local model service installed. Run freefall backend local to select it.\n'
