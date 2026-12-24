import json
import sys

import pytest

from setup_wizard import (
    configure,
    normalize_app_url,
    parse_server_port,
    read_token,
    token_display,
    token_hint,
)


@pytest.mark.parametrize("value", ["example.org/demo/", "https://example.org/demo/miniapp/", "http://example.org/demo"])
def test_app_url_is_normalized(value):
    assert normalize_app_url(value) == "https://example.org/demo"


@pytest.mark.parametrize("stage", ["token", "method", "username", "owner", "url"])
def test_cancel_at_each_setup_stage_preserves_saved_settings(stage, tmp_path, monkeypatch):
    original = '{"server": {"dev_mode": true}, "admin_telegram_ids": []}'
    (tmp_path / "config.json").write_text(original, encoding="utf-8")
    (tmp_path / ".env").write_text("BOT_TOKEN=existing\n", encoding="utf-8")
    def cancel(*args, **kwargs):
        raise KeyboardInterrupt
    monkeypatch.setattr("setup_wizard.read_token", cancel if stage == "token" else lambda: "123456:abcdef")
    monkeypatch.setattr("setup_wizard.api_call", lambda *args: {"is_bot": True, "username": "sample_bot"})
    monkeypatch.setattr("setup_wizard.mini_app_status", lambda *args: ("отключён", "команды"))
    def choose(*args):
        if stage == "method":
            cancel()
        return "3" if stage == "username" else "1"
    monkeypatch.setattr("wizard_ui.choose", choose)
    monkeypatch.setattr("wizard_ui.field", lambda *args: cancel())
    monkeypatch.setattr("setup_wizard.identify_owner", cancel if stage == "owner" else lambda *args: 42)
    assert configure(tmp_path, telegram_only=True) is False
    assert (tmp_path / "config.json").read_text(encoding="utf-8") == original
    assert (tmp_path / ".env").read_text(encoding="utf-8") == "BOT_TOKEN=existing\n"


def test_token_hint_distinguishes_typical_format_from_digits():
    expected, matches = token_hint("1234567890:" + "A" * 35)
    assert expected == 46 and matches
    assert token_hint("12345678901234567890") == (None, False)
    assert token_hint("1234567890:" + "A" * 34) == (46, False)


def test_token_display_fits_narrow_terminal_without_revealing_token():
    token = "1234567890:" + "A" * 130
    line, matches = token_display(token, 52)
    assert len(line) < 52
    assert token not in line
    assert "141 / ~46" in line
    assert not matches


