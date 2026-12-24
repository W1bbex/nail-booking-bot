import importlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_container_dependencies_are_not_installed_only_for_root():
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "pip install --no-cache-dir --user" not in dockerfile
    assert "/root/.local" not in dockerfile
    assert "USER appuser" in dockerfile


def test_docker_context_excludes_secrets_and_runtime_data():
    patterns = set((ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines())
    assert {".env", ".env.*", "*.db", "data/", "logs/", ".venv/", ".git/"} <= patterns
    assert "!.env.example" in patterns


def test_container_configuration_preserves_salon_and_admins(tmp_path):
    config = {"server": {"host": "127.0.0.1", "dev_mode": True, "port": 9090},
              "admin_telegram_ids": [123], "salon": {"name": "Synthetic salon"}}
    path = tmp_path / "config.json"
    path.write_text(json.dumps(config), encoding="utf-8")
    module = importlib.import_module("core.container_config")
    module.configure_container(path)
    configured = json.loads(path.read_text(encoding="utf-8"))
    assert configured["server"] == {"host": "0.0.0.0", "port": 8080}
    assert configured["admin_telegram_ids"] == [123]
    assert configured["salon"] == config["salon"]
    assert "python -m core.container_config" in (ROOT / "Dockerfile").read_text(encoding="utf-8")


def test_container_configuration_handles_invalid_root_missing_server_and_replace_error(
    tmp_path: Path, monkeypatch
):
    import pytest

    module = importlib.import_module("core.container_config")

    bad_path = tmp_path / "bad.json"
    bad_path.write_text("[]", encoding="utf-8")
    with pytest.raises(ValueError):
        module.configure_container(bad_path)

    no_server = tmp_path / "no_server.json"
    no_server.write_text(json.dumps({"salon": {"name": "Test"}}), encoding="utf-8")
    module.configure_container(no_server)
    assert json.loads(no_server.read_text(encoding="utf-8"))["server"] == {"host": "0.0.0.0", "port": 8080}

    def _fail_replace(_src: str, _dst: Path) -> None:
        raise OSError("simulated replace error")

    monkeypatch.setattr(module.os, "replace", _fail_replace)
    with pytest.raises(OSError):
        module.configure_container(no_server)
    assert list(tmp_path.glob(".config_*.tmp")) == []


def test_docker_compose_persists_config_on_data_volume():
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert "NAIL_CONFIG_PATH: /app/data/config.json" in compose
    assert "./data:/app/data" in compose


def test_docker_compose_binds_loopback_by_default():
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert '"${NAIL_BIND_HOST:-127.0.0.1}:${NAIL_BIND_PORT:-8080}:8080"' in compose
    assert '- "8080:8080"' not in compose


def test_ensure_persisted_config_seeds_once_and_preserves_changes(tmp_path):
    from core import config, salon_settings_service

    bundled = tmp_path / "config.json"
    bundled.write_text(
        json.dumps({"server": {"host": "0.0.0.0", "dev_mode": False}, "salon": {"name": "Initial"}}),
        encoding="utf-8",
    )
    persisted = tmp_path / "data" / "config.json"

    resolved = config.resolve_config_path(tmp_path, "data/config.json")
    assert resolved == persisted.resolve()

    # First boot seeds from bundled template
    config.ensure_persisted_config(resolved, bundled)
    assert json.loads(persisted.read_text(encoding="utf-8"))["salon"]["name"] == "Initial"

    # Admin updates salon settings in the persisted file
    old_path = config.CONFIG_PATH
    old_salon = dict(config.settings.salon)
    try:
        config.CONFIG_PATH = persisted
        config.settings.salon = {"name": "Initial", "timezone": "Europe/Moscow"}
        salon_settings_service.update_salon_settings({"name": "Persisted Salon"})
    finally:
        config.CONFIG_PATH = old_path
        config.settings.salon = old_salon

    # Simulated container rebuild must preserve admin edits instead of overwriting with bundled template
    config.ensure_persisted_config(resolved, bundled)
    assert json.loads(persisted.read_text(encoding="utf-8"))["salon"]["name"] == "Persisted Salon"


def test_container_runtime_env_overrides_persisted_server_binding(tmp_path: Path, monkeypatch):
    from core.config import Settings

    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "ENV NAIL_SERVER_HOST=0.0.0.0" in dockerfile
    assert "ENV NAIL_SERVER_PORT=8080" in dockerfile
    assert "ENV NAIL_LOCAL_PREVIEW=0" in dockerfile

    persisted_payload = {
        "server": {"host": "127.0.0.1", "port": 8765, "dev_mode": True},
        "admin_telegram_ids": [777],
        "salon": {"name": "Legacy Studio", "timezone": "Europe/Moscow"},
    }
    raw_before = json.dumps(persisted_payload, ensure_ascii=False, indent=2)
    persisted = tmp_path / "config.json"
    persisted.write_text(raw_before, encoding="utf-8")

    monkeypatch.setenv("NAIL_SERVER_HOST", "0.0.0.0")
    monkeypatch.setenv("NAIL_SERVER_PORT", "8080")
    monkeypatch.setenv("NAIL_DEV_MODE", "1")
    monkeypatch.delenv("NAIL_LOCAL_PREVIEW", raising=False)

    loaded = Settings(lazy=True).load(config_path=persisted)
    assert loaded.host == "0.0.0.0"
    assert loaded.port == 8080
    assert loaded.dev_mode is False
    assert loaded.salon["name"] == "Legacy Studio"
    assert persisted.read_text(encoding="utf-8") == raw_before


def test_compose_prepares_volume_permissions_and_alembic_percent_path_and_active_master_dedup(
    tmp_path: Path,
):
    import sqlite3

    from alembic.config import Config

    from alembic import command

    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert "init-permissions" in compose
    assert "service_completed_successfully" in compose
    assert "chown -R" in compose

    # Windows/POSIX folder containing '%' and spaces must work through Alembic without ConfigParser error
    pct_dir = tmp_path / "Salon 100% Real"
    pct_dir.mkdir(parents=True)
    db_file = pct_dir / "studio.db"
    db_url = f"sqlite+aiosqlite:///{db_file.as_posix()}"

    alembic_cfg = Config(str(ROOT / "alembic.ini"))
    alembic_cfg.attributes["database_url"] = db_url
    command.upgrade(alembic_cfg, "c4e2d9a71b03")

    conn = sqlite3.connect(str(db_file))
    try:
        # Insert active master #1 AND newer inactive master #2 sharing telegram_id=777000
        conn.execute(
            "INSERT INTO masters (id, full_name, specialization, experience_years, is_active, telegram_id) "
            "VALUES (1, 'Active Master', 'Top', 5, 1, 777000), "
            "(2, 'Inactive Duplicate', 'Junior', 1, 0, 777000)"
        )
        conn.commit()
    finally:
        conn.close()

    command.upgrade(alembic_cfg, "head")
    conn = sqlite3.connect(str(db_file))
    try:
        rows = conn.execute("SELECT id, is_active, telegram_id FROM masters ORDER BY id").fetchall()
        assert rows == [(1, 1, 777000), (2, 0, None)]
    finally:
        conn.close()

    # Downgrade below d7f1a4e82c19 restores recorded cleared binding cleanly
    command.downgrade(alembic_cfg, "c4e2d9a71b03")
    conn = sqlite3.connect(str(db_file))
    try:
        rows_after_down = conn.execute("SELECT id, is_active, telegram_id FROM masters ORDER BY id").fetchall()
        assert rows_after_down == [(1, 1, 777000), (2, 0, 777000)]
    finally:
        conn.close()


def test_dockerignore_excludes_local_config_sqlite_and_test_artifacts():
    lines = [
        line.strip()
        for line in (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    assert "..env.*" not in lines
    for pattern in ("config.json", "*.sqlite*", ".coverage", "tests/", ".github/"):
        assert pattern in lines


