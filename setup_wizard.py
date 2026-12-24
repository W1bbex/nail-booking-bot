"""Interactive local configuration for Nail Atelier."""

from __future__ import annotations

import getpass
import json
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from dotenv import dotenv_values

from core.config import PREVIEW_ADMIN_TELEGRAM_ID
from core.lock import SingleInstanceLock
from owner_setup import SetupError, api_call, identify_owner, mini_app_status

ROOT = Path(__file__).resolve().parent


def show_error(message: str) -> None:
    from launcher import enable_color
    print(f"\033[31m{message}\033[0m" if enable_color() else message)


def clipboard_text() -> str | None:
    """Read Unicode text only on an explicit Ctrl+V, without displaying it."""
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.GetClipboardData.argtypes = [wintypes.UINT]
    user32.GetClipboardData.restype = wintypes.HANDLE
    kernel32.GlobalLock.argtypes = [wintypes.HANDLE]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [wintypes.HANDLE]
    if not user32.OpenClipboard(None):
        return None
    try:
        handle = user32.GetClipboardData(13)  # CF_UNICODETEXT
        if not handle:
            return None
        address = kernel32.GlobalLock(handle)
        if not address:
            return None
        try:
            return ctypes.wstring_at(address)
        finally:
            kernel32.GlobalUnlock(handle)
    finally:
        user32.CloseClipboard()


def token_hint(token: str) -> tuple[int | None, bool]:
    """Typical token shape is only a hint; Telegram performs the actual validation."""
    prefix, separator, suffix = token.partition(":")
    if not separator or not prefix.isascii() or not prefix.isdigit():
        return None, False
    expected = len(prefix) + 1 + 35
    looks_typical = bool(re.fullmatch(r"[A-Za-z0-9_-]{35}", suffix))
    return expected, looks_typical


def token_display(token: str, width: int) -> tuple[str, bool]:
    expected, looks_typical = token_hint(token)
    count = f"{len(token)} / ~{expected}" if expected is not None else str(len(token))
    status = "формат похож" if looks_typical else "проверьте формат"
    prefix = "  Токен: "
    suffix = f"  < {count} >  {status}"
    available = max(0, width - 1 - len(prefix) - len(suffix))
    if available < len(token):
        masked = "*" * max(0, available - 1) + ("…" if available else "")
    else:
        masked = "*" * len(token)
    text = prefix + masked + suffix
    if len(text) >= width:
        text = (f"  Токен: < {len(token)} >")[:max(0, width - 1)]
    return text, looks_typical


def _render_token_line(token: str, colored: bool, previous_width: int) -> int:
    columns = shutil.get_terminal_size((80, 25)).columns
    plain_line, looks_typical = token_display(token, columns)
    padding = " " * max(0, min(previous_width, columns - 1) - len(plain_line))
    rendered = f"\033[{'32' if looks_typical else '31'}m{plain_line}\033[0m" if colored else plain_line
    print(f"\r{rendered}{padding}", end="", flush=True)
    return len(plain_line)


def _apply_token_key(key: str, chars: list[str], msvcrt: Any) -> bool:
    if key == "\x03":
        raise KeyboardInterrupt
    if key == "\b":
        if chars:
            chars.pop()
            return True
        return False
    if key == "\x16":
        pasted = clipboard_text()
        if pasted is None:
            print("\n  Не удалось прочитать буфер обмена. Попробуйте вставить ещё раз.")
        else:
            chars.extend(ch for ch in pasted if not ch.isspace())
        return True
    if key in ("\x00", "\xe0"):
        msvcrt.getwch()
        return False
    if key.isprintable() and not key.isspace():
        chars.append(key)
        return True
    return False


def read_token() -> str | None:
    if sys.platform != "win32" or not sys.stdin.isatty():
        return getpass.getpass("\n  Вставьте токен: ").strip()

    import msvcrt

    from launcher import enable_color
    print()
    chars: list[str] = []
    colored = enable_color()
    prev_width = _render_token_line("", colored, 0)
    while True:
        key = msvcrt.getwch()
        if key == "\x1b":
            print()
            return None
        if key in ("\r", "\n"):
            print()
            return "".join(chars).strip()
        if _apply_token_key(key, chars, msvcrt):
            prev_width = _render_token_line("".join(chars), colored, prev_width)


