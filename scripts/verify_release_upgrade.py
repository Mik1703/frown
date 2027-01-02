"""End-to-end release & self-updater verification script (runs in CI on Windows, macOS, and Ubuntu).

Verifies:
  1. Forward-upgrade & rollback on a standard wheel install (`frown` / `frown.exe` entrypoint):
     - Bad SHA-256 is rejected before touching installed files.
     - Broken wheel (syntax error on startup) automatically rolls back to the working version
       and records the broken version in `failed_versions` so startup never loops.
     - Good forward dummy wheel (`99.0.0`) installs cleanly via startup auto-update, relaunches,
       passes `--self-check` (`OK 99.0.0`), and leaves `accounts/` & `prefs.json` byte-for-byte intact.
  2. Editable ZIP folder install (no `.git`, launched from another cwd) upgrades cleanly to `99.0.0`
     while keeping `accounts/` & `prefs.json` intact.
  3. Clean `git clone` install fast-forwards strictly to release tag `v99.0.0` (NEVER pulling
     unreleased commits ahead of the tag on `main`); dirty `git clone` with local edits is left
     untouched and prints a notice.
  4. Real upgrade from the oldest published updater release (`>= 0.3.1`) and latest prior release
     directly into the newly built `--wheel` (when prior releases exist on GitHub).
"""

from __future__ import annotations

import argparse
import hashlib
import http.server
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import urllib.request
import zipfile
from pathlib import Path


def _venv_bins(venv_dir: Path) -> tuple[Path, Path]:
    if os.name == "nt":
        return venv_dir / "Scripts" / "python.exe", venv_dir / "Scripts" / "frown.exe"
    return venv_dir / "bin" / "python", venv_dir / "bin" / "frown"


def _clean_pip_env() -> dict[str, str]:
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    return env


def _create_venv(venv_dir: Path) -> tuple[Path, Path]:
    subprocess.run([sys.executable, "-m", "venv", str(venv_dir)], check=True, env=_clean_pip_env())
    return _venv_bins(venv_dir)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest().lower()


def _repack_wheel(src_whl: Path, out_dir: Path, new_version: str, *, break_cli: bool = False) -> tuple[Path, str]:
    """Clone an existing wheel with a new version string (and optional startup syntax crash for rollback tests)."""
    out_whl = out_dir / f"frown-{new_version}-py3-none-any.whl"
    new_dist = f"frown-{new_version}.dist-info"
    with zipfile.ZipFile(src_whl, "r") as zin, zipfile.ZipFile(out_whl, "w", compression=zipfile.ZIP_DEFLATED) as zout:
        for info in zin.infolist():
            name = info.filename.replace("\\", "/")
            data = zin.read(info)
            if name == "frown/__init__.py":
                txt = data.decode("utf-8")
                txt = re.sub(r'__version__\s*=\s*"[^"]+"', f'__version__ = "{new_version}"', txt)
                data = txt.encode("utf-8")
            elif break_cli and name == "frown/cli.py":
                data = b"def intentional_startup_crash(:\n" + data
            elif ".dist-info/" in name:
                rest = name.split(".dist-info/", 1)[1]
                name = f"{new_dist}/{rest}"
                if rest == "METADATA":
                    txt = data.decode("utf-8")
                    txt = re.sub(r"^Version:\s*.+$", f"Version: {new_version}", txt, count=1, flags=re.MULTILINE)
                    data = txt.encode("utf-8")
                elif rest == "RECORD":
                    continue
            zout.writestr(name, data)
    return out_whl, _sha256(out_whl)


