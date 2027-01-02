"""Safe cross-platform self-updater for FROWN (GitHub Releases + SHA-256 + automatic rollback).

Supports all three installation modes transparently across Windows, macOS, Linux, and Android (Termux):
  1. Standard wheel / non-editable install (`site-packages/frown`)
  2. Editable ZIP folder install (`<dir>/src/frown`, no `.git`)
  3. Clean `git clone` install (fast-forwards strictly to the released tag `vX.Y.Z`, never `git pull`)

Safety guarantees:
  - Never modifies `accounts/`, `prefs.json`, or `data/` master caches.
  - Verifies TLS (via `certifi` / system CA store; never bypasses SSL for code downloads) and SHA-256.
  - Guards against Zip Slip path traversal and oversized downloads.
  - Defers automatically if another live FROWN process is active (prevents Windows/multi-instance races).
  - Runs a child-process `--self-check` after installing and automatically rolls back on failure,
    recording the failed version so startup never loops.
  - Always fails open: network errors, timeouts, or unexpected issues never block FROWN from starting.
"""

from __future__ import annotations

import hashlib
import importlib.metadata
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from frown import __version__
from frown.headless.auth import _pid_alive as _pid_is_alive
from frown.headless.master_sync import _build_ssl_context
from frown.paths import DEFAULT_ACCOUNTS_DIR, DEFAULT_DATA_DIR, REPO_ROOT

GITHUB_REPO = "Mik1703/frown"
DEFAULT_MANIFEST_URL = f"https://github.com/{GITHUB_REPO}/releases/latest/download/release.json"
DEFAULT_DOWNLOAD_BASE = f"https://github.com/{GITHUB_REPO}/releases/download"
DEFAULT_CHECK_INTERVAL_S = 0  # check on every launch (GitHub CDN manifest, 2.5s fail-open timeout)
MAX_WHEEL_BYTES = 50 * 1024 * 1024  # 50 MiB sanity cap
_USER_AGENT = f"frown-updater/{__version__}"


@dataclass
class UpdateResult:
    status: str  # "up_to_date", "updated", "notice", "rolled_back", "skipped", "error"
    current_version: str = __version__
    target_version: str | None = None
    message: str = ""
    mode: str = ""


# --------------------------------------------------------------------------- version helpers


def parse_version(ver: str) -> tuple[int, ...]:
    """Parse a release version string like `'v0.3.1'` or `'0.3.1'` into an integer tuple."""
    cleaned = str(ver or "").strip().lstrip("vV")
    # Strip any pre-release/build suffix (e.g. '0.3.1-beta1' -> '0.3.1')
    core = re.split(r"[-+]", cleaned, maxsplit=1)[0]
    parts: list[int] = []
    for tok in core.split("."):
        m = re.match(r"(\d+)", tok.strip())
        if not m:
            break
        parts.append(int(m.group(1)))
    return tuple(parts) if parts else (0,)


def is_newer_version(candidate: str, current: str = __version__) -> bool:
    c_t = parse_version(candidate)
    cur_t = parse_version(current)
    n = max(len(c_t), len(cur_t))
    return c_t + (0,) * (n - len(c_t)) > cur_t + (0,) * (n - len(cur_t))


def _state_path(data_dir: Path | None = None) -> Path:
    return (data_dir or DEFAULT_DATA_DIR) / "update_state.json"


def _load_state(data_dir: Path | None = None) -> dict[str, Any]:
    p = _state_path(data_dir)
    if not p.exists():
        return {}
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except Exception:
        return {}


def _save_state(state: dict[str, Any], data_dir: Path | None = None) -> None:
    p = _state_path(data_dir)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
        tmp.replace(p)
    except Exception:
        pass


# --------------------------------------------------------------------------- URL & download safety


def _validate_download_url(url: str, *, allow_localhost_http: bool = False) -> str:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme == "https":
        return url
    if allow_localhost_http and parsed.scheme == "http" and parsed.hostname in ("127.0.0.1", "localhost"):
        return url
    raise ValueError(f"Refusing insecure update URL: {url!r}")


