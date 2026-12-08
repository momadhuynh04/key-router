#!/usr/bin/env bash
set -e

# Run from the repository root, wherever the script was invoked from. A file
# manager launches a double-clicked script with an arbitrary working directory,
# so relative paths like venv/bin/activate cannot be trusted.
SCRIPT_PATH="$0"
while [ -L "$SCRIPT_PATH" ]; do
    SCRIPT_DIR="$(cd "$(dirname "$SCRIPT_PATH")" && pwd)"
    SCRIPT_PATH="$(readlink "$SCRIPT_PATH")"
    case "$SCRIPT_PATH" in
        /*) ;;
        *) SCRIPT_PATH="$SCRIPT_DIR/$SCRIPT_PATH" ;;
    esac
done
cd "$(cd "$(dirname "$SCRIPT_PATH")" && pwd)"
SELF="$PWD/$(basename "$SCRIPT_PATH")"

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[0;33m'
CYAN='\033[0;36m'
NC='\033[0m'

# The emulator we launch closes its window as soon as this process exits, so a
# failure would flash by unread. Pause only when we are inside that window.
pause_on_error() {
    status=$?
    if [ "$status" -ne 0 ] && [ -n "$KEY_ROUTER_IN_TERMINAL" ]; then
        echo ""
        read -r -p "Press Enter to close..." _ || true
    fi
}
trap pause_on_error EXIT

# A file manager runs the script without a terminal, so the banner, the error
# messages and Ctrl+C handling would all be invisible. Re-exec inside an
# emulator and hand the user that window instead.
if [ ! -t 1 ] && [ -z "$KEY_ROUTER_IN_TERMINAL" ]; then
    if [ -n "$DISPLAY" ] || [ -n "$WAYLAND_DISPLAY" ]; then
        export KEY_ROUTER_IN_TERMINAL=1
        for emulator in konsole gnome-terminal xfce4-terminal x-terminal-emulator alacritty kitty xterm; do
            if command -v "$emulator" &>/dev/null; then
                case "$emulator" in
                    gnome-terminal) exec "$emulator" -- "$SELF" "$@" ;;
                    xfce4-terminal) exec "$emulator" -x "$SELF" "$@" ;;
                    *) exec "$emulator" -e "$SELF" "$@" ;;
                esac
            fi
        done
        # No emulator found: fall through and run headless rather than refuse.
    fi
fi

echo "========================================="
echo "   key-router - Development Mode"
echo "========================================="
echo ""

if [ ! -f "venv/bin/activate" ]; then
    echo -e "${RED}[!] Virtual environment not found (venv)!${NC}"
    echo -e "${RED}[!] Please run: python -m venv venv && source venv/bin/activate && pip install -r requirements.txt${NC}"
    exit 1
fi

# Do not `source venv/bin/activate`: it hardcodes the absolute path the venv was
# created at, so moving or renaming the repository leaves it pointing at a
# directory that no longer exists and `python` silently falls back to the system
# interpreter. Build the PATH from the current location instead.
echo -e "${CYAN}[*] Activating Python virtual environment (venv)...${NC}"
export VIRTUAL_ENV="$PWD/venv"
export PATH="$VIRTUAL_ENV/bin:$PATH"

if ! python -c "import uvicorn" &>/dev/null; then
    echo -e "${RED}[!] This venv cannot import uvicorn — it was probably moved or renamed after creation.${NC}"
    echo -e "${RED}[!] Recreate it: rm -rf venv && python -m venv venv && venv/bin/pip install -r requirements.txt${NC}"
    exit 1
fi

cleanup() {
    echo ""
    echo -e "${CYAN}[*] Shutting down services...${NC}"
    kill $BACKEND_PID 2>/dev/null
    kill $FRONTEND_PID 2>/dev/null
    exit 0
}
trap cleanup SIGINT SIGTERM

echo -e "${CYAN}[*] Starting Backend Proxy (Port ${PORT:-8082})...${NC}"
python -m cli.main &
BACKEND_PID=$!

echo -e "${YELLOW}[*] Starting Frontend Vite (Port 5173)...${NC}"
cd webui
npm run dev &
FRONTEND_PID=$!
cd ..

sleep 3

echo -e "${CYAN}[*] Opening WebUI Dev...${NC}"
if command -v xdg-open &>/dev/null; then
    xdg-open http://localhost:5173 &>/dev/null
elif command -v open &>/dev/null; then
    open http://localhost:5173 &>/dev/null
else
    echo -e "${CYAN}[*] Please open http://localhost:5173 in your browser.${NC}"
fi

echo ""
echo "========================================="
echo -e "${GREEN}[DEV MODE RUNNING]${NC}"
echo " - Backend:  http://127.0.0.1:${PORT:-8082}"
echo " - Frontend: http://localhost:5173"
echo "========================================="
echo "- Press Ctrl+C to stop all."

wait
