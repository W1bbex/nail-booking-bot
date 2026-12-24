import sys
import time
import urllib.error

import pytest

import owner_setup


@pytest.mark.parametrize(("bot", "button", "main_text", "menu_text"), [
    ({"has_main_web_app": True}, {"type": "web_app"}, "включён", "настроен"),
    ({"has_main_web_app": False}, {"type": "commands"}, "отключён", "команды"),
    ({}, {"type": "default"}, "не сообщил", "команды"),
    ({}, {}, "не сообщил", "не сообщил"),
])
def test_mini_app_status_reports_only_known_states(monkeypatch, bot, button, main_text, menu_text):
    monkeypatch.setattr(owner_setup, "api_call", lambda *args: button)
    main, menu = owner_setup.mini_app_status("test", bot)
    assert main_text in main
    assert menu_text in menu


def test_mini_app_status_handles_network_error(monkeypatch):
    def fail(*args):
        raise owner_setup.SetupError("offline")
    monkeypatch.setattr(owner_setup, "api_call", fail)
    assert "не удалось проверить" in owner_setup.mini_app_status("test", {})[1]


@pytest.mark.skipif(sys.platform != "win32", reason="Windows only")
def test_owner_requires_fresh_private_start_and_confirmation(monkeypatch, capsys):
    now = int(time.time())
    updates = [{"update_id": 1, "message": {"date": now - 100, "chat": {"type": "private", "id": 11},
                "from": {"id": 11, "first_name": "Old"}, "text": "/start"}},
               {"update_id": 2, "message": {"date": now, "chat": {"type": "private", "id": 42},
                "from": {"id": 42, "first_name": "Анна", "username": "anna"}, "text": "/start"}}]
    sent = []
    def api(token, method, params=None):
        if method == "getWebhookInfo":
            return {}
        if method == "sendMessage":
            sent.append(params)
            return {}
        return updates
    monkeypatch.setattr(owner_setup, "api_call", api)
    monkeypatch.setattr("msvcrt.kbhit", lambda: False)
    monkeypatch.setattr("builtins.input", lambda prompt: "да")
    assert owner_setup.identify_owner("test", "example_bot") == 42
    assert sent == [{"chat_id": 42, "text": "Проверьте терминал."}]
    output = capsys.readouterr().out
    assert "Анна" in output and "@anna" in output and "Old" not in output


def test_webhook_is_not_changed(monkeypatch):
    monkeypatch.setattr(owner_setup, "api_call", lambda *args: {"url": "https://example.org"})
    with pytest.raises(owner_setup.SetupError, match="webhook"):
        owner_setup.identify_owner("test", "example_bot")


def test_username_filter_requires_matching_start(monkeypatch):
    now = int(time.time())
    updates = [
        {"update_id": 1, "message": {"date": now, "chat": {"type": "private", "id": 11},
         "from": {"id": 11, "first_name": "Other", "username": "other"}, "text": "/start"}},
        {"update_id": 2, "message": {"date": now, "chat": {"type": "private", "id": 42},
         "from": {"id": 42, "first_name": "Owner", "username": "RightUser"}, "text": "/start"}},
    ]
    sent = []
    def api(token, method, params=None):
        if method == "getWebhookInfo":
            return {}
        if method == "sendMessage":
            sent.append(params["chat_id"])
            return {}
        return updates
    monkeypatch.setattr(owner_setup, "api_call", api)
    if sys.platform == "win32":
        monkeypatch.setattr("msvcrt.kbhit", lambda: False)
    def no_confirmation(prompt):
        raise AssertionError("Matched username must not require another confirmation")
    monkeypatch.setattr("builtins.input", no_confirmation)
    assert owner_setup.identify_owner("test", "bot", expected_username="rightuser") == 42
    assert sent == [42]


def test_telegram_auth_error_does_not_expose_token(monkeypatch):
    secret = "123:example_secret"
    def fail(*args, **kwargs):
        raise urllib.error.HTTPError("https://example.invalid/" + secret, 401, "unauthorized", {}, None)
    monkeypatch.setattr(owner_setup.urllib.request, "urlopen", fail)
    with pytest.raises(owner_setup.SetupError) as error:
        owner_setup.api_call(secret, "getMe")
    assert secret not in str(error.value)


def test_identify_owner_fails_fast_on_auth_or_conflict_error(monkeypatch):
    def api(token, method, params=None):
        if method == "getWebhookInfo":
            return {}
        raise owner_setup.SetupError("Бот уже запущен в другом месте. Остановите его и повторите настройку.")

    monkeypatch.setattr(owner_setup, "api_call", api)
    if sys.platform == "win32":
        monkeypatch.setattr("msvcrt.kbhit", lambda: False)
    with pytest.raises(owner_setup.SetupError, match="уже запущен"):
        owner_setup.identify_owner("test", "example_bot", timeout=60)


