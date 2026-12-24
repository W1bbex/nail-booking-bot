<div align="center">

# Nail Atelier

**Telegram-бот и Mini App для онлайн-записи и управления расписанием студии красоты.**

[![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB?style=for-the-badge&logo=python&logoColor=white)](https://www.python.org/)
[![Tests](https://img.shields.io/endpoint?url=https://gist.githubusercontent.com/W1bbex/459f378489d53b17ac5961f94e7a5184/raw/nail-booking-bot.json&style=for-the-badge)](https://github.com/W1bbex/nail-booking-bot/actions/workflows/tests.yml)
[![License](https://img.shields.io/badge/License-MIT-22C55E?style=for-the-badge)](./LICENSE)

</div>

Сервис объединяет Telegram-бота (`aiogram 3`), REST API (`FastAPI`), SQLite-хранилище (`SQLAlchemy 2.0` + `aiosqlite`) и веб-приложение Telegram Mini App для клиентов и администраторов студии.

## Возможности

- **Telegram Mini App для клиентов.** Пошаговая запись (услуга -> мастер или любой свободный -> дата -> слот -> контакты -> подтверждение), маска телефона `+7 (XXX) XXX-XX-XX`, вкладка «Мои записи» с отменой, поддержка BackButton и светлой/тёмной темы.
- **Клиентское меню бота.** Кнопки записи, просмотра своих визитов, услуг/цен, информации о студии и контактов, а также уведомления-подтверждения в личные сообщения.
- **Панель администратора.** Команды `/admin`, `/schedule`, `/services_admin`, `/block`, `/unblock`, `/manual_book`, `/backup`: навигация по дням, сводка по кассе и записям, блокировка интервалов, редактирование прайса и ручная запись.
- **Разграничение доступа и защита от гонок.** Админский API `/api/admin/*` проверяет HMAC-SHA256 `initData` и допускает только Telegram ID из `admin_telegram_ids` в `config.json`. Роль `master` доступа к этим операциям не даёт. Двойная бронь исключается блокировкой `asyncio.Lock` и частичным уникальным индексом SQLite `idx_unique_active_master_slot`.

## Архитектура

| Слой | Назначение |
| :--- | :--- |
| `core/` | Конфигурация (`.env` + `config.json`), модели SQLAlchemy, доменные сервисы бронирования, расписания, каталога, слотов, HMAC-авторизации, бэкапов и логирования |
| `notifiers/` | Транзакционный outbox уведомлений с арендой (lease), ретраями и синхронизацией карточек в Telegram |
| `api/` | FastAPI-приложение, DI-зависимости, Pydantic-схемы, клиентские и админские маршруты |
| `ui/` | Форматирование текстов, карточек, уведомлений и inline-клавиатур без I/O |
| `handlers/` | Тонкие обработчики команд и FSM-диалогов для клиента, мастера и администратора |
| `miniapp/` | Статический интерфейс Telegram Mini App (HTML/CSS/JS) |
| `alembic/` | Асинхронные миграции схемы SQLite |
| `bot.py`, `launcher.py` | Точки входа сервиса (FastAPI + aiogram polling) и интерактивной консольной панели |

## Быстрый старт

1. Запустите `run.bat` на Windows (или выполните команды вручную):
   ```powershell
   python -m venv .venv
   .\.venv\Scripts\activate
   pip install -e ".[dev]"
   ```
2. Откройте консольную панель (`python launcher.py`):
   - **Пункт 1** — локальный предпросмотр Mini App без реального токена (`NAIL_LOCAL_PREVIEW=1`).
   - **Пункт 2** — мастер настройки токена `@BotFather`, адреса сервера и автопривязки администратора.
   - **Пункт 3** — запуск бота и API.
3. Локальный предпросмотр напрямую:
   ```powershell
   $env:NAIL_LOCAL_PREVIEW="1"; python bot.py
   ```
   - Mini App: `http://127.0.0.1:8080/miniapp/`
   - OpenAPI / Swagger: `http://127.0.0.1:8080/docs`
   - Healthcheck: `http://127.0.0.1:8080/api/health`

## Сценарий проверки в браузере

1. Запустите локальный предпросмотр и откройте `http://127.0.0.1:8080/miniapp/`.
2. Выберите тестовый профиль в верхней панели (`Клиент Дарья` / `Клиент Мария` / `Мастер` / `Админ`).
3. Оформите запись (услуга, мастер, дата, слот, телефон) и проверьте, что длительность услуги резервируется целиком.
4. Перейдите во вкладку «Мои записи» и проверьте статус и кнопку отмены.
5. Переключитесь на `Админ` и проверьте расписание; у профиля `Мастер` админпанель недоступна.

## Подключение к Telegram

1. Создайте бота через `@BotFather` и запишите токен в `.env`:
   ```dotenv
   BOT_TOKEN=123456789:AA...
   ```
2. Поднимите HTTPS-туннель (например, Cloudflare Tunnel или `ngrok http 8080`) и укажите адрес в `data/config.json` (`public_url`; если его нет, используется корневой `config.json` / шаблон `config.example.json`).
3. Настройте кнопку меню у `@BotFather` командой `/setmenubutton`, указав адрес Mini App.

## Разработка и проверка

```powershell
ruff check .
mypy core api handlers notifiers ui bot.py console_mouse.py launcher.py owner_setup.py setup_wizard.py wizard_ui.py
pytest --cov=api --cov=core --cov=handlers --cov=notifiers --cov=ui --cov=bot --cov=console_mouse --cov=launcher --cov=owner_setup --cov=setup_wizard --cov=wizard_ui --cov-fail-under=85
```

Тесты проверяют подбор слотов, исключение блокировок и обедов, ролевую модель (HMAC `initData` и запрет доступа к 21 админской операции для клиента и мастера), конкурентную защиту от двойной брони, транзакционный outbox и архитектурные границы.

## Лицензия

Проект распространяется под лицензией [MIT](./LICENSE).
