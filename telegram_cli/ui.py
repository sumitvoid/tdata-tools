"""Terminal UI helpers: Telegram-accented centered banner, menu box, and arrow-key navigation."""

import os
import re
import select
import shutil
import sys
import termios
import threading
import time
import tty
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Callable, List, Optional, Tuple

ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")

# Telegram official brand accent palette
TG_SKY = "\033[38;2;116;204;248m"
TG_LIGHT = "\033[38;2;42;171;238m"
TG_PRIMARY = "\033[38;2;34;158;217m"
TG_DEEP = "\033[38;2;0;136;204m"
TG_SELECTED_BG = "\033[48;2;34;158;217m\033[38;2;255;255;255m\033[1m"
TG_BADGE_READY = "\033[38;2;74;222;128m"
TG_GREEN = "\033[38;2;74;222;128m"
TG_YELLOW = "\033[38;2;250;204;21m"
TG_RED = "\033[38;2;248;113;113m"
TG_MUTED = "\033[38;2;139;148;158m"
WHITE_BOLD = "\033[97;1m"
BOLD = "\033[1m"
DIM = "\033[2m"
RESET = "\033[0m"
HIDE_CURSOR = "\033[?25l"
SHOW_CURSOR = "\033[?25h"
CLEAR_SCREEN = "\033[3J\033[2J\033[H"
DOTS12_FRAMES = ("⢀", "⢠", "⢰", "⢸", "⢹", "⢻", "⢿", "⣿", "⣷", "⣧", "⣇", "⡇")

BANNER_LARGE = [
    "████████╗███████╗██╗     ███████╗ ██████╗ ██████╗  █████╗ ███╗   ███╗",
    "╚══██╔══╝██╔════╝██║     ██╔════╝██╔════╝ ██╔══██╗██╔══██╗████╗ ████║",
    "   ██║   █████╗  ██║     █████╗  ██║  ███╗██████╔╝███████║██╔████╔██║",
    "   ██║   ██╔══╝  ██║     ██╔══╝  ██║   ██║██╔══██╗██╔══██║██║╚██╔╝██║",
    "   ██║   ███████╗███████╗███████╗╚██████╔╝██║  ██║██║  ██║██║ ╚═╝ ██║",
    "   ╚═╝   ╚══════╝╚══════╝╚══════╝ ╚═════╝ ╚═╝  ╚═╝╚═╝  ╚═╝╚═╝     ╚═╝",
]

BANNER_COMPACT = [
    "╔╦╗╔═╗╦  ╔═╗╔═╗╦═╗╔═╗╔╦╗",
    " ║ ║╣ ║  ║╣ ║ ╦╠╦╝╠═╣║║║",
    " ╩ ╚═╝╩═╝╚═╝╚═╝╩╚═╩ ╩╩ ╩",
]

BANNER_GRADIENT = [TG_SKY, TG_LIGHT, TG_LIGHT, TG_PRIMARY, TG_PRIMARY, TG_DEEP]


@dataclass(frozen=True)
class MenuCommand:
    """Represents a selectable command in the main Telegram CLI menu."""

    name: str
    description: str
    ready: bool = False


def visible_len(text: str) -> int:
    """Return display length of text excluding ANSI escape codes."""
    return len(ANSI_RE.sub("", text))