def _http_fetch(url: str, *, timeout: float = 3.0, max_bytes: int = MAX_WHEEL_BYTES, allow_localhost_http: bool = False) -> bytes:
    _validate_download_url(url, allow_localhost_http=allow_localhost_http)
    req = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
    ctx = _build_ssl_context() if url.startswith("https://") else None
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
        data = resp.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError(f"Update download exceeded safety limit ({max_bytes} bytes)")
    return data


def fetch_latest_manifest(
    *,
    manifest_url: str | None = None,
    timeout: float = 2.5,
) -> dict[str, Any]:
    """Fetch `release.json` from the latest GitHub Release (or `FROWN_UPDATE_MANIFEST_URL`)."""
    env_url = os.environ.get("FROWN_UPDATE_MANIFEST_URL", "").strip()
    url = manifest_url or env_url or DEFAULT_MANIFEST_URL
    allow_local = bool(manifest_url or env_url)
    raw = _http_fetch(url, timeout=timeout, max_bytes=256 * 1024, allow_localhost_http=allow_local)
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict) or not data.get("version"):
        raise ValueError("Invalid release manifest: missing 'version'")
    version = str(data["version"]).strip().lstrip("vV")
    tag = str(data.get("tag") or f"v{version}").strip()
    wheel = str(data.get("wheel") or f"frown-{version}-py3-none-any.whl").strip()
    sha256 = str(data.get("sha256") or "").strip().lower()
    wheel_url = str(data.get("wheel_url") or f"{DEFAULT_DOWNLOAD_BASE}/{tag}/{wheel}").strip()
    return {
        "version": version,
        "tag": tag,
        "wheel": wheel,
        "sha256": sha256,
        "wheel_url": wheel_url,
        "allow_localhost_http": allow_local,
    }


# --------------------------------------------------------------------------- install mode & locks


def detect_install_mode(*, package_file: Path | None = None) -> tuple[str, Path]:
    """Identify how FROWN is installed: `('git', repo_root)`, `('editable_zip', repo_root)`, or `('wheel', site_packages)`."""
    pkg_dir = (package_file or Path(__file__)).resolve().parent  # .../frown
    # Editable layout: <root>/src/frown/updater.py
    if pkg_dir.parent.name == "src" and len(pkg_dir.parents) >= 2:
        root = pkg_dir.parents[1]
        if (root / ".git").exists():
            return "git", root
        if (root / "pyproject.toml").is_file() or (root / "data" / "api").is_dir():
            return "editable_zip", root
    return "wheel", pkg_dir.parent


def _other_instance_running(accounts_dir: Path | None = None, data_dir: Path | None = None) -> bool:
    """Return True if another live FROWN process currently holds an account or update lock."""
    my_pid = os.getpid()
    lock_dirs = [(accounts_dir or DEFAULT_ACCOUNTS_DIR) / ".locks"]
    upd_lock = (data_dir or DEFAULT_DATA_DIR) / ".update.lock"

    for ldir in lock_dirs:
        if not ldir.is_dir():
            continue
        for lf in ldir.glob("*.lock"):
            try:
                pid = int(lf.read_text(encoding="utf-8").strip())
                if pid != my_pid and _pid_is_alive(pid):
                    return True
            except Exception:
                continue

    if upd_lock.exists():
        try:
            pid = int(upd_lock.read_text(encoding="utf-8").strip())
            if pid != my_pid and _pid_is_alive(pid):
                return True
        except Exception:
            pass
    return False