class _LocalReleaseServer:
    def __init__(self, serve_dir: Path):
        self.serve_dir = serve_dir
        self.manifest: dict = {}
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                if self.path == "/release.json":
                    body = json.dumps(outer.manifest).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                fname = self.path.lstrip("/")
                fpath = outer.serve_dir / fname
                if fpath.is_file():
                    body = fpath.read_bytes()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_error(404)

            def log_message(self, fmt: str, *args) -> None:
                return

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    @property
    def manifest_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/release.json"

    def set_release(self, version: str, whl_path: Path, sha256: str, *, tag: str | None = None) -> None:
        self.manifest = {
            "version": version,
            "tag": tag or f"v{version}",
            "wheel": whl_path.name,
            "sha256": sha256,
            "wheel_url": f"http://127.0.0.1:{self.port}/{whl_path.name}",
        }

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


def _seed_user_data(frown_home: Path) -> dict[Path, bytes]:
    acc_dir = frown_home / "accounts"
    acc_dir.mkdir(parents=True, exist_ok=True)
    acc_file = acc_dir / "keepme.json"
    prefs_file = acc_dir / "prefs.json"
    acc_bytes = json.dumps(
        {
            "name": "keepme",
            "guid": "11111111-1111-1111-1111-111111111111",
            "key": "22222222-2222-2222-2222-222222222222",
            "player_name": "Hero",
        },
        indent=2,
    ).encode("utf-8")
    prefs_bytes = json.dumps({"active_account": "keepme", "speed": "fast", "auto_update": True}, indent=2).encode("utf-8")
    acc_file.write_bytes(acc_bytes)
    prefs_file.write_bytes(prefs_bytes)
    return {acc_file: acc_bytes, prefs_file: prefs_bytes}


def _assert_user_data_intact(snapshot: dict[Path, bytes]) -> None:
    for p, expected in snapshot.items():
        assert p.is_file(), f"User data file missing after update: {p}"
        assert p.read_bytes() == expected, f"User data file modified after update: {p}"


def _run_cmd(cmd: list[str], *, env: dict[str, str], cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        env=env,
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=90,
    )


def _assert_self_check(frown_exe: Path, expected_ver: str, *, env: dict[str, str]) -> None:
    res = _run_cmd([str(frown_exe), "--self-check"], env=env)
    assert res.returncode == 0, f"--self-check failed ({res.returncode}): stdout={res.stdout!r} stderr={res.stderr!r}"
    lines = [ln.strip() for ln in res.stdout.splitlines() if ln.strip()]
    assert lines and lines[-1] == f"OK {expected_ver}", f"Expected 'OK {expected_ver}', got {res.stdout!r}"


def _base_env(frown_home: Path, manifest_url: str) -> dict[str, str]:
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    env.pop("FROWN_NO_UPDATE", None)
    env.pop("FROWN_UPDATED_RELAUNCH", None)
    env["FROWN_HOME"] = str(frown_home)
    env["FROWN_UPDATE_MANIFEST_URL"] = manifest_url
    env["FROWN_UPDATE_CHECK_INTERVAL"] = "0"
    env["PYTHONUTF8"] = "1"
    return env


