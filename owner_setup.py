"""Validate a bot and identify its owner during interactive setup."""

from __future__ import annotations

import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from typing import Any


class SetupError(Exception):
    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


def api_call(token: str, method: str, params: dict[str, Any] | None = None) -> Any:
    url = f"https://api.telegram.org/bot{token}/{method}"
    body = urllib.parse.urlencode(params or {}).encode("utf-8")
    try:
        with urllib.request.urlopen(urllib.request.Request(url, data=body), timeout=8) as response:
            result = json.load(response)
    except urllib.error.HTTPError as exc:
        if exc.code == 401:
            raise SetupError(
                "Telegram отклонил токен. Откройте @BotFather → /mybots → ваш бот → API Token, скопируйте токен целиком и вставьте снова.",
                status_code=401,
            ) from None
        if exc.code == 409:
            raise SetupError(
                "Бот уже запущен в другом месте. Остановите его и повторите настройку.",
                status_code=409,
            ) from None
        raise SetupError(f"Telegram вернул ошибку {exc.code}. Попробуйте позже.", status_code=exc.code) from None
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        raise SetupError("Не удалось связаться с Telegram. Проверьте интернет и повторите попытку.") from None
    if not isinstance(result, dict) or not result.get("ok"):
        raise SetupError("Telegram не выполнил запрос. Попробуйте повторить настройку.")
    return result.get("result")


def mini_app_status(token: str, bot: dict[str, Any]) -> tuple[str, str]:
    """Report only the configuration states exposed by the Bot API."""
    main = bot.get("has_main_web_app")
    if main is True:
        main_status = "Main App: включён."
    elif main is False:
        main_status = "Main App: отключён."
    else:
        main_status = "Main App: Telegram не сообщил статус."
    try:
        button = api_call(token, "getChatMenuButton")
    except SetupError:
        return main_status, "Menu Button: не удалось проверить."
    if not isinstance(button, dict):
        return main_status, "Menu Button: Telegram не сообщил статус."
    if button.get("type") == "web_app":
        menu_status = "Menu Button: настроен для Mini App."
    elif button.get("type") in ("default", "commands"):
        menu_status = "Menu Button: открывает команды, а не Mini App."
    else:
        menu_status = "Menu Button: Telegram не сообщил статус."
    return main_status, menu_status


def _poll_escape_pressed() -> bool:
    if sys.platform != "win32":
        return False
    try:
        import msvcrt

        if msvcrt.kbhit():
            key = msvcrt.getwch()
            if key == "\x1b":
                return True
            if key in ("\x00", "\xe0"):
                msvcrt.getwch()
    except ImportError:
        pass
    return False


def _extract_start_candidate(
    update: object,
    *,
    started: int,
    seen_update_ids: set[int],
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]] | None:
    if not isinstance(update, dict):
        return None
    update_id = update.get("update_id")
    if type(update_id) is int:
        if update_id in seen_update_ids:
            return None
        seen_update_ids.add(update_id)
    message = update.get("message") or {}
    chat = message.get("chat") or {}
    user = message.get("from") or {}
    cmd_parts = (message.get("text") or "").split(maxsplit=1)[0:1]
    command = cmd_parts[0].split("@", 1)[0] if cmd_parts else ""
    msg_date = message.get("date")
    if (
        type(msg_date) is not int
        or msg_date < started
        or chat.get("type") != "private"
        or user.get("is_bot")
        or not user.get("id")
        or command != "/start"
    ):
        return None
    return message, chat, user


def _confirm_owner_candidate(
    token: str,
    message: dict[str, Any],
    chat: dict[str, Any],
    user: dict[str, Any],
    *,
    expected_username: str | None,
) -> int | None:
    from wizard_ui import choose

    if expected_username and (user.get("username") or "").casefold() != expected_username.casefold():
        print("  Это другой аккаунт. Ждём /start от указанного пользователя.")
        return None
    try:
        api_call(token, "sendMessage", {"chat_id": chat["id"], "text": "Проверьте терминал."})
    except SetupError:
        print("  Не удалось отправить ответ в Telegram. Проверьте профиль ниже.")
    name = " ".join(filter(None, (user.get("first_name"), user.get("last_name")))) or "Без имени"
    name = "".join(ch for ch in name if ch.isprintable())
    handle = "@" + user["username"] if user.get("username") else "имя пользователя не указано"
    stamp = datetime.fromtimestamp(message["date"]).strftime("%H:%M:%S")
    print(f"\n  {stamp}  {name}  |  ID: {user['id']}  |  {handle}")
    if expected_username:
        print(f"  @{expected_username} найден. Владелец определён.")
        return int(user["id"])
    answer = choose(
        "Назначить владельцем?",
        (("1", "Да, это мой аккаунт"), ("2", "Нет, ждать другого")),
        (name, f"ID: {user['id']} · {handle}"),
    )
    if answer in ("1", "д", "да", "y", "yes"):
        return int(user["id"])
    print("  Не назначаем администратора. Отправьте /start ещё раз с нужного аккаунта.")
    return None


def _is_fatal_setup_error(exc: SetupError) -> bool:
    return exc.status_code in (401, 409) or "отклонил токен" in str(exc) or "уже запущен" in str(exc)


def _match_owner_from_updates(
    token: str,
    updates: list[Any],
    *,
    started: int,
    seen_update_ids: set[int],
    expected_username: str | None,
) -> tuple[int | None, bool]:
    prev_seen = len(seen_update_ids)
    for update in updates:
        candidate = _extract_start_candidate(update, started=started, seen_update_ids=seen_update_ids)
        if candidate is None:
            continue
        owner_id = _confirm_owner_candidate(token, *candidate, expected_username=expected_username)
        if owner_id is not None:
            return owner_id, False
    return None, bool(updates) and len(seen_update_ids) == prev_seen


def identify_owner(token: str, username: str, *, timeout: float = 180, expected_username: str | None = None) -> int | None:
    from wizard_ui import clear, panel

    webhook = api_call(token, "getWebhookInfo")
    if isinstance(webhook, dict) and webhook.get("url"):
        raise SetupError("У бота включён webhook. Для настройки нужен свободный тестовый бот; webhook не изменён.")

    clear()
    panel(
        "Ждём сообщение в Telegram",
        (
            f"Откройте @{username} и отправьте /start.",
            f"Ждём @{expected_username}." if expected_username else "Покажем профиль первого написавшего.",
            "Esc / Ctrl+C — назад. Ожидание до 3 минут.",
        ),
    )
    started = int(time.time()) - 60
    deadline = time.monotonic() + timeout
    seen_update_ids: set[int] = set()
    warned_stale_batch = False
    while time.monotonic() < deadline:
        if _poll_escape_pressed():
            return None
        # Never send `offset` from setup wizard so pending updates in Telegram queue are not acknowledged/discarded
        try:
            updates = api_call(token, "getUpdates", {"timeout": 2, "allowed_updates": '["message"]'})
        except SetupError as exc:
            if _is_fatal_setup_error(exc):
                raise
            time.sleep(1)
            continue
        if not isinstance(updates, list):
            time.sleep(1)
            continue
        owner_id, all_seen = _match_owner_from_updates(
            token, updates, started=started, seen_update_ids=seen_update_ids, expected_username=expected_username
        )
        if owner_id is not None:
            return owner_id
        if all_seen:
            if not warned_stale_batch and len(updates) >= 100:
                print("  В очереди Telegram скопилось >=100 старых сообщений; подождём немного перед повтором.")
                warned_stale_batch = True
            time.sleep(1.5)
    print("  Время ожидания истекло. Повторите настройку, когда будете готовы.")
    return None