def center_line(text: str, width: int) -> str:
    """Pad a single line with leading spaces to center it in `width` columns."""
    pad = max(0, (width - visible_len(text)) // 2)
    return (" " * pad) + text


def get_terminal_size() -> Tuple[int, int]:
    """Return (columns, lines) of the active terminal."""
    size = shutil.get_terminal_size(fallback=(90, 28))
    return size.columns, size.lines


def build_banner_lines(term_width: int) -> List[str]:
    """Build the centered Telegram banner lines with logo blue accent."""
    if term_width >= 74:
        art = BANNER_LARGE
    elif term_width >= 28:
        art = BANNER_COMPACT
    else:
        art = ["TELEGRAM"]

    lines: List[str] = []
    for idx, row in enumerate(art):
        color = BANNER_GRADIENT[min(idx, len(BANNER_GRADIENT) - 1)]
        lines.append(center_line(f"{color}{row}{RESET}", term_width))

    subtitle = f"{TG_SKY}◆{RESET}  {WHITE_BOLD}Telegram Session Suite{RESET}  {TG_MUTED}|  Terminal CLI{RESET}"
    if visible_len(subtitle) > term_width:
        subtitle = f"{WHITE_BOLD}Telegram CLI{RESET}"
    lines.append("")
    lines.append(center_line(subtitle, term_width))
    return lines


def build_menu_lines(
    commands: List[MenuCommand],
    selected_idx: int,
    term_width: int,
) -> List[str]:
    """Build a centered, numbered, aligned command box with active arrow highlight."""
    max_cmd_len = max(len(c.name) for c in commands)
    max_desc_len = max(len(c.description) for c in commands)
    # Fixed column widths inside the box:
    # " > 1.  /check     Scan & verify tdata sessions   [ready] "
    prefix_w = 7   # " > 1.  " / "   1.  "
    gap_w = 2      # spacing after command
    tag_w = 7      # "[ready]" / "[soon] "
    overhead = prefix_w + max_cmd_len + gap_w + 1 + tag_w + 1

    ideal_inner = overhead + max_desc_len
    max_inner = max(32, term_width - 2)
    inner_width = min(max(56, ideal_inner), max_inner)
    desc_width = max(8, inner_width - overhead)

    lines: List[str] = []
    title = " Commands "
    left_bar = max(1, (inner_width - len(title)) // 2)
    right_bar = max(1, inner_width - len(title) - left_bar)
    top_border = (
        f"{TG_PRIMARY}╭{'─' * left_bar}{RESET}"
        f"{WHITE_BOLD}{title}{RESET}"
        f"{TG_PRIMARY}{'─' * right_bar}╮{RESET}"
    )
    empty_row = center_line(f"{TG_PRIMARY}│{RESET}{' ' * inner_width}{TG_PRIMARY}│{RESET}", term_width)
    lines.append(center_line(top_border, term_width))
    lines.append(empty_row)

    for idx, cmd in enumerate(commands):
        is_selected = idx == selected_idx
        num_str = f"{idx + 1}."
        cmd_str = f"{cmd.name:<{max_cmd_len}}"
        desc_text = cmd.description
        if len(desc_text) > desc_width:
            desc_text = desc_text[: max(1, desc_width - 3)] + "..." if desc_width >= 4 else desc_text[:desc_width]
        desc_str = f"{desc_text:<{desc_width}}"
        tag_plain = "[ready]" if cmd.ready else "[soon] "
        pointer = ">" if is_selected else " "

        plain_row = f" {pointer} {num_str:<3} {cmd_str}  {desc_str} {tag_plain} "
        extra_pad = max(0, inner_width - len(plain_row))
        pad_str = " " * extra_pad

        if is_selected:
            row_content = f"{TG_SELECTED_BG}{plain_row}{pad_str}{RESET}"
        else:
            tag_colored = (
                f"{TG_BADGE_READY}[ready]{RESET}"
                if cmd.ready
                else f"{TG_MUTED}[soon] {RESET}"
            )
            row_content = (
                f"   {TG_LIGHT}{num_str:<3}{RESET} "
                f"{WHITE_BOLD}{cmd_str}{RESET}  "
                f"{TG_MUTED}{desc_str}{RESET} "
                f"{tag_colored} {pad_str}"
            )

        lines.append(center_line(f"{TG_PRIMARY}│{RESET}{row_content}{TG_PRIMARY}│{RESET}", term_width))

    lines.append(empty_row)
    bottom_border = f"{TG_PRIMARY}╰{'─' * inner_width}╯{RESET}"
    lines.append(center_line(bottom_border, term_width))

    hint = (
        f"{TG_LIGHT}↑/↓{RESET} {TG_MUTED}Navigate{RESET}   "
        f"{TG_LIGHT}Enter{RESET} {TG_MUTED}Select{RESET}   "
        f"{TG_LIGHT}1-{len(commands)}{RESET} {TG_MUTED}Quick Jump{RESET}   "
        f"{TG_LIGHT}q/Esc{RESET} {TG_MUTED}Quit{RESET}"
    )
    if visible_len(hint) > term_width:
        hint = f"{TG_LIGHT}↑/↓{RESET} Move  {TG_LIGHT}Enter{RESET} Run  {TG_LIGHT}q{RESET} Quit"
    lines.append("")
    lines.append(center_line(hint, term_width))
    return lines


def render_home_screen(commands: List[MenuCommand], selected_idx: int) -> None:
    """Render the centered Telegram banner and command selector at the top of the terminal."""
    term_width, _ = get_terminal_size()
    banner_lines = build_banner_lines(term_width)
    menu_lines = build_menu_lines(commands, selected_idx, term_width)
    all_lines = [""] + banner_lines + [""] + menu_lines

    output = CLEAR_SCREEN + "\r\n".join(all_lines) + "\r\n"
    sys.stdout.write(output)
    sys.stdout.flush()


def read_key(fd: int) -> str:
    """Read a single key or arrow escape sequence from raw terminal fd."""
    ch = os.read(fd, 1)
    if not ch:
        return ""
    if ch == b"\x1b":
        # Distinguish standalone Esc from CSI/SS3 arrow sequences
        ready, _, _ = select.select([fd], [], [], 0.05)
        if not ready:
            return "ESC"
        seq = os.read(fd, 1)
        if seq in (b"[", b"O"):
            ready2, _, _ = select.select([fd], [], [], 0.05)
            if not ready2:
                return "ESC"
            code = os.read(fd, 1)
            if code == b"A":
                return "UP"
            if code == b"B":
                return "DOWN"
            if code == b"C":
                return "RIGHT"
            if code == b"D":
                return "LEFT"
        return "ESC"
    if ch in (b"\r", b"\n"):
        return "ENTER"
    if ch == b"\x03":
        return "CTRL_C"
    return ch.decode("utf-8", errors="ignore")


def select_command_interactive(
    commands: List[MenuCommand],
    initial_index: int = 0,
) -> Optional[int]:
    """
    Display the centered Telegram menu and let the user navigate with arrow keys.
    Returns selected command index, or None if the user quits.
    """
    if not sys.stdin.isatty():
        render_home_screen(commands, initial_index)
        try:
            choice = input("Select command number (or q to quit): ").strip().lower()
        except EOFError:
            return None
        if choice in ("q", "quit", "exit", ""):
            return None
        if choice.isdigit():
            idx = int(choice) - 1
            if 0 <= idx < len(commands):
                return idx
        return None

    selected = initial_index % len(commands)
    fd = sys.stdin.fileno()
    old_settings = termios.tcgetattr(fd)

    try:
        sys.stdout.write(HIDE_CURSOR)
        sys.stdout.flush()
        tty.setcbreak(fd)

        while True:
            render_home_screen(commands, selected)
            key = read_key(fd)

            if key in ("UP", "k", "K"):
                selected = (selected - 1) % len(commands)
            elif key in ("DOWN", "j", "J"):
                selected = (selected + 1) % len(commands)
            elif key == "ENTER":
                return selected
            elif key in ("q", "Q", "ESC", "CTRL_C"):
                return None
            elif key.isdigit():
                num = int(key)
                if 1 <= num <= len(commands):
                    return num - 1
    except KeyboardInterrupt:
        return None
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)
        sys.stdout.write(SHOW_CURSOR)
        sys.stdout.flush()


def strip_ansi(text: str) -> str:
    """Remove ANSI escape sequences to measure visible length."""
    return ANSI_RE.sub("", text)


def get_box_width() -> int:
    """Compute a safe box width that fits within the current terminal."""
    cols = shutil.get_terminal_size((100, 24)).columns
    return max(54, min(110, cols - 2))


def truncate_plain(text: str, max_len: int) -> str:
    """Truncate plain text to max_len so it never wraps onto a second line."""
    if max_len <= 0:
        return ""
    if len(text) <= max_len:
        return text
    if max_len <= 3:
        return text[:max_len]
    return text[: max_len - 3] + "..."


def format_kv_line(
    label: str,
    value: str,
    inner_width: int,
    label_width: int = 14,
    value_color: str = WHITE_BOLD,
) -> str:
    """Format a single-line key-value row inside a styled box."""
    lbl = f"{label}:".ljust(label_width)
    avail = inner_width - len(lbl)
    safe_val = truncate_plain(str(value), avail)
    return f"{TG_SKY}{lbl}{RESET}{value_color}{safe_val}{RESET}"


def draw_box(
    title: str,
    rows: List[str],
    border_color: str = TG_PRIMARY,
    title_color: str = WHITE_BOLD,
) -> None:
    """Render a Unicode rounded box with ANSI-aware padding so borders align cleanly."""
    width = get_box_width()
    inner_width = width - 4  # "│ " + content + " │"

    title_str = f" {title} " if title else ""
    title_str = truncate_plain(title_str, width - 6)
    top_fill = max(0, width - 3 - len(title_str))
    print(f"{border_color}╭─{RESET}{title_color}{title_str}{RESET}{border_color}{'─' * top_fill}╮{RESET}")

    for row in rows:
        if row == "---":
            print(f"{border_color}├{'─' * (width - 2)}┤{RESET}")
            continue
        vis = visible_len(row)
        if vis > inner_width:
            row = truncate_plain(strip_ansi(row), inner_width)
            vis = len(row)
        pad = " " * (inner_width - vis)
        print(f"{border_color}│{RESET} {row}{pad} {border_color}│{RESET}")

    print(f"{border_color}╰{'─' * (width - 2)}╯{RESET}", flush=True)


@contextmanager
def dots12_loader(status: str):
    """Show a Telegram-blue dots12 spinner while synchronous work runs."""
    stop_event = threading.Event()

    def _spin() -> None:
        i = 0
        while not stop_event.is_set():
            frame = DOTS12_FRAMES[i % len(DOTS12_FRAMES)]
            sys.stdout.write(f"\r\033[K  {TG_SKY}{BOLD}{frame}{RESET} {TG_LIGHT}{status}{RESET}")
            sys.stdout.flush()
            i += 1
            time.sleep(0.08)

    if sys.stdout.isatty():
        sys.stdout.write(HIDE_CURSOR)
        t = threading.Thread(target=_spin, daemon=True)
        t.start()
        try:
            yield
        finally:
            stop_event.set()
            t.join()
            sys.stdout.write(f"\r\033[K{SHOW_CURSOR}")
            sys.stdout.flush()
    else:
        yield


class AsyncSpinner:
    """Thread-backed dots12 spinner that can pause cleanly around boxed output."""

    def __init__(self, status_fn: Callable[[], str]) -> None:
        self._status_fn = status_fn
        self._stop = threading.Event()
        self._paused = threading.Event()
        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        self._isatty = sys.stdout.isatty()

    def start(self) -> None:
        if not self._isatty:
            return
        sys.stdout.write(HIDE_CURSOR)
        sys.stdout.flush()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        i = 0
        while not self._stop.is_set():
            if not self._paused.is_set():
                with self._lock:
                    if not self._paused.is_set() and not self._stop.is_set():
                        frame = DOTS12_FRAMES[i % len(DOTS12_FRAMES)]
                        text = self._status_fn()
                        sys.stdout.write(f"\r\033[K  {TG_SKY}{BOLD}{frame}{RESET} {TG_LIGHT}{text}{RESET}")
                        sys.stdout.flush()
                        i += 1
            time.sleep(0.08)

    def pause(self) -> None:
        if not self._isatty:
            return
        with self._lock:
            self._paused.set()
            sys.stdout.write("\r\033[K")
            sys.stdout.flush()

    def resume(self) -> None:
        if not self._isatty:
            return
        with self._lock:
            self._paused.clear()

    def stop(self) -> None:
        if not self._isatty:
            return
        self._stop.set()
        if self._thread is not None:
            self._thread.join()
        sys.stdout.write(f"\r\033[K{SHOW_CURSOR}")
        sys.stdout.flush()


def prompt_value(label: str, default: Optional[str] = None) -> str:
    """Prompt the user in Telegram accent styling, returning default on empty input."""
    default_hint = f" {TG_MUTED}[{default}]{RESET}" if default is not None else ""
    try:
        val = input(f"{TG_LIGHT}>{RESET} {WHITE_BOLD}{label}{RESET}{default_hint}: ").strip()
    except EOFError:
        return default or ""
    return val if val else (default or "")


def prompt_yes_no(label: str, default: bool = False) -> bool:
    """Prompt a yes/no question with Telegram accent styling."""
    hint = "Y/n" if default else "y/N"
    raw = prompt_value(f"{label} ({hint})", default="").lower()
    if not raw:
        return default
    return raw in ("y", "yes", "1", "true")


def select_option_interactive(
    title: str,
    options: List[Tuple[str, str]],
    default_index: int = 0,
) -> Optional[int]:
    """
    Display an inline arrow-key option selector (↑/↓ or ←/→ + Enter).
    Returns the selected option index, or None if cancelled.
    """
    if not options:
        return None

    selected = default_index % len(options)

    def _render_lines(sel: int) -> List[str]:
        max_lbl = max(len(lbl) for lbl, _ in options)
        lines = [f"{TG_LIGHT}>{RESET} {WHITE_BOLD}{title}{RESET} {TG_MUTED}(↑/↓ arrows, Enter to select){RESET}"]
        for idx, (lbl, desc) in enumerate(options):
            num_str = f"{idx + 1}."
            lbl_pad = f"{lbl:<{max_lbl}}"
            if idx == sel:
                lines.append(f"  {TG_SELECTED_BG} > {num_str} {lbl_pad}  {desc} {RESET}")
            else:
                lines.append(f"    {TG_LIGHT}{num_str}{RESET} {WHITE_BOLD}{lbl_pad}{RESET}  {TG_MUTED}{desc}{RESET}")
        return lines

    if not sys.stdin.isatty():
        for line in _render_lines(selected):
            print(line)
        try:
            choice = input(f"Select option [1-{len(options)}, default {selected + 1}]: ").strip().lower()
        except EOFError:
            return selected
        if choice in ("q", "quit", "exit"):
            return None
        if not choice:
            return selected
        if choice.isdigit():
            idx = int(choice) - 1
            if 0 <= idx < len(options):
                return idx
        return None

    fd = sys.stdin.fileno()
    old_settings = termios.tcgetattr(fd)
    num_lines = len(options) + 1

    try:
        sys.stdout.write(HIDE_CURSOR)
        tty.setcbreak(fd)

        first_draw = True
        while True:
            lines = _render_lines(selected)
            if not first_draw:
                sys.stdout.write(f"\033[{num_lines}A\r")
            for line in lines:
                sys.stdout.write(f"\033[2K{line}\r\n")
            sys.stdout.flush()
            first_draw = False

            key = read_key(fd)
            if key in ("UP", "LEFT", "k", "K"):
                selected = (selected - 1) % len(options)
            elif key in ("DOWN", "RIGHT", "j", "J"):
                selected = (selected + 1) % len(options)
            elif key == "ENTER":
                return selected
            elif key in ("q", "Q", "ESC", "CTRL_C"):
                return None
            elif key.isdigit():
                num = int(key)
                if 1 <= num <= len(options):
                    return num - 1
    except KeyboardInterrupt:
        return None
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)
        sys.stdout.write(SHOW_CURSOR)
        sys.stdout.flush()