def verify_wheel_forward_and_rollback(whl_path: Path, cur_ver: str, tmp: Path, srv: _LocalReleaseServer) -> None:
    print(f"[1/4] Testing wheel install ({cur_ver}): bad SHA-256 -> broken 99.0.1 rollback -> forward 99.0.0...")
    venv_dir = tmp / "venv_wheel"
    py_exe, frown_exe = _create_venv(venv_dir)
    subprocess.run([str(py_exe), "-m", "pip", "install", "--quiet", str(whl_path)], check=True, env=_clean_pip_env())

    frown_home = tmp / "home_wheel"
    snap = _seed_user_data(frown_home)
    env = _base_env(frown_home, srv.manifest_url)
    _assert_self_check(frown_exe, cur_ver, env=env)

    good_whl, good_sha = _repack_wheel(whl_path, srv.serve_dir, "99.0.0", break_cli=False)
    bad_whl, bad_sha = _repack_wheel(whl_path, srv.serve_dir, "99.0.1", break_cli=True)

    # 1a. Bad SHA-256 must be rejected without touching install
    srv.set_release("99.0.0", good_whl, "0" * 64)
    r_badsha = _run_cmd([str(frown_exe), "update"], env=env)
    assert r_badsha.returncode != 0, f"Expected bad SHA-256 failure, got rc=0: {r_badsha.stdout}"
    _assert_self_check(frown_exe, cur_ver, env=env)
    _assert_user_data_intact(snap)

    # 1b. Broken wheel (valid SHA-256, SyntaxError in cli.py) must roll back automatically!
    srv.set_release("99.0.1", bad_whl, bad_sha)
    r_rb = _run_cmd([str(frown_exe), "accounts"], env=env)
    assert r_rb.returncode == 0, f"Expected clean launch after rollback: rc={r_rb.returncode} out={r_rb.stdout} err={r_rb.stderr}"
    assert "rolled back" in (r_rb.stdout + r_rb.stderr).lower(), f"Expected rollback notice: {r_rb.stdout}"
    _assert_self_check(frown_exe, cur_ver, env=env)
    st_file = frown_home / "data" / "api" / "update_state.json"
    st_data = json.loads(st_file.read_text(encoding="utf-8"))
    assert "99.0.1" in (st_data.get("failed_versions") or []), f"99.0.1 not recorded in failed_versions: {st_data}"
    # Second launch skips 99.0.1 without rolling back again
    r_skip = _run_cmd([str(frown_exe), "accounts"], env=env)
    assert r_skip.returncode == 0 and "rolled back" not in r_skip.stdout.lower()
    _assert_user_data_intact(snap)

    # 1c. Good forward upgrade (cur_ver -> 99.0.0) via automatic startup update + relaunch on real frown(.exe)!
    srv.set_release("99.0.0", good_whl, good_sha)
    r_up = _run_cmd([str(frown_exe), "accounts"], env=env)
    assert r_up.returncode == 0, f"Forward auto-update failed: rc={r_up.returncode} out={r_up.stdout} err={r_up.stderr}"
    assert "keepme" in r_up.stdout, f"Relaunched `accounts` output missing saved account: {r_up.stdout}"
    _assert_self_check(frown_exe, "99.0.0", env=env)
    r_ver = _run_cmd([str(frown_exe), "--version"], env=env)
    assert r_ver.stdout.strip() == "frown 99.0.0", f"Unexpected --version: {r_ver.stdout!r}"
    _assert_user_data_intact(snap)
    print("      PASSED wheel SHA-256 rejection, automatic rollback, and forward auto-update -> 99.0.0")


def verify_editable_zip_upgrade(repo_root: Path, whl_path: Path, cur_ver: str, tmp: Path, srv: _LocalReleaseServer) -> None:
    print(f"[2/4] Testing editable ZIP folder install ({cur_ver} -> 99.0.0)...")
    zip_folder = tmp / "frown-main"
    zip_folder.mkdir()
    shutil.copytree(
        repo_root / "src",
        zip_folder / "src",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.egg-info"),
    )
    for fn in ("pyproject.toml", "README.md", "LICENSE"):
        if (repo_root / fn).is_file():
            shutil.copy2(repo_root / fn, zip_folder / fn)

    venv_dir = tmp / "venv_zip"
    py_exe, frown_exe = _create_venv(venv_dir)
    subprocess.run([str(py_exe), "-m", "pip", "install", "--quiet", "-e", str(zip_folder)], check=True, env=_clean_pip_env())

    snap = _seed_user_data(zip_folder)
    elsewhere = tmp / "elsewhere"
    elsewhere.mkdir()

    good_whl = srv.serve_dir / "frown-99.0.0-py3-none-any.whl"
    srv.set_release("99.0.0", good_whl, _sha256(good_whl))

    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    env.pop("FROWN_HOME", None)  # intentionally unset: must still find zip_folder/accounts from elsewhere!
    env.pop("FROWN_NO_UPDATE", None)
    env.pop("FROWN_UPDATED_RELAUNCH", None)
    env["FROWN_UPDATE_MANIFEST_URL"] = srv.manifest_url
    env["FROWN_UPDATE_CHECK_INTERVAL"] = "0"
    env["PYTHONUTF8"] = "1"

    r = _run_cmd([str(frown_exe), "accounts"], env=env, cwd=elsewhere)
    assert r.returncode == 0, f"Editable ZIP auto-update failed: rc={r.returncode} out={r.stdout} err={r.stderr}"
    assert "keepme" in r.stdout, f"Editable ZIP lost accounts/ after update: {r.stdout}"
    _assert_self_check(frown_exe, "99.0.0", env=env)
    _assert_user_data_intact(snap)
    print("      PASSED editable ZIP folder upgrade -> 99.0.0 (accounts/ preserved from external cwd)")


