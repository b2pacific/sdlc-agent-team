"""Tests for utils/dependency_resolver.py — adapters and public API.

Most tests use tmp_path fixtures and mock subprocesses so they run
without a real Go/Python/Java environment in CI.
"""
import hashlib
import json
import subprocess
import textwrap
from pathlib import Path
from unittest.mock import MagicMock, patch, call

import pytest

from utils.dependency_resolver import (
    _sha256_str,
    _sha256_file,
    _safe_relpath,
    _detect_ecosystem,
    _get_adapter,
    resolve_dependency,
    read_dependency_source,
    list_dependency_files,
    get_binary_api_citation,
    GoAdapter,
    PythonAdapter,
    JavaAdapter,
    ResolvedModule,
    ResolvedFile,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _make_resolved_module(version="1.0.0", src_dir=None, is_src=True) -> ResolvedModule:
    return ResolvedModule(
        canonical_path="example.com/pkg",
        effective_path="example.com/pkg",
        version=version,
        source_dir=src_dir or Path("/tmp/fake"),
        is_source_available=is_src,
        manifest_hash="abc123",
    )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def test_sha256_str():
    assert _sha256_str("hello") == hashlib.sha256(b"hello").hexdigest()


def test_sha256_file(tmp_path):
    f = tmp_path / "f.txt"
    f.write_text("content")
    assert _sha256_file(f) == hashlib.sha256(b"content").hexdigest()


def test_safe_relpath_ok():
    assert _safe_relpath("foo/bar.go") == "foo/bar.go"


def test_safe_relpath_traversal():
    with pytest.raises(ValueError, match="Unsafe"):
        _safe_relpath("../secret.go")


def test_safe_relpath_absolute():
    with pytest.raises(ValueError, match="Unsafe"):
        _safe_relpath("/etc/passwd")


# ---------------------------------------------------------------------------
# Ecosystem detection
# ---------------------------------------------------------------------------

def test_detect_go(tmp_path):
    (tmp_path / "go.mod").write_text("module example.com/app\ngo 1.21\n")
    assert _detect_ecosystem(tmp_path) == "go"


def test_detect_python_pyproject(tmp_path):
    (tmp_path / "pyproject.toml").write_text("[tool.poetry]\nname='app'\n")
    assert _detect_ecosystem(tmp_path) == "python"


def test_detect_python_requirements(tmp_path):
    (tmp_path / "requirements.txt").write_text("requests==2.31.0\n")
    assert _detect_ecosystem(tmp_path) == "python"


def test_detect_maven(tmp_path):
    (tmp_path / "pom.xml").write_text("<project/>")
    assert _detect_ecosystem(tmp_path) == "maven"


def test_detect_gradle(tmp_path):
    (tmp_path / "build.gradle").write_text("plugins { id 'java' }")
    assert _detect_ecosystem(tmp_path) == "gradle"


def test_detect_unknown(tmp_path):
    # No manifest file present — returns the sentinel string 'unknown' (not None)
    assert _detect_ecosystem(tmp_path) == "unknown"


# ---------------------------------------------------------------------------
# _get_adapter
# ---------------------------------------------------------------------------

def test_get_adapter_go(tmp_path):
    (tmp_path / "go.mod").write_text("module x\ngo 1.21\n")
    adapter = _get_adapter(tmp_path)
    assert isinstance(adapter, GoAdapter)


def test_get_adapter_python(tmp_path):
    (tmp_path / "requirements.txt").write_text("flask==3.0.0\n")
    adapter = _get_adapter(tmp_path)
    assert isinstance(adapter, PythonAdapter)


def test_get_adapter_no_manifest(tmp_path):
    with pytest.raises(ValueError, match="Cannot detect"):
        _get_adapter(tmp_path)


# ---------------------------------------------------------------------------
# GoAdapter
# ---------------------------------------------------------------------------

_GO_JSON = json.dumps({
    "Path": "github.com/gorilla/mux",
    "Version": "v1.8.1",
    "Dir": "/tmp/go/pkg/mod/github.com/gorilla/mux@v1.8.1",
})

_GO_LIST_ALL = "\n".join([
    json.dumps({"Path": "github.com/gorilla/mux", "Version": "v1.8.1",
                "Dir": "/tmp/go/mod/github.com/gorilla/mux@v1.8.1"}),
    json.dumps({"Path": "github.com/pkg/errors", "Version": "v0.9.1",
                "Dir": "/tmp/go/mod/github.com/pkg/errors@v0.9.1"}),
])


def test_go_adapter_resolve(tmp_path):
    (tmp_path / "go.mod").write_text("module x\ngo 1.21\n")
    (tmp_path / "go.sum").write_text("")

    with patch("subprocess.run") as mock_run:
        mock_run.return_value = MagicMock(
            stdout=_GO_LIST_ALL,
            returncode=0,
        )
        adapter = GoAdapter()
        mod = adapter.resolve(tmp_path, "github.com/gorilla/mux")

    assert mod.version == "v1.8.1"
    assert mod.canonical_path == "github.com/gorilla/mux"


def test_go_adapter_resolve_not_found(tmp_path):
    (tmp_path / "go.mod").write_text("module x\ngo 1.21\n")
    (tmp_path / "go.sum").write_text("")

    with patch("subprocess.run") as mock_run:
        mock_run.return_value = MagicMock(stdout=_GO_LIST_ALL, returncode=0)
        adapter = GoAdapter()
        with pytest.raises(KeyError):
            adapter.resolve(tmp_path, "github.com/unknown/module")


def test_go_adapter_go_not_available(tmp_path):
    (tmp_path / "go.mod").write_text("module x\ngo 1.21\n")
    (tmp_path / "go.sum").write_text("")

    with patch("utils.dependency_resolver.subprocess.run",
               side_effect=FileNotFoundError("go not found")):
        adapter = GoAdapter()
        with pytest.raises(RuntimeError, match="go binary not found"):
            adapter.resolve(tmp_path, "github.com/gorilla/mux")


# ---------------------------------------------------------------------------
# PythonAdapter
# ---------------------------------------------------------------------------

def test_python_adapter_resolve(tmp_path):
    (tmp_path / "requirements.txt").write_text("requests==2.31.0\n")

    # _locate_source falls back to locate_file("") which must return a real dir
    src_dir = tmp_path / "site-packages" / "requests"
    src_dir.mkdir(parents=True)
    (src_dir / "__init__.py").write_text("")

    mock_dist = MagicMock()
    mock_dist.metadata = {"Name": "requests", "Version": "2.31.0"}
    mock_dist.read_text.return_value = None  # no direct_url.json
    mock_dist.locate_file.return_value = src_dir

    import importlib.metadata as _imeta
    with patch.object(_imeta, "distributions", return_value=[mock_dist]):
        adapter = PythonAdapter()
        mod = adapter.resolve(tmp_path, "requests")

    assert mod.version == "2.31.0"
    assert mod.canonical_path == "requests"


def test_python_adapter_not_installed(tmp_path):
    (tmp_path / "requirements.txt").write_text("requests==2.31.0\n")

    import importlib.metadata as _imeta
    with patch.object(_imeta, "distributions", return_value=[]):
        adapter = PythonAdapter()
        with pytest.raises(KeyError):
            adapter.resolve(tmp_path, "requests")


# ---------------------------------------------------------------------------
# read_dependency_source — basic wiring
# ---------------------------------------------------------------------------

def test_read_dependency_source_ok(tmp_path):
    (tmp_path / "go.mod").write_text("module x\ngo 1.21\n")
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    (src_dir / "main.go").write_text("package main\n")

    mod = _make_resolved_module(src_dir=src_dir)
    with patch("utils.dependency_resolver.resolve_dependency", return_value=mod):
        rf = read_dependency_source(tmp_path, "example.com/pkg", "main.go")

    assert rf.content == "package main\n"
    assert rf.content_hash == _sha256("package main\n")


def test_read_dependency_source_binary_only_raises(tmp_path):
    (tmp_path / "go.mod").write_text("module x\ngo 1.21\n")
    mod = _make_resolved_module(is_src=False)
    with patch("utils.dependency_resolver.resolve_dependency", return_value=mod):
        with pytest.raises(RuntimeError, match="BinaryApiCitation"):
            read_dependency_source(tmp_path, "example.com/pkg", "Foo.class")


def test_read_dependency_source_missing_file(tmp_path):
    (tmp_path / "go.mod").write_text("module x\ngo 1.21\n")
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    mod = _make_resolved_module(src_dir=src_dir)
    with patch("utils.dependency_resolver.resolve_dependency", return_value=mod):
        with pytest.raises(KeyError):
            read_dependency_source(tmp_path, "example.com/pkg", "nonexistent.go")


# ---------------------------------------------------------------------------
# list_dependency_files
# ---------------------------------------------------------------------------

def test_list_dependency_files(tmp_path):
    (tmp_path / "go.mod").write_text("module x\ngo 1.21\n")
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    (src_dir / "a.go").write_text("")
    (src_dir / "b.go").write_text("")

    mod = _make_resolved_module(src_dir=src_dir)
    with patch("utils.dependency_resolver.resolve_dependency", return_value=mod):
        files = list_dependency_files(tmp_path, "example.com/pkg", "*.go")

    assert "a.go" in files
    assert "b.go" in files


def test_list_dependency_files_binary_returns_empty(tmp_path):
    (tmp_path / "go.mod").write_text("module x\ngo 1.21\n")
    mod = _make_resolved_module(is_src=False)
    with patch("utils.dependency_resolver.resolve_dependency", return_value=mod):
        files = list_dependency_files(tmp_path, "example.com/pkg")
    assert files == []


# ---------------------------------------------------------------------------
# get_binary_api_citation
# ---------------------------------------------------------------------------

_JAVAP_OUTPUT = textwrap.dedent("""\
    Compiled from "Foo.java"
    public class com.example.Foo {
      public com.example.Foo();
        descriptor: ()V

      public void process(java.util.List);
        descriptor: (Ljava/util/List;)V

      private int helper(int);
        descriptor: (I)I
    }
""")


def test_get_binary_api_citation_ok(tmp_path):
    (tmp_path / "pom.xml").write_text("<project/>")
    mod = _make_resolved_module(version="1.2.3", is_src=False)

    fake_jar = tmp_path / "my-lib-1.2.3.jar"
    fake_jar.write_bytes(b"PK")  # fake zip

    with patch("utils.dependency_resolver.resolve_dependency", return_value=mod):
        with patch("utils.dependency_resolver._find_binary_jar", return_value=fake_jar):
            with patch("subprocess.run") as mock_run:
                mock_run.return_value = MagicMock(
                    stdout=_JAVAP_OUTPUT, stderr="", returncode=0,
                )
                citations = get_binary_api_citation(
                    tmp_path, "com.example:my-lib", "com.example.Foo"
                )

    assert len(citations) >= 2
    sigs = [c.method_signature for c in citations]
    assert any("process" in s for s in sigs)
    assert any("helper" in s for s in sigs)
    # All share the same module/version
    for c in citations:
        assert c.module == "com.example:my-lib"
        assert c.resolved_version == "1.2.3"
        assert c.class_name == "com.example.Foo"
        # signature_hash is sha256 of method_signature
        assert c.signature_hash == _sha256(c.method_signature)


def test_get_binary_api_citation_jar_not_found(tmp_path):
    (tmp_path / "pom.xml").write_text("<project/>")
    mod = _make_resolved_module(version="1.0.0", is_src=False)

    with patch("utils.dependency_resolver.resolve_dependency", return_value=mod):
        with patch("utils.dependency_resolver._find_binary_jar", return_value=None):
            with pytest.raises(RuntimeError, match="not found"):
                get_binary_api_citation(tmp_path, "com.example:lib", "com.example.Foo")


def test_get_binary_api_citation_javap_missing(tmp_path):
    (tmp_path / "pom.xml").write_text("<project/>")
    mod = _make_resolved_module(version="1.0.0", is_src=False)
    fake_jar = tmp_path / "lib.jar"
    fake_jar.write_bytes(b"PK")

    with patch("utils.dependency_resolver.resolve_dependency", return_value=mod):
        with patch("utils.dependency_resolver._find_binary_jar", return_value=fake_jar):
            with patch("subprocess.run", side_effect=FileNotFoundError("javap")):
                with pytest.raises(RuntimeError, match="javap not found"):
                    get_binary_api_citation(tmp_path, "com.example:lib", "com.example.Foo")


def test_get_binary_api_citation_javap_fails(tmp_path):
    (tmp_path / "pom.xml").write_text("<project/>")
    mod = _make_resolved_module(version="1.0.0", is_src=False)
    fake_jar = tmp_path / "lib.jar"
    fake_jar.write_bytes(b"PK")

    with patch("utils.dependency_resolver.resolve_dependency", return_value=mod):
        with patch("utils.dependency_resolver._find_binary_jar", return_value=fake_jar):
            with patch("subprocess.run") as mock_run:
                mock_run.return_value = MagicMock(
                    stdout="", stderr="class not found", returncode=1,
                )
                with pytest.raises(RuntimeError, match="javap failed"):
                    get_binary_api_citation(tmp_path, "com.example:lib", "com.example.Foo")
