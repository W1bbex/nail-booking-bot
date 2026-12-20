import json
import sys
from types import SimpleNamespace

import pytest

import console_mouse
import launcher
from console_mouse import menu_hit


def test_repeated_cancel_never_opens_another_prompt(monkeypatch):
    choices = iter(["interrupt", "2", "0"])
    seen_choices = []
    def choose():
        value = next(choices)
        seen_choices.append(value)
        if value == "interrupt":
            raise KeyboardInterrupt
        return value
    def cancel(**kwargs):
        raise KeyboardInterrupt
    def unexpected(*args):
        raise AssertionError("No prompt is allowed during cancellation")
    monkeypatch.setattr(launcher, "choose_action", choose)
    monkeypatch.setattr("setup_wizard.configure", cancel)
    monkeypatch.setattr("wizard_ui.field", unexpected)
    launcher.main()
    assert seen_choices == ["interrupt", "2", "0"]


def test_mouse_hit_only_accepts_menu_rows():
    assert menu_hit(8, 16, 0, 10, 4) == 0
    assert menu_hit(8, 18, 0, 10, 4) == 1
    assert menu_hit(8, 17, 0, 10, 4) == 0
    assert menu_hit(44, 19, 0, 10, 4) == 1
    assert menu_hit(2, 16, 0, 10, 4) == 0
    assert menu_hit(50, 16, 0, 10, 4) is None
    assert menu_hit(8, 24, 0, 10, 4) is None