def parse_server_port(raw_port: object, default: int = 8080) -> int:
    """Validate and return TCP port from server configuration."""
    from core.config import parse_server_port as _parse_server_port

    return _parse_server_port(raw_port, default=default)


def normalize_app_url(value: str) -> str:
    value = value.strip()
    if "://" not in value:
        value = "https://" + value
    if value.lower().startswith("http://"):
        value = "https://" + value[7:]
    try:
        parsed = urlsplit(value)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username
                or parsed.password or parsed.query or parsed.fragment or any(c.isspace() for c in value)):
            raise ValueError("Некорректный адрес")
        _ = parsed.port
        path = parsed.path.rstrip("/")
        if path.endswith("/miniapp"):
            path = path[:-8]
        return f"https://{parsed.netloc}{path}"
    except ValueError:
        raise ValueError("Укажите адрес сайта, например example.org/app") from None


def configure(root: Path = ROOT, *, telegram_only: bool = False) -> bool:
    try:
        return _configure(root, telegram_only=telegram_only)
    except (KeyboardInterrupt, EOFError):
        return False


def _atomic_write_text(target: Path, content: str) -> None:
    if target.parent:
        target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.", suffix=".tmp")
    replaced = False
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
        os.replace(tmp_name, str(target))
        replaced = True
    finally:
        if not replaced and os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def _resolve_live_config_path(root: Path, env_path: Path) -> Path:
    """Resolve the active non-preview config path, never modifying tracked root config.json."""
    from core.config import get_env_value

    env_map = dotenv_values(env_path) if env_path.is_file() else {}
    raw_override = (get_env_value("NAIL_CONFIG_PATH") or str(env_map.get("NAIL_CONFIG_PATH") or "")).strip()
    if raw_override:
        candidate = Path(raw_override)
        resolved = candidate.resolve() if candidate.is_absolute() else (root / candidate).resolve()
        if resolved.name != "preview_config.json" and resolved != (root / "config.json").resolve():
            return resolved
        if resolved == (root / "config.json").resolve():
            print("  Внимание: NAIL_CONFIG_PATH указывает на корневой config.json; мастер сохранит настройки в data/config.json.")
    return root / "data" / "config.json"


def _load_wizard_config(
    config_path: Path,
    template_path: Path,
) -> tuple[dict[str, Any], dict[str, Any], bool, str | None] | None:
    from wizard_ui import field, panel

    read_path = config_path if config_path.is_file() else template_path
    initial_cfg_exists = config_path.is_file()
    try:
        initial_cfg_raw = config_path.read_text(encoding="utf-8") if initial_cfg_exists else None
        config = json.loads(read_path.read_text(encoding="utf-8")) if read_path.is_file() else {}
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        panel("Ошибка в config.json", (f"Не удалось прочитать конфигурацию: {exc}",))
        field("Enter — назад")
        return None
    if not isinstance(config, dict):
        panel("Ошибка в config.json", ("Корневой элемент конфигурации должен быть JSON-объектом.",))
        field("Enter — назад")
        return None
    server = config.get("server")
    if server is None:
        server = {}
        config["server"] = server
    elif not isinstance(server, dict):
        panel("Ошибка в config.json", ("Раздел server должен быть JSON-объектом.",))
        field("Enter — назад")
        return None
    return config, server, initial_cfg_exists, initial_cfg_raw


def _prepare_local_demo(root: Path, config: dict[str, Any], server: dict[str, Any]) -> bool:
    from wizard_ui import clear, field, panel

    try:
        port = parse_server_port(server.get("port"))
    except ValueError as err:
        panel("Ошибка в config.json", (str(err),))
        field("Enter — назад")
        return False
    demo_config = dict(config)
    demo_server = dict(server)
    demo_server.pop("dev_mode", None)
    demo_server.update(host="127.0.0.1", public_url=f"http://127.0.0.1:{port}")
    demo_config["server"] = demo_server
    raw_admins = demo_config.get("admin_telegram_ids")
    demo_admins = list(raw_admins) if isinstance(raw_admins, list) else []
    if PREVIEW_ADMIN_TELEGRAM_ID not in demo_admins:
        demo_admins.append(PREVIEW_ADMIN_TELEGRAM_ID)
    demo_config["admin_telegram_ids"] = demo_admins
    demo_config_path = root / "data" / "preview_config.json"
    _atomic_write_text(demo_config_path, json.dumps(demo_config, ensure_ascii=False, indent=2) + "\n")
    clear()
    preview_cmd = (
        "Запуск (PowerShell): powershell -NoProfile -Command '$env:NAIL_LOCAL_PREVIEW=\"1\"; python bot.py' или через launcher.py."
        if sys.platform == "win32"
        else "Запуск: NAIL_LOCAL_PREVIEW=1 python bot.py или через launcher.py."
    )
    panel(
        "Локальное демо подготовлено",
        (
            f"Конфигурация демо сохранена в {demo_config_path.relative_to(root).as_posix()}.",
            "Рабочий config.json и база studio.db не изменены.",
            preview_cmd,
        ),
    )
    return True


