import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _subprocess_env(base_dir: Path) -> dict[str, str]:
    env = os.environ.copy()
    env["NAIL_BASE_DIR"] = str(base_dir)
    env["PYTHONPATH"] = str(ROOT)
    env.pop("NAIL_CONFIG_PATH", None)
    env.pop("BOT_TOKEN", None)
    return env


def test_importing_core_config_has_no_disk_side_effects(tmp_path: Path):
    code = (
        "import core.config as cfg; "
        "assert cfg.CONFIG_PATH.name == 'config.json'"
    )
    res = subprocess.run(
        [sys.executable, "-u", "-c", code],
        cwd=str(ROOT),
        env=_subprocess_env(tmp_path),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
    )
    assert res.returncode == 0, res.stderr
    assert not (tmp_path / "data").exists()
    assert not (tmp_path / "logs").exists()
    assert not (tmp_path / "config.json").exists()


def test_lazy_settings_fails_fast_without_config_and_loads_on_demand(tmp_path: Path):
    missing_res = subprocess.run(
        [sys.executable, "-u", "-c", "from core.config import settings; _ = settings.salon"],
        cwd=str(ROOT),
        env=_subprocess_env(tmp_path),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
    )
    assert missing_res.returncode == 1

    (tmp_path / "config.json").write_text(
        json.dumps({"salon": {"name": "Lazy Studio", "timezone": "Europe/Moscow"}}),
        encoding="utf-8",
    )
    (tmp_path / ".env").write_text("BOT_TOKEN=987654:LazyTestToken\n", encoding="utf-8")

    ok_res = subprocess.run(
        [
            sys.executable,
            "-u",
            "-c",
            (
                "import json; from core.config import init_config, settings; "
                "s = init_config(); "
                "assert s is settings.ensure_loaded(); "
                "print(json.dumps({'name': settings.salon['name'], 'token': settings.bot_token}))"
            ),
        ],
        cwd=str(ROOT),
        env=_subprocess_env(tmp_path),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
    )
    assert ok_res.returncode == 0, ok_res.stderr
    payload = json.loads(ok_res.stdout.strip())
    assert payload == {"name": "Lazy Studio", "token": "987654:LazyTestToken"}
    assert (tmp_path / "data").is_dir()
