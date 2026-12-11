#!/bin/sh
set -e

REPO_URL="${TG_INSTALL_REPO_URL:-https://github.com/sumitvoid/tdata-tools.git}"
REPO_BRANCH="${TG_INSTALL_BRANCH:-main}"

if [ -n "${TG_INSTALL_DIR:-}" ]; then
    INSTALL_DIR="$TG_INSTALL_DIR"
elif [ -f "$(pwd)/pyproject.toml" ] && [ -d "$(pwd)/telegram_cli" ]; then
    INSTALL_DIR="$(pwd)"
else
    INSTALL_DIR="$(pwd)/tdata-tools"
fi
BIN_DIR="$HOME/.local/bin"

# Colors (Telegram Official Brand Palette)
TG_SKY='\033[38;2;116;204;248m'
TG_BLUE='\033[38;2;34;158;217m'
GREEN='\033[38;2;74;222;128m'
YELLOW='\033[38;2;250;204;21m'
RED='\033[38;2;248;113;113m'
WHITE='\033[1;97m'
GRAY='\033[90m'
BOLD='\033[1m'
RESET='\033[0m'

# Detect local repo directory when invoked as a file (not piped from curl)
LOCAL_DIR=""
if [ -n "$0" ] && [ -f "$0" ]; then
    CAND_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" 2>/dev/null && pwd || true)
    if [ -n "$CAND_DIR" ] && [ -f "$CAND_DIR/pyproject.toml" ] && [ -f "$CAND_DIR/requirements.txt" ]; then
        LOCAL_DIR="$CAND_DIR"
    fi
fi

clear_screen() {
    if [ -t 1 ]; then
        printf '\033[3J\033[2J\033[H'
    fi
}

print_banner() {
    clear_screen
    printf "\n"
    printf "  ${TG_SKY}${BOLD}████████╗███████╗██╗     ███████╗ ██████╗ ██████╗  █████╗ ███╗   ███╗${RESET}\n"
    printf "  ${TG_SKY}${BOLD}╚══██╔══╝██╔════╝██║     ██╔════╝██╔════╝ ██╔══██╗██╔══██╗████╗ ████║${RESET}\n"
    printf "  ${TG_BLUE}${BOLD}   ██║   █████╗  ██║     █████╗  ██║  ███╗██████╔╝███████║██╔████╔██║${RESET}\n"
    printf "  ${TG_BLUE}${BOLD}   ██║   ██╔══╝  ██║     ██╔══╝  ██║   ██║██╔══██╗██╔══██║██║╚██╔╝██║${RESET}\n"
    printf "  ${TG_BLUE}${BOLD}   ██║   ███████╗███████╗███████╗╚██████╔╝██║  ██║██║  ██║██║ ╚═╝ ██║${RESET}\n"
    printf "  ${TG_BLUE}${BOLD}   ╚═╝   ╚══════╝╚══════╝╚══════╝ ╚═════╝ ╚═╝  ╚═╝╚═╝  ╚═╝╚═╝     ╚═╝${RESET}\n"
    printf "\n"
    printf "  ${WHITE}Telegram Session Suite Installer${RESET} ${GRAY}(tdata Scanner, Auditor & CLI)${RESET}\n\n"
}