def verify_git_clone_upgrade(repo_root: Path, whl_path: Path, cur_ver: str, tmp: Path, srv: _LocalReleaseServer) -> None:
    if not shutil.which("git"):
        print("[3/4] Skipping git clone test (git not on PATH)")
        return
    print(f"[3/4] Testing clean & dirty git clone installs (tag v99.0.0, ignoring unreleased main commits)...")
    origin_bare = tmp / "origin.git"
    subprocess.run(["git", "init", "--bare", str(origin_bare)], check=True, capture_output=True)

    work = tmp / "seed_git"
    work.mkdir()
    shutil.copytree(
        repo_root / "src",
        work / "src",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.egg-info"),
    )
    for fn in ("pyproject.toml", "README.md", "LICENSE"):
        if (repo_root / fn).is_file():
            shutil.copy2(repo_root / fn, work / fn)

    git_env = dict(os.environ)
    git_env.update(
        {
            "GIT_AUTHOR_NAME": "CI",
            "GIT_AUTHOR_EMAIL": "ci@example.com",
            "GIT_COMMITTER_NAME": "CI",
            "GIT_COMMITTER_EMAIL": "ci@example.com",
        }
    )

    def _g(cwd: Path, *args: str) -> str:
        r = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            env=git_env,
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        return r.stdout.strip()

    _g(work, "init", "-b", "main")
    _g(work, "add", ".")
    _g(work, "commit", "-m", f"Release {cur_ver}")
    _g(work, "tag", f"v{cur_ver}")

    # Commit 2: released tag v99.0.0
    init_p = work / "src" / "frown" / "__init__.py"
    init_p.write_text(re.sub(r'__version__\s*=\s*"[^"]+"', '__version__ = "99.0.0"', init_p.read_text("utf-8")), "utf-8")
    _g(work, "add", ".")
    _g(work, "commit", "-m", "Release 99.0.0")
    _g(work, "tag", "v99.0.0")

    # Commit 3: UNRELEASED commit on main AFTER tag v99.0.0 (must NOT be pulled!)
    (work / "UNRELEASED.txt").write_text("do not pull me\n", encoding="utf-8")
    init_p.write_text(re.sub(r'__version__\s*=\s*"[^"]+"', '__version__ = "99.0.99"', init_p.read_text("utf-8")), "utf-8")
    _g(work, "add", ".")
    _g(work, "commit", "-m", "Unreleased WIP on main")

    _g(work, "remote", "add", "origin", str(origin_bare))
    _g(work, "push", "origin", "main", "--tags")

    good_whl = srv.serve_dir / "frown-99.0.0-py3-none-any.whl"
    srv.set_release("99.0.0", good_whl, _sha256(good_whl), tag="v99.0.0")

    # 3a. Clean clone starting at v<cur_ver> (without v99.0.0 fetched yet!)
    clean_clone = tmp / "clean_clone"
    _g(tmp, "clone", "--branch", "main", str(origin_bare), str(clean_clone))
    _g(clean_clone, "reset", "--hard", f"v{cur_ver}")
    _g(clean_clone, "tag", "-d", "v99.0.0")
    venv_clean = tmp / "venv_git_clean"
    py_c, frown_c = _create_venv(venv_clean)
    subprocess.run([str(py_c), "-m", "pip", "install", "--quiet", "-e", str(clean_clone)], check=True, env=_clean_pip_env())
    snap_c = _seed_user_data(clean_clone)

    env_c = _base_env(clean_clone, srv.manifest_url)
    env_c["FROWN_UPDATE_ALLOW_GIT_TEST"] = "1"
    r_c = _run_cmd([str(frown_c), "accounts"], env=env_c)
    assert r_c.returncode == 0, f"Clean git clone auto-update failed: out={r_c.stdout} err={r_c.stderr}"
    assert "updated to v99.0.0" in r_c.stdout.lower(), f"Expected clean git clone update, got: {r_c.stdout!r}"
    _assert_self_check(frown_c, "99.0.0", env=env_c)
    assert _g(clean_clone, "symbolic-ref", "--short", "HEAD") == "main", "Clean clone ended up in detached HEAD!"
    assert not (clean_clone / "UNRELEASED.txt").exists(), "Clean clone pulled unreleased commit past tag v99.0.0!"
    _assert_user_data_intact(snap_c)

    # 3b. Dirty clone with local tracked edit -> must NOT overwrite and must print notice!
    dirty_clone = tmp / "dirty_clone"
    _g(tmp, "clone", "--branch", "main", str(origin_bare), str(dirty_clone))
    _g(dirty_clone, "reset", "--hard", f"v{cur_ver}")
    readme_p = dirty_clone / "README.md"
    orig_readme = readme_p.read_text("utf-8") + "\nLOCAL_EDIT_KEEP_ME\n"
    readme_p.write_text(orig_readme, encoding="utf-8")
    venv_dirty = tmp / "venv_git_dirty"
    py_d, frown_d = _create_venv(venv_dirty)
    subprocess.run([str(py_d), "-m", "pip", "install", "--quiet", "-e", str(dirty_clone)], check=True, env=_clean_pip_env())

    env_d = _base_env(dirty_clone, srv.manifest_url)
    env_d["FROWN_UPDATE_ALLOW_GIT_TEST"] = "1"
    r_d = _run_cmd([str(frown_d), "accounts"], env=env_d)
    assert r_d.returncode == 0, f"Dirty clone run failed: out={r_d.stdout} err={r_d.stderr}"
    assert "local edits" in r_d.stdout.lower(), f"Expected local edits notice, got: {r_d.stdout}"
    assert readme_p.read_text("utf-8") == orig_readme, "Dirty clone local edit was overwritten!"
    _assert_self_check(frown_d, cur_ver, env=env_d)
    print("      PASSED clean git clone release-tag FF (unreleased commits ignored) + dirty clone notice")


