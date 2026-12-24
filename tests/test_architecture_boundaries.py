"""Mechanical AST guardrails for layer boundaries and repository invariants."""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PROD_TARGETS: tuple[Path, ...] = (
    ROOT / "api",
    ROOT / "core",
    ROOT / "handlers",
    ROOT / "notifiers",
    ROOT / "ui",
    ROOT / "bot.py",
    ROOT / "console_mouse.py",
    ROOT / "launcher.py",
    ROOT / "owner_setup.py",
    ROOT / "setup_wizard.py",
    ROOT / "wizard_ui.py",
)
INTERNAL_PACKAGES: frozenset[str] = frozenset({"api", "core", "handlers", "notifiers", "ui"})
TESTS_ROOT = ROOT / "tests"
MAX_MODULE_LOC = 500
_SKIP_PARTS = {".venv", "venv", "__pycache__", ".git", ".cache", "build", "dist"}

CLI_PRINT_ALLOWLIST: frozenset[str] = frozenset(
    {
        "launcher.py",
        "owner_setup.py",
        "setup_wizard.py",
        "wizard_ui.py",
    }
)
ENV_READ_ALLOWLIST: frozenset[str] = frozenset({"core/config.py"})

FORBIDDEN_LAYER_IMPORTS: dict[str, tuple[str, ...]] = {
    "core": ("api", "handlers", "ui", "notifiers", "fastapi", "starlette", "aiogram", "uvicorn"),
    "ui": ("api", "handlers", "notifiers", "sqlalchemy", "sqlite3", "aiosqlite", "core.database"),
    "notifiers": ("api", "handlers", "fastapi", "starlette", "uvicorn"),
    "handlers": ("api", "sqlite3", "aiosqlite", "fastapi", "starlette", "uvicorn"),
    "api": ("handlers", "ui"),
}


def _iter_prod_files() -> list[Path]:
    files: list[Path] = []
    for target in PROD_TARGETS:
        if target.is_file() and target.suffix == ".py":
            files.append(target)
        elif target.is_dir():
            files.extend(
                p for p in target.rglob("*.py")
                if not any(part in _SKIP_PARTS for part in p.parts)
            )
    return sorted(set(files))


def _is_private_ident(name: str) -> bool:
    return name.startswith("_") and not (name.startswith("__") and name.endswith("__"))


def test_no_cross_module_private_imports() -> None:
    violations: list[str] = []
    for path in _iter_prod_files():
        rel = path.relative_to(ROOT).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                top = mod.split(".", 1)[0]
                if node.level == 0 and top not in INTERNAL_PACKAGES:
                    continue
                if any(_is_private_ident(seg) for seg in mod.split(".") if seg):
                    violations.append(f"{rel}:{node.lineno} imports from private module {mod}")
                for alias in node.names:
                    if _is_private_ident(alias.name):
                        violations.append(f"{rel}:{node.lineno} imports {alias.name}")
            elif isinstance(node, ast.Call):
                func = node.func
                if (
                    isinstance(func, ast.Name)
                    and func.id == "__import__"
                ) or (
                    isinstance(func, ast.Attribute)
                    and isinstance(func.value, ast.Name)
                    and func.value.id == "importlib"
                    and func.attr == "import_module"
                ):
                    violations.append(f"{rel}:{node.lineno} uses dynamic import")
    assert not violations, f"Cross-module private or dynamic imports found: {violations}"


def test_no_disallowed_print_calls() -> None:
    violations: list[str] = []
    for path in _iter_prod_files():
        rel = path.relative_to(ROOT).as_posix()
        if rel in CLI_PRINT_ALLOWLIST:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "print":
                violations.append(f"{rel}:{node.lineno}")
    assert not violations, f"Disallowed print() calls: {violations}"


def test_env_reads_confined_to_config() -> None:
    violations: list[str] = []
    for path in _iter_prod_files():
        rel = path.relative_to(ROOT).as_posix()
        if rel in ENV_READ_ALLOWLIST:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Attribute)
                and isinstance(node.value, ast.Name)
                and node.value.id == "os"
                and node.attr in {"environ", "getenv"}
            ):
                violations.append(f"{rel}:{node.lineno} uses os.{node.attr}")
            elif isinstance(node, ast.ImportFrom) and node.module == "os":
                for alias in node.names:
                    if alias.name in {"environ", "getenv"}:
                        violations.append(f"{rel}:{node.lineno} imports os.{alias.name}")
    assert not violations, f"os.environ/getenv outside config: {violations}"


def test_no_unittest_testcase_in_tests() -> None:
    violations: list[str] = []
    for path in sorted(TESTS_ROOT.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef):
                for base in node.bases:
                    base_name = base.attr if isinstance(base, ast.Attribute) else getattr(base, "id", "")
                    if base_name == "TestCase":
                        violations.append(f"{path.relative_to(ROOT).as_posix()}:{node.lineno} {node.name}")
    assert not violations, f"Use pure pytest instead of unittest.TestCase: {violations}"


def test_module_size_within_limit() -> None:
    violations: list[str] = []
    for path in _iter_prod_files():
        rel = path.relative_to(ROOT).as_posix()
        loc = len(path.read_text(encoding="utf-8").splitlines())
        if loc > MAX_MODULE_LOC:
            violations.append(f"{rel} ({loc} LOC > {MAX_MODULE_LOC})")
    assert not violations, f"Oversized modules: {violations}"


def test_layer_import_boundaries() -> None:
    violations: list[str] = []
    for path in _iter_prod_files():
        rel = path.relative_to(ROOT).as_posix()
        parts = path.relative_to(ROOT).parts
        layer = next((part for part in parts[:-1] if part in FORBIDDEN_LAYER_IMPORTS), None)
        if layer is None:
            continue
        forbidden = FORBIDDEN_LAYER_IMPORTS[layer]
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                if node.module:
                    names = [node.module]
                elif node.level > 0:
                    pkg_parts = path.relative_to(ROOT).parts[:-node.level]
                    base = ".".join(pkg_parts)
                    names = [f"{base}.{a.name}" if base else a.name for a in node.names]
                else:
                    continue
            else:
                continue
            for name in names:
                if any(name == bad or name.startswith(bad + ".") for bad in forbidden):
                    violations.append(f"{rel}:{node.lineno} imports {name}")
    assert not violations, f"Layer boundary violations: {violations}"
