import ast
from pathlib import Path

FORBIDDEN_MODULES = {"re", "regex"}
SCANNED_DIRS = (Path("app"), Path("scripts"), Path("tests"))


def _is_forbidden_module(name: str) -> bool:
    return name.split(".", 1)[0] in FORBIDDEN_MODULES


def _find_regex_violations(source_path: Path) -> list[str]:
    tree = ast.parse(source_path.read_text(encoding="utf-8"), filename=str(source_path))
    violations: list[str] = []

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if _is_forbidden_module(alias.name):
                    violations.append(f"{source_path}:{node.lineno}: import {alias.name}")
        elif isinstance(node, ast.ImportFrom) and node.module:
            if _is_forbidden_module(node.module):
                violations.append(f"{source_path}:{node.lineno}: from {node.module} import ...")
        elif isinstance(node, ast.Call):
            if (
                isinstance(node.func, ast.Name)
                and node.func.id == "__import__"
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
                and _is_forbidden_module(node.args[0].value)
            ):
                violations.append(f"{source_path}:{node.lineno}: __import__({node.args[0].value!r})")
            elif (
                isinstance(node.func, ast.Attribute)
                and node.func.attr == "import_module"
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
                and _is_forbidden_module(node.args[0].value)
            ):
                violations.append(f"{source_path}:{node.lineno}: import_module({node.args[0].value!r})")

    return violations


def test_no_regex_imports_in_python_code() -> None:
    violations: list[str] = []
    for base_dir in SCANNED_DIRS:
        if not base_dir.exists():
            continue
        for py_file in sorted(base_dir.rglob("*.py")):
            violations.extend(_find_regex_violations(py_file))

    assert violations == [], "Forbidden regex imports found:\n" + "\n".join(violations)
