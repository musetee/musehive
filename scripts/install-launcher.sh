#!/bin/sh
# Install the `musehive` launcher into ~/.local/bin (or $MUSEHIVE_BIN_DIR).
# The launcher is a thin POSIX sh script that execs this checkout's wizard.py.
# Idempotent: the launcher file is replaced only when its content would change.
# Works on Linux, WSL and macOS. No third-party dependencies.
set -eu

MUSEHIVE_HOME=${MUSEHIVE_HOME:-$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd)}
BIN_DIR=${MUSEHIVE_BIN_DIR:-"$HOME/.local/bin"}
LAUNCHER=$BIN_DIR/musehive

[ -f "$MUSEHIVE_HOME/wizard.py" ] || {
    echo "install-launcher: wizard.py not found in $MUSEHIVE_HOME" >&2
    exit 1
}
[ ! -d "$LAUNCHER" ] || {
    echo "install-launcher: $LAUNCHER is a directory - refusing to overwrite it" >&2
    exit 1
}
mkdir -p "$BIN_DIR"

# Unique temp file inside the target dir: no fixed name to pre-create or
# pre-link, and the final mv is an atomic rename on the same filesystem.
tmp=$(mktemp "$BIN_DIR/.musehive.tmp.XXXXXX")
trap 'rm -f "$tmp"' EXIT
# The path is embedded single-quoted (' -> '\''), so spaces, $, ` and "
# in a checkout path can never be re-expanded or split when the launcher runs.
quoted=$(printf '%s' "$MUSEHIVE_HOME/wizard.py" | sed "s/'/'\\\\''/g")
{
    printf '%s\n' '#!/bin/sh'
    printf '%s\n' '# musehive - start the hive console. Installed by scripts/install-launcher.sh.'
    printf '%s\n' "exec python3 '$quoted' \"\$@\""
} > "$tmp"
chmod 755 "$tmp"

if [ -f "$LAUNCHER" ] && cmp -s "$tmp" "$LAUNCHER"; then
    if [ -x "$LAUNCHER" ]; then
        echo "musehive launcher already up to date: $LAUNCHER"
    else
        chmod 755 "$LAUNCHER"
        echo "restored exec permission on $LAUNCHER"
    fi
else
    mv -f "$tmp" "$LAUNCHER"
    echo "installed $LAUNCHER -> $MUSEHIVE_HOME/wizard.py"
fi

case :$PATH: in
    *":$BIN_DIR:"*) ;;
    *) echo "note: add $BIN_DIR to your PATH to run 'musehive' from anywhere" ;;
esac