def test_identify_owner_does_not_confirm_pending_updates_via_offset(monkeypatch):
    now = int(time.time())
    poll_params = []
    updates = [
        {"update_id": 500, "message": {"date": now, "chat": {"type": "private", "id": 11}, "from": {"id": 11}, "text": "hello"}},
        {"update_id": 501, "message": {"date": now, "chat": {"type": "private", "id": 42}, "from": {"id": 42, "username": "owner"}, "text": "/start"}},
    ]

    def api(_token, method, params=None):
        if method == "getWebhookInfo":
            return {}
        if method == "getUpdates":
            poll_params.append(dict(params or {}))
            return updates
        return {}

    monkeypatch.setattr(owner_setup, "api_call", api)
    if sys.platform == "win32":
        monkeypatch.setattr("msvcrt.kbhit", lambda: False)
    assert owner_setup.identify_owner("test", "bot", expected_username="owner") == 42
    assert poll_params
    assert all("offset" not in p for p in poll_params)


@pytest.mark.parametrize(("code", "needle"), [(409, "уже запущен"), (500, "500")])
def test_api_call_maps_http_errors_without_leaking_token(monkeypatch, code, needle):
    secret = "123:example_secret"

    def fail(*_args, **_kwargs):
        raise urllib.error.HTTPError("https://example.invalid/" + secret, code, "err", {}, None)

    monkeypatch.setattr(owner_setup.urllib.request, "urlopen", fail)
    with pytest.raises(owner_setup.SetupError, match=needle) as exc_info:
        owner_setup.api_call(secret, "getMe")
    assert secret not in str(exc_info.value)


def test_api_call_handles_network_error_and_not_ok_payload(monkeypatch):
    import io

    def fail_net(*_args, **_kwargs):
        raise urllib.error.URLError("offline")

    monkeypatch.setattr(owner_setup.urllib.request, "urlopen", fail_net)
    with pytest.raises(owner_setup.SetupError, match="связаться"):
        owner_setup.api_call("123:tok", "getMe")

    class FakeResp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.close()
            return False

    monkeypatch.setattr(
        owner_setup.urllib.request,
        "urlopen",
        lambda *_a, **_kw: FakeResp(b'{"ok": false}'),
    )
    with pytest.raises(owner_setup.SetupError, match="не выполнил"):
        owner_setup.api_call("123:tok", "getMe")


def test_mini_app_status_handles_non_dict_button_and_esc_polling(monkeypatch):
    monkeypatch.setattr(owner_setup, "api_call", lambda *_a: ["bad"])
    assert "не сообщил" in owner_setup.mini_app_status("tok", {})[1]

    if sys.platform == "win32":
        keys = iter(["\x00", "P", "\x1b"])
        monkeypatch.setattr("msvcrt.kbhit", lambda: True)
        monkeypatch.setattr("msvcrt.getwch", lambda: next(keys))
        assert owner_setup._poll_escape_pressed() is False
        assert owner_setup._poll_escape_pressed() is True


def test_extract_start_candidate_rejects_bool_update_id() -> None:
    now = int(time.time())
    seen: set[int] = set()
    update = {
        "update_id": True,
        "message": {
            "date": now,
            "chat": {"type": "private", "id": 42},
            "from": {"id": 42, "username": "owner"},
            "text": "/start",
        },
    }
    candidate = owner_setup._extract_start_candidate(update, started=now, seen_update_ids=seen)
    assert candidate is not None
    assert seen == set()


def test_setup_error_status_code_and_malformed_json_guards(monkeypatch):
    import io

    err = owner_setup.SetupError("custom auth text", status_code=401)
    assert err.status_code == 401

    class _FakeResp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(
        owner_setup.urllib.request,
        "urlopen",
        lambda *_a, **_kw: _FakeResp(b"[]"),
    )
    with pytest.raises(owner_setup.SetupError):
        owner_setup.api_call("123:tok", "getMe")

    now = int(time.time())
    assert (
        owner_setup._extract_start_candidate(
            {"update_id": 99, "message": {"date": None, "chat": {"type": "private", "id": 1}, "from": {"id": 1}, "text": "/start"}},
            started=now,
            seen_update_ids=set(),
        )
        is None
    )


def test_identify_owner_backs_off_when_batch_only_contains_seen_updates(monkeypatch):
    now = int(time.time())
    stale_updates = [
        {"update_id": i, "message": {"date": now - 500, "chat": {"type": "private", "id": 1}, "from": {"id": 1}, "text": "old"}}
        for i in range(1, 5)
    ]
    calls = {"n": 0}
    sleeps: list[float] = []

    def _api(_token, method, _params=None):
        if method == "getWebhookInfo":
            return {}
        calls["n"] += 1
        return stale_updates

    clock = {"t": 0.0}

    def _monotonic():
        clock["t"] += 0.4
        return clock["t"]

    monkeypatch.setattr(owner_setup, "api_call", _api)
    monkeypatch.setattr(owner_setup.time, "monotonic", _monotonic)
    monkeypatch.setattr(owner_setup.time, "sleep", sleeps.append)
    if sys.platform == "win32":
        monkeypatch.setattr("msvcrt.kbhit", lambda: False)

    assert owner_setup.identify_owner("test", "bot", timeout=1.5) is None
    assert sleeps, "Expected backoff sleep when all returned updates were already seen"