run_step() {
    label="$1"
    shift
    log_file=$(mktemp /tmp/tg_install_XXXXXX.log)

    if [ -t 1 ]; then
        "$@" >"$log_file" 2>&1 &
        pid=$!
        i=0
        while kill -0 "$pid" 2>/dev/null; do
            case $((i % 12)) in
                0) sp='⢀' ;; 1) sp='⢠' ;; 2) sp='⢰' ;; 3) sp='⢸' ;;
                4) sp='⢹' ;; 5) sp='⢻' ;; 6) sp='⢿' ;; 7) sp='⣿' ;;
                8) sp='⣷' ;; 9) sp='⣧' ;; 10) sp='⣇' ;; 11) sp='⡇' ;;
            esac
            printf "\r\033[K  ${TG_SKY}${BOLD}%s${RESET} %s..." "$sp" "$label"
            i=$((i + 1))
            sleep 0.08
        done
        set +e
        wait "$pid"
        rc=$?
        set -e
        if [ "$rc" -eq 0 ]; then
            printf "\r\033[K  ${GREEN}${BOLD}[✓]${RESET} %s\n" "$label"
            rm -f "$log_file"
        else
            printf "\r\033[K  ${RED}${BOLD}[✗]${RESET} %s\n\n" "$label"
            tail -n 20 "$log_file" || true
            rm -f "$log_file"
            exit "$rc"
        fi
    else
        printf "  [*] %s...\n" "$label"
        if "$@" >"$log_file" 2>&1; then
            printf "  [✓] %s\n" "$label"
            rm -f "$log_file"
        else
            rc=$?
            printf "  [✗] %s\n" "$label"
            tail -n 20 "$log_file" || true
            rm -f "$log_file"
            exit "$rc"
        fi
    fi
}

step_check_prereqs() {
    if ! command -v python3 >/dev/null 2>&1; then
        echo "python3 (3.10+) is required but was not found." >&2
        return 1
    fi
    if ! command -v git >/dev/null 2>&1; then
        echo "git is required to install tdesktop-decrypter." >&2
        return 1
    fi
}

step_prepare_repo() {
    if [ -n "$LOCAL_DIR" ]; then
        INSTALL_DIR="$LOCAL_DIR"
        return 0
    fi
    if [ -d "$INSTALL_DIR/.git" ] && [ -f "$INSTALL_DIR/pyproject.toml" ]; then
        git -C "$INSTALL_DIR" pull --ff-only || true
    else
        git clone -b "$REPO_BRANCH" "$REPO_URL" "$INSTALL_DIR"
    fi
}

step_python_deps() {
    python3 -m pip install --upgrade -r "$INSTALL_DIR/requirements.txt" --break-system-packages 2>/dev/null || \
    python3 -m pip install --upgrade -r "$INSTALL_DIR/requirements.txt" --user 2>/dev/null || \
    python3 -m pip install --upgrade -r "$INSTALL_DIR/requirements.txt"
}

step_wire_command() {
    python3 -m pip install --no-deps -e "$INSTALL_DIR" --break-system-packages 2>/dev/null || \
    python3 -m pip install --no-deps -e "$INSTALL_DIR" --user 2>/dev/null || \
    python3 -m pip install --no-deps -e "$INSTALL_DIR"

    for rc in "$HOME/.bashrc" "$HOME/.zshrc" "$HOME/.profile"; do
        if [ -f "$rc" ]; then
            if ! grep -q '\$HOME/.local/bin' "$rc" 2>/dev/null; then
                printf '\nexport PATH="$HOME/.local/bin:$PATH"\n' >> "$rc"
            fi
        fi
    done
}

print_banner

run_step "Checking Python 3.10+ and Git" step_check_prereqs
run_step "Preparing Telegram Session Suite workspace" step_prepare_repo
run_step "Installing Python dependencies (telethon, tgcrypto, decrypter)" step_python_deps
run_step "Installing global 'telegram' CLI shortcut" step_wire_command

printf "\n"
printf "  ${GREEN}${BOLD}✔ Setup complete!${RESET}\n"
printf "  ${WHITE}Start using command:${RESET} ${TG_SKY}${BOLD}telegram${RESET}\n"
if ! command -v telegram >/dev/null 2>&1; then
    case ":$PATH:" in
        *":$BIN_DIR:"*) ;;
        *)
            printf "  ${YELLOW}Note:${RESET} Run ${WHITE}export PATH=\"\$HOME/.local/bin:\$PATH\"${RESET} or open a new terminal.\n"
            ;;
    esac
fi
printf "\n"
