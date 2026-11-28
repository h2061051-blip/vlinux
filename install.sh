#!/usr/bin/env bash
# Install vlinux into a stable location and expose a `vlinux` command.
# Idempotent. No packages, no daemon, no network.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC="$HERE/skills/vlinux/scripts/vlinux.py"
DEST_DIR="${VLINUX_INSTALL_DIR:-$HOME/.local/share/vlinux}"
BIN_DIR="${VLINUX_BIN_DIR:-$HOME/.local/bin}"

[ -f "$SRC" ] || { echo "install: vlinux.py not found at $SRC" >&2; exit 1; }

mkdir -p "$DEST_DIR" "$BIN_DIR"
install -m 0755 "$SRC" "$DEST_DIR/vlinux.py"
cat > "$BIN_DIR/vlinux" <<SH
#!/usr/bin/env bash
exec python3 "$DEST_DIR/vlinux.py" "\$@"
SH
chmod 0755 "$BIN_DIR/vlinux"

case ":$PATH:" in
  *":$BIN_DIR:"*) ;;
  *) echo "install: add $BIN_DIR to PATH, e.g. export PATH=\"$BIN_DIR:\$PATH\"" ;;
esac

echo "install: vlinux -> $BIN_DIR/vlinux"
echo "install: next: vlinux doctor && vlinux init"
