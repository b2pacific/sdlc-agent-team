"""Code inventory read straight from Python source (no LLM).

The TestDesigner used to ask a model to list the functions and classes in the
workspace. On code with subtle bugs the model reasoned for 6 to 10+ minutes over
that listing and timed the stage out. Parsing gives the same list at once.
"""
from __future__ import annotations

import ast
import os
import sys

# Source files in other languages still need the model.
_OTHER_CODE_EXTENSIONS = {
    ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".go", ".rs", ".java", ".kt",
    ".scala", ".rb", ".php", ".c", ".h", ".cc", ".cpp", ".hpp", ".cs", ".swift",
    ".sh", ".sql", ".vue", ".svelte", ".ex", ".exs", ".lua", ".dart", ".m", ".r",
}

# Imports whose use means the code talks to something outside the process.
_IO_MODULES = {
    "subprocess", "socket", "requests", "httpx", "urllib", "http", "aiohttp",
    "sqlite3", "psycopg2", "pymysql", "sqlalchemy", "redis", "boto3", "smtplib",
    "ftplib", "paramiko", "shutil", "pymongo",
}

_TEST_ONLY_NAMES = {"destroy", "reset", "clear_state", "clearstate", "cleanup"}

INVENTORY_KEYS = (
    "functions", "classes", "dependencies", "edge_cases", "error_paths",
    "integration_points", "mock_risk_surfaces", "test_only_candidates",
)


def empty_inventory() -> dict:
    return {key: [] for key in INVENTORY_KEYS}


def merge_inventories(first: dict, second: dict) -> dict:
    merged = empty_inventory()
    for key in INVENTORY_KEYS:
        for source in (first, second):
            for item in source.get(key) or []:
                if item not in merged[key]:
                    merged[key].append(item)
    return merged


def build_inventory(files: dict) -> tuple[dict, dict]:
    """Return ``(inventory, rest)``.

    *rest* holds the source files that could not be read this way (other
    languages, or Python that does not parse). Docs, data and config files
    hold no functions and are in neither.
    """
    inventory, rest, parsed = empty_inventory(), {}, {}
    for path, content in files.items():
        ext = os.path.splitext(path)[1].lower()
        if ext in (".py", ".pyi"):
            try:
                parsed[path] = ast.parse(content)
            except (SyntaxError, ValueError, RecursionError, TypeError):
                rest[path] = content
        elif ext in _OTHER_CODE_EXTENSIONS:
            rest[path] = content

    local = set()
    for path in files:
        parts = os.path.splitext(path.replace("\\", "/"))[0].split("/")
        local.update(parts)
    for path, tree in parsed.items():
        _scan_module(path, tree, local, inventory)
    return inventory, rest


def _scan_module(path: str, tree: ast.Module, local: set, inv: dict) -> None:
    io_names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                _add_dependency(root, local, inv)
                if root in _IO_MODULES:
                    io_names.add((alias.asname or alias.name).split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            root = node.module.split(".")[0]
            _add_dependency(root, local, inv)
            if root in _IO_MODULES:
                io_names.update(a.asname or a.name for a in node.names)

    for node in _definitions(tree.body):
        if isinstance(node, ast.ClassDef):
            _add_class(path, node, io_names, inv)
        else:
            _add_function(path, node, node.name, io_names, inv)


def _definitions(body: list):
    """Top-level definitions, including those under ``if``/``try``."""
    for node in body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            yield node
        elif isinstance(node, (ast.If, ast.Try)):
            yield from _definitions(node.body)
            yield from _definitions(node.orelse)
            for handler in getattr(node, "handlers", []):
                yield from _definitions(handler.body)


def _add_dependency(root: str, local: set, inv: dict) -> None:
    if root in local or root in sys.stdlib_module_names or root in inv["dependencies"]:
        return
    inv["dependencies"].append(root)


def _add_class(path: str, node: ast.ClassDef, io_names: set, inv: dict) -> None:
    methods = [n for n in _definitions(node.body) if not isinstance(n, ast.ClassDef)]
    risks = [
        _add_function(path, m, f"{node.name}.{m.name}", io_names, inv)
        for m in methods
    ]
    inv["classes"].append({
        "name": node.name,
        "file": path,
        "methods": [m.name for m in methods],
        "description": _first_line(node),
        "mock_risk": "high" if "high" in risks else "low",
    })


def _add_function(path: str, node, name: str, io_names: set, inv: dict) -> str:
    """Record one function or method and return its mock risk."""
    io_calls, raises = set(), set()
    for child in ast.walk(node):
        if isinstance(child, ast.Call):
            called = ast.unparse(child.func)
            if called.split(".")[0] in io_names or called == "open":
                io_calls.add(called)
        elif isinstance(child, ast.Raise) and child.exc is not None:
            exc = child.exc.func if isinstance(child.exc, ast.Call) else child.exc
            raises.add(ast.unparse(exc))

    for exc in sorted(raises):
        inv["error_paths"].append(f"{name} ({path}) raises {exc}")
    for called in sorted(io_calls):
        inv["integration_points"].append(f"{name} ({path}) calls {called}")
    if io_calls:
        inv["mock_risk_surfaces"].append(name)
    if node.name.lower() in _TEST_ONLY_NAMES:
        inv["test_only_candidates"].append(name)

    risk = "high" if io_calls else "low"
    dunder = node.name.startswith("__") and node.name.endswith("__")
    if not dunder:
        inv["functions"].append({
            "name": name,
            "file": path,
            "params": _params(node.args),
            "returns": ast.unparse(node.returns) if node.returns else "",
            "description": _first_line(node),
            "mock_risk": risk,
        })
    return risk


def _params(args: ast.arguments) -> list[str]:
    names = [a.arg for a in args.posonlyargs + args.args if a.arg not in ("self", "cls")]
    if args.vararg:
        names.append("*" + args.vararg.arg)
    names += [a.arg for a in args.kwonlyargs]
    if args.kwarg:
        names.append("**" + args.kwarg.arg)
    return names


def _first_line(node) -> str:
    return (ast.get_docstring(node) or "").strip().split("\n")[0]
