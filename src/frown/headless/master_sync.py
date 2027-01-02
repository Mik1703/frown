"""Pure-Python automatic Master Data sync from Bandai's official HTTPS CDN.

Zero emulator, zero Frida, zero manual dumps required whenever DBL adds new
events, story chapters, or characters on weekly updates.

Protocol (live-verified from IL2CPP NetworkConfig.GetDirectoryName,
MasterDataLoader.CreateMasterURL, and LocalSave):
  - Folder hash:  sha1(struct.pack("<I", master_version) + b"master").hexdigest()
  - File hash:    md5(group_name.encode("utf-8")).hexdigest()
  - CDN URL:      https://nah3ohdioj7ye3sh.dblgnds.channel.or.jp/clientdata/<folder>/m/<file>
  - OriginalMasterVersion: zlib.decompress(raw) then byte ^ 0xFF -> UTF-8 JSON
  - Master groups (StoryGroup, CharacterGroup):
      AES-256-CBC (LocalSave.aesKey / aesIv) -> PKCS7 unpad -> gzip.decompress -> UTF-8 JSON
"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import ssl
import struct
import time
import urllib.error
import urllib.request
import zlib
from collections import defaultdict
from pathlib import Path
from typing import Any, Callable

from ..paths import DEFAULT_DATA_DIR, REPO_ROOT

MASTER_CDN_BASE = "https://nah3ohdioj7ye3sh.dblgnds.channel.or.jp/clientdata"
MASTER_SCHEMA_VERSION = 2
_AES_KEY = b"5JL!tnhYHGJP5P&i9USf!m9C7@RtK6|7"
_AES_IV = b"p79A(|J=hp7R%YLW"
_USER_AGENT = "UnityPlayer/2022.3"


class MasterSyncError(RuntimeError):
    """Raised when downloading or decoding Bandai master data fails."""


def master_dir_hash(master_version: int) -> str:
    """Compute NetworkConfig.GetDirectoryName(master_version, 'master')."""
    return hashlib.sha1(struct.pack("<I", int(master_version)) + b"master").hexdigest()


def master_file_hash(group_name: str) -> str:
    """Compute LocalSave.GetHash(group_name) (lowercase hex MD5)."""
    return hashlib.md5(group_name.encode("utf-8")).hexdigest()


def build_master_url(master_version: int, group_name: str) -> str:
    """Build Bandai's official HTTPS CDN URL for a master group binary."""
    return f"{MASTER_CDN_BASE}/{master_dir_hash(master_version)}/m/{master_file_hash(group_name)}"


def decode_master_version_manifest(raw: bytes) -> dict[str, Any]:
    """Decode `OriginalMasterVersion` (zlib-compressed, bitwise-NOT UTF-8 JSON)."""
    decompressed = zlib.decompress(raw)
    decoded = bytes(b ^ 0xFF for b in decompressed)
    obj = json.loads(decoded.decode("utf-8"))
    return obj.get("data_", obj)


def decode_master_group(raw: bytes) -> dict[str, Any]:
    """Decode a LocalSave master group (`StoryGroup`, `CharacterGroup`, etc.)."""
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    except ImportError as exc:
        raise MasterSyncError(
            "Missing optional `cryptography` package required for auto master sync. "
            "Install with: pip install cryptography"
        ) from exc

    if not raw or len(raw) % 16 != 0:
        raise MasterSyncError(f"Unexpected master group ciphertext length: {len(raw)}")

    decryptor = Cipher(algorithms.AES(_AES_KEY), modes.CBC(_AES_IV)).decryptor()
    pt = decryptor.update(raw) + decryptor.finalize()
    pad = pt[-1]
    if 1 <= pad <= 16 and pt.endswith(bytes([pad]) * pad):
        pt = pt[:-pad]
    obj = json.loads(gzip.decompress(pt).decode("utf-8"))
    return obj.get("data_", obj)


_SYSTEM_CA_BUNDLES = (
    "/etc/ssl/cert.pem",  # macOS system LibreSSL root certificates
    "/etc/ssl/certs/ca-certificates.crt",  # Debian / Ubuntu / Alpine
    "/etc/pki/tls/certs/ca-bundle.crt",  # Fedora / RHEL
)


