#!/usr/bin/env bash
# ============================================================================
# Universal File Converter - macOS Double-Click (.command) Launcher
# Apple Silicon (arm64) & Intel (x86_64) aware, checks Homebrew/.venv & Gatekeeper.
# ============================================================================

set -Eeuo pipefail

REPO_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$REPO_DIR"

APP_TITLE="Universal File Converter"
VENV_DIR="$REPO_DIR/.venv"
VENV_PY="$VENV_DIR/bin/python"
REQ_FILE="$REPO_DIR/requirements.txt"
STAMP_FILE="$VENV_DIR/.deps_stamp"

log_info()  { printf '[%s] %s\n' "$APP_TITLE" "$*"; }
log_warn()  { printf '[%s][WARN] %s\n' "$APP_TITLE" "$*" >&2; }
log_error() { printf '[%s][ERROR] %s\n' "$APP_TITLE" "$*" >&2; }

pause_on_exit() {
    local code=$?
    if [[ "$code" -ne 0 ]]; then
        log_error "Startup failed with exit code $code."
        read -r -p "Press Enter to close this window..." _ || true
    fi
    exit "$code"
}
trap pause_on_exit EXIT

# 1. Architecture & Rosetta awareness
ARCH="$(uname -m)"
TRANSLATED="0"
if command -v sysctl >/dev/null 2>&1; then
    TRANSLATED="$(sysctl -in sysctl.proc_translated 2>/dev/null || echo 0)"
fi
if [[ "$ARCH" == "arm64" ]]; then
    log_info "Architecture: Apple Silicon (arm64)"
elif [[ "$TRANSLATED" == "1" ]]; then
    log_warn "Running x86_64 shell under Rosetta 2 on Apple Silicon. Native arm64 Python is recommended for best performance."
else
    log_info "Architecture: Intel (x86_64)"
fi

# 2. Gatekeeper / quarantine awareness (informational only)
if command -v xattr >/dev/null 2>&1; then
    if xattr -p com.apple.quarantine "$0" >/dev/null 2>&1; then
        log_warn "macOS quarantine attribute detected on launcher."
        log_warn "If macOS blocks unsigned binaries or Qt frameworks, inspect and clear quarantine only if you trust the source:"
        log_warn "  xattr -dr com.apple.quarantine \"$REPO_DIR\""
    fi
fi

# 3. Locate Python 3.12+ (venv -> Homebrew arm64/x86_64 -> python.org framework -> PATH)
CANDIDATES=(
    "$VENV_PY"
    "/opt/homebrew/bin/python3.13"
    "/opt/homebrew/bin/python3.12"
    "/opt/homebrew/bin/python3"
    "/usr/local/bin/python3.13"
    "/usr/local/bin/python3.12"
    "/usr/local/bin/python3"
    "/Library/Frameworks/Python.framework/Versions/3.13/bin/python3"
    "/Library/Frameworks/Python.framework/Versions/3.12/bin/python3"
    "python3.13"
    "python3.12"
    "python3"
)

SYS_PY=""
for cand in "${CANDIDATES[@]}"; do
    if [[ "$cand" == */* ]]; then
        [[ -x "$cand" ]] || continue
    else
        command -v "$cand" >/dev/null 2>&1 || continue
        cand="$(command -v "$cand")"
    fi
    if "$cand" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 12) else 1)' 2>/dev/null; then
        SYS_PY="$cand"
        break
    fi
done

if [[ -z "$SYS_PY" ]]; then
    log_error "Python 3.12 or newer was not found."
    log_error "Install via Homebrew: brew install python@3.13"
    log_error "Or download from: https://www.python.org/downloads/macos/"
    exit 1
fi
log_info "Using Python: $SYS_PY"

# 4. Create .venv if missing
if [[ ! -x "$VENV_PY" ]]; then
    log_info "Creating virtual environment in .venv ..."
    "$SYS_PY" -m venv "$VENV_DIR"
fi

# 5. Install/verify pinned requirements.txt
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

# 6. Extend PATH with Homebrew & common macOS app binaries for optional engine detection
export PATH="/opt/homebrew/bin:/usr/local/bin:/Applications/LibreOffice.app/Contents/MacOS:/Applications/calibre.app/Contents/MacOS:$PATH"
export PYTHONPATH="$REPO_DIR${PYTHONPATH:+:$PYTHONPATH}"

EXTRA_ARGS=()
if [[ "${1:-}" == "--debug" ]]; then
    shift
    export UFC_DEBUG=1
    export UFC_LOG_LEVEL=DEBUG
    export PYTHONFAULTHANDLER=1
    EXTRA_ARGS=(--verbose --console)
fi

log_info "Launching $APP_TITLE ..."
"$VENV_PY" -m app.main "${EXTRA_ARGS[@]}" "$@"