def _parse_ver(v: str) -> tuple[int, ...]:
    parts = [int(m.group(1)) for tok in v.lstrip("vV").split(".") if (m := re.match(r"(\d+)", tok))]
    return tuple(parts) if parts else (0,)


def verify_prior_github_releases(repo: str, new_whl: Path, new_ver: str, tmp: Path, srv: _LocalReleaseServer) -> None:
    print(f"[4/4] Checking prior GitHub Releases in {repo} (oldest updater release + previous -> {new_ver})...")
    api_url = f"https://api.github.com/repos/{repo}/releases?per_page=30"
    headers = {"User-Agent": "frown-ci-verify", "Accept": "application/vnd.github+json"}
    tok = os.environ.get("GITHUB_TOKEN", "").strip()
    if tok:
        headers["Authorization"] = f"Bearer {tok}"
    try:
        req = urllib.request.Request(api_url, headers=headers)
        with urllib.request.urlopen(req, timeout=15.0) as resp:
            releases = json.loads(resp.read().decode("utf-8"))
    except Exception as exc:
        print(f"      Skipping prior release check (could not query GitHub API: {exc})")
        return

    new_t = _parse_ver(new_ver)
    candidates: list[tuple[tuple[int, ...], str, str, str]] = []
    for rel in releases:
        if rel.get("draft") or rel.get("prerelease"):
            continue
        tag = str(rel.get("tag_name") or "").strip()
        vt = _parse_ver(tag)
        if vt < (0, 3, 1) or vt >= new_t:
            continue
        for asset in rel.get("assets") or []:
            aname = str(asset.get("name") or "")
            if aname.endswith(".whl") and asset.get("browser_download_url"):
                candidates.append((vt, tag.lstrip("vV"), aname, str(asset["browser_download_url"])))
                break

    if not candidates:
        print("      No prior updater releases (>= 0.3.1) published yet — skipping (expected for first release).")
        return

    candidates.sort(key=lambda x: x[0])
    targets = [candidates[0]]
    if len(candidates) > 1:
        targets.append(candidates[-1])

    # Serve the newly built wheel on local server
    served_new = srv.serve_dir / new_whl.name
    shutil.copy2(new_whl, served_new)
    srv.set_release(new_ver, served_new, _sha256(served_new))

    for idx, (_vt, old_ver, old_name, old_url) in enumerate(targets):
        label = "oldest" if idx == 0 else "previous"
        print(f"      Upgrading {label} published release v{old_ver} -> v{new_ver}...")
        dl_dir = tmp / f"dl_{old_ver}"
        dl_dir.mkdir(parents=True, exist_ok=True)
        old_whl = dl_dir / old_name
        req = urllib.request.Request(old_url, headers={"User-Agent": "frown-ci-verify"})
        with urllib.request.urlopen(req, timeout=30.0) as resp:
            old_whl.write_bytes(resp.read())

        venv_dir = tmp / f"venv_from_{old_ver}"
        py_exe, frown_exe = _create_venv(venv_dir)
        subprocess.run([str(py_exe), "-m", "pip", "install", "--quiet", str(old_whl)], check=True, env=_clean_pip_env())
        home = tmp / f"home_from_{old_ver}"
        snap = _seed_user_data(home)
        env = _base_env(home, srv.manifest_url)

        _assert_self_check(frown_exe, old_ver, env=env)
        r = _run_cmd([str(frown_exe), "accounts"], env=env)
        assert r.returncode == 0, f"Upgrade {old_ver} -> {new_ver} failed: out={r.stdout} err={r.stderr}"
        assert "keepme" in r.stdout, f"Accounts missing after upgrade {old_ver} -> {new_ver}: {r.stdout}"
        _assert_self_check(frown_exe, new_ver, env=env)
        _assert_user_data_intact(snap)
        print(f"      PASSED {label} release upgrade v{old_ver} -> v{new_ver}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--wheel", required=True, help="Path to newly built frown wheel")
    ap.add_argument("--version", required=True, help="Expected version of the built wheel")
    ap.add_argument("--repo", default="Mik1703/frown")
    ap.add_argument("--skip-github-releases", action="store_true")
    args = ap.parse_args()

    whl_path = Path(args.wheel).resolve()
    assert whl_path.is_file(), f"Wheel not found: {whl_path}"
    repo_root = Path(__file__).resolve().parents[1]

    with tempfile.TemporaryDirectory(prefix="frown-ci-upd-") as tmp_s:
        tmp = Path(tmp_s)
        serve_dir = tmp / "serve"
        serve_dir.mkdir()
        srv = _LocalReleaseServer(serve_dir)
        try:
            verify_wheel_forward_and_rollback(whl_path, args.version, tmp, srv)
            verify_editable_zip_upgrade(repo_root, whl_path, args.version, tmp, srv)
            verify_git_clone_upgrade(repo_root, whl_path, args.version, tmp, srv)
            if not args.skip_github_releases:
                verify_prior_github_releases(args.repo, whl_path, args.version, tmp, srv)
        finally:
            srv.close()

    print("ALL RELEASE UPGRADE VERIFICATIONS PASSED!")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