def strip_ansi(text: str) -> str:
    """Remove ANSI escape sequences to measure visible length."""
    return ANSI_RE.sub("", text)


def get_box_width() -> int:
    """Compute a safe box width that fits within the current terminal."""
    cols = shutil.get_terminal_size((100, 24)).columns
    return max(54, min(110, cols - 2))


def truncate_plain(text: str, max_len: int) -> str:
    """Truncate plain text to max_len so it never wraps onto a second line."""
    if max_len <= 0:
        return ""
    if len(text) <= max_len:
        return text
    if max_len <= 3:
        return text[:max_len]
    return text[: max_len - 3] + "..."


def format_kv_line(
    label: str,
    value: str,
    inner_width: int,
    label_width: int = 14,
    value_color: str = WHITE_BOLD,
) -> str:
    """Format a single-line key-value row inside a styled box."""
    lbl = f"{label}:".ljust(label_width)
    avail = inner_width - len(lbl)
    safe_val = truncate_plain(str(value), avail)
    return f"{TG_SKY}{lbl}{RESET}{value_color}{safe_val}{RESET}"


def draw_box(
    title: str,
    rows: List[str],
    border_color: str = TG_PRIMARY,
    title_color: str = WHITE_BOLD,
) -> None:
    """Render a Unicode rounded box with ANSI-aware padding so borders align cleanly."""
    width = get_box_width()
    inner_width = width - 4  # "│ " + content + " │"

    title_str = f" {title} " if title else ""
    title_str = truncate_plain(title_str, width - 6)
    top_fill = max(0, width - 3 - len(title_str))
    print(f"{border_color}╭─{RESET}{title_color}{title_str}{RESET}{border_color}{'─' * top_fill}╮{RESET}")

    for row in rows:
        if row == "---":
            print(f"{border_color}├{'─' * (width - 2)}┤{RESET}")
            continue
        vis = visible_len(row)
        if vis > inner_width:
            row = truncate_plain(strip_ansi(row), inner_width)
            vis = len(row)
        pad = " " * (inner_width - vis)
        print(f"{border_color}│{RESET} {row}{pad} {border_color}│{RESET}")

    print(f"{border_color}╰{'─' * (width - 2)}╯{RESET}", flush=True)


