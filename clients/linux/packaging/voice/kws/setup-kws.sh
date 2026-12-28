#!/usr/bin/bash
# Install reproducible local English wake-word runtime from a pinned model archive.
set -euo pipefail
umask 077
recipe_dir="$(cd "$(dirname "$0")" && pwd)"
wake_install="${FREEFALL_WAKE_HOME:-$HOME/.local/opt/freefall/wake}"
python_path="${FREEFALL_WAKE_PYTHON:-3.13}"
archive_name=sherpa-onnx-kws-zipformer-gigaspeech-3.3M-2024-01-01
archive_url="https://github.com/k2-fsa/sherpa-onnx/releases/download/kws-models/$archive_name.tar.bz2"
archive_hash=f170013b4716e41b62b9bfd809687c207cef798ef9bc6534d524e17af9b6561a
mkdir -p -- "$wake_install"
if [[ -e "$wake_install/model" || -L "$wake_install/model" || -e "$wake_install/venv" || -L "$wake_install/venv" ]]; then
  printf 'Existing wake installation at %s; choose a fresh FREEFALL_WAKE_HOME.\n' "$wake_install" >&2
  exit 1
fi
build_dir="$(mktemp -d "$wake_install/.kws-setup.XXXXXXXX")"
venv_identity=
model_identity=
completed=0
remove_reserved() {
  local path="$1" identity="$2"
  if [[ -n "$identity" && -d "$path" && ! -L "$path" ]]; then
    if [[ "$(stat -c '%d:%i' -- "$path")" == "$identity" ]]; then
      rm -rf -- "$path"
    fi
  fi
}
cleanup() {
  status=$?
  trap - EXIT
  if [[ "$completed" == 0 ]]; then
    # Remove only directories created by this installation. Leave any
    # existing directory or one substituted by another process untouched.
    remove_reserved "$wake_install/venv" "$venv_identity"
    remove_reserved "$wake_install/model" "$model_identity"
  fi
  rm -rf -- "$build_dir"
  exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
trap 'exit 129' HUP
curl --fail --location --retry 3 --output "$build_dir/kws.tar.bz2" "$archive_url"
printf '%s  %s\n' "$archive_hash" "$build_dir/kws.tar.bz2" | sha256sum --check
tar -xjf "$build_dir/kws.tar.bz2"     -C "$build_dir"     "$archive_name/bpe.model"     "$archive_name/tokens.txt"     "$archive_name/encoder-epoch-12-avg-2-chunk-16-left-64.onnx"     "$archive_name/decoder-epoch-12-avg-2-chunk-16-left-64.onnx"     "$archive_name/joiner-epoch-12-avg-2-chunk-16-left-64.onnx"
# Claim an absent destination atomically. The empty directory is ours;
# uv may populate it, and cleanup can safely identify it on partial failure.
mkdir -- "$wake_install/venv"
venv_identity="$(stat -c '%d:%i' -- "$wake_install/venv")"
uv venv --allow-existing --python "$python_path" "$wake_install/venv"
uv pip install --python "$wake_install/venv/bin/python" --requirement "$recipe_dir/requirements.txt"
mkdir "$build_dir/model"
cp -- "$build_dir/$archive_name/"{bpe.model,tokens.txt} "$build_dir/model/"
for role in encoder decoder joiner; do
  cp -- "$build_dir/$archive_name/$role-epoch-12-avg-2-chunk-16-left-64.onnx" \
    "$build_dir/model/$role.onnx"
done
"$wake_install/venv/bin/python" -I - "$build_dir/model" <<'PY'
from pathlib import Path
import sys
import sentencepiece

directory = Path(sys.argv[1])
processor = sentencepiece.SentencePieceProcessor(model_file=str(directory / "bpe.model"))
vocabulary = {line.rsplit(" ", 1)[0] for line in (directory / "tokens.txt").read_text().splitlines()}
phrases = ("FREEFALL", "FREE FALL", "HEY FREEFALL", "HEY FREE FALL")
lines = []
for phrase in phrases:
    pieces = processor.encode(phrase, out_type=str)
    if not all(piece in vocabulary for piece in pieces):
        raise ValueError(f"Unsupported keyword tokens for {phrase}")
    lines.append(" ".join(pieces) + " @FREEFALL")
(directory / "keywords.txt").write_text("\n".join(lines) + "\n")
PY
(cd "$build_dir/model" && sha256sum --check "$recipe_dir/model.sha256")
model_identity="$(stat -c '%d:%i' -- "$build_dir/model")"
mv --no-clobber -T -- "$build_dir/model" "$wake_install/model"
if [[ -e "$build_dir/model" ]]; then
  printf 'Model destination appeared during setup; leaving existing files untouched.\n' >&2
  exit 1
fi
completed=1
