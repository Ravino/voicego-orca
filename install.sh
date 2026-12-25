#!/bin/sh
# install.sh — one-line installer for voicego-orca (Orca speech-server plugin).
#
# Usage:
#   curl -fsSL https://raw.githubusercontent.com/Ravino/voicego-orca/main/install.sh | sh
#   ./install.sh                  # from a git checkout: installs this tree
#   ./install.sh --version v0.1.0 # download and install a tag/ref from GitHub
#   ./install.sh --no-enable      # install the package, skip Orca registration
#   ./install.sh --uninstall      # unregister from Orca and pip-uninstall
#
# The installer never restarts Orca; run `orca --replace` yourself when ready.
#
# Environment:
#   VOICEGO_ORCA_BASE_URL  GitHub repository base URL for --version/piped mode
#                          (default: https://github.com/Ravino/voicego-orca)
#   TMPDIR                 temporary directory root for the downloaded source
#
# Requires: POSIX sh, python3 >= 3.10 with pip, and for remote installs curl+tar.
# Runtime dependencies (provided by the distro / Orca): python3-speechd,
# python3-gi, and Orca >= 48.1.
set -eu
umask 022

DEFAULT_BASE_URL="https://github.com/Ravino/voicego-orca"
BASE_URL="${VOICEGO_ORCA_BASE_URL:-$DEFAULT_BASE_URL}"
REF="main"
REF_EXPLICIT=0
DO_ENABLE=1
DO_UNINSTALL=0
TMPDIR_CREATED=""

usage() {
    cat <<'USAGE'
voicego-orca installer

Usage:
  curl -fsSL https://raw.githubusercontent.com/Ravino/voicego-orca/main/install.sh | sh
  ./install.sh [OPTIONS]

Options:
  --version REF     install a GitHub tag/branch/commit (default: main);
                    in a checkout this downloads REF instead of the local tree
  --no-enable       install the Python package only; do not edit
                    ~/.local/share/orca/orca-customizations.py
  --uninstall       run `voicego-orca disable` (restores Orca's hook file)
                    and `pip uninstall voicego-orca`
  -h, --help        show this help

Environment:
  VOICEGO_ORCA_BASE_URL  repository base URL for remote downloads
                         (default: https://github.com/Ravino/voicego-orca)
  TMPDIR                 temp directory for downloaded source

After installing, restart Orca when convenient:  orca --replace
Registration is idempotent and backed up by `voicego-orca enable`.
USAGE
}

die() {
    echo "install.sh: error: $*" >&2
    exit 1
}

info() {
    echo "install.sh: $*"
}

cleanup() {
    if [ -n "$TMPDIR_CREATED" ] && [ -d "$TMPDIR_CREATED" ]; then
        rm -rf "$TMPDIR_CREATED"
    fi
}
trap cleanup EXIT HUP INT TERM

# ---- argument parsing -------------------------------------------------
while [ $# -gt 0 ]; do
    case "$1" in
        -h|--help)
            usage
            exit 0
            ;;
        --no-enable)
            DO_ENABLE=0
            ;;
        --uninstall)
            DO_UNINSTALL=1
            ;;
        --version)
            [ $# -ge 2 ] || die "--version requires a tag or ref"
            REF="$2"
            REF_EXPLICIT=1
            shift
            ;;
        --version=*)
            REF="${1#--version=}"
            [ -n "$REF" ] || die "--version requires a tag or ref"
            REF_EXPLICIT=1
            ;;
        --)
            shift
            break
            ;;
        *)
            die "unknown option: $1 (use --help)"
            ;;
    esac
    shift
done
[ $# -eq 0 ] || die "unexpected argument: $1"

# ---- prerequisites ----------------------------------------------------
command -v python3 >/dev/null 2>&1 || die \
    "python3 not found — install Python >= 3.10 (e.g. sudo apt install python3)"

if ! python3 -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)' 2>/dev/null; then
    v=$(python3 -c 'import sys; print("%d.%d" % sys.version_info[:2])' 2>/dev/null || echo "unknown")
    die "Python >= 3.10 is required (found $v)"
fi

if ! python3 -m pip --version >/dev/null 2>&1; then
    die "pip is missing for python3 — install it (e.g. sudo apt install python3-pip)"
fi

PEP668_FLAG=""
if python3 -c 'import os, sysconfig; raise SystemExit(0 if os.path.exists(os.path.join(sysconfig.get_path("stdlib"), "EXTERNALLY-MANAGED")) else 1)' 2>/dev/null; then
    if python3 -m pip install --help 2>/dev/null | grep -q -- '--break-system-packages'; then
        PEP668_FLAG="--break-system-packages"
    fi