def _build_ssl_context() -> ssl.SSLContext:
    """Build a verified TLS context that works out-of-the-box on macOS python.org installs."""
    try:
        import certifi

        ca_file = certifi.where()
        if ca_file and os.path.isfile(ca_file):
            return ssl.create_default_context(cafile=ca_file)
    except Exception:
        pass

    ctx = ssl.create_default_context()
    try:
        has_ca = int(ctx.cert_store_stats().get("x509_ca", 0)) > 0
    except Exception:
        has_ca = True
    if not has_ca:
        for candidate in _SYSTEM_CA_BUNDLES:
            if os.path.isfile(candidate):
                try:
                    return ssl.create_default_context(cafile=candidate)
                except Exception:
                    continue
    return ctx


def _is_cert_verify_error(exc: BaseException) -> bool:
    cur: BaseException | None = exc
    seen: set[int] = set()
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, ssl.SSLCertVerificationError):
            return True
        if isinstance(cur, ssl.SSLError) and "CERTIFICATE_VERIFY_FAILED" in str(cur):
            return True
        nxt = getattr(cur, "reason", None)
        if isinstance(nxt, BaseException):
            cur = nxt
            continue
        cur = cur.__cause__ or cur.__context__
    return False


def _http_get(url: str, *, timeout: float = 25.0) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
    ctx = _build_ssl_context()
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            return resp.read()
    except (urllib.error.URLError, ssl.SSLError) as exc:
        # On macOS python.org installs without certifi or Install Certificates.command,
        # retry Bandai's fixed CDN host without CA verification (payloads are AES+JSON validated).
        if url.startswith(MASTER_CDN_BASE) and _is_cert_verify_error(exc):
            unverified = ssl._create_unverified_context()
            with urllib.request.urlopen(req, timeout=timeout, context=unverified) as resp:
                return resp.read()
        raise


def _atomic_write_json(path: Path, payload: Any, *, compact: bool = True) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{time.time_ns()}.tmp")
    text = (
        json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
        if compact
        else json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    )
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def extract_story_master_rows(story_group: dict[str, Any]) -> list[list[int]]:
    """Build compact 21-column `story_master_dump.json` rows (17 core + sorty1/2 param2 & sorty3)."""
    scm: dict[int, tuple[int, int]] = {}
    for r in (story_group.get("story_challenge_master_") or {}).get("data_") or []:
        cid = int(r.get("challenge_master_id_", -1))
        mask = 0
        cnt = 0
        p10 = 1
        for i in range(1, 8):
            if int(r.get(f"challenge{i}_id_", -1)) > 0:
                mask += p10
                cnt += 1
            p10 *= 10
        scm[cid] = (mask, cnt)

    rows: list[list[int]] = []
    for r in (story_group.get("story_master_") or {}).get("data_") or []:
        cid = int(r.get("story_challenge_master_id_", -1))
        mask, cnt = scm.get(cid, (0, 0))
        rows.append(
            [
                int(r["story_master_id_"]),
                int(r["battle_type_"]),
                int(r["difficulty_type_"]),
                int(r["party_entry_person_limit_"]),
                int(r["battle_entry_person_limit_"]),
                int(r["story_unlock_id_"]),
                int(r["story_unlock_param1_"]),
                int(r["story_sorty1_id_"]),
                int(r["story_sorty1_param1_"]),
                int(r["story_sorty2_id_"]),
                int(r["story_sorty2_param1_"]),
                int(r["support_ability_use_enable_"]),
                mask,
                cnt,
                int(r["story_playable1_id_"]),
                int(r["story_playable1_param1_"]),
                int(r["consumption_stamina_"]),
                int(r.get("story_sorty1_param2_", -1)),
                int(r.get("story_sorty2_param2_", -1)),
                int(r.get("story_sorty3_id_", -1)),
                int(r.get("story_sorty3_param1_", -1)),
            ]
        )
    return rows


