"""Isolated per-account credential store plus official Bandai Namco ID & Capy onboarding.

NEVER bypasses or auto-solves CAPTCHAs. All interactive authentication happens
through Bandai's official URLs in the user's own browser:
  - Bandai Namco ID OAuth:
    https://account.bandainamcoid.com/login.html?client_id=lgndsdt_ww&prompt=login&redirect_uri=https://dble.bn-ent.net/
  - Official Capy CAPTCHA (fresh account creation):
    https://li2vou0jaeghu5al.dblgnds.channel.or.jp/login.php?u=<base64(sha1(guid))>&lang=en
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import secrets
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import parse_qs, urlparse

from .protocol import (
    HeadlessApiClient,
    LoginApiClient,
    ROM_REGION_WW,
    SNS_BNID,
    normalize_platform,
    resolve_platform_id,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_ACCOUNTS_DIR = REPO_ROOT / "accounts"

BNID_CLIENT_ID = "lgndsdt_ww"
BNID_REDIRECT_URI = "https://dble.bn-ent.net/"
CAPY_BASE_URL = "https://li2vou0jaeghu5al.dblgnds.channel.or.jp/login.php"

_SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def _generate_platform_user_id(platform: str) -> str:
    """Generate a platform-appropriate device identifier (`String50`)."""
    if normalize_platform(platform) == "ios":
        return str(uuid.uuid4()).upper()
    return secrets.token_hex(8)


@dataclass
class AccountCredentials:
    name: str
    guid: str
    key: str
    region: str = "EU"
    lang: str = "EN"
    uid: int = 0
    player_id: str = ""
    player_name: str = ""
    platform: str = "android"
    platform_user_id: str = ""
    country: str = "US"
    currency: str = "USD"
    bnid_linked: bool | None = None
    auth_source: str = ""

    def __post_init__(self) -> None:
        self.platform = normalize_platform(self.platform)
        if not self.platform_user_id:
            self.platform_user_id = _generate_platform_user_id(self.platform)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any], *, fallback_name: str = "default") -> "AccountCredentials":
        raw_bnid = data.get("bnid_linked")
        bnid_linked: bool | None = None if raw_bnid is None else bool(raw_bnid)
        return cls(
            name=str(data.get("name") or fallback_name),
            guid=str(data["guid"]),
            key=str(data["key"]),
            region=str(data.get("region") or "EU"),
            lang=str(data.get("lang") or "EN"),
            uid=int(data.get("uid") or 0),
            player_id=str(data.get("player_id") or ""),
            player_name=str(data.get("player_name") or ""),
            platform=normalize_platform(data.get("platform")),
            platform_user_id=str(data.get("platform_user_id") or ""),
            country=str(data.get("country") or "US"),
            currency=str(data.get("currency") or "USD"),
            bnid_linked=bnid_linked,
            auth_source=str(data.get("auth_source") or ""),
        )


def validate_account_name(name: str) -> str:
    if not name or not _SAFE_NAME_RE.match(name):
        raise ValueError(f"Invalid account alias {name!r}: use 1-64 chars of [A-Za-z0-9._-]")
    return name


def validate_uuid_str(val: str, label: str = "UUID") -> str:
    try:
        return str(uuid.UUID(val.strip()))
    except Exception as exc:
        raise ValueError(f"Invalid {label} {val!r}: expected standard UUID (e.g. 11111111-2222-3333-4444-555555555555)") from exc


def _account_path(name: str, accounts_dir: Path | None = None) -> Path:
    validate_account_name(name)
    base = accounts_dir or DEFAULT_ACCOUNTS_DIR
    return base / f"{name}.json"


def account_exists(name: str, *, accounts_dir: Path | None = None) -> bool:
    return _account_path(name, accounts_dir).exists()


def delete_account(name: str, *, accounts_dir: Path | None = None) -> Path:
    path = _account_path(name, accounts_dir)
    if not path.exists():
        raise FileNotFoundError(f"Account {name!r} not found.")
    path.unlink()
    return path


def save_account(creds: AccountCredentials, *, accounts_dir: Path | None = None) -> Path:
    path = _account_path(creds.name, accounts_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(creds.to_dict(), indent=2), encoding="utf-8")
    tmp.replace(path)
    return path


def load_account(name: str, *, accounts_dir: Path | None = None) -> AccountCredentials:
    path = _account_path(name, accounts_dir)
    if not path.exists():
        raise FileNotFoundError(f"Account {name!r} not found at {path}")
    raw = json.loads(path.read_text(encoding="utf-8"))
    return AccountCredentials.from_dict(raw, fallback_name=name)


def list_accounts(*, accounts_dir: Path | None = None) -> list[AccountCredentials]:
    base = accounts_dir or DEFAULT_ACCOUNTS_DIR
    if not base.exists():
        return []
    out: list[AccountCredentials] = []
    for p in sorted(base.glob("*.json")):
        if p.name == "prefs.json":
            continue
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
            out.append(AccountCredentials.from_dict(raw, fallback_name=p.stem))
        except Exception:
            continue
    return out


def build_bnid_login_url(
    *,
    client_id: str = BNID_CLIENT_ID,
    redirect_uri: str = BNID_REDIRECT_URI,
) -> str:
    """Official Bandai Namco ID OAuth login URL (extracted from BNIDSettings)."""
    return (
        "https://account.bandainamcoid.com/login.html"
        f"?client_id={client_id}&prompt=login&redirect_uri={redirect_uri}"
    )


def extract_bnid_code(code_or_url: str) -> str:
    """Accept either a redirected URL (`https://dble.bn-ent.net/?code=...`) or a bare code."""
    s = code_or_url.strip()
    if not s:
        raise ValueError("Empty Bandai Namco ID code/URL")
    if "://" in s or "code=" in s:
        parsed = urlparse(s)
        qs = parse_qs(parsed.query)
        if "code" in qs and qs["code"]:
            return qs["code"][0].strip()
        # Handle fragment or bare query string
        qs_frag = parse_qs(parsed.fragment)
        if "code" in qs_frag and qs_frag["code"]:
            return qs_frag["code"][0].strip()
        m = re.search(r"[?&#]?code=([^&#\s]+)", s)
        if m:
            return m.group(1).strip()
        raise ValueError(f"Could not find 'code=' query parameter in {s!r}")
    return s


def import_bnid_account(
    name: str,
    code_or_url: str,
    *,
    platform: str = "android",
    accounts_dir: Path | None = None,
    rom_region: int = ROM_REGION_WW,
    login_client: LoginApiClient | None = None,
) -> AccountCredentials:
    """Transfer an existing Bandai Namco ID account via the official 2-step flow and save to `accounts/<name>.json`.

    Matches DBL's `PreviewTakeOverUserStatus` (`RequestUserInfoWithSnsId 0x0002`, `romRegion=0`)
    followed by `GetTakeOverUserStatus` (`RequestLoginId 0x0003`, fresh `newGuid`/`newKey`) on one
    open LoginAPI connection.
    """
    plat = normalize_platform(platform)
    code = extract_bnid_code(code_or_url)
    if login_client is not None:
        res = login_client.transfer_with_sns(SNS_BNID, code, "", rom_region=rom_region)
    else:
        with LoginApiClient() as login:
            res = login.transfer_with_sns(SNS_BNID, code, "", rom_region=rom_region)
    creds = AccountCredentials(
        name=name,
        guid=res["guid"],
        key=res["key"],
        region=res["region"],
        lang=res["lang"],
        uid=int(res.get("uid") or 0),
        player_id=str(res.get("playerId") or ""),
        player_name=str(res.get("playerName") or ""),
        platform=plat,
        platform_user_id=_generate_platform_user_id(plat),
        bnid_linked=True,
        auth_source="bnid",
    )
    save_account(creds, accounts_dir=accounts_dir)
    return creds


def link_bnid_account(
    api: HeadlessApiClient,
    code_or_url: str,
    *,
    rom_region: int = ROM_REGION_WW,
) -> dict[str, Any]:
    """Link the active headless account to a Bandai Namco ID using its OAuth redirect code."""
    code = extract_bnid_code(code_or_url)
    return api.register_bnid(code, rom_region=rom_region)


def unlink_bnid_account(
    api: HeadlessApiClient,
    *,
    rom_region: int = ROM_REGION_WW,
) -> dict[str, Any]:
    """Unlink Bandai Namco ID from the active headless account (UnregisterBnId 0xB007)."""
    return api.unregister_bnid(rom_region=rom_region)


def build_capy_url(guid_str: str, *, lang: str = "en") -> str:
    """Official Capy CAPTCHA URL (live-verified bit-for-bit against CapyDialog.GetHashBase64)."""
    u = base64.b64encode(hashlib.sha1(guid_str.encode("utf-8")).digest()).decode("ascii")
    return f"{CAPY_BASE_URL}?u={u}&lang={lang}"


def parse_capy_payload(raw_text: str) -> dict[str, Any]:
    """Parse Capy callback output (raw JSON, base64 JSON, or `unity:<base64>` URI)."""
    s = raw_text.strip()
    if s.startswith("unity:"):
        s = s[len("unity:") :].strip()
    if not s:
        raise ValueError("Empty Capy payload")
    if s.startswith("{"):
        obj = json.loads(s)
    else:
        # Try base64-encoded JSON (exact format emitted to CapyDialog.JsEvent)
        padded = s + "=" * ((4 - len(s) % 4) % 4)
        decoded = base64.b64decode(padded).decode("utf-8")
        obj = json.loads(decoded)
    status = int(obj.get("status", -1))
    if status != 0:
        raise ValueError(f"Capy verification payload has non-zero status={status}")
    d_bytes = base64.b64decode(obj["d"])
    s_bytes = base64.b64decode(obj["s"])
    if len(d_bytes) != 256 or len(s_bytes) != 256:
        raise ValueError(f"Expected 256-byte d and s, got {len(d_bytes)} and {len(s_bytes)}")
    return {
        "region": str(obj.get("region") or "EU"),
        "status": status,
        "d": d_bytes,
        "s": s_bytes,
    }


def generate_fresh_identity(name: str, *, lang: str = "en", platform: str = "android") -> dict[str, Any]:
    """Generate a brand-new `(guid, key, platform_user_id)` and its official Capy URL."""
    plat = normalize_platform(platform)
    guid_str = str(uuid.uuid4())
    key_str = str(uuid.uuid4())
    return {
        "name": name,
        "guid": guid_str,
        "key": key_str,
        "platform": plat,
        "platform_user_id": _generate_platform_user_id(plat),
        "capy_url": build_capy_url(guid_str, lang=lang),
    }


def create_account_from_capy(
    name: str,
    guid: str,
    key: str,
    capy_payload: str,
    *,
    platform: str = "android",
    platform_user_id: str | None = None,
    lang: str = "EN",
    accounts_dir: Path | None = None,
) -> tuple[AccountCredentials, HeadlessApiClient]:
    """Submit user-solved Capy payload -> RequestLogin -> Hello -> CreateUser, saving credentials."""
    plat = normalize_platform(platform)
    parsed = parse_capy_payload(capy_payload)
    puid = platform_user_id or _generate_platform_user_id(plat)
    api = HeadlessApiClient.connect_and_create(
        guid,
        key,
        parsed["d"],
        parsed["s"],
        region=parsed["region"],
        lang=lang,
        platform_id=resolve_platform_id(plat),
        platform_user_id=puid,
    )
    creds = AccountCredentials(
        name=name,
        guid=guid,
        key=key,
        region=parsed["region"],
        lang=lang,
        uid=api.uid,
        platform=plat,
        platform_user_id=puid,
        bnid_linked=False,
        auth_source="guest",
    )
    save_account(creds, accounts_dir=accounts_dir)
    return creds, api


def import_ecd_file(
    name: str,
    ecd_path: str | Path,
    *,
    platform: str = "android",
    accounts_dir: Path | None = None,
) -> AccountCredentials:
    """Import an existing DBL `ecd1bb8b626d380e93748523485ef051` save file (bitwise-NOT JSON)."""
    plat = normalize_platform(platform)
    raw = Path(ecd_path).read_bytes()
    decoded = bytes(b ^ 0xFF for b in raw).decode("utf-8")
    obj = json.loads(decoded)
    creds = AccountCredentials(
        name=name,
        guid=str(obj["guid_"]),
        key=str(obj["key_"]),
        region=str(obj.get("region_") or "EU"),
        lang=str(obj.get("loginLanguage_") or "EN"),
        uid=int(obj.get("uid_") or 0),
        player_id=str(obj.get("playerId_") or ""),
        player_name=str(obj.get("playerName_") or ""),
        platform=plat,
        bnid_linked=None,
        auth_source="ecd",
    )
    save_account(creds, accounts_dir=accounts_dir)
    return creds


class AccountBusyError(RuntimeError):
    """Raised when another FROWN process is already actively using the same account."""


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        SYNCHRONIZE = 0x00100000
        handle = ctypes.windll.kernel32.OpenProcess(SYNCHRONIZE, False, pid)
        if not handle:
            return False
        ctypes.windll.kernel32.CloseHandle(handle)
        return True
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


@contextmanager
def account_lock(name: str, *, accounts_dir: Path | None = None) -> Iterator[Path]:
    """Acquire an exclusive per-account lock so parallel terminals never collide on the same account."""
    validate_account_name(name)
    base = accounts_dir or DEFAULT_ACCOUNTS_DIR
    lock_dir = base / ".locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    lock_file = lock_dir / f"{name}.lock"

    my_pid = os.getpid()
    if lock_file.exists():
        try:
            existing_pid = int(lock_file.read_text(encoding="utf-8").strip() or "0")
        except Exception:
            existing_pid = 0
        if existing_pid and existing_pid != my_pid and _pid_alive(existing_pid):
            raise AccountBusyError(
                f"Account {name!r} is already running in another FROWN terminal (PID {existing_pid}). "
                "Pick a different account or wait for that run to finish."
            )
        # Stale lock from a dead process — reclaim cleanly
        try:
            lock_file.unlink()
        except OSError:
            pass

    lock_file.write_text(str(my_pid), encoding="utf-8")
    try:
        yield lock_file
    finally:
        try:
            if lock_file.exists() and lock_file.read_text(encoding="utf-8").strip() == str(my_pid):
                lock_file.unlink()
        except OSError:
            pass
