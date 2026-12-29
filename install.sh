#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

usage() {
  cat << 'EOF'
Usage: ./install.sh [OP25_APPS_DIR]

Copies LinScan-OP25 (linscan_op25.py and linscan_op25_audio.py) into your
Boatbod OP25 gr-op25_repeater/apps/ directory without overwriting OP25's
own files (such as README.md or multi_rx.py).

If OP25_APPS_DIR is omitted, checks common locations:
  ~/op25/op25/gr-op25_repeater/apps
  ~/Radio_Projects/op25/op25/gr-op25_repeater/apps
  /opt/op25/op25/gr-op25_repeater/apps
EOF
}

if [[ "${1:-}" == "-h" || "${1:-}" == "--help" ]]; then
  usage
  exit 0
fi

TARGET="${1:-}"
if [[ -z "$TARGET" ]]; then
  for cand in \
    "$HOME/op25/op25/gr-op25_repeater/apps" \
    "$HOME/Radio_Projects/op25/op25/gr-op25_repeater/apps" \
    "/opt/op25/op25/gr-op25_repeater/apps"; do
    if [[ -f "$cand/multi_rx.py" ]]; then
      TARGET="$cand"
      break
    fi
  done
fi

if [[ -z "$TARGET" || ! -f "$TARGET/multi_rx.py" ]]; then
  echo "ERROR: Could not find Boatbod OP25 'multi_rx.py'." >&2
  echo "Install Boatbod OP25 first (https://github.com/boatbod/op25), then run:" >&2
  echo "  ./install.sh /path/to/op25/op25/gr-op25_repeater/apps" >&2
  exit 1
fi

echo "Installing LinScan-OP25 into: $TARGET"
cp -f "$REPO_DIR/linscan_op25.py" "$REPO_DIR/linscan_op25_audio.py" "$TARGET/"
chmod +x "$TARGET/linscan_op25.py" "$TARGET/linscan_op25_audio.py"

for pair in \
  "config.example.json:config.example.json" \
  "talkgroups.example.tsv:talkgroups.example.tsv" \
  "rids.example.tsv:rids.example.tsv"; do
  src="${pair%%:*}"
  dst="${pair##*:}"
  if [[ ! -f "$TARGET/$dst" ]]; then
    cp "$REPO_DIR/$src" "$TARGET/$dst"
  fi
done

echo ""
echo "Done! Next steps:"
echo "  cd \"$TARGET\""
echo "  ./linscan_op25.py --test your_op25_config.json"
echo "  ./linscan_op25.py your_op25_config.json"
echo ""
echo "Note: Make sure your OP25 JSON config has an HTTP terminal enabled, e.g.:"
echo '  "terminal_type": "http:127.0.0.1:8081"'