def _prompt_and_verify_bot_token() -> tuple[str, dict[str, Any]] | None:
    from wizard_ui import clear, panel

    clear()
    panel("1 / 3  ·  Подключаем бота", ("Вставьте токен из @BotFather.", "Enter — проверить. Esc / Ctrl+C — назад."))
    while True:
        token = read_token()
        if not token:
            return None
        if not re.fullmatch(r"\d+:[A-Za-z0-9_-]+", token):
            show_error("  Токен неполный. Скопируйте его целиком из @BotFather → API Token.")
            continue
        try:
            print("  Проверяем…", flush=True)
            bot = api_call(token, "getMe")
            if not isinstance(bot, dict) or not bot.get("is_bot") or not bot.get("username"):
                raise SetupError("Не удалось определить бота.")
            return token, bot
        except SetupError as exc:
            show_error(f"  {exc}")


def _prompt_owner_admin_id(token: str, bot: dict[str, Any], bot_label: str) -> tuple[int, str] | None:
    from wizard_ui import choose, clear, field, panel

    main_status, menu_status = mini_app_status(token, bot)
    main = "[ВКЛ]" if "включён" in main_status else "[НЕТ]" if "отключён" in main_status else "[?]"
    menu = "[ВКЛ]" if "настроен" in menu_status else "[НЕТ]" if "команды" in menu_status else "[?]"
    method = choose(
        "2 / 3  ·  Кто владелец?",
        (("1", "Определить через /start"), ("2", "Ввести Telegram ID"), ("3", "Указать @username"), ("0", "Назад")),
        (
            bot_label,
            "",
            f"{main} Кнопка приложения в профиле",
            f"{menu} Кнопка приложения в чате",
            "Настроить: @BotFather → Mini Apps → Fullsize",
        ),
    )
    if method == "0":
        return None
    clear()
    panel("Владелец", (bot_label, "Esc / Ctrl+C — назад"))
    admin: int | None = None
    expected = ""
    if method == "2":
        while True:
            value = field("Telegram ID")
            if value.isascii() and value.isdigit() and int(value) > 0:
                admin = int(value)
                break
            show_error("  Введите числовой ID.")
    elif method == "3":
        while True:
            expected = field("Ваш @username").lstrip("@")
            if re.fullmatch(r"[A-Za-z0-9_]{5,32}", expected):
                break
            show_error("  Username — от 5 до 32 латинских букв, цифр или _.")
        admin = identify_owner(token, bot["username"], expected_username=expected)
    elif method == "1":
        admin = identify_owner(token, bot["username"])
    else:
        return None

    if admin is None:
        return None
    owner_label = f"@{expected} · ID {admin}" if method == "3" else f"ID {admin}"
    return admin, owner_label


def _prompt_public_app_url(bot_label: str, owner_label: str) -> str | None:
    from wizard_ui import clear, field, panel

    clear()
    panel(
        "3 / 3  ·  Где открывать запись?",
        (bot_label, f"Владелец: {owner_label}", "", "Вставьте ссылку на приложение.", "https:// и нужный путь подставим сами."),
    )
    while True:
        raw = field("Ссылка")
        if not raw:
            return None
        try:
            return normalize_app_url(raw)
        except ValueError as exc:
            show_error(f"  {exc}")


def _merge_admin_ids(raw_existing_admins: object, admin: int) -> list[int]:
    from core.config import parse_admin_ids

    existing_admins: list[int] = []
    for parsed_id in parse_admin_ids(raw_existing_admins):
        if parsed_id not in existing_admins:
            existing_admins.append(parsed_id)
    if admin in existing_admins:
        return [admin] + [a for a in existing_admins if a != admin]
    return [admin]