fi

find_cli() {
    user_base=$(python3 -m site --user-base 2>/dev/null || true)
    if [ -n "$user_base" ] && [ -x "$user_base/bin/voicego-orca" ]; then
        printf '%s\n' "$user_base/bin/voicego-orca"
        return 0
    fi
    if command -v voicego-orca >/dev/null 2>&1; then
        command -v voicego-orca
        return 0
    fi
    if python3 -c 'import voicego_orca.cli' >/dev/null 2>&1; then
        printf '%s\n' "python3 -m voicego_orca.cli"
        return 0
    fi
    return 1
}

# ---- uninstall --------------------------------------------------------
if [ "$DO_UNINSTALL" -eq 1 ]; then
    if cli=$(find_cli); then
        info "unregistering from Orca via: $cli disable"
        # shellcheck disable=SC2086
        $cli disable || die "voicego-orca disable failed"
    else
        info "voicego-orca CLI not found; skipping Orca unregistration"
    fi
    if python3 -m pip show voicego-orca >/dev/null 2>&1; then
        info "uninstalling Python package voicego-orca"
        # shellcheck disable=SC2086
        python3 -m pip uninstall -y $PEP668_FLAG voicego-orca \
            || die "pip uninstall voicego-orca failed"
    else
        info "voicego-orca package is not installed via pip; nothing to uninstall"
    fi
    info "done. Restart Orca when convenient: orca --replace"
    exit 0
fi

# ---- runtime dependency check ----------------------------------------
if ! python3 -c 'import speechd' >/dev/null 2>&1; then
    die "python3-speechd (module 'speechd') is missing — install it first: sudo apt install python3-speechd"
fi
if ! python3 -c 'import gi; gi.require_version("GLib", "2.0")' >/dev/null 2>&1; then
    die "python3-gi (PyGObject) is missing — install it first: sudo apt install python3-gi"
fi

# ---- resolve source tree ---------------------------------------------
SCRIPT_DIR=""
case "$0" in
    */*)
        if [ -f "$0" ]; then
            SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
        fi
        ;;
    *)
        if [ -f "./$0" ]; then
            SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "./$0")" && pwd)
        fi
        ;;
esac

SOURCE_DIR=""
if [ "$REF_EXPLICIT" -eq 0 ] && [ -n "$SCRIPT_DIR" ] \
   && [ -f "$SCRIPT_DIR/pyproject.toml" ] && [ -d "$SCRIPT_DIR/voicego_orca" ]; then
    SOURCE_DIR="$SCRIPT_DIR"
    info "using local checkout: $SOURCE_DIR"
else
    command -v curl >/dev/null 2>&1 || die "curl not found — required for remote install"
    command -v tar >/dev/null 2>&1 || die "tar not found — required for remote install"
    TMPDIR_CREATED=$(mktemp -d "${TMPDIR:-/tmp}/voicego-orca-install.XXXXXX") \
        || die "cannot create temporary directory"
    archive="$TMPDIR_CREATED/source.tar.gz"
    url="$BASE_URL/archive/$REF.tar.gz"
    info "downloading $url"
    curl -fsSL "$url" -o "$archive" \
        || die "download failed: $url"
    tar -xzf "$archive" -C "$TMPDIR_CREATED" \
        || die "cannot extract $archive"
    for d in "$TMPDIR_CREATED"/*; do
        if [ -d "$d" ] && [ -f "$d/pyproject.toml" ] && [ -d "$d/voicego_orca" ]; then
            SOURCE_DIR="$d"
            break
        fi
    done
    [ -n "$SOURCE_DIR" ] || die "downloaded archive does not contain a voicego-orca source tree"
fi

# ---- pip install ------------------------------------------------------
if [ -n "$PEP668_FLAG" ]; then
    info "Python is externally managed (PEP 668); installing to ~/.local with --break-system-packages"
fi

info "installing voicego_orca from $SOURCE_DIR"
# shellcheck disable=SC2086
python3 -m pip install --user --upgrade $PEP668_FLAG \
    --disable-pip-version-check "$SOURCE_DIR" \
    || die "pip install failed"

# ---- register with Orca ----------------------------------------------
if [ "$DO_ENABLE" -eq 1 ]; then
    cli=$(find_cli) || die "installed voicego-orca command not found"
    info "registering plugin with Orca via: $cli enable"
    # shellcheck disable=SC2086
    $cli enable || die "voicego-orca enable failed"
else
    info "skipping Orca registration (--no-enable); later run: voicego-orca enable"
fi

info "done. Restart Orca when convenient: orca --replace"
