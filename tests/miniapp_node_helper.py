import json
import shutil
import subprocess
from pathlib import Path

import pytest

MINIAPP_DIR = Path(__file__).resolve().parents[1] / "miniapp"
CORE_SCRIPTS = ("date_utils.js", "api_client.js")
ALL_MODULES = (
    "client_catalog.js",
    "client_slots.js",
    "client_booking.js",
    "client_bookings.js",
    "admin.js",
    "admin_analytics.js",
    "admin_services.js",
    "admin_masters.js",
    "admin_studio.js",
    "admin_modals.js",
)


def _run_miniapp_node(
    preamble: str,
    script_body: str,
    modules: tuple[str, ...] = ALL_MODULES,
) -> dict:
    """Execute a Mini App harness script in Node.js and parse JSON stdout."""
    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("Node.js runtime not installed")

    ordered_modules = list(modules)
    if "client_booking.js" in ordered_modules:
        for dep_name in ("client_catalog.js", "client_slots.js"):
            if dep_name not in ordered_modules and (MINIAPP_DIR / dep_name).is_file():
                idx = ordered_modules.index("client_booking.js")
                ordered_modules.insert(idx, dep_name)

    core_js = "\n".join((MINIAPP_DIR / name).read_text(encoding="utf-8") for name in CORE_SCRIPTS)
    app_js = (MINIAPP_DIR / "app.js").read_text(encoding="utf-8")
    delimiter = "// Start application on DOM content loaded"
    assert delimiter in app_js, f"Expected delimiter {delimiter!r} in miniapp/app.js"
    app_core = app_js.split(delimiter, 1)[0]
    module_js = "\n".join(
        (MINIAPP_DIR / name).read_text(encoding="utf-8")
        for name in ordered_modules
        if name not in CORE_SCRIPTS and (MINIAPP_DIR / name).is_file()
    )
    full_script = f"{preamble}\n{core_js}\n{app_core}\n{module_js}\n{script_body}"
    res = subprocess.run(
        [node_bin, "-"],
        input=full_script,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
    )
    assert res.returncode == 0, res.stderr
    return json.loads(res.stdout.strip())
