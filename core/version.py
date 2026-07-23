"""Application version + build provenance.

The whole point of this module is to answer one question at a glance: *is the
running process the code I think it is?* Three signals do that:

  * ``version``    — semantic version from the source-controlled VERSION file.
  * ``git_sha``    — exact commit the running code was built from.
  * ``build_time`` — when the image was built.

``git_sha`` / ``build_time`` are baked into the Docker image at build time and
read back through :mod:`core.config` (the only component that touches the
environment). In a bare dev checkout they are "unknown", so we fall back to
reading the ``.git`` worktree directly — no ``git`` binary or subprocess needed,
which keeps this working the same on Windows and in the Linux container.
"""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from core.config import settings

_ROOT = Path(__file__).resolve().parent.parent


def _read_version_file() -> str:
    try:
        return (_ROOT / "VERSION").read_text(encoding="utf-8").strip() or "0.0.0"
    except OSError:
        return "0.0.0"


def _git_sha_from_worktree() -> str:
    """Best-effort short SHA read straight from ``.git`` (dev fallback)."""
    git = _ROOT / ".git"
    try:
        head = (git / "HEAD").read_text(encoding="utf-8").strip()
        if not head.startswith("ref:"):
            return head[:12]  # detached HEAD points straight at a commit
        ref = head[4:].strip()
        loose = git / ref
        if loose.exists():
            return loose.read_text(encoding="utf-8").strip()[:12]
        # Freshly-cloned / gc'd repos keep refs in packed-refs instead.
        packed = git / "packed-refs"
        if packed.exists():
            for line in packed.read_text(encoding="utf-8").splitlines():
                if line.endswith(" " + ref):
                    return line.split()[0][:12]
    except OSError:
        pass
    return "unknown"


@lru_cache
def version_info() -> dict[str, str]:
    """Immutable version/provenance dict, computed once per process."""
    sha = settings.git_sha
    if sha == "unknown":
        sha = _git_sha_from_worktree()
    return {
        "version": _read_version_file(),
        "git_sha": sha,
        "build_time": settings.build_time,
    }
