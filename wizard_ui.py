"""Small, consistent terminal controls for the setup wizard."""

from __future__ import annotations

import os
import shutil
import sys
import textwrap
from collections.abc import Sequence


def clear() -> None:
    if os.name == "nt" and sys.stdout.isatty():
        os.system("cls")


def panel(title: str, lines: Sequence[object] = ()) -> None:
    from launcher import enable_color
    width = max(25, min(58, shutil.get_terminal_size((80, 25)).columns - 6))
    print("\n  ┌" + "─" * width + "┐")
    heading = f" {title} "[:width].ljust(width)
    print("  │" + (f"\033[7m{heading}\033[0m" if enable_color() else heading) + "│")
    print("  ├" + "─" * width + "┤")
    for line in lines:
        for part in textwrap.wrap(str(line), width=width - 4) or [""]:
            print("  │  " + part.ljust(width - 4) + "  │")
    print("  └" + "─" * width + "┘")


def field(label: str, default: str = "") -> str:
    prompt = f"  {label}" + (f" [{default}]" if default else "") + ": "
    if sys.platform != "win32" or not sys.stdin.isatty() or not sys.stdout.isatty():
        value = input(prompt).strip()
        if value == "\x1b":
            raise KeyboardInterrupt
        return value or default
    import msvcrt

    from setup_wizard import clipboard_text
    print(prompt, end="", flush=True)
    chars: list[str] = []
    length = 0
    while True:
        key = msvcrt.getwch()
        if key in ("\x1b", "\x03"):
            raise KeyboardInterrupt
        if key in ("\r", "\n"):
            print()
            return "".join(chars).strip() or default
        if key == "\b":
            if chars:
                chars.pop()
        elif key == "\x16":
            chars.extend(ch for ch in (clipboard_text() or "") if ch.isprintable())
        elif key in ("\x00", "\xe0"):
            msvcrt.getwch()
        elif key.isprintable():
            chars.append(key)
        available = max(1, shutil.get_terminal_size((80, 25)).columns - len(prompt) - 2)
        visible = "".join(chars)[-available:]
        print("\r" + prompt + visible + " " * max(0, length - len(visible)), end="", flush=True)
        length = len(visible)


def _fallback_choose(
    title: str,
    options: tuple[tuple[str, str], ...],
    lines: Sequence[object] = (),
) -> str:
    panel(title, lines)
    for key, label in options:
        print(f"  {key}. {label}")
    return field("Выбор", options[0][0])


def _handle_choose_key(
    key: object,
    options: tuple[tuple[str, str], ...],
    selected: int,
) -> tuple[str | None, int, bool]:
    vk = getattr(key, "virtual_key", 0)
    if vk == 0x1B:
        raise KeyboardInterrupt
    if vk == 13:
        return options[selected][0], selected, False
    if vk in (0x26, 0x28):
        return None, (selected + (-1 if vk == 0x26 else 1)) % len(options), True
    char_val = getattr(getattr(key, "char", None), "unicode", "")
    if char_val in {opt_key for opt_key, _ in options}:
        return str(char_val), selected, False
    return None, selected, False


def _handle_choose_mouse(
    mouse: object,
    origin_y: int,
    options: tuple[tuple[str, str], ...],
    selected: int,
    armed: int | None,
    left: bool,
) -> tuple[str | None, int, int | None, bool, bool]:
    flags = getattr(mouse, "flags", 0)
    buttons = getattr(mouse, "buttons", 0)
    if flags == 4:
        raw_delta = (buttons >> 16) & 0xFFFF
        if raw_delta != 0:
            delta = -1 if raw_delta < 32768 else 1
            return None, max(0, min(len(options) - 1, selected + delta)), None, left, True
    pressed = bool(buttons & 1)
    pos = getattr(mouse, "position", None)
    if pressed and not left and flags in (0, 2) and pos is not None:
        row = (pos.y - origin_y) // 2
        if 0 <= row < len(options) and 2 <= pos.x <= 60:
            if armed == row:
                return options[row][0], selected, armed, pressed, False
            return None, row, row, True, True
        return None, selected, None, pressed, False
    return None, selected, armed, pressed, False


def choose(
    title: str,
    options: tuple[tuple[str, str], ...],
    lines: Sequence[object] = (),
) -> str:
    if os.name != "nt" or not sys.stdin.isatty() or not sys.stdout.isatty():
        return _fallback_choose(title, options, lines)
    from console_mouse import ConsoleInput
    from launcher import enable_color
    selected, armed, left = 0, None, False
    try:
        with ConsoleInput() as console:
            while True:
                clear()
                console.enable_mouse()
                panel(title, lines)
                _x, y = console.cursor()
                for index, (_key, label) in enumerate(options):
                    row = f"  {'›' if index == selected else ' '}  {label}"
                    print(f"\033[7m{row}\033[0m" if index == selected and enable_color() else row)
                    print()
                print("  ↑↓ / колесо / мышь — выбор  ·  Enter — дальше  ·  Esc — назад", flush=True)
                while True:
                    event = console.read()
                    if event.event_type == 1 and event.event.key.down:
                        chosen, selected, redraw = _handle_choose_key(event.event.key, options, selected)
                        if chosen is not None:
                            return chosen
                        if redraw:
                            armed = None
                            break
                    elif event.event_type == 2:
                        chosen, selected, armed, left, redraw = _handle_choose_mouse(
                            event.event.mouse, y, options, selected, armed, left
                        )
                        if chosen is not None:
                            return chosen
                        if redraw:
                            break
    except (OSError, Exception):
        return _fallback_choose(title, options, lines)
