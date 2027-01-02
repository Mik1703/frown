"""Safe runtime path resolution for both editable (`pip install -e .`) and standard (`pip install .`) installs."""

from __future__ import annotations

import os
from pathlib import Path

_PACKAGE_ROOT = Path(__file__).resolve().parent
BUNDLED_UPLOAD_TEMPLATE = _PACKAGE_ROOT / "headless" / "templates" / "story_upload_template.gz"


def resolve_runtime_root(
    *,
    package_file: Path | None = None,
    cwd: Path | None = None,
    home: Path | None = None,
) -> Path:
    """Resolve the writable root directory for `accounts/` and `data/api/`.

    Priority:
      1. `FROWN_HOME` environment variable (if set).
      2. Source checkout root (`parents[2]` of `src/frown/paths.py`) when running from
         an editable install or repo checkout (detected by `pyproject.toml` or `data/api`).
      3. Current working directory if it looks like a FROWN workspace (`pyproject.toml`,
         `accounts/`, or `data/api/`).
      4. User data directory (`~/.frown`) — never writes inside Python's `site-packages`.
    """
    env_home = os.environ.get("FROWN_HOME", "").strip()
    if env_home:
        return Path(env_home).expanduser().resolve()

    pkg_dir = (package_file or Path(__file__)).resolve().parent
    # Editable layout: <repo>/src/frown/paths.py -> parents[1] == <repo> (from pkg_dir)
    if len(pkg_dir.parents) >= 2:
        repo_cand = pkg_dir.parents[1]
        if (repo_cand / "pyproject.toml").is_file() or (repo_cand / "data" / "api").is_dir():
            return repo_cand

    work_dir = (cwd or Path.cwd()).resolve()
    if (
        (work_dir / "pyproject.toml").is_file()
        or (work_dir / "accounts").is_dir()
        or (work_dir / "data" / "api").is_dir()
    ):
        return work_dir

    return ((home or Path.home()).resolve()) / ".frown"


def resolve_upload_template(runtime_root: Path | None = None) -> Path:
    """Return `data/api/templates/story_upload_template.gz` if present, else the bundled template."""
    root = runtime_root or resolve_runtime_root()
    repo_tpl = root / "data" / "api" / "templates" / "story_upload_template.gz"
    if repo_tpl.is_file():
        return repo_tpl
    return BUNDLED_UPLOAD_TEMPLATE


REPO_ROOT = resolve_runtime_root()
DEFAULT_ACCOUNTS_DIR = REPO_ROOT / "accounts"
DEFAULT_DATA_DIR = REPO_ROOT / "data" / "api"
DEFAULT_UPLOAD_TEMPLATE = resolve_upload_template(REPO_ROOT)
