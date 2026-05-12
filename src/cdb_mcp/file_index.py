"""In-memory file index with .gitignore support for fast file search."""
from __future__ import annotations

import logging
import os
import threading
import time
from pathlib import Path
from typing import List, Dict, Any, Optional, Set

import pathspec

log = logging.getLogger(__name__)

MAX_FILES = 300_000


class FileIndex:
    """Builds and caches an in-memory file index for a project directory.

    Uses os.walk with extension-based fast path for performance on large
    codebases. Respects .gitignore rules for directory pruning and falls
    back to extension whitelist for file filtering.
    """

    def __init__(self) -> None:
        self._root: Optional[Path] = None
        self._files: List[Dict[str, str]] = []
        self._lock = threading.Lock()
        self._status: str = "idle"  # idle | building | ready | error
        self._build_thread: Optional[threading.Thread] = None
        self._file_count = 0
        self._build_time = 0.0

    @property
    def status(self) -> str:
        return self._status

    @property
    def root(self) -> Optional[str]:
        return str(self._root) if self._root else None

    @property
    def file_count(self) -> int:
        return self._file_count

    @property
    def build_time(self) -> float:
        return self._build_time

    def build_async(self, root: str) -> None:
        """Start building the index in a background thread."""
        root_path = Path(root)
        if not root_path.is_dir():
            return
        if self._status == "building" and self._root == root_path:
            return
        self._root = root_path
        self._status = "building"
        self._file_count = 0
        self._build_thread = threading.Thread(
            target=self._build, args=(root_path,), daemon=True
        )
        self._build_thread.start()

    def _build(self, root: Path) -> None:
        """Walk the directory tree and build the file list."""
        t0 = time.monotonic()
        try:
            root_str = str(root)
            gitignore_path = os.path.join(root_str, ".gitignore")

            allowed_exts, allowed_names = self._parse_allowed_extensions(gitignore_path)
            dir_spec = self._parse_dir_ignore_spec(root_str)

            files: List[Dict[str, str]] = []
            hit_limit = False

            for dirpath, dirnames, filenames in os.walk(root_str, topdown=True):
                kept = []
                for d in dirnames:
                    if d.startswith("."):
                        continue
                    full = os.path.join(dirpath, d)
                    if os.path.islink(full):
                        continue
                    if dir_spec:
                        rel = os.path.relpath(full, root_str).replace(os.sep, "/") + "/"
                        if dir_spec.match_file(rel):
                            continue
                    kept.append(d)
                dirnames[:] = kept

                rel_dir = os.path.relpath(dirpath, root_str).replace(os.sep, "/")
                if rel_dir == ".":
                    rel_dir = ""

                for fname in filenames:
                    if fname.startswith("."):
                        continue

                    _, ext = os.path.splitext(fname)
                    if ext.lower() not in allowed_exts and fname not in allowed_names:
                        continue

                    files.append({
                        "name": fname,
                        "path": os.path.join(dirpath, fname),
                        "relDir": rel_dir,
                        "nameLower": fname.lower(),
                    })

                    if len(files) >= MAX_FILES:
                        hit_limit = True
                        break

                self._file_count = len(files)

                if hit_limit:
                    break

            with self._lock:
                self._files = files
                self._file_count = len(files)
                self._build_time = time.monotonic() - t0
                self._status = "ready"

            log.info(
                "File index built: %d files in %.2fs from %s%s",
                len(files), self._build_time, root,
                " (limit reached)" if hit_limit else "",
            )
        except Exception as e:
            log.error("File index build failed: %s", e, exc_info=True)
            self._status = "error"

    @staticmethod
    def _parse_allowed_extensions(gitignore_path: str) -> tuple[Set[str], Set[str]]:
        """Extract whitelisted extensions and filenames from .gitignore.

        Looks for patterns like ``!*.cpp`` (negated glob → allowed extension)
        and ``!README`` (negated literal → allowed name).
        """
        allowed_exts: Set[str] = set()
        allowed_names: Set[str] = set()
        try:
            with open(gitignore_path, "r", encoding="utf-8", errors="replace") as f:
                for raw_line in f:
                    line = raw_line.strip()
                    if not line or line.startswith("#") or not line.startswith("!"):
                        continue
                    pat = line[1:]  # strip leading '!'
                    if pat.startswith("*.") and "/" not in pat and "*" not in pat[1:]:
                        allowed_exts.add(pat[1:].lower())  # "*.cpp" → ".cpp"
                    elif "." not in pat and "*" not in pat and "/" not in pat:
                        allowed_names.add(pat)
        except (OSError, IOError):
            pass

        if not allowed_exts:
            allowed_exts = {
                ".c", ".cc", ".cpp", ".cxx", ".h", ".hpp", ".hxx", ".inl",
                ".cs", ".py", ".js", ".ts", ".tsx", ".java", ".json", ".xml",
                ".ini", ".cfg", ".yaml", ".yml", ".toml", ".md", ".txt",
                ".html", ".css", ".sh", ".bat", ".cmake", ".usf", ".ush",
                ".hlsl", ".glsl",
            }
        return allowed_exts, allowed_names

    @staticmethod
    def _parse_dir_ignore_spec(root_str: str) -> Optional[pathspec.PathSpec]:
        """Build a pathspec from .gitignore patterns relevant to directory pruning.

        Collects all non-negation patterns that contain ``/`` or end with ``/``
        (directory-scoped rules) so that ``os.walk`` can skip entire subtrees.
        """
        gitignore_path = os.path.join(root_str, ".gitignore")
        patterns: List[str] = []
        try:
            with open(gitignore_path, "r", encoding="utf-8", errors="replace") as f:
                for raw_line in f:
                    line = raw_line.strip()
                    if not line or line.startswith("#") or line.startswith("!"):
                        continue
                    if line.endswith("/") or "/" in line:
                        patterns.append(line)
        except (OSError, IOError):
            pass

        if patterns:
            return pathspec.PathSpec.from_lines("gitwildmatch", patterns)
        return None

    def search(self, query: str, limit: int = 200) -> List[Dict[str, Any]]:
        """Search the cached index by filename substring.

        Results are ranked by relevance:
          0) exact filename match (case-insensitive)
          1) filename starts with query (case-sensitive)
          2) filename starts with query (case-insensitive)
          3) case-sensitive substring match, shorter names first
          4) case-insensitive substring match, shorter names first
        """
        if self._status != "ready":
            return []
        q_lower = query.lower()
        candidates: List[tuple] = []
        with self._lock:
            for f in self._files:
                name_lower = f["nameLower"]
                if q_lower not in name_lower:
                    continue
                name = f["name"]
                name_len = len(name)
                if name_lower == q_lower:
                    key = (0, 0, name_len)
                elif name.startswith(query):
                    key = (1, 0, name_len)
                elif name_lower.startswith(q_lower):
                    key = (2, 0, name_len)
                elif query in name:
                    key = (3, name_len, 0)
                else:
                    key = (4, name_len, 0)
                candidates.append((key, f))
        candidates.sort(key=lambda x: x[0])
        return [
            {"name": f["name"], "path": f["path"], "relDir": f["relDir"]}
            for _, f in candidates[:limit]
        ]

    def invalidate(self) -> None:
        """Clear the index and reset to idle."""
        with self._lock:
            self._files.clear()
            self._file_count = 0
            self._status = "idle"
            self._root = None
