#!/usr/bin/env bash
# install.sh — install process_analyser on macOS or Ubuntu/Debian Linux
# Usage:  bash install.sh
# On a remote server you can pipe it directly:
#   scp process_analyser.py user@server:~/ && ssh user@server 'bash -s' < install.sh

set -euo pipefail

INSTALL_DIR="$HOME/.local/share/process_analyser"
BIN_DIR="$HOME/.local/bin"
SCRIPT_SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/process_analyser.py"

# ── Colours ──────────────────────────────────────────────────────────────────
RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'; BOLD='\033[1m'; NC='\033[0m'
info()    { echo -e "${BOLD}[process_analyser]${NC} $*"; }
success() { echo -e "${GREEN}✔${NC}  $*"; }
warn()    { echo -e "${YELLOW}⚠${NC}  $*"; }
die()     { echo -e "${RED}✖${NC}  $*" >&2; exit 1; }

echo
echo -e "${BOLD}══════════════════════════════════════════${NC}"
echo -e "${BOLD}  process_analyser — installer            ${NC}"
echo -e "${BOLD}══════════════════════════════════════════${NC}"
echo

# ── 1. Locate process_analyser.py ─────────────────────────────────────────────
# If the source file isn't beside this script, check $HOME and the cwd.
if [[ ! -f "$SCRIPT_SRC" ]]; then
    for candidate in "$HOME/process_analyser.py" "$(pwd)/process_analyser.py"; do
        if [[ -f "$candidate" ]]; then
            SCRIPT_SRC="$candidate"
            break
        fi
    done
fi
[[ -f "$SCRIPT_SRC" ]] || die "Cannot find process_analyser.py. Place it in the same directory as this script."
info "Source: $SCRIPT_SRC"

# ── 2. Ensure python3 is available ────────────────────────────────────────────
if ! command -v python3 &>/dev/null; then
    die "python3 not found. Install it first:\n  Ubuntu: sudo apt install -y python3\n  macOS:  brew install python3"
fi
PY_VERSION=$(python3 -c 'import sys; print("%d.%d" % sys.version_info[:2])')
info "Python: $(command -v python3)  ($PY_VERSION)"

# ── 3. Ensure python3-venv is available (Linux only) ─────────────────────────
if [[ "$(uname -s)" == "Linux" ]]; then
    if ! python3 -m venv --help &>/dev/null 2>&1; then
        info "python3-venv not found — installing via apt …"
        if command -v apt-get &>/dev/null; then
            sudo apt-get install -y python3-venv python3-pip
        else
            die "Cannot install python3-venv automatically. Run: sudo apt install python3-venv"
        fi
    fi
fi

# ── 4. Create install directory and copy script ───────────────────────────────
mkdir -p "$INSTALL_DIR" "$BIN_DIR"
cp "$SCRIPT_SRC" "$INSTALL_DIR/process_analyser.py"
chmod +x "$INSTALL_DIR/process_analyser.py"
success "Installed script to $INSTALL_DIR/process_analyser.py"

# ── 5. Create virtual environment and install dependencies ────────────────────
VENV="$INSTALL_DIR/.venv"
VENV_PY="$VENV/bin/python3"

if [[ -f "$VENV_PY" ]]; then
    info "Existing venv found — upgrading dependencies …"
else
    info "Creating virtual environment …"
    python3 -m venv "$VENV"
fi

"$VENV_PY" -m pip install -q --upgrade pip
"$VENV_PY" -m pip install -q psutil rich
success "Dependencies installed (psutil, rich)"

# ── 6. Write wrapper script to ~/.local/bin ────────────────────────────────────
WRAPPER="$BIN_DIR/process_analyser"
cat > "$WRAPPER" << EOF
#!/bin/sh
exec "$VENV_PY" "$INSTALL_DIR/process_analyser.py" "\$@"
EOF
chmod +x "$WRAPPER"
success "Wrapper created at $WRAPPER"

# ── 7. Add ~/.local/bin to PATH in shell rc files if missing ──────────────────
add_to_path() {
    local RC="$1"
    if [[ -f "$RC" ]] && grep -q '\.local/bin' "$RC" 2>/dev/null; then
        return  # already there
    fi
    echo '' >> "$RC"
    echo '# Added by process_analyser installer' >> "$RC"
    echo 'export PATH="$HOME/.local/bin:$PATH"' >> "$RC"
    success "Added ~/.local/bin to PATH in $RC"
}

for RC in "$HOME/.bashrc" "$HOME/.zshrc" "$HOME/.profile"; do
    [[ -f "$RC" ]] && add_to_path "$RC"
done

# Apply to current session
export PATH="$HOME/.local/bin:$PATH"

# ── 8. Smoke-test ─────────────────────────────────────────────────────────────
echo
info "Running smoke test …"
if "$WRAPPER" --once --top 2 2>&1 | grep -q "System Overview"; then
    success "Smoke test passed."
else
    warn "Smoke test output unexpected — check manually: process_analyser --once"
fi

# ── Done ─────────────────────────────────────────────────────────────────────
echo
echo -e "${GREEN}${BOLD}Installation complete!${NC}"
echo
echo -e "  Run now:     ${BOLD}process_analyser${NC}"
echo -e "  System view: ${BOLD}process_analyser${NC}                (no args)"
echo -e "  Watch nginx: ${BOLD}process_analyser nginx${NC}"
echo -e "  One-shot:    ${BOLD}process_analyser --once${NC}"
echo
echo -e "  ${YELLOW}Open a new terminal (or run: source ~/.bashrc) to ensure PATH is updated.${NC}"
echo