@contextmanager
def dots12_loader(status: str):
    """Show a Telegram-blue dots12 spinner while synchronous work runs."""
    stop_event = threading.Event()

    def _spin() -> None:
        i = 0
        while not stop_event.is_set():
            frame = DOTS12_FRAMES[i % len(DOTS12_FRAMES)]
            sys.stdout.write(f"\r\033[K  {TG_SKY}{BOLD}{frame}{RESET} {TG_LIGHT}{status}{RESET}")
            sys.stdout.flush()
            i += 1
            time.sleep(0.08)

    if sys.stdout.isatty():
        sys.stdout.write(HIDE_CURSOR)
        t = threading.Thread(target=_spin, daemon=True)
        t.start()
        try:
            yield
        finally:
            stop_event.set()
            t.join()
            sys.stdout.write(f"\r\033[K{SHOW_CURSOR}")
            sys.stdout.flush()
    else:
        yield


class AsyncSpinner:
    """Thread-backed dots12 spinner that can pause cleanly around boxed output."""

    def __init__(self, status_fn: Callable[[], str]) -> None:
        self._status_fn = status_fn
        self._stop = threading.Event()
        self._paused = threading.Event()
        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        self._isatty = sys.stdout.isatty()

    def start(self) -> None:
        if not self._isatty:
            return
        sys.stdout.write(HIDE_CURSOR)
        sys.stdout.flush()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        i = 0
        while not self._stop.is_set():
            if not self._paused.is_set():
                with self._lock:
                    if not self._paused.is_set() and not self._stop.is_set():
                        frame = DOTS12_FRAMES[i % len(DOTS12_FRAMES)]
                        text = self._status_fn()
                        sys.stdout.write(f"\r\033[K  {TG_SKY}{BOLD}{frame}{RESET} {TG_LIGHT}{text}{RESET}")
                        sys.stdout.flush()
                        i += 1
            time.sleep(0.08)

    def pause(self) -> None:
        if not self._isatty:
            return
        with self._lock:
            self._paused.set()
            sys.stdout.write("\r\033[K")
            sys.stdout.flush()

    def resume(self) -> None:
        if not self._isatty:
            return
        with self._lock:
            self._paused.clear()

    def stop(self) -> None:
        if not self._isatty:
            return
        self._stop.set()
        if self._thread is not None:
            self._thread.join()
        sys.stdout.write(f"\r\033[K{SHOW_CURSOR}")
        sys.stdout.flush()
