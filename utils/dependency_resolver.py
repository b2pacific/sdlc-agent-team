"""Dependency resolver — ecosystem-aware third-party source reader.

Provides a single typed interface for Go, Python, and Java (Maven + Gradle)
so agents never need raw filesystem access to module caches.

Public API (all workspace-scoped):
    resolve_dependency(workspace, module_ref)            -> ResolvedModule
    read_dependency_source(workspace, module_ref, relpath) -> ResolvedFile
    list_dependency_files(workspace, module_ref, glob)   -> list[str]
    get_binary_api_citation(workspace, module_ref, class_name) -> list[BinaryApiCitation]

Invariants:
- module_ref is the *canonical* path from the lock file; replace/relocation
  chains are applied transparently.
- read_dependency_source rejects absolute paths and ".." traversal.
- Outputs are capped at 50 KB per file / 400 KB aggregate to prevent token
  blowouts (mirrors utils/workspace.py limits).
- Adapter results are cached per workspace keyed on the lock file's sha256.
  Cache invalidates automatically when the lock file changes.
"""
from __future__ import annotations

import fnmatch
import glob as globmod
import hashlib
import json
import logging
import os
import re
import subprocess
import threading
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Optional

from pydantic import BaseModel, ConfigDict

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Per-file / aggregate read limits (mirrors workspace.py)
# ---------------------------------------------------------------------------
_FILE_CAP = 50_000    # bytes
_AGG_CAP = 400_000    # bytes per call

# ---------------------------------------------------------------------------
# Output models
# ---------------------------------------------------------------------------