@pytest.mark.skipif(sys.platform != "win32", reason="Windows only")
def test_long_paste_and_backspace_never_wrap_counter(monkeypatch, capsys):
    import msvcrt
    import os

    import setup_wizard

    secret = "1234567890:" + "A" * 100
    keys = iter(["\x16", "\b", "\x1b"])
    monkeypatch.setattr(setup_wizard.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(msvcrt, "getwch", lambda: next(keys))
    monkeypatch.setattr(setup_wizard, "clipboard_text", lambda: secret)
    monkeypatch.setattr(setup_wizard.shutil, "get_terminal_size", lambda *args, **kwargs: os.terminal_size((52, 25)))
    assert read_token() is None
    output = capsys.readouterr().out
    assert secret not in output
    assert all(len(line) < 52 for line in output.replace("\n", "\r").split("\r"))
    assert "111 / ~46" in output and "110 / ~46" in output


@pytest.mark.skipif(sys.platform != "win32", reason="Windows console key handling")
def test_escape_cancels_secret_input_without_echo(monkeypatch, capsys):
    import msvcrt

    import setup_wizard

    keys = iter(["s", "e", "c", "\x1b"])
    monkeypatch.setattr(setup_wizard.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(msvcrt, "getwch", lambda: next(keys))
    assert read_token() is None
    assert "sec" not in capsys.readouterr().out


@pytest.mark.skipif(sys.platform != "win32", reason="Windows console clipboard input")
def test_ctrl_v_pastes_token_without_exposing_it(monkeypatch, capsys):
    import msvcrt

    import setup_wizard

    keys = iter(["\x16", "\r"])
    monkeypatch.setattr(setup_wizard.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(msvcrt, "getwch", lambda: next(keys))
    monkeypatch.setattr(setup_wizard, "clipboard_text", lambda: " 123456 :abc def\n")
    assert read_token() == "123456:abcdef"
    output = capsys.readouterr().out
    assert "123456:abcdef" not in output
    assert "*************" in output


@pytest.mark.skipif(sys.platform != "win32", reason="Windows console key handling")
def test_token_entry_ignores_accidental_spaces(monkeypatch, capsys):
    import msvcrt

    import setup_wizard

    keys = iter([" ", "1", "2", "3", ":", "a", " ", "b", " ", "\r"])
    monkeypatch.setattr(setup_wizard.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(msvcrt, "getwch", lambda: next(keys))
    assert read_token() == "123:ab"
    assert "123:ab" not in capsys.readouterr().out


def test_cancel_does_not_change_settings(tmp_path, monkeypatch):
    config = '{"server": {"dev_mode": true}}'
    (tmp_path / "config.json").write_text(config, encoding="utf-8")
    (tmp_path / ".env").write_text("BOT_TOKEN=existing\n", encoding="utf-8")
    monkeypatch.setattr("setup_wizard.read_token", lambda: None)
    assert not configure(tmp_path, telegram_only=True)
    assert (tmp_path / "config.json").read_text(encoding="utf-8") == config
    assert (tmp_path / ".env").read_text(encoding="utf-8") == "BOT_TOKEN=existing\n"


def test_invalid_token_can_be_retried_then_cancelled(tmp_path, monkeypatch, capsys):
    (tmp_path / "config.json").write_text('{"server": {"dev_mode": true}}', encoding="utf-8")
    tokens = iter(["incomplete", None])
    monkeypatch.setattr("setup_wizard.read_token", lambda: next(tokens))
    assert not configure(tmp_path, telegram_only=True)
    assert "@BotFather" in capsys.readouterr().out
    assert not (tmp_path / ".env").exists()


def test_telegram_setup_disables_demo_and_preserves_other_secrets(tmp_path, monkeypatch, capsys):
    config = {"server": {"host": "127.0.0.1", "port": 8080, "dev_mode": True}, "admin_telegram_ids": []}
    (tmp_path / "config.json").write_text(json.dumps(config), encoding="utf-8")
    (tmp_path / ".env").write_text("SECRET_KEY=keep\nBOT_TOKEN=old\n", encoding="utf-8")
    answers = iter(["2", "1", "https://example.org"])
    monkeypatch.setattr("builtins.input", lambda prompt: next(answers))
    monkeypatch.setattr("getpass.getpass", lambda prompt: "123456:abcdefghijklmnopqrstuvwxyz")
    monkeypatch.setattr("setup_wizard.api_call", lambda *args: {"is_bot": True, "username": "example_bot"})
    monkeypatch.setattr("setup_wizard.mini_app_status", lambda *args: ("Main App: статус", "Menu Button: статус"))
    monkeypatch.setattr("setup_wizard.identify_owner", lambda *args: 42)
    assert configure(tmp_path)
    result = json.loads((tmp_path / "data" / "config.json").read_text(encoding="utf-8"))
    assert "dev_mode" not in result["server"]
    assert result["admin_telegram_ids"] == [42]
    assert json.loads((tmp_path / "config.json").read_text(encoding="utf-8")) == config
    assert "SECRET_KEY=keep" in (tmp_path / ".env").read_text(encoding="utf-8")
    output = capsys.readouterr().out
    assert "Fullsize" in output and "@example_bot" in output and "настройки сохранены" in output


def test_https_address_validation():
    assert normalize_app_url("https://example.org") == "https://example.org"
    assert normalize_app_url("example.org") == "https://example.org"
    assert normalize_app_url("http://example.org") == "https://example.org"
    with pytest.raises(ValueError):
        normalize_app_url("ftp://example.org")
    with pytest.raises(ValueError):
        normalize_app_url("https://user:pass@example.org")


def test_owner_can_be_confirmed_by_numeric_id(tmp_path, monkeypatch):
    config = {"server": {"host": "127.0.0.1", "dev_mode": True}, "admin_telegram_ids": []}
    (tmp_path / "config.json").write_text(json.dumps(config), encoding="utf-8")
    answers = iter(["2", "42", "https://example.org/demo/miniapp/"])
    monkeypatch.setattr("builtins.input", lambda prompt: next(answers))
    monkeypatch.setattr("setup_wizard.read_token", lambda: "123456:abcdef")
    monkeypatch.setattr("setup_wizard.api_call", lambda *args: {"is_bot": True, "username": "example_bot"})
    monkeypatch.setattr("setup_wizard.mini_app_status", lambda *args: ("Main App: отключён", "Menu Button: команды"))
    assert configure(tmp_path, telegram_only=True)
    result = json.loads((tmp_path / "data" / "config.json").read_text(encoding="utf-8"))
    assert result["admin_telegram_ids"] == [42]
    assert result["server"]["public_url"] == "https://example.org/demo"


def test_preview_uses_local_demo_without_changing_configuration(tmp_path, monkeypatch):
    from core import config as cfg_module

    (tmp_path / "config.json").write_text(
        json.dumps({"server": {"host": "0.0.0.0", "port": 9090, "dev_mode": False}}),
        encoding="utf-8",
    )
    (tmp_path / ".env").write_text("", encoding="utf-8")
    monkeypatch.setattr(cfg_module, "CONFIG_PATH", tmp_path / "config.json")
    monkeypatch.setattr(cfg_module, "ENV_PATH", tmp_path / ".env")
    monkeypatch.setenv("NAIL_LOCAL_PREVIEW", "1")
    settings = cfg_module.Settings()
    assert settings.dev_mode is True
    assert settings.host == "127.0.0.1"
    assert settings.port == 9090
    assert settings.public_url == f"http://127.0.0.1:{settings.port}"


def test_normalize_app_url_accepts_uppercase_http_and_parse_server_port():
    assert normalize_app_url("HTTP://example.org/app/") == "https://example.org/app"
    assert parse_server_port(None) == 8080
    assert parse_server_port("9090") == 9090
    for invalid in (True, False, 0, 70000, "not-a-port"):
        with pytest.raises(ValueError):
            parse_server_port(invalid)


def test_local_demo_choice_writes_isolated_preview_config_without_mutating_live_config(
    tmp_path, monkeypatch
):
    from core.config import PREVIEW_ADMIN_TELEGRAM_ID

    live_config = {
        "server": {"host": "0.0.0.0", "port": 8080, "dev_mode": False, "public_url": "https://prod.example.org"},
        "admin_telegram_ids": [42],
        "salon": {"name": "Live Salon"},
    }
    live_raw = json.dumps(live_config, ensure_ascii=False, indent=2)
    (tmp_path / "config.json").write_text(live_raw, encoding="utf-8")

    monkeypatch.setattr("wizard_ui.choose", lambda *args, **kwargs: "1")
    monkeypatch.setattr("wizard_ui.clear", lambda: None)
    monkeypatch.setattr("wizard_ui.panel", lambda *args, **kwargs: None)

    assert configure(tmp_path, telegram_only=False) is True
    assert (tmp_path / "config.json").read_text(encoding="utf-8") == live_raw

    preview_cfg_path = tmp_path / "data" / "preview_config.json"
    assert preview_cfg_path.is_file()
    preview_cfg = json.loads(preview_cfg_path.read_text(encoding="utf-8"))
    assert "dev_mode" not in preview_cfg["server"]
    assert preview_cfg["server"]["host"] == "127.0.0.1"
    assert preview_cfg["server"]["public_url"] == "http://127.0.0.1:8080"
    assert PREVIEW_ADMIN_TELEGRAM_ID in preview_cfg["admin_telegram_ids"]


def test_configure_rolls_back_env_if_config_write_fails(tmp_path, monkeypatch):
    import setup_wizard

    orig_cfg = json.dumps({"server": {"host": "127.0.0.1", "dev_mode": True}, "admin_telegram_ids": []})
    orig_env = "BOT_TOKEN=old_secret\nOTHER=1\n"
    cfg_path = tmp_path / "data" / "config.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    env_path = tmp_path / ".env"
    cfg_path.write_text(orig_cfg, encoding="utf-8")
    env_path.write_text(orig_env, encoding="utf-8")

    answers = iter(["2", "42", "https://example.org"])
    monkeypatch.setattr("builtins.input", lambda _prompt: next(answers))
    monkeypatch.setattr("setup_wizard.read_token", lambda: "123456:abcdef")
    monkeypatch.setattr("setup_wizard.api_call", lambda *args: {"is_bot": True, "username": "example_bot"})
    monkeypatch.setattr("setup_wizard.mini_app_status", lambda *args: ("Main App: статус", "Menu Button: статус"))

    real_atomic_write = setup_wizard._atomic_write_text

    def fail_on_config(target, content):
        if target == cfg_path:
            raise OSError("Simulated disk full")
        real_atomic_write(target, content)

    monkeypatch.setattr("setup_wizard._atomic_write_text", fail_on_config)
    with pytest.raises(OSError, match="Simulated disk full"):
        configure(tmp_path, telegram_only=True)

    assert env_path.read_text(encoding="utf-8") == orig_env
    assert cfg_path.read_text(encoding="utf-8") == orig_cfg

    # Cancellation via KeyboardInterrupt (BaseException) during config write must also roll back .env
    answers_interrupt = iter(["2", "42", "https://example.org"])
    monkeypatch.setattr("builtins.input", lambda _prompt: next(answers_interrupt))

    def cancel_on_config(target, content):
        if target == cfg_path:
            raise KeyboardInterrupt
        real_atomic_write(target, content)

    monkeypatch.setattr("setup_wizard._atomic_write_text", cancel_on_config)
    assert configure(tmp_path, telegram_only=True) is False
    assert env_path.read_text(encoding="utf-8") == orig_env
    assert cfg_path.read_text(encoding="utf-8") == orig_cfg


def test_setup_wizard_preserves_other_admins_when_reconfirming_owner_and_shows_platform_cmd(
    tmp_path, monkeypatch
):
    import setup_wizard

    config = {
        "server": {"host": "127.0.0.1", "dev_mode": True},
        "admin_telegram_ids": [84, 42],
    }
    (tmp_path / "data").mkdir(parents=True, exist_ok=True)
    live_cfg = tmp_path / "data" / "config.json"
    live_cfg.write_text(json.dumps(config), encoding="utf-8")
    answers = iter(["2", "42", "https://example.org"])
    monkeypatch.setattr("builtins.input", lambda _prompt: next(answers))
    monkeypatch.setattr("setup_wizard.read_token", lambda: "123456:abcdef")
    monkeypatch.setattr("setup_wizard.api_call", lambda *args: {"is_bot": True, "username": "example_bot"})
    monkeypatch.setattr("setup_wizard.mini_app_status", lambda *args: ("Main App: статус", "Menu Button: статус"))
    assert configure(tmp_path, telegram_only=True)
    updated = json.loads(live_cfg.read_text(encoding="utf-8"))
    assert updated["admin_telegram_ids"] == [42, 84]

    # Switching to a brand-new owner replaces the admin list
    answers_new = iter(["2", "99", "https://example.org"])
    monkeypatch.setattr("builtins.input", lambda _prompt: next(answers_new))
    assert configure(tmp_path, telegram_only=True)
    switched = json.loads(live_cfg.read_text(encoding="utf-8"))
    assert switched["admin_telegram_ids"] == [99]

    # Demo hint shows isolated PowerShell command on Windows and POSIX syntax on Linux
    captured_panels: list[tuple[str, tuple[str, ...]]] = []
    monkeypatch.setattr("wizard_ui.choose", lambda *args, **kwargs: "1")
    monkeypatch.setattr("wizard_ui.clear", lambda: None)
    monkeypatch.setattr("wizard_ui.panel", lambda title, lines: captured_panels.append((title, lines)))

    monkeypatch.setattr(setup_wizard.sys, "platform", "win32")
    assert configure(tmp_path, telegram_only=False) is True
    assert any("powershell -NoProfile -Command" in line and "NAIL_LOCAL_PREVIEW" in line for line in captured_panels[-1][1])

    monkeypatch.setattr(setup_wizard.sys, "platform", "linux")
    assert configure(tmp_path, telegram_only=False) is True
    assert any("NAIL_LOCAL_PREVIEW=1 python bot.py" in line for line in captured_panels[-1][1])


def test_setup_wizard_detects_concurrent_config_edit_and_respects_env_config_path(
    tmp_path, monkeypatch
):
    custom_cfg = tmp_path / "volume" / "live_config.json"
    custom_cfg.parent.mkdir(parents=True, exist_ok=True)
    initial_data = {"server": {"dev_mode": False}, "admin_telegram_ids": [10], "salon": {"name": "Initial"}}
    custom_cfg.write_text(json.dumps(initial_data), encoding="utf-8")
    (tmp_path / ".env").write_text(f"BOT_TOKEN=old_tok\nNAIL_CONFIG_PATH={custom_cfg}\n", encoding="utf-8")

    # Simulate another process modifying custom_cfg while user completes URL prompt
    answers = iter(["2", "42"])

    def concurrent_url(_prompt):
        concurrent_data = {"server": {"dev_mode": False}, "admin_telegram_ids": [10, 777], "salon": {"name": "Updated Studio"}}
        custom_cfg.write_text(json.dumps(concurrent_data), encoding="utf-8")
        return "https://example.org"

    def field_mock(prompt, *_args):
        if "Ссылка" in prompt:
            return concurrent_url(prompt)
        return next(answers, "")

    monkeypatch.setattr("wizard_ui.field", field_mock)
    monkeypatch.setattr("wizard_ui.choose", lambda *args, **kwargs: "2")
    monkeypatch.setattr("wizard_ui.clear", lambda: None)
    monkeypatch.setattr("wizard_ui.panel", lambda *args, **kwargs: None)
    monkeypatch.setattr("setup_wizard.read_token", lambda: "123456:abcdef")
    monkeypatch.setattr("setup_wizard.api_call", lambda *args: {"is_bot": True, "username": "example_bot"})
    monkeypatch.setattr("setup_wizard.mini_app_status", lambda *args: ("Main App: статус", "Menu Button: статус"))

    assert configure(tmp_path, telegram_only=True) is False
    saved = json.loads(custom_cfg.read_text(encoding="utf-8"))
    assert saved["salon"]["name"] == "Updated Studio"
    assert saved["admin_telegram_ids"] == [10, 777]


def test_atomic_write_text_cleans_up_temp_file_on_keyboard_interrupt(tmp_path, monkeypatch):
    from setup_wizard import _atomic_write_text

    env_path = tmp_path / ".env"

    def _interrupt_replace(_src, _dst):
        raise KeyboardInterrupt

    monkeypatch.setattr("setup_wizard.os.replace", _interrupt_replace)
    with pytest.raises(KeyboardInterrupt):
        _atomic_write_text(env_path, "BOT_TOKEN=secret\n")

    assert not env_path.exists()
    assert list(tmp_path.glob("*.tmp")) == []


def test_setup_wizard_falls_back_to_config_example_json_on_clean_clone(tmp_path, monkeypatch):
    example_cfg = {
        "server": {"host": "127.0.0.1", "port": 8080},
        "salon": {"name": "Example Studio", "timezone": "Europe/Moscow"},
        "booking": {"work_start_hour": 10, "work_end_hour": 21},
        "admin_telegram_ids": [],
        "initial_masters": [{"full_name": "Мастер 1"}],
        "initial_services": [{"name": "Услуга 1", "price": 1500, "duration_minutes": 60}],
    }
    (tmp_path / "config.example.json").write_text(json.dumps(example_cfg), encoding="utf-8")
    monkeypatch.delenv("NAIL_CONFIG_PATH", raising=False)
    monkeypatch.setattr("wizard_ui.choose", lambda *args, **kwargs: "2")
    monkeypatch.setattr("wizard_ui.field", lambda *args, **kwargs: "https://example.org")
    monkeypatch.setattr("wizard_ui.clear", lambda: None)
    monkeypatch.setattr("wizard_ui.panel", lambda *args, **kwargs: None)
    monkeypatch.setattr("setup_wizard.read_token", lambda: "123456:abcdef")
    monkeypatch.setattr("setup_wizard.api_call", lambda *args: {"is_bot": True, "username": "example_bot"})
    monkeypatch.setattr("setup_wizard.mini_app_status", lambda *args: ("Main App: статус", "Menu Button: статус"))
    monkeypatch.setattr("setup_wizard._prompt_owner_admin_id", lambda *args: (42, "42"))

    assert configure(tmp_path, telegram_only=True) is True
    saved = json.loads((tmp_path / "data" / "config.json").read_text(encoding="utf-8"))
    assert saved["salon"]["name"] == "Example Studio"
    assert saved["initial_masters"] == [{"full_name": "Мастер 1"}]
    assert saved["initial_services"] == [{"name": "Услуга 1", "price": 1500, "duration_minutes": 60}]


def test_setup_wizard_handles_non_dict_getme_response(tmp_path, monkeypatch):
    monkeypatch.setattr("setup_wizard.read_token", lambda: "123456:abcdef")
    monkeypatch.setattr("setup_wizard.api_call", lambda *args: ["not-a-dict"])
    errors: list[str] = []
    calls = {"n": 0}

    def _read_tok():
        calls["n"] += 1
        return "123456:abcdef" if calls["n"] == 1 else None

    monkeypatch.setattr("setup_wizard.read_token", _read_tok)
    monkeypatch.setattr("setup_wizard.show_error", errors.append)
    monkeypatch.setattr("wizard_ui.clear", lambda: None)
    monkeypatch.setattr("wizard_ui.panel", lambda *args, **kwargs: None)

    import setup_wizard

    assert setup_wizard._prompt_and_verify_bot_token() is None
    assert errors