class _UpdateLock:
    """Simple PID lockfile under `data/api/.update.lock` to prevent concurrent self-updates."""

    def __init__(self, data_dir: Path | None = None):
        self.path = (data_dir or DEFAULT_DATA_DIR) / ".update.lock"
        self.acquired = False

    def __enter__(self) -> bool:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            if self.path.exists():
                try:
                    pid = int(self.path.read_text(encoding="utf-8").strip())
                    if pid != os.getpid() and _pid_is_alive(pid):
                        return False
                    self.path.unlink(missing_ok=True)
                except Exception:
                    self.path.unlink(missing_ok=True)
            fd = os.open(str(self.path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(str(os.getpid()))
            self.acquired = True
            return True
        except Exception:
            return False

    def __exit__(self, *exc: Any) -> None:
        if self.acquired:
            try:
                self.path.unlink(missing_ok=True)
            except Exception:
                pass


# --------------------------------------------------------------------------- wheel & dependency helpers


def _verify_and_validate_wheel(whl_path: Path, expected_sha256: str) -> list[str]:
    """Verify SHA-256, ZIP integrity, Zip Slip safety, and return wheel `Requires-Dist` runtime specs."""
    if not expected_sha256 or not re.fullmatch(r"[0-9a-f]{64}", expected_sha256.lower()):
        raise ValueError("Release manifest missing valid 64-char SHA-256 checksum")
    actual = hashlib.sha256(whl_path.read_bytes()).hexdigest().lower()
    if actual != expected_sha256.lower():
        raise ValueError(f"SHA-256 mismatch: expected {expected_sha256[:12]}..., got {actual[:12]}...")

    has_init = False
    requires_dist: list[str] = []
    with zipfile.ZipFile(whl_path, "r") as zf:
        bad = zf.testzip()
        if bad is not None:
            raise ValueError(f"Corrupt wheel member: {bad}")
        for info in zf.infolist():
            name = info.filename.replace("\\", "/")
            if name.startswith("/") or ".." in Path(name).parts:
                raise ValueError(f"Unsafe path in wheel: {name!r}")
            if name == "frown/__init__.py":
                has_init = True
            if name.endswith(".dist-info/METADATA"):
                meta_txt = zf.read(info).decode("utf-8", errors="replace")
                for line in meta_txt.splitlines():
                    if line.startswith("Requires-Dist:"):
                        spec = line.split(":", 1)[1].strip()
                        # Skip optional extras (e.g. `; extra == "dev"`)
                        if "extra ==" in spec or "extra==" in spec:
                            continue
                        # Strip simple markers after `;` only after checking platform if any
                        base_spec = spec.split(";", 1)[0].strip()
                        if base_spec:
                            requires_dist.append(base_spec)
    if not has_init:
        raise ValueError("Wheel does not contain frown/__init__.py")
    return requires_dist


def _missing_dependencies(specs: list[str]) -> list[str]:
    """Return any `Requires-Dist` specs not currently installed (or below a `>=` floor)."""
    missing: list[str] = []
    for raw in specs:
        m = re.match(r"^([A-Za-z0-9_.-]+)(?:\s*>=\s*([0-9]+(?:\.[0-9]+)*))?", raw.strip())
        if not m:
            continue
        pkg_name = m.group(1)
        min_ver = m.group(2)
        try:
            inst_ver = importlib.metadata.version(pkg_name)
        except importlib.metadata.PackageNotFoundError:
            missing.append(raw.strip())
            continue
        if min_ver and parse_version(inst_ver) < parse_version(min_ver):
            missing.append(raw.strip())
    return missing


def _ensure_dependencies(specs: list[str], *, python_exe: str | None = None) -> None:
    missing = _missing_dependencies(specs)
    if not missing:
        return
    py = python_exe or sys.executable
    res = subprocess.run(
        [py, "-m", "pip", "install", "--quiet", *missing],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
    )
    if res.returncode != 0:
        err = (res.stderr or res.stdout or "").strip().splitlines()
        tail = err[-1] if err else f"exit={res.returncode}"
        raise RuntimeError(f"Failed installing new dependencies ({', '.join(missing)}): {tail}")


def run_self_check(expected_version: str, *, python_exe: str | None = None, cwd: Path | None = None) -> bool:
    """Spawn a clean child process to verify the newly installed FROWN starts and matches `expected_version`."""
    py = python_exe or sys.executable
    env = dict(os.environ)
    env["FROWN_NO_UPDATE"] = "1"
    env["FROWN_UPDATED_RELAUNCH"] = "1"
    try:
        res = subprocess.run(
            [py, "-m", "frown.cli", "--self-check"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
            env=env,
            cwd=str(cwd) if cwd else None,
        )
    except Exception:
        return False
    if res.returncode != 0:
        return False
    out_lines = [ln.strip() for ln in (res.stdout or "").splitlines() if ln.strip()]
    return bool(out_lines) and out_lines[-1] == f"OK {expected_version}"


def _extract_dir_from_wheel(whl_path: Path, prefix: str, dest_root: Path) -> None:
    """Extract only members starting with `prefix` safely into `dest_root`."""
    with zipfile.ZipFile(whl_path, "r") as zf:
        for info in zf.infolist():
            name = info.filename.replace("\\", "/")
            if not name.startswith(prefix) or name.endswith("/"):
                continue
            rel = Path(name)
            if rel.is_absolute() or ".." in rel.parts:
                raise ValueError(f"Unsafe archive entry: {name!r}")
            target = dest_root / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info, "r") as src, open(target, "wb") as dst:
                shutil.copyfileobj(src, dst)


def _swap_dir_with_rollback(
    *,
    target_parent: Path,
    whl_path: Path,
    target_version: str,
    update_dist_info: bool,
    python_exe: str | None = None,
) -> tuple[bool, str]:
    """Atomically replace `<target_parent>/frown` (and optionally `frown-*.dist-info`), rolling back on failed self-check."""
    ts = str(time.time_ns())
    stage_dir = target_parent / f".frown_stage_{ts}"
    backup_dir = target_parent / f".frown_backup_{ts}"
    pkg_target = target_parent / "frown"
    old_dist_infos: list[Path] = []
    new_dist_name: str | None = None

    try:
        stage_dir.mkdir(parents=True, exist_ok=True)
        _extract_dir_from_wheel(whl_path, "frown/", stage_dir)
        if not (stage_dir / "frown" / "__init__.py").is_file():
            raise ValueError("Extracted wheel missing frown/__init__.py")

        if update_dist_info:
            with zipfile.ZipFile(whl_path, "r") as zf:
                for name in zf.namelist():
                    top = name.replace("\\", "/").split("/", 1)[0]
                    if top.startswith("frown-") and top.endswith(".dist-info"):
                        new_dist_name = top
                        break
            if new_dist_name:
                _extract_dir_from_wheel(whl_path, f"{new_dist_name}/", stage_dir)

        backup_dir.mkdir(parents=True, exist_ok=True)

        # Move existing frown/ (and dist-info if wheel install) into backup dir on same filesystem
        if pkg_target.exists():
            shutil.move(str(pkg_target), str(backup_dir / "frown"))
        if update_dist_info and new_dist_name:
            for p in target_parent.glob("frown-*.dist-info"):
                if p.is_dir():
                    old_dist_infos.append(p)
                    shutil.move(str(p), str(backup_dir / p.name))

        # Move staged new package into place
        shutil.move(str(stage_dir / "frown"), str(pkg_target))
        if update_dist_info and new_dist_name and (stage_dir / new_dist_name).is_dir():
            shutil.move(str(stage_dir / new_dist_name), str(target_parent / new_dist_name))

        # Post-install health check in a fresh child process
        if run_self_check(target_version, python_exe=python_exe):
            shutil.rmtree(backup_dir, ignore_errors=True)
            shutil.rmtree(stage_dir, ignore_errors=True)
            return True, "ok"

        # Health check FAILED -> roll back atomically!
        broken_dir = target_parent / f".frown_broken_{ts}"
        broken_dir.mkdir(parents=True, exist_ok=True)
        if pkg_target.exists():
            shutil.move(str(pkg_target), str(broken_dir / "frown"))
        if update_dist_info and new_dist_name and (target_parent / new_dist_name).exists():
            shutil.move(str(target_parent / new_dist_name), str(broken_dir / new_dist_name))

        if (backup_dir / "frown").exists():
            shutil.move(str(backup_dir / "frown"), str(pkg_target))
        for old_di in old_dist_infos:
            b_di = backup_dir / old_di.name
            if b_di.exists():
                shutil.move(str(b_di), str(old_di))

        shutil.rmtree(broken_dir, ignore_errors=True)
        shutil.rmtree(backup_dir, ignore_errors=True)
        shutil.rmtree(stage_dir, ignore_errors=True)
        return False, "self_check_failed"
    except Exception as exc:
        # Best-effort restore if anything failed mid-swap
        try:
            if (backup_dir / "frown").exists() and not pkg_target.exists():
                shutil.move(str(backup_dir / "frown"), str(pkg_target))
            for old_di in old_dist_infos:
                b_di = backup_dir / old_di.name
                if b_di.exists() and not old_di.exists():
                    shutil.move(str(b_di), str(old_di))
        except Exception:
            pass
        shutil.rmtree(backup_dir, ignore_errors=True)
        shutil.rmtree(stage_dir, ignore_errors=True)
        raise exc


# --------------------------------------------------------------------------- git-clone updater


def _run_git(repo_root: Path, *args: str, timeout: float = 20.0) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def _update_git_clone(
    repo_root: Path,
    manifest: dict[str, Any],
    *,
    python_exe: str | None = None,
) -> UpdateResult:
    target_ver = manifest["version"]
    tag = manifest["tag"]
    py = python_exe or sys.executable

    if not shutil.which("git"):
        return UpdateResult(
            status="notice",
            target_version=target_ver,
            mode="git",
            message=f"New version v{target_ver} available (git not found — update manually).",
        )

    # Check if working tree has local tracked edits (ignores untracked accounts/, data/, etc.)
    st = _run_git(repo_root, "status", "--porcelain", "--untracked-files=no")
    if st.returncode != 0 or st.stdout.strip():
        return UpdateResult(
            status="notice",
            target_version=target_ver,
            mode="git",
            message=f"New version v{target_ver} available (local edits detected — update manually).",
        )

    # Require being on a local branch (e.g. main), not detached HEAD
    br = _run_git(repo_root, "symbolic-ref", "--short", "-q", "HEAD")
    if br.returncode != 0 or not br.stdout.strip():
        return UpdateResult(
            status="notice",
            target_version=target_ver,
            mode="git",
            message=f"New version v{target_ver} available (detached HEAD — update manually).",
        )

    head_res = _run_git(repo_root, "rev-parse", "HEAD")
    if head_res.returncode != 0:
        return UpdateResult(
            status="notice",
            target_version=target_ver,
            mode="git",
            message=f"New version v{target_ver} available (could not read git HEAD).",
        )
    prev_sha = head_res.stdout.strip()
    pyproj = repo_root / "pyproject.toml"
    prev_pyproj_sha = hashlib.sha256(pyproj.read_bytes()).hexdigest() if pyproj.is_file() else ""

    # Fetch ONLY the exact released tag (never untested branch commits!)
    ft = _run_git(repo_root, "fetch", "origin", "tag", tag, "--no-tags", timeout=30.0)
    if ft.returncode != 0:
        return UpdateResult(
            status="notice",
            target_version=target_ver,
            mode="git",
            message=f"New version v{target_ver} available (could not fetch release tag {tag}).",
        )

    # Fast-forward strictly to the released tag (keeps user on branch, never forces diverged branches)
    mg = _run_git(repo_root, "merge", "--ff-only", tag)
    if mg.returncode != 0:
        return UpdateResult(
            status="notice",
            target_version=target_ver,
            mode="git",
            message=f"New version v{target_ver} available (branch diverged from {tag} — update manually).",
        )

    new_pyproj_sha = hashlib.sha256(pyproj.read_bytes()).hexdigest() if pyproj.is_file() else ""
    pyproj_changed = new_pyproj_sha != prev_pyproj_sha
    pip_ok = True
    if pyproj_changed:
        pr = subprocess.run(
            [py, "-m", "pip", "install", "--quiet", "-e", str(repo_root)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
        )
        pip_ok = pr.returncode == 0

    if pip_ok and run_self_check(target_ver, python_exe=py, cwd=repo_root):
        return UpdateResult(
            status="updated",
            target_version=target_ver,
            mode="git",
            message=f"Updated to v{target_ver} ({tag}).",
        )

    # Rollback git checkout to previous working SHA
    _run_git(repo_root, "reset", "--hard", prev_sha)
    if pyproj_changed:
        subprocess.run(
            [py, "-m", "pip", "install", "--quiet", "-e", str(repo_root)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
        )
    return UpdateResult(
        status="rolled_back",
        target_version=target_ver,
        mode="git",
        message=f"Update v{target_ver} failed startup check — rolled back safely to v{__version__}.",
    )


# --------------------------------------------------------------------------- wheel / editable-zip updater


def _update_via_wheel(
    mode: str,
    target_root: Path,
    manifest: dict[str, Any],
    *,
    python_exe: str | None = None,
    timeout: float = 30.0,
) -> UpdateResult:
    target_ver = manifest["version"]
    whl_url = manifest["wheel_url"]
    expected_sha = manifest["sha256"]
    allow_local = bool(manifest.get("allow_localhost_http"))
    py = python_exe or sys.executable

    with tempfile.TemporaryDirectory(prefix="frown-upd-") as tmp:
        whl_path = Path(tmp) / manifest["wheel"]
        whl_bytes = _http_fetch(whl_url, timeout=timeout, max_bytes=MAX_WHEEL_BYTES, allow_localhost_http=allow_local)
        whl_path.write_bytes(whl_bytes)

        # Verify SHA-256, ZIP integrity, Zip Slip safety, and extract runtime dependencies
        deps = _verify_and_validate_wheel(whl_path, expected_sha)
        _ensure_dependencies(deps, python_exe=py)

        target_parent = (target_root / "src") if mode == "editable_zip" else target_root
        ok, reason = _swap_dir_with_rollback(
            target_parent=target_parent,
            whl_path=whl_path,
            target_version=target_ver,
            update_dist_info=(mode == "wheel"),
            python_exe=py,
        )
        if ok:
            return UpdateResult(
                status="updated",
                target_version=target_ver,
                mode=mode,
                message=f"Updated to v{target_ver}.",
            )
        return UpdateResult(
            status="rolled_back",
            target_version=target_ver,
            mode=mode,
            message=f"Update v{target_ver} failed startup check ({reason}) — rolled back safely to v{__version__}.",
        )


# --------------------------------------------------------------------------- main entrypoints


def check_and_apply_update(
    *,
    force_check: bool = False,
    check_only: bool = False,
    manifest_url: str | None = None,
    accounts_dir: Path | None = None,
    data_dir: Path | None = None,
    package_file: Path | None = None,
    python_exe: str | None = None,
    current_version: str = __version__,
    on_status: Any = None,
) -> UpdateResult:
    """Check latest GitHub Release and transparently install & verify it if newer.

    Always fails open: returns `UpdateResult(status="error"|"skipped"|...)` instead of raising.
    """
    eff_data = data_dir or (
        (accounts_dir.parent / "data" / "api") if accounts_dir is not None else DEFAULT_DATA_DIR
    )
    eff_accounts = accounts_dir or DEFAULT_ACCOUNTS_DIR

    if not force_check:
        if os.environ.get("FROWN_NO_UPDATE", "").strip() in ("1", "true", "yes"):
            return UpdateResult(status="skipped", current_version=current_version)
        if os.environ.get("FROWN_UPDATED_RELAUNCH", "").strip() == "1":
            return UpdateResult(status="skipped", current_version=current_version)

    state = _load_state(eff_data)
    interval_env = os.environ.get("FROWN_UPDATE_CHECK_INTERVAL", "").strip()
    interval_s = int(interval_env) if interval_env.isdigit() else DEFAULT_CHECK_INTERVAL_S
    now = int(time.time())
    if not force_check and interval_s > 0:
        last_ts = int(state.get("last_check_ts") or 0)
        if now - last_ts < interval_s:
            return UpdateResult(status="skipped", current_version=current_version)

    try:
        manifest = fetch_latest_manifest(manifest_url=manifest_url, timeout=2.5)
    except Exception as exc:
        return UpdateResult(status="error", current_version=current_version, message=str(exc))

    state["last_check_ts"] = now
    _save_state(state, eff_data)

    target_ver = manifest["version"]
    if not is_newer_version(target_ver, current_version):
        return UpdateResult(
            status="up_to_date",
            current_version=current_version,
            target_version=target_ver,
            message=f"Already on the latest version (v{current_version}).",
        )

    if check_only:
        return UpdateResult(
            status="notice",
            current_version=current_version,
            target_version=target_ver,
            message=f"New version v{target_ver} available (current: v{current_version}).",
        )

    failed_vers = set(str(v) for v in (state.get("failed_versions") or []))
    if not force_check and target_ver in failed_vers:
        return UpdateResult(
            status="skipped",
            current_version=current_version,
            target_version=target_ver,
            message=f"Skipping previously failed update v{target_ver}.",
        )

    if _other_instance_running(accounts_dir=eff_accounts, data_dir=eff_data):
        return UpdateResult(
            status="notice",
            current_version=current_version,
            target_version=target_ver,
            message=f"New version v{target_ver} found — deferred while another FROWN window is running.",
        )

    mode, root = detect_install_mode(package_file=package_file)
    # Allow tests / CI to run wheel-mode explicitly on a custom manifest without hitting git remote
    if mode == "git" and (manifest_url or os.environ.get("FROWN_UPDATE_MANIFEST_URL", "").strip()):
        if os.environ.get("FROWN_UPDATE_ALLOW_GIT_TEST", "").strip() != "1":
            mode = "editable_zip"

    with _UpdateLock(eff_data) as locked:
        if not locked:
            return UpdateResult(
                status="notice",
                current_version=current_version,
                target_version=target_ver,
                mode=mode,
                message=f"New version v{target_ver} found — another update is in progress.",
            )

        if callable(on_status):
            on_status(f"New version v{target_ver} found — updating...")

        try:
            if mode == "git":
                res = _update_git_clone(root, manifest, python_exe=python_exe)
            else:
                res = _update_via_wheel(mode, root, manifest, python_exe=python_exe)
        except Exception as exc:
            return UpdateResult(
                status="error",
                current_version=current_version,
                target_version=target_ver,
                mode=mode,
                message=f"Update to v{target_ver} failed ({exc}) — continuing on v{current_version}.",
            )

    if res.status == "rolled_back":
        failed_vers.add(target_ver)
        state["failed_versions"] = sorted(failed_vers)
        _save_state(state, eff_data)
    elif res.status == "updated" and target_ver in failed_vers:
        failed_vers.discard(target_ver)
        state["failed_versions"] = sorted(failed_vers)
        _save_state(state, eff_data)

    return res


def relaunch_self(argv: list[str] | None = None) -> int:
    """Re-execute FROWN with the newly installed code and identical arguments."""
    args = list(sys.argv[1:] if argv is None else argv)
    env = dict(os.environ)
    env["FROWN_UPDATED_RELAUNCH"] = "1"
    cmd = [sys.executable, "-m", "frown.cli", *args]
    if os.name == "nt":
        return subprocess.call(cmd, env=env)
    os.execve(sys.executable, cmd, env)
    return 0  # unreachable on POSIX


def perform_self_check() -> int:
    """Import all core FROWN modules and verify bundled assets (used by updater & CI gate)."""
    import frown  # noqa: F401
    import frown.cli as _cli
    import frown.headless.auth as _auth  # noqa: F401
    import frown.headless.browser_auth as _ba  # noqa: F401
    import frown.headless.codec as _codec  # noqa: F401
    import frown.headless.master_sync as _ms  # noqa: F401
    import frown.headless.protocol as _proto  # noqa: F401
    import frown.headless.runner as _runner  # noqa: F401
    import frown.headless.tutorial as _tut  # noqa: F401
    import frown.prefs as _prefs  # noqa: F401
    import frown.tui as _tui  # noqa: F401
    from frown.paths import BUNDLED_UPLOAD_TEMPLATE

    _cli.build_parser()
    if not BUNDLED_UPLOAD_TEMPLATE.is_file():
        print("FAIL missing bundled story_upload_template.gz", file=sys.stderr)
        return 1
    print(f"OK {frown.__version__}")
    return 0
