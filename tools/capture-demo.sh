#!/usr/bin/env bash
# Run inside WSL/Linux from any directory. All generated files stay in the repo.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
if [[ $# -gt 1 || ( $# -eq 1 && "$1" != --screenshots-only ) ]]; then
    echo "Usage: bash tools/capture-demo.sh [--screenshots-only]" >&2
    exit 1
fi

for tool in uv curl tar gzip; do
    command -v "$tool" >/dev/null || { echo "Missing capture tool: $tool" >&2; exit 1; }
done

export UV_PROJECT_ENVIRONMENT=.venv-demo
export UV_CACHE_DIR=.demo-cache/uv
uv sync --frozen --no-dev --python 3.14
mkdir -p .demo-cache/bin .demo-cache/fonts .demo-cache/screenshots .demo-cache/outlined docs/images

# Pin the renderer and font. Cache them locally rather than installing globally.
arch=$(uname -m)
case "$arch" in
    x86_64|aarch64) ;;
    *) echo "Unsupported agg binary architecture: $arch" >&2; exit 1 ;;
esac
agg=.demo-cache/bin/agg
recorder=.demo-cache/bin/asciinema
renderer=.demo-cache/bin/resvg
outliner=.demo-cache/bin/usvg
font=.demo-cache/fonts/FiraCodeNerdFont-Regular.ttf
if [[ ! -x "$recorder" ]]; then
    curl -fL "https://github.com/asciinema/asciinema/releases/download/v3.2.1/asciinema-${arch}-unknown-linux-gnu" -o "$recorder"
    chmod +x "$recorder"
fi
if [[ ! -x "$agg" ]]; then
    curl -fL "https://github.com/asciinema/agg/releases/download/v1.9.0/agg-${arch}-unknown-linux-gnu" -o "$agg"
    chmod +x "$agg"
fi
if [[ ! -x "$renderer" ]]; then
    curl -fL "https://github.com/linebender/resvg/releases/download/v0.51.0/resvg-linux-${arch}.tar.gz" \
        -o .demo-cache/resvg.tar.gz
    tar -xzf .demo-cache/resvg.tar.gz -C .demo-cache/bin resvg
fi
if [[ ! -x "$outliner" ]]; then
    curl -fL "https://github.com/linebender/resvg/releases/download/v0.51.0/usvg-linux-${arch}.tar.gz" \
        -o .demo-cache/usvg.tar.gz
    tar -xzf .demo-cache/usvg.tar.gz -C .demo-cache/bin usvg
fi
if [[ ! -f "$font" ]]; then
    curl -fL https://raw.githubusercontent.com/ryanoasis/nerd-fonts/v3.4.0/patched-fonts/FiraCode/Regular/FiraCodeNerdFont-Regular.ttf \
        -o "$font"
fi

if [[ "${1:-}" == --screenshots-only ]]; then
    .venv-demo/bin/python -m tools.demo --screenshots .demo-cache/screenshots
else
    # Explicit output path and environment allowlist; no upload or shell profile recording.
    "$recorder" rec --headless --return --overwrite --output-format asciicast-v2 \
        --window-size 132x42 --capture-env TERM --title AWS-SSH-fictional-demo \
        -c '.venv-demo/bin/python -m tools.demo --tour --screenshots .demo-cache/screenshots' .demo-cache/untrimmed.cast

    .venv-demo/bin/python -m tools.prepare_demo_cast .demo-cache/untrimmed.cast docs/images/demo.cast
    gzip -n -c docs/images/demo.cast > docs/images/demo.cast.gz
    "$agg" --font-dir .demo-cache/fonts --font-family 'FiraCode Nerd Font' --font-size 14 \
        --fps-cap 10 --idle-time-limit 5 --last-frame-duration 3 docs/images/demo.cast docs/images/demo.gif
fi

for name in overview context-menu custom-ssh save-options emr; do
    # Outlined glyphs are portable even in SVG viewers that cannot load fonts.
    "$outliner" --skip-system-fonts --use-font-file "$font" --stylesheet tools/demo-font.css \
        --monospace-family 'FiraCode Nerd Font' --font-family 'FiraCode Nerd Font' \
        --coordinates-precision 3 --transforms-precision 3 --indent none \
        ".demo-cache/screenshots/$name.svg" ".demo-cache/outlined/$name.svg"
    uv tool run --from scour==0.38.2 scour --enable-id-stripping --shorten-ids \
        --strip-xml-prolog --no-line-breaks \
        -i ".demo-cache/outlined/$name.svg" -o "docs/images/$name.svg"
    "$renderer" --skip-system-fonts "docs/images/$name.svg" "docs/images/$name.png"
done
echo 'Captures saved to docs/images. Nothing was uploaded.'
