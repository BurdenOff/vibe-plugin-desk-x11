#!/usr/bin/env bash
#
# test-x11.sh: run the X11 desk tests against a real X server.
#
#   bash scripts/test-x11.sh            # on this machine
#   bash scripts/test-x11.sh --docker   # in an Ubuntu 24.04 container
#
# It starts a fresh Xvfb on a free display and a private session D-Bus (for
# the AT-SPI accessibility bus), then runs:
#   1. the helper's Python unit tests (helper/test_desk_x11_helper.py);
#   2. src/__tests__/x11.test.ts, the common desk API driven through the SDK
#      desk guard against a real GTK window on that display;
#   3. src/__tests__/meta.x11.test.ts, the desk meta's app allow list
#      (vibe-plugin-desk safety layer) on top of the real backend;
#   4. src/__tests__/v3.x11.test.ts, the desk contract v3 actions (P2-05x);
#   5. src/__tests__/controls.x11.test.ts, the indicator, the person's input
#      and the kill hotkey (S-16567) on its own Xvnc (skipped without Xvnc).
# Extra arguments go to `bun test`.
#
# Packages (Ubuntu/Debian): xvfb tigervnc-standalone-server dbus at-spi2-core python3-xlib python3-gi
# gir1.2-atspi-2.0 gir1.2-gtk-3.0. CI installs the same set
# (.github/workflows/pr-check.yml, job `x11`); --docker uses
# scripts/x11-test.Dockerfile, which lists them too.

set -euo pipefail

ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)

if [ "${1:-}" = "--docker" ]; then
  shift
  BUN_BIN=$(command -v bun) || {
    echo "test-x11: bun is not on PATH" >&2
    exit 2
  }
  BUN_BIN=$(readlink -f "$BUN_BIN")
  docker build -q -t desk-x11-test:local -f "$ROOT/scripts/x11-test.Dockerfile" "$ROOT/scripts" >/dev/null
  exec docker run --rm --init \
    -u "$(id -u):$(id -g)" \
    -e HOME=/tmp \
    -v "$ROOT:/work" -w /work \
    -v "$BUN_BIN:/usr/local/bin/bun:ro" \
    desk-x11-test:local bash scripts/test-x11.sh "$@"
fi

missing=()
for cmd in Xvfb dbus-run-session python3 bun; do
  command -v "$cmd" >/dev/null 2>&1 || missing+=("$cmd")
done
if [ "${#missing[@]}" -gt 0 ]; then
  echo "test-x11: missing ${missing[*]}; install the packages listed in this script or use --docker" >&2
  exit 2
fi
if ! /usr/bin/env python3 -c 'import Xlib, gi; gi.require_version("Atspi", "2.0"); gi.require_version("Gtk", "3.0")' 2>/dev/null; then
  echo "test-x11: python3-xlib, python3-gi, gir1.2-atspi-2.0 or gir1.2-gtk-3.0 is missing; install them or use --docker" >&2
  exit 2
fi

WORK=$(mktemp -d "${TMPDIR:-/tmp}/desk-x11-test.XXXXXX")
XVFB_PID=""
cleanup() {
  if [ -n "$XVFB_PID" ]; then
    kill "$XVFB_PID" 2>/dev/null || true
    wait "$XVFB_PID" 2>/dev/null || true
  fi
  rm -rf "$WORK"
}
trap cleanup EXIT INT TERM

# -displayfd: Xvfb picks a free display and writes its number once it accepts
# connections.
mkfifo "$WORK/displayfd"
Xvfb -displayfd 3 -screen 0 1280x800x24 -nolisten tcp -noreset 3>"$WORK/displayfd" \
  >"$WORK/xvfb.log" 2>&1 &
XVFB_PID=$!
if ! read -r -t 20 DISPLAY_NUM <"$WORK/displayfd"; then
  echo "test-x11: Xvfb did not start" >&2
  cat "$WORK/xvfb.log" >&2 || true
  exit 1
fi
export DISPLAY=":${DISPLAY_NUM}"
echo "test-x11: Xvfb on ${DISPLAY}"

cd "$ROOT"
# The Python suite maps real windows only on this dedicated display.
DESK_X11_TEST_DISPLAY="$DISPLAY" python3 -m unittest discover -s helper -p 'test_*.py'

# A private session bus: the AT-SPI bus launcher is activated on it, and the
# GTK window and the helper both find the accessibility bus through it.
export DESK_X11_TEST_DISPLAY="$DISPLAY"
export NO_AT_BRIDGE=0
export GTK_A11Y=atspi
dbus-run-session -- bun test src/__tests__/x11.test.ts src/__tests__/meta.x11.test.ts src/__tests__/v3.x11.test.ts src/__tests__/controls.x11.test.ts --timeout 60000 "$@"