def extract_event_master_tables(story_group: dict[str, Any]) -> dict[str, list[list[int]]]:
    """Build compact `event_master_dump.json` (`story_event` + `story_event_group`)."""
    story_event = [
        [
            int(r["story_event_group_id_"]),
            int(r["story_event_tab_group_id_"]),
            int(r["story_event_mode_id_"]),
            int(r["story_event_id_"]),
        ]
        for r in (story_group.get("story_event_") or {}).get("data_") or []
    ]
    story_event_group = [
        [
            int(r["id_"]),
            int(r["story_event_group_id_"]),
            int(r["story_event_episode_id_"]),
            int(r["story_event_story_master_normal_id_"]),
            int(r["story_event_story_master_hard_id_"]),
            int(r["story_event_story_master_scream_id_"]),
            int(r["story_event_story_master_despair_id_"]),
        ]
        for r in (story_group.get("story_event_group_") or {}).get("data_") or []
    ]
    return {
        "story_event": story_event,
        "story_event_group": story_event_group,
    }


def extract_character_tags(char_group: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Build compact `character_tags_dump.json` (`r`, `a`, `g`, `ll`, `ev`, `e`)."""
    elems_by_char: dict[int, set[int]] = defaultdict(set)
    for r in (char_group.get("character_element_correlation_master_") or {}).get("data_") or []:
        cid = int(r.get("character_id_", -1))
        eid = int(r.get("element_id_", -1))
        if cid >= 0 and eid >= 0:
            elems_by_char[cid].add(eid)

    out: dict[str, dict[str, Any]] = {}
    for r in (char_group.get("character_property_master_") or {}).get("data_") or []:
        cid = int(r["character_id_"])
        out[str(cid)] = {
            "r": int(r["character_rarity_"]),
            "a": int(r["character_attribute_id_"]),
            "g": int(r["character_group_id_"]),
            "ll": int(r["legends_limited_flag_"]),
            "ev": int(r["event_character_flag_"]),
            "e": sorted(elems_by_char.get(cid, set())),
        }
    return out


def _norm_master_date(val: Any) -> str:
    return " ".join(str(val or "").strip().split())


def extract_event_mission_banners(mission_group: dict[str, Any]) -> list[dict[str, Any]]:
    """Extract all released, unlocked Event-tab (mission_type=2) banners with JST start/end dates.

    Covers both permanent banners (end_date starting with `2100/`) and dated temporary
    campaign/event banners so runtime claiming can filter dynamically by current JST time
    with zero manual banner ID maintenance.
    """
    sets_by_id: dict[int, tuple[str, str, bool]] = {}
    for r in (mission_group.get("mission_set_master_") or {}).get("data_") or []:
        if (
            int(r.get("mission_type_", -1)) == 2
            and int(r.get("release_flag_", 0)) == 1
            and int(r.get("mission_unlock_id_", -1)) == -1
        ):
            sid = int(r["mission_set_id_"])
            start = _norm_master_date(r.get("mission_start_date_"))
            end = _norm_master_date(r.get("mission_end_date_"))
            perm = end.startswith("2100/")
            sets_by_id[sid] = (start, end, perm)

    by_banner: dict[int, dict[str, Any]] = {}

    def _merge(bid: int, start: str, end: str, perm: bool) -> None:
        cur = by_banner.get(bid)
        if cur is None:
            by_banner[bid] = {"id": bid, "start": start, "end": end, "permanent": perm}
            return
        if perm:
            cur["permanent"] = True
        if start and (not cur["start"] or start < cur["start"]):
            cur["start"] = start
        if end and (not cur["end"] or end > cur["end"]):
            cur["end"] = end

    for m in (mission_group.get("mission_master_") or {}).get("data_") or []:
        sid = int(m.get("mission_set_id_", -1))
        bid = int(m.get("banner_id_", -1))
        if sid in sets_by_id and bid > 0:
            _merge(bid, *sets_by_id[sid])

    # Always preserve permanent small set IDs (e.g. Z-Missions=1, 10, Story Support=500)
    for sid, (start, end, perm) in sets_by_id.items():
        if perm and sid < 1000:
            _merge(sid, start, end, True)

    return [by_banner[k] for k in sorted(by_banner)]


def extract_permanent_event_banners(mission_group: dict[str, Any]) -> list[int]:
    """Extract unlocked, released permanent Event-tab (mission_type=2) banner IDs ending in 2100."""
    return [int(b["id"]) for b in extract_event_mission_banners(mission_group) if b.get("permanent")]


def extract_special_mission_banners(mission_group: dict[str, Any]) -> list[dict[str, Any]]:
    """Extract free unlocked Special-tab (mission_type=6) banners plus Story Special Missions (5010).

    Banner 5010 (Story Special Missions, 8,100 CC) is unlocked via a free Intermediate-Mission key
    and safely returns 0 rewards when still locked while auto-claiming all 8,100 CC once unlocked.
    """
    sets_by_id: dict[int, tuple[str, str, bool]] = {}
    for r in (mission_group.get("mission_set_master_") or {}).get("data_") or []:
        sid = int(r.get("mission_set_id_", -1))
        if int(r.get("mission_type_", -1)) != 6 or int(r.get("release_flag_", 0)) != 1:
            continue
        if int(r.get("mission_unlock_id_", -1)) != -1 and sid != 5010:
            continue
        start = _norm_master_date(r.get("mission_start_date_"))
        end = _norm_master_date(r.get("mission_end_date_"))
        perm = end.startswith("2100/")
        sets_by_id[sid] = (start, end, perm)

    by_banner: dict[int, dict[str, Any]] = {}
    for m in (mission_group.get("mission_master_") or {}).get("data_") or []:
        sid = int(m.get("mission_set_id_", -1))
        bid = int(m.get("banner_id_", -1))
        if sid in sets_by_id and bid > 0:
            start, end, perm = sets_by_id[sid]
            cur = by_banner.get(bid)
            if cur is None:
                by_banner[bid] = {"id": bid, "start": start, "end": end, "permanent": perm}
            else:
                if perm:
                    cur["permanent"] = True
                if start and (not cur["start"] or start < cur["start"]):
                    cur["start"] = start
                if end and (not cur["end"] or end > cur["end"]):
                    cur["end"] = end

    return [by_banner[k] for k in sorted(by_banner)]


def load_master_meta(data_dir: Path | None = None) -> dict[str, Any]:
    meta_path = (data_dir or DEFAULT_DATA_DIR) / "master_meta.json"
    if not meta_path.exists():
        return {}
    try:
        return json.loads(meta_path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def sync_masters_from_cdn(
    master_version: int,
    *,
    data_dir: Path | None = None,
    force: bool = False,
    timeout: float = 25.0,
    fetcher: Callable[[str], bytes] | None = None,
) -> dict[str, Any]:
    """Ensure local story/event/character master dumps match `master_version`.

    Checks `master_meta.json` first (<1ms no-op when already current). When
    Bandai pushes a new master version, fetches `OriginalMasterVersion` (~1 KB)
    to see whether `StoryGroup` and/or `CharacterGroup` changed, downloads only
    the changed group(s) from Bandai's HTTPS CDN, and updates the JSON dumps
    atomically.
    """
    ver = int(master_version)
    if ver <= 0:
        return {"ok": False, "updated": False, "reason": "invalid_master_version", "masterVersion": ver}

    target_dir = data_dir or DEFAULT_DATA_DIR
    story_path = target_dir / "story_master_dump.json"
    event_path = target_dir / "event_master_dump.json"
    char_path = target_dir / "character_tags_dump.json"
    perm_path = target_dir / "permanent_event_banners.json"
    meta_path = target_dir / "master_meta.json"

    meta = load_master_meta(target_dir)
    schema_current = int(meta.get("schema_version") or 1) >= MASTER_SCHEMA_VERSION
    perm_has_all = False
    if perm_path.exists():
        try:
            pdata = json.loads(perm_path.read_text(encoding="utf-8"))
            perm_has_all = isinstance(pdata.get("all_banners"), list) and isinstance(pdata.get("special_banners"), list)
        except Exception:
            perm_has_all = False
    files_exist = (
        story_path.exists()
        and event_path.exists()
        and char_path.exists()
        and perm_path.exists()
        and perm_has_all
    )
    if not force and schema_current and files_exist and int(meta.get("master_version") or 0) == ver:
        return {
            "ok": True,
            "updated": False,
            "masterVersion": ver,
            "storyGroupVersion": int(meta.get("storygroup_version") or 0),
            "charGroupVersion": int(meta.get("charactergroup_version") or 0),
            "missionGroupVersion": int(meta.get("missiongroup_version") or 0),
        }

    get_bytes = fetcher or (lambda url: _http_get(url, timeout=timeout))

    # 1. Check lightweight per-group manifest first (falls back to full download if unavailable)
    sg_ver = ver
    cg_ver = ver
    mg_ver = ver
    try:
        manifest_raw = get_bytes(build_master_url(ver, "OriginalMasterVersion"))
        manifest = decode_master_version_manifest(manifest_raw)
        sg_ver = int((manifest.get("storygroup_") or {}).get("version_") or ver)
        cg_ver = int((manifest.get("charactergroup_") or {}).get("version_") or ver)
        mg_ver = int((manifest.get("missiongroup_") or {}).get("version_") or ver)
    except Exception:
        pass

    need_story = (
        force
        or not schema_current
        or not (story_path.exists() and event_path.exists())
        or int(meta.get("storygroup_version") or 0) != sg_ver
    )
    need_char = force or not char_path.exists() or int(meta.get("charactergroup_version") or 0) != cg_ver
    need_mission = (
        force
        or not schema_current
        or not (perm_path.exists() and perm_has_all)
        or int(meta.get("missiongroup_version") or 0) != mg_ver
    )

    updated_groups: list[str] = []
    counts: dict[str, int] = dict(meta.get("counts") or {})

    if need_story:
        raw_sg = get_bytes(build_master_url(ver, "StoryGroup"))
        sg = decode_master_group(raw_sg)
        sm_rows = extract_story_master_rows(sg)
        em_tables = extract_event_master_tables(sg)
        _atomic_write_json(story_path, sm_rows, compact=True)
        _atomic_write_json(event_path, em_tables, compact=True)
        updated_groups.append("StoryGroup")
        counts["story_master"] = len(sm_rows)
        counts["story_event"] = len(em_tables["story_event"])
        counts["story_event_group"] = len(em_tables["story_event_group"])

    if need_char:
        raw_cg = get_bytes(build_master_url(ver, "CharacterGroup"))
        cg = decode_master_group(raw_cg)
        ct = extract_character_tags(cg)
        _atomic_write_json(char_path, ct, compact=True)
        updated_groups.append("CharacterGroup")
        counts["characters"] = len(ct)

    if need_mission:
        try:
            raw_mg = get_bytes(build_master_url(ver, "MissionGroup"))
            mg = decode_master_group(raw_mg)
            all_banners = extract_event_mission_banners(mg)
            special_banners = extract_special_mission_banners(mg)
            perm_ids = [int(b["id"]) for b in all_banners if b.get("permanent")]
            if all_banners:
                _atomic_write_json(
                    perm_path,
                    {
                        "description": "Auto-synced Event-tab (mt=2) & Special-tab (mt=6) banners: permanent (`banner_ids`), all unlocked Event banners (`all_banners`), and Special banners (`special_banners`).",
                        "banner_ids": perm_ids,
                        "all_banners": all_banners,
                        "special_banners": special_banners,
                    },
                    compact=False,
                )
                updated_groups.append("MissionGroup")
                counts["permanent_banners"] = len(perm_ids)
                counts["event_banners"] = len(all_banners)
                counts["special_banners"] = len(special_banners)
        except Exception:
            if not perm_path.exists():
                raise

    new_meta = {
        "schema_version": MASTER_SCHEMA_VERSION,
        "master_version": ver,
        "storygroup_version": sg_ver,
        "charactergroup_version": cg_ver,
        "missiongroup_version": mg_ver,
        "synced_at": int(time.time()),
        "counts": counts,
    }
    _atomic_write_json(meta_path, new_meta, compact=False)

    return {
        "ok": True,
        "updated": bool(updated_groups),
        "updatedGroups": updated_groups,
        "masterVersion": ver,
        "storyGroupVersion": sg_ver,
        "charGroupVersion": cg_ver,
        "missionGroupVersion": mg_ver,
        "counts": counts,
    }