class _M(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ResolvedModule(_M):
    canonical_path: str           # e.g. "bitbucket.org/acme-backend/events-kafka-go"
    effective_path: str           # what's on disk; differs when replace/relocation applies
    version: str                  # exact resolved version including commit suffix
    source_dir: Path              # absolute path; agents never see this directly
    replace_chain: list[str] = [] # e.g. ["github.com/acme-tech/events-kafka-go"]
    is_source_available: bool = True
    manifest_hash: str            # sha256 of the lock file that produced this resolution


class ResolvedFile(_M):
    module: ResolvedModule
    relpath: str                  # relative to source_dir
    content: str
    content_hash: str             # sha256 of content
    line_count: int
    truncated: bool = False

    @property
    def content_hash_bytes(self) -> str:  # convenience alias
        return self.content_hash


# ---------------------------------------------------------------------------
# Per-workspace cache
# ---------------------------------------------------------------------------

_cache_lock = threading.Lock()
# workspace_path_str -> { manifest_hash -> { module_ref -> ResolvedModule } }
_module_cache: dict[str, dict[str, dict[str, ResolvedModule]]] = {}


def _cache_get(workspace: Path, manifest_hash: str, ref: str) -> Optional[ResolvedModule]:
    ws = str(workspace)
    with _cache_lock:
        return _module_cache.get(ws, {}).get(manifest_hash, {}).get(ref)


def _cache_put(workspace: Path, manifest_hash: str, ref: str, mod: ResolvedModule) -> None:
    ws = str(workspace)
    with _cache_lock:
        _module_cache.setdefault(ws, {}).setdefault(manifest_hash, {})[ref] = mod


def _cache_put_all(workspace: Path, manifest_hash: str, mods: dict[str, ResolvedModule]) -> None:
    ws = str(workspace)
    with _cache_lock:
        _module_cache.setdefault(ws, {})[manifest_hash] = dict(mods)


def _cache_get_all(workspace: Path, manifest_hash: str) -> Optional[dict[str, ResolvedModule]]:
    ws = str(workspace)
    with _cache_lock:
        return _module_cache.get(ws, {}).get(manifest_hash)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _sha256_str(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


def _safe_relpath(relpath: str) -> str:
    """Raise ValueError for absolute paths or directory traversal."""
    parts = relpath.replace("\\", "/").split("/")
    if ".." in parts or relpath.startswith("/"):
        raise ValueError(f"Unsafe dependency path: {relpath!r}")
    return relpath


def _read_capped(path: Path, agg_remaining: list[int]) -> tuple[str, bool]:
    """Read up to _FILE_CAP bytes; honour aggregate remaining budget."""
    cap = min(_FILE_CAP, agg_remaining[0])
    with open(path, "r", errors="replace") as f:
        content = f.read(cap)
    truncated = os.path.getsize(path) > cap
    agg_remaining[0] -= len(content.encode())
    return content, truncated


# ---------------------------------------------------------------------------
# Ecosystem detection
# ---------------------------------------------------------------------------

def _detect_ecosystem(workspace: Path) -> str:
    """Return 'go', 'python', 'maven', 'gradle', or 'unknown'."""
    if (workspace / "go.mod").exists():
        return "go"
    if (workspace / "pom.xml").exists():
        return "maven"
    if (workspace / "build.gradle").exists() or (workspace / "build.gradle.kts").exists():
        return "gradle"
    for f in ("pyproject.toml", "setup.py", "setup.cfg", "requirements.txt"):
        if (workspace / f).exists():
            return "python"
    return "unknown"


# ---------------------------------------------------------------------------
# Abstract adapter
# ---------------------------------------------------------------------------

class _Adapter(ABC):
    @abstractmethod
    def manifest_hash(self, workspace: Path) -> str: ...

    @abstractmethod
    def list_modules(self, workspace: Path) -> dict[str, ResolvedModule]:
        """Return all resolved modules keyed by canonical path."""
        ...

    def resolve(self, workspace: Path, module_ref: str) -> ResolvedModule:
        mhash = self.manifest_hash(workspace)
        cached = _cache_get_all(workspace, mhash)
        if cached is None:
            cached = self.list_modules(workspace)
            _cache_put_all(workspace, mhash, cached)
        mod = cached.get(module_ref)
        if mod is None:
            raise KeyError(
                f"Module {module_ref!r} not found in workspace {workspace}. "
                f"Known modules: {sorted(cached.keys())[:10]}"
            )
        return mod


# ---------------------------------------------------------------------------
# Go adapter
# ---------------------------------------------------------------------------

class GoAdapter(_Adapter):
    """Resolves modules via `go list -m -json all`.

    Handles replace directives transparently: source_dir and effective_path
    reflect the final on-disk location; canonical_path and replace_chain
    record the indirection.
    """

    def manifest_hash(self, workspace: Path) -> str:
        go_sum = workspace / "go.sum"
        go_mod = workspace / "go.mod"
        # go.sum is authoritative; fall back to go.mod hash if go.sum absent
        target = go_sum if go_sum.exists() else go_mod
        if not target.exists():
            return "no-manifest"
        return _sha256_file(target)

    def list_modules(self, workspace: Path) -> dict[str, ResolvedModule]:
        mhash = self.manifest_hash(workspace)

        # Ensure module cache is populated (cold workspaces).
        try:
            subprocess.run(
                ["go", "mod", "download"],
                cwd=workspace, check=False, capture_output=True, timeout=60,
            )
        except (subprocess.TimeoutExpired, FileNotFoundError):
            pass

        try:
            proc = subprocess.run(
                ["go", "list", "-m", "-json", "all"],
                cwd=workspace, capture_output=True, text=True, timeout=120,
            )
        except FileNotFoundError:
            raise RuntimeError("go binary not found; cannot resolve Go dependencies")
        except subprocess.TimeoutExpired:
            raise RuntimeError("`go list -m -json all` timed out (>120s)")

        if proc.returncode != 0:
            raise RuntimeError(
                f"`go list -m -json all` failed (rc={proc.returncode}):\n{proc.stderr[:2000]}"
            )

        modules: dict[str, ResolvedModule] = {}
        decoder = _StreamingJsonDecoder(proc.stdout)
        for obj in decoder:
            canonical = obj.get("Path", "")
            version = obj.get("Version", "")
            replace = obj.get("Replace")
            if replace:
                effective = replace.get("Path", canonical)
                src_dir = replace.get("Dir", "")
                replace_chain = [effective] if effective != canonical else []
            else:
                effective = canonical
                src_dir = obj.get("Dir", "")
                replace_chain = []

            if not src_dir:
                continue  # stdlib or replaced-to-local without Dir

            modules[canonical] = ResolvedModule(
                canonical_path=canonical,
                effective_path=effective,
                version=version,
                source_dir=Path(src_dir),
                replace_chain=replace_chain,
                is_source_available=True,
                manifest_hash=mhash,
            )
        return modules


class _StreamingJsonDecoder:
    """Decode a stream of concatenated JSON objects from `go list -json`."""
    def __init__(self, text: str):
        self._text = text
        self._pos = 0

    def __iter__(self):
        decoder = json.JSONDecoder()
        text = self._text.strip()
        pos = 0
        while pos < len(text):
            try:
                obj, end = decoder.raw_decode(text, pos)
                yield obj
                pos = end
                # skip whitespace between objects
                while pos < len(text) and text[pos] in " \t\n\r":
                    pos += 1
            except json.JSONDecodeError:
                break


# ---------------------------------------------------------------------------
# Python adapter
# ---------------------------------------------------------------------------

class PythonAdapter(_Adapter):
    """Resolves installed Python packages using importlib.metadata.

    Supports regular wheel/sdist installs and editable (`pip install -e`)
    installs via direct_url.json.
    """

    def manifest_hash(self, workspace: Path) -> str:
        for f in ("poetry.lock", "requirements.txt", "Pipfile.lock", "pyproject.toml"):
            candidate = workspace / f
            if candidate.exists():
                return _sha256_file(candidate)
        return "no-python-manifest"

    def list_modules(self, workspace: Path) -> dict[str, ResolvedModule]:
        mhash = self.manifest_hash(workspace)
        import importlib.metadata as _imeta

        modules: dict[str, ResolvedModule] = {}
        try:
            dists = list(_imeta.distributions())
        except Exception as exc:
            logger.warning(f"PythonAdapter: importlib.metadata failed: {exc}")
            return modules

        for dist in dists:
            name = dist.metadata.get("Name", "")
            version = dist.metadata.get("Version", "")
            if not name:
                continue

            # Prefer canonical PyPI name (normalised).
            canonical = re.sub(r"[-_.]+", "-", name).lower()

            # Locate source directory.
            src_dir = self._locate_source(dist)
            if src_dir is None:
                continue

            # Check if source (Python files) is available.
            has_py = any(
                p.suffix == ".py"
                for p in src_dir.rglob("*")
                if p.is_file()
            ) if src_dir.is_dir() else False

            modules[canonical] = ResolvedModule(
                canonical_path=canonical,
                effective_path=canonical,
                version=version,
                source_dir=src_dir,
                is_source_available=has_py,
                manifest_hash=mhash,
            )
            # Also index by original (un-normalised) name.
            modules[name] = modules[canonical]

        return modules

    def _locate_source(self, dist) -> Optional[Path]:
        """Return source dir for *dist*, following editable install pointers."""
        # Check direct_url.json for editable installs.
        try:
            direct_url_text = dist.read_text("direct_url.json")
            if direct_url_text:
                info = json.loads(direct_url_text)
                url = info.get("url", "")
                if url.startswith("file://"):
                    return Path(url[7:])
        except Exception:
            pass

        # Fall back to the package location via locate_file.
        try:
            loc = dist.locate_file("")
            if loc and Path(loc).is_dir():
                return Path(loc)
        except Exception:
            pass

        return None


# ---------------------------------------------------------------------------
# Java / Maven adapter
# ---------------------------------------------------------------------------

class JavaAdapter(_Adapter):
    """Resolves Maven or Gradle dependencies; fetches and unpacks source jars."""

    _SOURCES_CACHE_DIR = ".cache/dep-source"

    def __init__(self, build_tool: str = "maven"):
        self.build_tool = build_tool  # "maven" | "gradle"

    def manifest_hash(self, workspace: Path) -> str:
        candidates = ["pom.xml", "build.gradle", "build.gradle.kts",
                      "gradle/wrapper/gradle-wrapper.properties"]
        parts: list[str] = []
        for f in candidates:
            p = workspace / f
            if p.exists():
                parts.append(_sha256_file(p))
        return _sha256_str("|".join(parts)) if parts else "no-java-manifest"

    def list_modules(self, workspace: Path) -> dict[str, ResolvedModule]:
        if self.build_tool == "maven":
            return self._maven_list(workspace)
        return self._gradle_list(workspace)

    # ---- Maven ----

    def _maven_list(self, workspace: Path) -> dict[str, ResolvedModule]:
        mhash = self.manifest_hash(workspace)
        modules: dict[str, ResolvedModule] = {}

        # Resolve sources into ~/.m2 so they're available for reading.
        try:
            subprocess.run(
                ["mvn", "dependency:resolve-sources", "-DincludeScope=runtime",
                 "-q", "--batch-mode"],
                cwd=workspace, capture_output=True, timeout=300,
            )
        except (subprocess.TimeoutExpired, FileNotFoundError):
            pass

        try:
            proc = subprocess.run(
                ["mvn", "dependency:list", "-DincludeScope=runtime",
                 "-DoutputAbsoluteArtifactFilename=true", "--batch-mode"],
                cwd=workspace, capture_output=True, text=True, timeout=180,
            )
        except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
            raise RuntimeError(f"Maven not available or timed out: {exc}")

        # Parse output lines like:
        #   [INFO]    group:artifact:jar:version:scope
        dep_re = re.compile(
            r"\[INFO\]\s+([\w.\-]+):([\w.\-]+):[\w.\-]+:([\w.\-]+):\w+"
        )
        for line in proc.stdout.splitlines():
            m = dep_re.search(line)
            if not m:
                continue
            group, artifact, version = m.group(1), m.group(2), m.group(3)
            coords = f"{group}:{artifact}"
            src_dir = self._unpack_sources(group, artifact, version, workspace)
            is_src = src_dir is not None and src_dir.is_dir()
            modules[coords] = ResolvedModule(
                canonical_path=f"{group}:{artifact}:{version}",
                effective_path=f"{group}:{artifact}:{version}",
                version=version,
                source_dir=src_dir or Path("/dev/null"),
                is_source_available=is_src,
                manifest_hash=mhash,
            )
        return modules

    def _unpack_sources(self, group: str, artifact: str, version: str,
                        workspace: Path) -> Optional[Path]:
        """Unzip -sources.jar lazily into workspace-local cache."""
        m2_root = Path.home() / ".m2" / "repository"
        group_path = group.replace(".", "/")
        jar = m2_root / group_path / artifact / version / f"{artifact}-{version}-sources.jar"
        if not jar.exists():
            return None

        cache_dir = workspace / self._SOURCES_CACHE_DIR / group / artifact / version
        cache_dir.mkdir(parents=True, exist_ok=True)
        sentinel = cache_dir / ".unpacked"
        if not sentinel.exists():
            try:
                import zipfile
                with zipfile.ZipFile(jar) as zf:
                    zf.extractall(cache_dir)
                sentinel.touch()
            except Exception as exc:
                logger.warning(f"JavaAdapter: failed to unpack {jar}: {exc}")
                return None
        return cache_dir

    # ---- Gradle ----

    def _gradle_list(self, workspace: Path) -> dict[str, ResolvedModule]:
        mhash = self.manifest_hash(workspace)
        modules: dict[str, ResolvedModule] = {}

        gradle_cmd = "gradlew" if (workspace / "gradlew").exists() else "gradle"
        try:
            proc = subprocess.run(
                [gradle_cmd, "dependencies", "--configuration", "runtimeClasspath",
                 "--console=plain", "-q"],
                cwd=workspace, capture_output=True, text=True, timeout=300,
            )
        except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
            raise RuntimeError(f"Gradle not available or timed out: {exc}")

        # Parse lines like: +--- org.springframework:spring-core:5.3.21
        dep_re = re.compile(r"[+\\|`\- ]+([\w.\-]+):([\w.\-]+):([\w.\-]+)")
        for line in proc.stdout.splitlines():
            m = dep_re.search(line)
            if not m:
                continue
            group, artifact, version = m.group(1), m.group(2), m.group(3)
            coords = f"{group}:{artifact}"
            src_dir = self._gradle_sources(group, artifact, version, workspace)
            is_src = src_dir is not None and src_dir.is_dir()
            modules[coords] = ResolvedModule(
                canonical_path=f"{group}:{artifact}:{version}",
                effective_path=f"{group}:{artifact}:{version}",
                version=version,
                source_dir=src_dir or Path("/dev/null"),
                is_source_available=is_src,
                manifest_hash=mhash,
            )
        return modules

    def _gradle_sources(self, group: str, artifact: str, version: str,
                        workspace: Path) -> Optional[Path]:
        """Find Gradle-cached -sources.jar and unpack into workspace cache."""
        gradle_caches = Path.home() / ".gradle" / "caches" / "modules-2" / "files-2.1"
        search = gradle_caches / group / artifact / version
        if not search.is_dir():
            return None

        jar = None
        for path in search.rglob(f"{artifact}-{version}-sources.jar"):
            jar = path
            break
        if jar is None:
            return None

        cache_dir = workspace / self._SOURCES_CACHE_DIR / group / artifact / version
        cache_dir.mkdir(parents=True, exist_ok=True)
        sentinel = cache_dir / ".unpacked"
        if not sentinel.exists():
            try:
                import zipfile
                with zipfile.ZipFile(jar) as zf:
                    zf.extractall(cache_dir)
                sentinel.touch()
            except Exception as exc:
                logger.warning(f"JavaAdapter: Gradle unpack failed for {jar}: {exc}")
                return None
        return cache_dir


# ---------------------------------------------------------------------------
# Adapter factory
# ---------------------------------------------------------------------------

def _get_adapter(workspace: Path) -> _Adapter:
    ecosystem = _detect_ecosystem(workspace)
    if ecosystem == "go":
        return GoAdapter()
    if ecosystem == "python":
        return PythonAdapter()
    if ecosystem == "maven":
        return JavaAdapter("maven")
    if ecosystem == "gradle":
        return JavaAdapter("gradle")
    raise ValueError(
        f"Cannot detect ecosystem in {workspace}. "
        f"Ensure go.mod / pyproject.toml / pom.xml / build.gradle exists."
    )


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def find_versioned_source_dir(canonical_path: str, version: str) -> Optional[Path]:
    """Locate a module version in the local Go module cache.

    Go encodes capital letters as !lowercase (e.g. GitHub → !git!hub).
    Returns None if the directory doesn't exist.
    """
    gopath = os.environ.get("GOPATH") or os.path.expanduser("~/go")
    encoded = re.sub(r"[A-Z]", lambda m: "!" + m.group().lower(), canonical_path)
    candidate = Path(gopath) / "pkg" / "mod" / f"{encoded}@{version}"
    return candidate if candidate.is_dir() else None


def resolve_dependency(workspace: Path, module_ref: str) -> ResolvedModule:
    """Resolve *module_ref* to its on-disk location for *workspace*.

    The canonical module path (as it appears in the lock file) is the
    expected input. Replace/relocation chains are followed transparently.

    Raises KeyError if the module is not in the dependency graph.
    Raises RuntimeError if the underlying tool (go list / mvn / pip) fails.
    """
    adapter = _get_adapter(workspace)
    return adapter.resolve(workspace, module_ref)


def read_dependency_source(workspace: Path, module_ref: str, relpath: str) -> ResolvedFile:
    """Read *relpath* inside the source directory of *module_ref*.

    relpath must be relative (no leading "/" or "..").
    Content is capped at 50 KB; aggregate per-call limit is 400 KB.

    Raises ValueError for unsafe paths.
    Raises KeyError if module or file is not found.
    """
    relpath = _safe_relpath(relpath)
    mod = resolve_dependency(workspace, module_ref)

    if not mod.is_source_available:
        raise RuntimeError(
            f"Source not available for {module_ref}@{mod.version}. "
            f"For binary-only modules use BinaryApiCitation with javap signatures instead."
        )

    full_path = mod.source_dir / relpath
    if not full_path.exists():
        raise KeyError(f"{relpath!r} not found in {module_ref}@{mod.version}")

    agg = [_AGG_CAP]
    content, truncated = _read_capped(full_path, agg)
    return ResolvedFile(
        module=mod,
        relpath=relpath,
        content=content,
        content_hash=_sha256_str(content),
        line_count=content.count("\n") + (1 if content else 0),
        truncated=truncated,
    )


def list_dependency_files(workspace: Path, module_ref: str,
                          glob: str = "**/*") -> list[str]:
    """Return relative paths of files matching *glob* inside *module_ref*'s source.

    Results are capped at 500 entries to prevent token blowouts.
    """
    mod = resolve_dependency(workspace, module_ref)
    if not mod.is_source_available:
        return []

    base = mod.source_dir
    matches: list[str] = []
    for full in base.rglob("*"):
        if full.is_file():
            rel = str(full.relative_to(base))
            if fnmatch.fnmatch(rel, glob) or fnmatch.fnmatch(full.name, glob):
                matches.append(rel)
            if len(matches) >= 500:
                break
    return sorted(matches)


# ---------------------------------------------------------------------------
# javap-backed binary API citation
# ---------------------------------------------------------------------------

_JAVAP_SIG_MAX = 8_000  # chars of javap output to capture


def _find_binary_jar(module_ref: str, version: str) -> Optional[Path]:
    """Locate the binary .jar for a Maven coordinate *module_ref*@*version*.

    Tries ~/.m2 first (Maven local repo), then common Gradle cache locations.
    Returns None when the jar is not found locally.
    """
    # module_ref may be "group:artifact" or "group:artifact:version"
    parts = module_ref.split(":")
    if len(parts) < 2:
        return None
    group, artifact = parts[0], parts[1]
    group_path = group.replace(".", "/")

    # Maven local repository
    m2_jar = (
        Path.home() / ".m2" / "repository"
        / group_path / artifact / version
        / f"{artifact}-{version}.jar"
    )
    if m2_jar.exists():
        return m2_jar

    # Gradle module caches (files-*.*.*/... layout)
    gradle_base = Path.home() / ".gradle" / "caches" / "modules-2" / "files-2.1"
    candidate_dir = gradle_base / group / artifact / version
    if candidate_dir.is_dir():
        for jar in candidate_dir.rglob(f"{artifact}-{version}.jar"):
            if jar.exists():
                return jar

    return None


def get_binary_api_citation(
    workspace: Path, module_ref: str, class_name: str
) -> list:
    """Return BinaryApiCitation objects for every method in *class_name*.

    Uses ``javap -p -s -classpath <jar> <class_name>`` to enumerate public
    and private method signatures without requiring source availability.

    Raises RuntimeError when javap is not on PATH or the jar cannot be found.
    Raises KeyError when *module_ref* is not in the workspace dependency graph.
    """
    from utils.result_types import BinaryApiCitation  # avoid circular at module load

    mod = resolve_dependency(workspace, module_ref)
    jar = _find_binary_jar(module_ref, mod.version)
    if jar is None:
        raise RuntimeError(
            f"Binary jar for {module_ref}@{mod.version} not found in "
            f"~/.m2 or ~/.gradle/caches. Run 'mvn dependency:resolve' or "
            f"'gradle dependencies' first."
        )

    try:
        proc = subprocess.run(
            ["javap", "-p", "-s", "-classpath", str(jar), class_name],
            capture_output=True, text=True, timeout=30,
        )
    except FileNotFoundError:
        raise RuntimeError(
            "javap not found on PATH. Install a JDK (e.g. apt install default-jdk)."
        )
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"javap timed out inspecting {class_name} in {jar}")

    output = proc.stdout[:_JAVAP_SIG_MAX]
    if proc.returncode != 0 or not output.strip():
        raise RuntimeError(
            f"javap failed for {class_name}: {proc.stderr[:500]}"
        )

    # Parse "descriptor: <sig>" lines that follow each method declaration.
    # javap -s emits:
    #   public void foo(java.util.List);
    #     descriptor: (Ljava/util/List;)V
    citations: list[BinaryApiCitation] = []
    method_re = re.compile(
        r"^\s*((?:public|protected|private|static|final|native|synchronized|abstract|\s)+\S[^;]+;)",
        re.MULTILINE,
    )
    descriptor_re = re.compile(r"^\s+descriptor:\s+(\S+)", re.MULTILINE)

    method_matches = list(method_re.finditer(output))
    descriptor_matches = list(descriptor_re.finditer(output))

    # Pair each method with its immediately following descriptor.
    for i, mm in enumerate(method_matches):
        sig = mm.group(1).strip()
        descriptor = ""
        # Find the first descriptor that appears after this method match.
        for dm in descriptor_matches:
            if dm.start() > mm.start():
                descriptor = dm.group(1)
                break

        full_sig = f"{sig}  # descriptor: {descriptor}" if descriptor else sig
        citations.append(BinaryApiCitation(
            module=module_ref,
            resolved_version=mod.version,
            class_name=class_name,
            method_signature=full_sig,
            signature_hash=_sha256_str(full_sig),
        ))

    return citations