def _persist_live_configuration(
    env_path: Path, config_path: Path, *, token: str, admin: int, url: str,
    config: dict[str, Any], initial_cfg_exists: bool, initial_cfg_raw: str | None,
) -> bool:
    from wizard_ui import field, panel

    current_cfg_exists = config_path.is_file()
    current_cfg_raw = config_path.read_text(encoding="utf-8") if current_cfg_exists else None
    if current_cfg_exists != initial_cfg_exists or current_cfg_raw != initial_cfg_raw:
        panel("Обнаружен конфликт изменений", (
            "Конфигурация изменилась во время работы мастера настройки.",
            "Повторите настройку заново, чтобы не затереть чужие изменения.",
        ))
        field("Enter — назад")
        return False

    had_env = env_path.exists()
    prev_env = env_path.read_text(encoding="utf-8") if had_env else ""
    lines = [line for line in prev_env.splitlines() if not re.match(r"\s*(?:export\s+)?BOT_TOKEN\s*=", line)]
    lines.append(f"BOT_TOKEN={token}")
    config["admin_telegram_ids"] = _merge_admin_ids(config.get("admin_telegram_ids", []), admin)
    config["server"].pop("dev_mode", None)
    config["server"].update(public_url=url)

    _atomic_write_text(env_path, "\n".join(lines) + "\n")
    try:
        _atomic_write_text(config_path, json.dumps(config, ensure_ascii=False, indent=2) + "\n")
    except BaseException:
        _atomic_write_text(env_path, prev_env) if had_env else env_path.unlink(missing_ok=True)
        if initial_cfg_exists and initial_cfg_raw is not None:
            _atomic_write_text(config_path, initial_cfg_raw)
        elif not initial_cfg_exists:
            config_path.unlink(missing_ok=True)
        raise
    return True


def _complete_live_setup(
    env_path: Path, config_path: Path, *, token: str, bot: dict[str, Any], bot_label: str,
    config: dict[str, Any], initial_cfg_exists: bool, initial_cfg_raw: str | None,
) -> bool:
    from wizard_ui import clear, panel

    owner = _prompt_owner_admin_id(token, bot, bot_label)
    if owner is None:
        return False
    admin, owner_label = owner
    url = _prompt_public_app_url(bot_label, owner_label)
    if url is None:
        return False
    if not _persist_live_configuration(
        env_path, config_path, token=token, admin=admin, url=url,
        config=config, initial_cfg_exists=initial_cfg_exists, initial_cfg_raw=initial_cfg_raw,
    ):
        return False
    clear()
    panel("ГОТОВО · настройки сохранены", (bot_label, f"Владелец: {owner_label}", f"Приложение: {url}/miniapp/"))
    return True


def _configure(root: Path, *, telegram_only: bool) -> bool:
    from wizard_ui import choose, field, panel

    env_path = root / ".env"
    config_path = _resolve_live_config_path(root, env_path)
    template_path = root / "config.json"
    if not template_path.is_file() and (root / "config.example.json").is_file():
        template_path = root / "config.example.json"
    loaded = _load_wizard_config(config_path, template_path)
    if loaded is None:
        return False
    config, server, initial_cfg_exists, initial_cfg_raw = loaded

    if not telegram_only:
        choice = choose("Настройка", (("2", "Подключить бота"), ("1", "Локальное демо"), ("0", "Назад")))
        if choice == "0":
            return False
        if choice == "1":
            return _prepare_local_demo(root, config, server)

    token_pair = _prompt_and_verify_bot_token()
    if token_pair is None:
        return False
    token, bot = token_pair
    bot_label = f"{bot.get('first_name') or 'Бот'} · @{bot['username']}"

    lock = SingleInstanceLock(root / "bot.lock")
    if not lock.acquire():
        panel("Бот уже запущен", ("Остановите его и повторите настройку.",))
        field("Enter — назад")
        return False
    try:
        return _complete_live_setup(
            env_path, config_path, token=token, bot=bot, bot_label=bot_label,
            config=config, initial_cfg_exists=initial_cfg_exists, initial_cfg_raw=initial_cfg_raw,
        )
    except SetupError as exc:
        panel("Не удалось продолжить", (str(exc),))
        field("Enter — назад")
        return False
    finally:
        lock.release()


if __name__ == "__main__":
    configure()
