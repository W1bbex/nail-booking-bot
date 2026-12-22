"""Small, consistent terminal controls for the setup wizard."""

from __future__ import annotations

import os
import shutil
import sys
import textwrap
from collections.abc import Callable, Sequence
from typing import Any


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


def _read_win32_field(prompt: str, default: str) -> str:
    if sys.platform != "win32":
        raise OSError("Windows console input is supported on win32 only")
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


def field(label: str, default: str = "") -> str:
    prompt = f"  {label}" + (f" [{default}]" if default else "") + ": "
    if sys.platform != "win32" or not sys.stdin.isatty() or not sys.stdout.isatty():
        value = input(prompt).strip()
        if value == "\x1b":
            raise KeyboardInterrupt
        return value or default
    return _read_win32_field(prompt, default)


def _fallback_choose(
    title: str,
    options: tuple[tuple[str, str], ...],
    lines: Sequence[object] = (),
) -> str:
    panel(title, lines)
    for key, label in options:
        print(f"  {key}. {label}")
    return field("Выбор", options[0][0])


def handle_choice_key(
    key: Any,
    keys: tuple[str, ...],
    selected: int,
    *,
    on_escape: str | None = None,
) -> tuple[str | None, int, bool]:
    vk = getattr(key, "virtual_key", 0)
    if vk == 0x1B:
        if on_escape is not None:
            return on_escape, selected, False
        raise KeyboardInterrupt
    if vk == 0x0D:
        return keys[selected], selected, False
    if vk in (0x26, 0x28):
        return None, (selected + (-1 if vk == 0x26 else 1)) % len(keys), True
    char_val = getattr(getattr(key, "char", None), "unicode", "")
    if char_val in keys:
        return str(char_val), selected, False
    return None, selected, False


def handle_choice_mouse(
    mouse: Any,
    keys: tuple[str, ...],
    selected: int,
    armed: int | None,
    left: bool,
    *,
    hit_index: Callable[[int, int], int | None],
) -> tuple[str | None, int, int | None, bool, bool]:
    flags = getattr(mouse, "flags", 0)
    buttons = getattr(mouse, "buttons", 0)
    if flags == 4:
        raw_delta = (buttons >> 16) & 0xFFFF
        if raw_delta != 0:
            delta = -1 if raw_delta < 32768 else 1
            return None, max(0, min(len(keys) - 1, selected + delta)), None, left, True
    pressed = bool(buttons & 1)
    pos = getattr(mouse, "position", None)
    if pressed and not left and flags in (0, 2) and pos is not None:
        index = hit_index(pos.x, pos.y)
        if index is None or not (0 <= index < len(keys)):
            return None, selected, None, pressed, False
        if armed == index:
            return keys[index], selected, index, pressed, False
        if selected != index:
            return None, index, index, True, True
        return None, selected, index, pressed, False
    return None, selected, armed, pressed, False


def read_choice_events(
    console: Any,
    keys: tuple[str, ...],
    render: Callable[[int], Callable[[int, int], int | None]],
    *,
    on_escape: str | None = None,
    selected: int = 0,
    armed: int | None = None,
    left_down: bool = False,
) -> str:
    """Shared interactive console event loop for keyboard, wheel, and mouse selection."""
    while True:
        clear()
        console.enable_mouse()
        hit_index = render(selected)
        sys.stdout.flush()
        while True:
            event = console.read()
            if event.event_type == 1 and event.event.key.down:
                chosen, selected, redraw = handle_choice_key(
                    event.event.key, keys, selected, on_escape=on_escape
                )
                if chosen is not None:
                    return chosen
                if redraw:
                    armed = None
                    break
            elif event.event_type == 2:
                chosen, selected, armed, left_down, redraw = handle_choice_mouse(
                    event.event.mouse, keys, selected, armed, left_down, hit_index=hit_index
                )
                if chosen is not None:
                    return chosen
                if redraw:
                    break


def choose(
    title: str,
    options: tuple[tuple[str, str], ...],
    lines: Sequence[object] = (),
) -> str:
    if os.name != "nt" or not sys.stdin.isatty() or not sys.stdout.isatty():
        return _fallback_choose(title, options, lines)
    from console_mouse import ConsoleInput
    from launcher import enable_color

    keys = tuple(opt_key for opt_key, _ in options)
    try:
        with ConsoleInput() as console:
            def _render(current: int) -> Callable[[int, int], int | None]:
                panel(title, lines)
                _x, origin_y = console.cursor()
                for index, (_key, label) in enumerate(options):
                    row = f"  {'›' if index == current else ' '}  {label}"
                    print(f"\033[7m{row}\033[0m" if index == current and enable_color() else row)
                    print()
                print("  ↑↓ / колесо / мышь — выбор  ·  Enter — дальше  ·  Esc — назад", flush=True)
                return lambda x, y: (y - origin_y) // 2 if 2 <= x <= 60 else None

            return read_choice_events(console, keys, _render)
    except (OSError, Exception):
        return _fallback_choose(title, options, lines)
