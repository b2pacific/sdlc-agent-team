"""WorkspaceManifest — structured file listing for planner recon.

Replaces the raw `ls/find` blob that recon previously stored.  The blob
required every consumer to do ad-hoc substring search, which caused false
positives (e.g. "requirements" as a substring of a directory name).

A WorkspaceManifest is built once per recon call and exposes:
  - ``paths``        — sorted list of all relative file paths
  - ``by_basename``  — ``basename → [path, …]`` (sorted root-first by depth)

Config-file detection becomes an exact basename lookup; when a basename is
present at multiple depths, ``pick()`` returns the shallowest (root) match.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Optional


@dataclass
class WorkspaceManifest:
    paths: list[str] = field(default_factory=list)
    by_basename: dict[str, list[str]] = field(default_factory=dict)

    # ------------------------------------------------------------------ #
    # Construction                                                         #
    # ------------------------------------------------------------------ #

    @classmethod
    def from_find_output(cls, output: str, strip_prefix: str = "") -> "WorkspaceManifest":
        """Parse the stdout of a ``find … -type f`` command.

        *strip_prefix* can be used to remove a leading directory component
        (e.g. the cloned repo directory name) so all paths stored in the
        manifest are relative to the workspace, not to the find root.

        Lines are sorted by depth (fewest components first) so that root-level
        files always appear before deeply-nested ones in ``by_basename`` lists.
        """
        raw_paths: list[str] = []
        for line in output.splitlines():
            line = line.strip()
            if not line:
                continue
            # Skip ls -la header/total lines and non-path lines
            if line.startswith("total ") or line.startswith("---"):
                continue
            # Skip ls -la detail lines (start with permissions like drwx, -rwx)
            if re.match(r'^[dl-][rwx-]{9}', line):
                continue
            # Normalise to forward-slash, strip leading ./
            p = line.replace("\\", "/").lstrip("./")
            if not p:
                continue
            if strip_prefix:
                prefix = strip_prefix.rstrip("/") + "/"
                if p.startswith(prefix):
                    p = p[len(prefix):]
                elif p == strip_prefix.rstrip("/"):
                    continue  # the directory itself
            raw_paths.append(p)

        # Sort by depth (ascending), then alphabetically for determinism
        raw_paths.sort(key=lambda p: (p.count("/"), p))

        by_basename: dict[str, list[str]] = {}
        for p in raw_paths:
            basename = PurePosixPath(p).name
            if basename:
                by_basename.setdefault(basename, []).append(p)

        return cls(paths=raw_paths, by_basename=by_basename)

    # ------------------------------------------------------------------ #
    # Query helpers                                                        #
    # ------------------------------------------------------------------ #

    def has(self, basename: str) -> bool:
        """Return True iff *basename* appears anywhere in the manifest."""
        return basename in self.by_basename

    def pick(self, basename: str) -> Optional[str]:
        """Return the shallowest path whose basename matches *basename*.

        When the same filename exists at multiple depths (e.g. a root
        ``requirements.txt`` and a nested ``src/lib/requirements.txt``),
        the root version is returned because dependencies listed there
        apply to the whole project.

        Returns None when *basename* is not present.
        """
        candidates = self.by_basename.get(basename)
        if not candidates:
            return None
        # Already sorted shallowest-first by construction
        return candidates[0]

    def all_paths_for(self, basename: str) -> list[str]:
        """Return all paths (shallowest first) for *basename*."""
        return list(self.by_basename.get(basename, []))

    def __len__(self) -> int:
        return len(self.paths)

    def __bool__(self) -> bool:
        return bool(self.paths)
