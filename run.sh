#!/usr/bin/env bash
# ============================================================================
# Universal File Converter - Linux One-Click Launcher
# Detects Python 3.12+, sets up .venv, checks X11/Wayland & Qt libs, launches GUI.
# ============================================================================

set -Eeuo pipefail

# Resolve script directory even when invoked via symlink
SOURCE_PATH="${BASH_SOURCE[0]}"
while [[ -L "$SOURCE_PATH" ]]; do
    DIR="$(cd -P "$(dirname "$SOURCE_PATH")" && pwd)"
    SOURCE_PATH="$(readlink "$SOURCE_PATH")"
    [[ "$SOURCE_PATH" != /* ]] && SOURCE_PATH="$DIR/$SOURCE_PATH"
done
REPO_DIR="$(cd -P "$(dirname "$SOURCE_PATH")" && pwd)"
cd "$REPO_DIR"

APP_TITLE="Universal File Converter"
VENV_DIR="$REPO_DIR/.venv"
VENV_PY="$VENV_DIR/bin/python"
REQ_FILE="$REPO_DIR/requirements.txt"
STAMP_FILE="$VENV_DIR/.deps_stamp"

log_info()  { printf '[%s] %s\n' "$APP_TITLE" "$*"; }
log_warn()  { printf '[%s][WARN] %s\n' "$APP_TITLE" "$*" >&2; }
log_error() { printf '[%s][ERROR] %s\n' "$APP_TITLE" "$*" >&2; }

on_error() {
    local code=$?
    log_error "Startup failed (exit code $code)."
    if [[ -t 0 ]]; then
        read -r -p "Press Enter to close..." _ || true
    fi
    exit "$code"
}
trap on_error ERR

# 1. Check file permissions & Python 3.12+
if [[ ! -r "$REPO_DIR" || ! -w "$REPO_DIR" ]]; then
    log_warn "Repository directory $REPO_DIR is not writable; .venv creation may fail if not pre-created."
fi

find_python() {
    if [[ -x "$VENV_PY" ]] && "$VENV_PY" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 12) else 1)' 2>/dev/null; then
        printf '%s\n' "$VENV_PY"
        return 0
    fi
    for candidate in python3.13 python3.12 python3 python; do
        if command -v "$candidate" >/dev/null 2>&1; then
            if "$candidate" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 12) else 1)' 2>/dev/null; then
                command -v "$candidate"
                return 0
            fi
        fi
    done
    return 1
}

SYS_PY="$(find_python || true)"
if [[ -z "$SYS_PY" ]]; then
    log_error "Python 3.12 or newer is required but was not found on PATH."
    log_error "Install Python 3.12+ via your package manager (e.g. apt, dnf, pacman, or pyenv)."
    exit 1
fi

# 2. Create .venv if missing
if [[ ! -x "$VENV_PY" ]]; then
    log_info "Creating virtual environment in .venv using $SYS_PY ..."
    "$SYS_PY" -m venv "$VENV_DIR"
fi

# 3. Install/verify pinned requirements.txt
NEEDS_INSTALL=0
if [[ -f "$REQ_FILE" ]]; then
    REQ_HASH="$("$VENV_PY" -c 'import hashlib, pathlib, sys; print(hashlib.sha256(pathlib.Path(sys.argv[1]).read_bytes()).hexdigest())' "$REQ_FILE")"
    OLD_HASH=""
    [[ -f "$STAMP_FILE" ]] && OLD_HASH="$(<"$STAMP_FILE")"
    if [[ "$REQ_HASH" != "$OLD_HASH" ]]; then
        NEEDS_INSTALL=1
    fi
fi

if ! "$VENV_PY" -c 'import PySide6, PIL, pymupdf, pikepdf, pandas' >/dev/null 2>&1; then
    NEEDS_INSTALL=1
fi

if [[ "$NEEDS_INSTALL" -eq 1 ]]; then
    if [[ ! -f "$REQ_FILE" ]]; then
        log_error "requirements.txt not found and core dependencies are missing."
        exit 1
    fi
    if "$VENV_PY" -c 'import importlib.metadata as m, pathlib, sys; from packaging.requirements import Requirement; b=pathlib.Path(sys.argv[1]).read_bytes(); txt=b.decode("utf-16") if b[:2] in (b"\xff\xfe",b"\xfe\xff") else b.decode("utf-8-sig"); reqs=[Requirement(l.strip()) for l in txt.splitlines() if l.strip() and not l.strip().startswith(("#","-"))]; [sys.exit(1) for r in reqs if (not r.marker or r.marker.evaluate()) and not r.specifier.contains(m.version(r.name), prereleases=True)]' "$REQ_FILE" >/dev/null 2>&1 && "$VENV_PY" -c 'import PySide6, PIL, pymupdf, pikepdf, pandas' >/dev/null 2>&1; then
        [[ -n "${REQ_HASH:-}" ]] && printf '%s\n' "$REQ_HASH" > "$STAMP_FILE"
        NEEDS_INSTALL=0
    fi
fi

if [[ "$NEEDS_INSTALL" -eq 1 ]]; then
    log_info "Installing/verifying pinned dependencies from requirements.txt ..."
    "$VENV_PY" -m pip install --upgrade pip >/dev/null
    "$VENV_PY" -m pip install -r "$REQ_FILE"
    [[ -n "${REQ_HASH:-}" ]] && printf '%s\n' "$REQ_HASH" > "$STAMP_FILE"
fi

# 4. X11 / Wayland & Qt shared library diagnostics
if [[ -z "${QT_QPA_PLATFORM:-}" ]]; then
    if [[ -n "${WAYLAND_DISPLAY:-}" ]]; then
        log_info "Detected Wayland display ($WAYLAND_DISPLAY)."
    elif [[ -n "${DISPLAY:-}" ]]; then
        log_info "Detected X11 display ($DISPLAY)."
    else
        log_warn "Neither DISPLAY nor WAYLAND_DISPLAY is set. If running headlessly, set QT_QPA_PLATFORM=offscreen."
    fi
fi

if command -v ldconfig >/dev/null 2>&1; then
    LD_CACHE="$(ldconfig -p 2>/dev/null || true)"
    MISSING_LIBS=()
    for lib in libGL.so.1 libEGL.so.1 libxkbcommon.so.0 libxcb-cursor.so.0; do
        if ! grep -q "$lib" <<<"$LD_CACHE"; then
            MISSING_LIBS+=("$lib")
        fi
    done
    if [[ "${#MISSING_LIBS[@]}" -gt 0 ]]; then
        log_warn "Some Qt/OpenGL system libraries were not found in ldconfig cache: ${MISSING_LIBS[*]}"
        log_warn "Debian/Ubuntu hint: sudo apt-get install -y libxcb-cursor0 libegl1 libgl1 libxkbcommon-x11-0"
        log_warn "Fedora/RHEL hint:   sudo dnf install -y xcb-util-cursor mesa-libEGL mesa-libGL libxkbcommon-x11"
    fi
fi

# 5. Optional external engines check (informational)
for tool in ffmpeg ffprobe 7z 7zz soffice gs pandoc ebook-convert inkscape magick; do
    if ! command -v "$tool" >/dev/null 2>&1; then
        : # Pure-Python engines handle built-in routes; optional tools are logged in debug mode
    fi
done

EXTRA_ARGS=()
if [[ "${1:-}" == "--debug" ]]; then
    shift
    export UFC_DEBUG=1
    export UFC_LOG_LEVEL=DEBUG
    export PYTHONFAULTHANDLER=1
    export QT_DEBUG_PLUGINS="${QT_DEBUG_PLUGINS:-1}"
    EXTRA_ARGS=(--verbose --console)
fi

# 6. Launch GUI
export PYTHONPATH="$REPO_DIR${PYTHONPATH:+:$PYTHONPATH}"
exec "$VENV_PY" -m app.main "${EXTRA_ARGS[@]}" "$@"