@pytest.mark.skipif(sys.platform != "win32", reason="Windows console mouse handling")
def test_first_click_selects_and_second_click_activates(monkeypatch):
    def mouse(y, pressed):
        return SimpleNamespace(event_type=2, event=SimpleNamespace(mouse=SimpleNamespace(
            position=SimpleNamespace(x=10, y=y), buttons=int(pressed), flags=0)))

    events = iter([mouse(6, True), mouse(6, False), mouse(6, True)])
    seen = []

    class FakeConsole:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            pass

        def cursor(self):
            return (0, 0)

        def enable_mouse(self):
            pass

        def read(self):
            seen.append("read")
            return next(events)

    monkeypatch.setattr(console_mouse, "ConsoleInput", FakeConsole)
    monkeypatch.setattr(launcher.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(launcher.sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr("wizard_ui.clear", lambda: None)
    monkeypatch.setattr(launcher, "show_menu", lambda *args, **kwargs: None)
    assert launcher.choose_action() == "1"
    assert len(seen) == 3


@pytest.mark.skipif(sys.platform != "win32", reason="Windows console mouse handling")
def test_mouse_wheel_moves_selection(monkeypatch):
    wheel = SimpleNamespace(event_type=2, event=SimpleNamespace(mouse=SimpleNamespace(
        position=SimpleNamespace(x=10, y=6), buttons=(0xFF88 << 16), flags=4)))
    enter = SimpleNamespace(event_type=1, event=SimpleNamespace(key=SimpleNamespace(
        down=True, virtual_key=0x0D, char=SimpleNamespace(unicode="\r"))))
    events = iter([wheel, enter])

    class FakeConsole:
        def __enter__(self): return self
        def __exit__(self, *_args): pass
        def cursor(self): return (0, 0)
        def enable_mouse(self): pass
        def read(self): return next(events)

    monkeypatch.setattr(console_mouse, "ConsoleInput", FakeConsole)
    monkeypatch.setattr(launcher.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(launcher.sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr("wizard_ui.clear", lambda: None)
    monkeypatch.setattr(launcher, "show_menu", lambda *args, **kwargs: None)
    assert launcher.choose_action() == "2"


def test_menu_items_do_not_move_with_selection(capsys):
    positions = []
    for selected in range(len(launcher.MENU_ITEMS)):
        launcher.show_menu(selected, interactive=True)
        lines = capsys.readouterr().out.splitlines()
        positions.append([next(i for i, line in enumerate(lines) if label in line)
                          for _, label, _ in launcher.MENU_ITEMS])
    assert all(position == positions[0] for position in positions)


def test_preview_stops_process_on_enter(tmp_path, monkeypatch):
    (tmp_path / "config.json").write_text(json.dumps({"server": {"port": 8080}}), encoding="utf-8")
    events = []

    class Process:
        def poll(self):
            return None

        def send_signal(self, value):
            events.append("stop")

        def wait(self, timeout=None):
            events.append("wait")

    class Thread:
        def __init__(self, **kwargs):
            pass

        def start(self):
            pass

    monkeypatch.setattr(launcher, "ROOT", tmp_path)
    monkeypatch.setattr(launcher.subprocess, "Popen", lambda *args, **kwargs: Process())
    monkeypatch.setattr(launcher.threading, "Thread", Thread)
    monkeypatch.setattr("builtins.input", lambda: "")
    launcher.preview()
    assert events == ["stop", "wait"]


def test_preview_isolates_base_dir_and_cleans_up_temp_dir(tmp_path, monkeypatch):
    from pathlib import Path

    (tmp_path / "config.json").write_text(json.dumps({"server": {"port": 8080}}), encoding="utf-8")
    captured: dict = {}

    class Process:
        def poll(self):
            return 0

        def send_signal(self, value):
            pass

        def wait(self, timeout=None):
            pass

    class Thread:
        def __init__(self, **kwargs):
            pass

        def start(self):
            pass

    def fake_popen(_cmd, *, cwd=None, env=None, creationflags=0):
        captured["base_dir"] = Path(env["NAIL_BASE_DIR"])
        captured["local_preview"] = env.get("NAIL_LOCAL_PREVIEW")
        captured["has_config_override"] = "NAIL_CONFIG_PATH" in env
        captured["config_exists_during_run"] = (captured["base_dir"] / "config.json").is_file()
        return Process()

    monkeypatch.setattr(launcher, "ROOT", tmp_path)
    monkeypatch.setenv("NAIL_CONFIG_PATH", str(tmp_path / "custom_config.json"))
    monkeypatch.setattr(launcher.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(launcher.threading, "Thread", Thread)
    monkeypatch.setattr("builtins.input", lambda: "")

    launcher.preview()

    assert captured["local_preview"] == "1"
    assert captured["base_dir"] != tmp_path
    assert captured["config_exists_during_run"] is True
    assert captured["has_config_override"] is False
    assert not captured["base_dir"].exists()


def test_run_bat_checks_deps_installed_marker():
    from pathlib import Path

    run_bat = (Path(__file__).resolve().parents[1] / "run.bat").read_text(encoding="utf-8")
    assert ".deps_installed" in run_bat
    assert ":INSTALL_DEPS" in run_bat


def test_launcher_and_wizard_console_input_oserror_fallback():
    """Verify interactive menus gracefully fall back to text prompts when console mode is unavailable."""
    from unittest.mock import patch

    import wizard_ui

    with patch("console_mouse.ConsoleInput.__enter__", side_effect=OSError("Console mode not supported")):
        with patch("launcher.show_menu"), patch("builtins.input", return_value="1"):
            choice = launcher.choose_action()
            assert choice == "1"

        with patch("builtins.input", return_value="2"):
            res = wizard_ui.choose("Title", [("1", "First"), ("2", "Second")], ["Desc"])
            assert res == "2"


def test_launcher_preview_handles_missing_config_cleanly(monkeypatch, capsys):
    import tempfile
    from pathlib import Path

    popen_called = False

    def fake_popen(*args, **kwargs):
        nonlocal popen_called
        popen_called = True
        raise AssertionError("Popen must not be called when config.json is missing")

    with tempfile.TemporaryDirectory() as td:
        monkeypatch.setattr(launcher, "ROOT", Path(td))
        monkeypatch.setattr(launcher.subprocess, "Popen", fake_popen)
        launcher.preview()

    out = capsys.readouterr().out
    assert "Файл конфигурации не найден" in out
    assert popen_called is False


def test_register_shutdown_signals_registers_sigbreak_on_win32(monkeypatch):
    import bot as bot_module

    registered = {}

    class FakeLoop:
        def __init__(self):
            self.scheduled = []

        def call_soon_threadsafe(self, fn):
            self.scheduled.append(fn)
            fn()

        def add_signal_handler(self, sig, fn):
            raise AssertionError("add_signal_handler should not run on win32")

    fake_loop = FakeLoop()
    called = []
    monkeypatch.setattr(bot_module.sys, "platform", "win32")
    monkeypatch.setattr(bot_module.signal, "SIGBREAK", 21, raising=False)
    monkeypatch.setattr(
        bot_module.signal,
        "signal",
        lambda sig, handler: registered.setdefault(sig, handler),
    )

    bot_module._register_shutdown_signals(fake_loop, lambda: called.append("stopped"))

    assert 21 in registered
    registered[21](21, None)
    assert called == ["stopped"]
    assert len(fake_loop.scheduled) == 1


def test_launcher_preview_defaults_null_port_and_rejects_bool_port(tmp_path, monkeypatch, capsys):
    (tmp_path / "config.json").write_text(json.dumps({"server": {"port": True}}), encoding="utf-8")
    monkeypatch.setattr(launcher, "ROOT", tmp_path)

    def fail_popen(*args, **kwargs):
        raise AssertionError("Popen must not run on invalid port")

    monkeypatch.setattr(launcher.subprocess, "Popen", fail_popen)
    launcher.preview()
    out = capsys.readouterr().out
    assert "Ошибка в config.json" in out

    (tmp_path / "config.json").write_text(json.dumps({"server": {"port": None}}), encoding="utf-8")
    import io
    import threading

    captured_urls: list[str] = []
    opened = threading.Event()

    class FakeProc:
        def poll(self):
            return None

        def send_signal(self, _sig):
            pass

        def wait(self, timeout=None):
            return 0

    class FakeResponse(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.close()
            return False

    monkeypatch.setattr(launcher.subprocess, "Popen", lambda *a, **kw: FakeProc())
    monkeypatch.setattr(
        launcher.urllib.request,
        "urlopen",
        lambda *a, **kw: FakeResponse(json.dumps({"service": "nail-booking-bot", "dev_mode": True}).encode("utf-8")),
    )
    monkeypatch.setattr(
        launcher.webbrowser,
        "open",
        lambda url: (captured_urls.append(url), opened.set(), True)[-1],
    )
    monkeypatch.setattr("builtins.input", lambda _p="": opened.wait(timeout=2) and "" or "")
    launcher.preview()
    assert captured_urls == ["http://127.0.0.1:8080/miniapp/"]


def test_preview_syncs_env_port_and_regular_launch_clears_preview_env(tmp_path, monkeypatch):
    import io
    import threading
    from pathlib import Path

    (tmp_path / "data").mkdir(parents=True, exist_ok=True)
    (tmp_path / "data" / "config.json").write_text(
        json.dumps({"server": {"host": "127.0.0.1", "port": 8080, "dev_mode": False}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(launcher, "ROOT", tmp_path)
    monkeypatch.setenv("NAIL_SERVER_PORT", "18080")
    monkeypatch.setenv("NAIL_LOCAL_PREVIEW", "1")

    seen_urls: list[str] = []
    preview_envs: list[dict] = []
    opened = threading.Event()

    class FakeProc:
        def poll(self):
            return None

        def send_signal(self, _sig):
            pass

        def wait(self, timeout=None):
            return 0

    class FakeResponse(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.close()
            return False

    def fake_popen(_cmd, *, cwd=None, env=None, creationflags=0):
        preview_envs.append(dict(env or {}))
        return FakeProc()

    def fake_urlopen(url, timeout=0.5):
        seen_urls.append(url)
        return FakeResponse(json.dumps({"service": "nail-booking-bot", "dev_mode": True}).encode("utf-8"))

    monkeypatch.setattr(launcher.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(launcher.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(launcher.webbrowser, "open", lambda _u: (opened.set(), True)[-1])
    monkeypatch.setattr("builtins.input", lambda _p="": opened.wait(timeout=2) and "" or "")
    launcher.preview()

    assert preview_envs[0]["NAIL_SERVER_PORT"] == "18080"
    assert any(":18080/api/health" in u for u in seen_urls)

    # Choosing option "3" (regular run) clears NAIL_LOCAL_PREVIEW even if set in current shell
    (tmp_path / ".env").write_text("BOT_TOKEN=987654:RealBotTokenForLauncherTest\n", encoding="utf-8")
    launched_envs: list[dict] = []

    class DoneProc:
        def poll(self):
            return 0

        def wait(self, timeout=None):
            return 0

    monkeypatch.setattr(
        launcher.subprocess,
        "Popen",
        lambda _cmd, *, cwd=None, env=None, creationflags=0: (launched_envs.append(dict(env or {})), DoneProc())[-1],
    )
    choices = iter(["3", "0"])
    monkeypatch.setattr(launcher, "choose_action", lambda: next(choices))
    monkeypatch.setattr("wizard_ui.clear", lambda: None)
    monkeypatch.setattr("wizard_ui.field", lambda _p="": "")
    launcher.main()

    assert launched_envs[0]["NAIL_LOCAL_PREVIEW"] == "0"
    run_bat = (Path(__file__).resolve().parents[1] / "run.bat").read_text(encoding="utf-8")
    assert "sys.version_info >= (3, 11)" in run_bat
    assert '"py -3.12"' in run_bat


def test_shared_choice_key_and_mouse_handlers():
    from types import SimpleNamespace

    import pytest

    from wizard_ui import handle_choice_key, handle_choice_mouse

    keys = ("1", "2", "3", "0")
    assert handle_choice_key(SimpleNamespace(virtual_key=0x28), keys, 0) == (None, 1, True)
    assert handle_choice_key(SimpleNamespace(virtual_key=0x26), keys, 0) == (None, 3, True)
    assert handle_choice_key(SimpleNamespace(virtual_key=0x0D), keys, 1) == ("2", 1, False)
    assert handle_choice_key(SimpleNamespace(virtual_key=0x1B), keys, 0, on_escape="0") == ("0", 0, False)
    with pytest.raises(KeyboardInterrupt):
        handle_choice_key(SimpleNamespace(virtual_key=0x1B), keys, 0)
    assert handle_choice_key(SimpleNamespace(virtual_key=0, char=SimpleNamespace(unicode="3")), keys, 0) == (
        "3",
        0,
        False,
    )
    assert handle_choice_key(SimpleNamespace(virtual_key=0, char=SimpleNamespace(unicode="x")), keys, 0) == (
        None,
        0,
        False,
    )

    hit = lambda x, y: (y - 10) // 2 if 2 <= x <= 40 else None  # noqa: E731
    # Wheel down (negative 16-bit delta) and up (positive 16-bit delta)
    wheel_down = SimpleNamespace(flags=4, buttons=(0xFF88 << 16), position=None)
    wheel_up = SimpleNamespace(flags=4, buttons=(0x0078 << 16), position=None)
    assert handle_choice_mouse(wheel_down, keys, 0, None, False, hit_index=hit) == (None, 1, None, False, True)
    assert handle_choice_mouse(wheel_up, keys, 1, None, False, hit_index=hit) == (None, 0, None, False, True)

    # First click arms & moves selection; second click confirms; click outside clears arm
    click_row_2 = SimpleNamespace(flags=0, buttons=1, position=SimpleNamespace(x=10, y=14))
    click_outside = SimpleNamespace(flags=0, buttons=1, position=SimpleNamespace(x=80, y=14))
    assert handle_choice_mouse(click_row_2, keys, 0, None, False, hit_index=hit) == (None, 2, 2, True, True)
    assert handle_choice_mouse(click_row_2, keys, 2, 2, False, hit_index=hit) == ("3", 2, 2, True, False)
    assert handle_choice_mouse(click_row_2, keys, 2, None, False, hit_index=hit) == (None, 2, 2, True, False)
    assert handle_choice_mouse(click_outside, keys, 2, 2, False, hit_index=hit) == (None, 2, None, True, False)
    assert handle_choice_mouse(SimpleNamespace(flags=0, buttons=0, position=None), keys, 2, 2, False, hit_index=hit) == (
        None,
        2,
        2,
        False,
        False,
    )


def test_read_menu_events_handles_key_and_mouse_sequence(monkeypatch):
    from types import SimpleNamespace

    events = iter(
        [
            SimpleNamespace(event_type=1, event=SimpleNamespace(key=SimpleNamespace(down=True, virtual_key=0x28))),
            SimpleNamespace(
                event_type=2,
                event=SimpleNamespace(
                    mouse=SimpleNamespace(flags=0, buttons=1, position=SimpleNamespace(x=8, y=18))
                ),
            ),
            SimpleNamespace(
                event_type=2,
                event=SimpleNamespace(
                    mouse=SimpleNamespace(flags=0, buttons=0, position=SimpleNamespace(x=8, y=18))
                ),
            ),
            SimpleNamespace(
                event_type=2,
                event=SimpleNamespace(
                    mouse=SimpleNamespace(flags=0, buttons=1, position=SimpleNamespace(x=8, y=18))
                ),
            ),
        ]
    )

    class FakeConsole:
        def enable_mouse(self):
            pass

        def cursor(self):
            return (0, 10)

        def read(self):
            return next(events)

    monkeypatch.setattr("wizard_ui.clear", lambda: None)
    monkeypatch.setattr(launcher, "show_menu", lambda *_a, **_kw: None)
    assert launcher.read_menu_events(FakeConsole(), lambda x, y, ox, oy, _n: (y - oy - 6) // 2) == "2"


def test_stop_process_escalates_on_timeout():
    import subprocess

    class EscalatingProc:
        def __init__(self, fail_steps: int):
            self.fail_steps = fail_steps
            self.actions: list[str] = []

        def poll(self):
            return None

        def send_signal(self, _sig):
            self.actions.append("signal")

        def terminate(self):
            self.actions.append("terminate")

        def kill(self):
            self.actions.append("kill")

        def wait(self, timeout=None):
            if self.fail_steps > 0:
                self.fail_steps -= 1
                raise subprocess.TimeoutExpired(cmd="bot.py", timeout=timeout or 1)
            return 0

    proc = EscalatingProc(fail_steps=2)
    launcher._stop_process(proc)
    assert proc.actions == ["signal", "terminate", "kill"]

    proc_ok = EscalatingProc(fail_steps=3)
    launcher._stop_process(proc_ok)
    assert proc_ok.actions == ["signal", "terminate", "kill"]


def test_wizard_fallback_choose_renders_panel_and_reads_field(monkeypatch, capsys):
    import wizard_ui

    monkeypatch.setattr(wizard_ui.os, "name", "posix")
    monkeypatch.setattr("builtins.input", lambda _prompt: "2")
    monkeypatch.setattr("launcher.enable_color", lambda: False)
    chosen = wizard_ui.choose("Test", (("1", "One"), ("2", "Two")), ("Line one",))
    assert chosen == "2"
    out = capsys.readouterr().out
    assert "Test" in out and "Line one" in out and "2. Two" in out
