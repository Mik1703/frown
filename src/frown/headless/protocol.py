"""Pure-Python Codebook.Runtime TLS-TCP wire protocol and DBL Login/Game RPCs.

Live-verified against DBL v6.34.0 (apiVersion=277) with zero emulator and zero
Frida. Framing uses standard TLS over TCP with DummyPacketCipher (identity):

    Packet = VLong(len(body), enc=False) || body || uint16_le(calc_crc(body))
    Request body  = uint16_le(cmdId) || uint64_le(seq) || payload
    Response body = uint16_le(cmdId) || uint64_le(seq) || uint16_le(status) || payload
"""

from __future__ import annotations

import gzip
import json
import os
import socket
import ssl
import struct
import time
import uuid
from pathlib import Path
from typing import Any

from ..paths import DEFAULT_DATA_DIR
from .codec import (
    _proto_fields,
    decode_present_ids,
    decode_story_mode_status,
    patch_upload_story,
)

LOGIN_HOST = "ul2ahv9ohheiyu3t.dblgnds.channel.or.jp"
LOGIN_PORT = 34210
DEFAULT_API_VERSION = 277  # v6.34.0
VERSION_CONFIG_PATH = DEFAULT_DATA_DIR / "version.json"


def get_configured_api_version() -> int:
    """Resolve active API version: FROWN_API_VERSION env -> data/api/version.json -> DEFAULT_API_VERSION."""
    env_val = os.environ.get("FROWN_API_VERSION", "").strip()
    if env_val.isdigit():
        return int(env_val)
    if VERSION_CONFIG_PATH.exists():
        try:
            data = json.loads(VERSION_CONFIG_PATH.read_text(encoding="utf-8"))
            v = int(data.get("api_version") or 0)
            if v > 0:
                return v
        except Exception:
            pass
    return DEFAULT_API_VERSION


def save_api_version(version: int, *, path: Path | None = None) -> Path:
    if int(version) < 1:
        raise ValueError(f"Invalid api_version: {version}")
    target = path or VERSION_CONFIG_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps({"api_version": int(version)}, indent=2) + "\n", encoding="utf-8")
    return target


API_VERSION = get_configured_api_version()

# Login Server status code for outdated API version (live-verified: 501)
LOGIN_STATUS_API_VERSION_UNMATCHED = 501

# Game Server ClientRequest.VERSION_UP_ERROR_CODES (live-verified: 32752=ROM version, 32753=master/asset version)
VERSION_UP_STATUSES = (32752, 32753)

# Login Server cmdIds (Scream.Login.Api)
CMD_LOGIN_REQUEST_LOGIN = 0x0000
CMD_LOGIN_REQUEST_LOGIN_ID_WITH_SNS = 0x0001
CMD_LOGIN_REQUEST_USER_INFO_WITH_SNS = 0x0002
CMD_LOGIN_REQUEST_LOGIN_ID = 0x0003
CMD_LOGIN_SEND_CAPY_VERIFICATION = 0x0005

# Game Server cmdIds (Scream.Api)
CMD_HELLO = 0x0001
CMD_CHECK_ALIVE = 0x0090
CMD_CREATE_USER = 0x1000
CMD_GET_VERSION = 0x1001
CMD_SET_OPTIONS = 0x1002
CMD_SET_VALUE = 0x100E
CMD_CHECK_NEW_DAY = 0x1011
CMD_GET_USER_CODE = 0x1014
CMD_LOGIN_USER = 0x1017
CMD_GET_ITEMS_PROTO = 0x1030
CMD_GET_USER_ITEM_AND_POINT_PROTO = 0x1033
CMD_SET_VALUE_RESERVED = 0x103C
CMD_GET_HOME_INFO = 0x1101
CMD_UPDATE_USER_NAME = 0x1106
CMD_GET_PRESENT_BOX_PROTO = 0x1138
CMD_RECEIVE_PRESENT_BOX_PROTO = 0x113A
CMD_PLAY_STORY_BATTLE = 0x1152
CMD_GET_STORY_MODE_STATUS_PROTO = 0x1178
CMD_GET_RESULT_STORY_BATTLE_PROTO = 0x1179
CMD_GET_STORY_INFO_PROTO = 0x117A
CMD_UPDATE_RAID_STORY_STATUS_PROTO = 0x117C
CMD_EXECUTE_GASHA = 0x1250
CMD_UPDATE_PARTY_INFO = 0x1301
CMD_SELL_EQUIPMENT = 0x1308
CMD_UPDATE_FAVORITE_CHARACTER = 0x1318
CMD_GET_DISPATCH_INFO = 0x1451
CMD_COMPLETE_DISPATCH_PROTO = 0x1456
CMD_GET_STAMP_REWARD = 0x1561
CMD_GET_STAMP_STATUS = 0x1562
CMD_GET_MISSION_INFO_PROTO = 0x1565
CMD_UPLOAD_MISSION_PROGRESS_PROTO = 0x1568
CMD_GET_COMPLETED_MISSION_PROTO = 0x1569
CMD_GET_MISSION_REWARD_BULK_PROTO = 0x1575
CMD_REGISTER_BN_ID = 0xB006
CMD_UNREGISTER_BN_ID = 0xB007
CMD_HAS_BN_ID = 0xB011

# Worldwide ROM constants
# Live-verified from IL2CPP ClientRequest + GetShopItemListProto (0x151A):
#   kRomType = 2 (CreateUser / LoginUser)
#   kLoginAPISnsIdLoginRomRegion = 0 (RegisterBnId / UnregisterBnId / HasBnId / RequestUserInfoWithSnsId)
#   GetPlatformCode: 1 = Android, 2 = iOS, 3 = Android HPE (0 and 4 rejected with status=22002)
ROM_TYPE_WW = 2
ROM_REGION_WW = 0

PLATFORM_ANDROID = 1
PLATFORM_IOS = 2
PLATFORM_ANDROID_HPE = 3
VALID_PLATFORMS = ("android", "ios")
PLATFORM_IDS: dict[str, int] = {
    "android": PLATFORM_ANDROID,
    "ios": PLATFORM_IOS,
}


def normalize_platform(platform: str | None) -> str:
    """Normalize a user-supplied platform string to `'android'` or `'ios'`."""
    val = (platform or "android").strip().lower()
    if val in ("android", "and", "google", "1"):
        return "android"
    if val in ("ios", "iphone", "ipad", "apple", "2"):
        return "ios"
    raise ValueError(f"Unsupported platform {platform!r}: choose 'android' or 'ios'")


def resolve_platform_id(platform: str | int | None) -> int:
    """Convert `'android'`/`'ios'` (or raw numeric id) into Bandai's `platformId` byte."""
    if isinstance(platform, int):
        if platform in (PLATFORM_ANDROID, PLATFORM_IOS, PLATFORM_ANDROID_HPE):
            return platform
        raise ValueError(f"Unsupported numeric platform_id: {platform}")
    return PLATFORM_IDS[normalize_platform(platform)]


def platform_label(platform: str | None) -> str:
    return "iOS" if normalize_platform(platform) == "ios" else "Android"

# SnsType enum (Scream.Login.Api.SnsType)
SNS_FACEBOOK = 0
SNS_TWITTER = 1
SNS_GOOGLE = 2
SNS_BNID = 3
SNS_APPLE = 4
SNS_GPGS = 5

# Free Tutorial Summon (0 CC — the ONLY gasha allowed by default)
TUTORIAL_FREE_GASHA_ID = 101

# Live-verified Equipment slot1AbilityLamp values (APIProto.EquipmentInfo f5)
EQUIPMENT_LAMP_FIXED = 1   # Special/unique fixed-roll equipment (NEVER sell)
EQUIPMENT_LAMP_GREEN = 2   # Low-roll green slot 1 (raw junk drop)
EQUIPMENT_LAMP_YELLOW = 3  # High-roll yellow/gold slot 1 (NEVER sell)
EQUIPMENT_LAMP_RED = 4     # Near-max red slot 1 (NEVER sell)

# Standard GetItemsProto categories (lean 6-category default)
#   3=Z-Power (f1), 29=Awakening Z-Power (f14), 51=Supports (f29),
#   103=Char Levels (f20), 1000=Values (f15), 1001=Parties (f21).
# Skipping Equipment (7), Souls, Titles, Avatars, Sleeves, etc. prevents huge
# veteran-account payloads from hitting pagination caps and speeds up login.
DEFAULT_ITEM_CATEGORIES = (3, 29, 51, 103, 1000, 1001)


class CodebookError(RuntimeError):
    """Raised on wire-protocol errors or non-zero server status codes."""

    def __init__(self, message: str, *, cmd_id: int | None = None, status: int | None = None):
        super().__init__(message)
        self.cmd_id = cmd_id
        self.status = status


class ApiVersionMismatchError(CodebookError):
    """Raised when Bandai's LoginServer rejects the configured API_VERSION (status=501)."""

    def __init__(self, tried_version: int, *, status: int = LOGIN_STATUS_API_VERSION_UNMATCHED):
        self.tried_version = tried_version
        super().__init__(
            f"Game update detected: API version {tried_version} is outdated (status={status}). "
            "Run `frown check-version --save` to detect the new version or `frown set-version <N>`.",
            cmd_id=CMD_LOGIN_REQUEST_LOGIN,
            status=status,
        )


class TransferCooldownError(CodebookError):
    """Raised when Bandai reports an active 24-hour data transfer cooldown (remainingTime >= 1)."""

    def __init__(self, *, player_id: str = "", player_name: str = "", remaining_time: int = 1):
        self.player_id = player_id
        self.player_name = player_name
        self.remaining_time = int(remaining_time)
        who = f"'{player_name}' (ID {player_id})" if player_name or player_id else "this account"
        super().__init__(
            f"Data transfer cooldown is active for {who} — Bandai only allows one data transfer every 24 hours. "
            "Wait until 24 hours have passed since the last transfer and try again.",
            cmd_id=CMD_LOGIN_REQUEST_USER_INFO_WITH_SNS,
            status=0,
        )


def calc_crc(data: bytes) -> int:
    """Codebook.Runtime.Packet.CalcCrc: bitwise-NOT of signed-byte sum (uint16)."""
    s = sum(b if b < 128 else b - 256 for b in data)
    return (~s) & 0xFFFF


def encode_vlong(n: int, *, encrypted: bool = False) -> bytes:
    """Encode Codebook VLong (6 bits in byte 0, bit 6 = enc/sign, 7 bits in tail, bit 7 = stop)."""
    if n < 0:
        raise ValueError(f"VLong must be non-negative, got {n}")
    enc_bit = 0x40 if encrypted else 0x00
    b0 = enc_bit | (n & 0x3F)
    n >>= 6
    if n == 0:
        return bytes([b0 | 0x80])
    out = bytearray([b0])
    while True:
        chunk = n & 0x7F
        n >>= 7
        if n == 0:
            out.append(chunk | 0x80)
            break
        out.append(chunk)
    return bytes(out)


def decode_vlong(buf: bytes, pos: int = 0) -> tuple[int, int]:
    """Decode Codebook VLong starting at `pos`. Returns `(value, next_pos)`."""
    if pos >= len(buf):
        raise ValueError("Truncated VLong")
    b0 = buf[pos]
    pos += 1
    val = b0 & 0x3F
    if b0 & 0x80:
        return val, pos
    shift = 6
    while True:
        if pos >= len(buf):
            raise ValueError("Truncated multi-byte VLong")
        b = buf[pos]
        pos += 1
        val |= (b & 0x7F) << shift
        shift += 7
        if b & 0x80:
            return val, pos


def encode_str(s: str) -> bytes:
    raw = s.encode("utf-8")
    return encode_vlong(len(raw)) + raw


def decode_str(buf: bytes, pos: int) -> tuple[str, int]:
    n, pos = decode_vlong(buf, pos)
    end = pos + n
    if end > len(buf):
        raise ValueError(f"Truncated string: need {n} bytes at {pos}, len={len(buf)}")
    return buf[pos:end].decode("utf-8", errors="replace"), end


def encode_bytes_list(raw: bytes) -> bytes:
    return encode_vlong(len(raw)) + raw


def decode_bytes_list(buf: bytes, pos: int) -> tuple[bytes, int]:
    n, pos = decode_vlong(buf, pos)
    end = pos + n
    if end > len(buf):
        raise ValueError(f"Truncated bytes list: need {n} bytes at {pos}, len={len(buf)}")
    return buf[pos:end], end


def frame_packet(body: bytes, *, encrypted: bool = False) -> bytes:
    return encode_vlong(len(body), encrypted=encrypted) + body + struct.pack("<H", calc_crc(body))


def _maybe_gunzip(raw: bytes) -> bytes:
    if len(raw) >= 2 and raw[0] == 0x1F and raw[1] == 0x8B:
        return gzip.decompress(raw)
    return raw


def parse_common(data: bytes, pos: int = 0) -> tuple[dict[str, Any], int]:
    """Parse Scream.Api.CommonResponse header (`_serverTime`, `_userDataVersion`, `_achievedMissionFlg`)."""
    server_time = struct.unpack_from("<Q", data, pos)[0]
    pos += 8
    cnt, pos = decode_vlong(data, pos)
    # Each UserDataVersion is (int16 category + int32 version) = 6 bytes
    pos += cnt * 6
    achieved = data[pos]
    pos += 1
    return {
        "serverTime": server_time,
        "udvCount": cnt,
        "achievedMissionFlg": achieved,
    }, pos


def _to_signed32(v: int) -> int:
    v &= 0xFFFFFFFF
    return v - 0x100000000 if v >= 0x80000000 else v


def _to_signed64(v: int) -> int:
    v &= 0xFFFFFFFFFFFFFFFF
    return v - 0x10000000000000000 if v >= 0x8000000000000000 else v


def _now_ms() -> int:
    return int(time.time() * 1000)


class CodebookSocket:
    """TLS-TCP transport for Codebook.Runtime RPCs."""

    def __init__(self, host: str, port: int = LOGIN_PORT, *, timeout: float = 20.0):
        self.host = host
        self.port = port
        self.timeout = timeout
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        raw = socket.create_connection((host, port), timeout=timeout)
        self.sock = ctx.wrap_socket(raw, server_hostname=host)
        self.sock.settimeout(timeout)
        self.seq = 0
        self._buf = bytearray()
        self.closed = False

    def close(self) -> None:
        self.closed = True
        try:
            self.sock.close()
        except Exception:
            pass

    def _recv_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self.sock.recv(16384)
            if not chunk:
                raise EOFError(f"Connection closed by {self.host}:{self.port}")
            self._buf.extend(chunk)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def recv_packet(self) -> bytes:
        b0 = self._recv_exact(1)[0]
        length = b0 & 0x3F
        shift = 6
        if not (b0 & 0x80):
            while True:
                b = self._recv_exact(1)[0]
                length |= (b & 0x7F) << shift
                shift += 7
                if b & 0x80:
                    break
        body = self._recv_exact(length)
        crc_wire = struct.unpack("<H", self._recv_exact(2))[0]
        crc_calc = calc_crc(body)
        if crc_wire != crc_calc:
            raise CodebookError(f"CRC mismatch: wire={crc_wire:#x} calc={crc_calc:#x}")
        return body

    def rpc(self, cmd_id: int, payload: bytes = b"") -> tuple[int, bytes]:
        """Send one RPC and return `(status, response_payload)`, auto-skipping CheckAlive pushes."""
        self.seq += 1
        sent_seq = self.seq
        body = struct.pack("<HQ", cmd_id & 0xFFFF, sent_seq) + payload
        self.sock.sendall(frame_packet(body))
        for _ in range(16):
            resp = self.recv_packet()
            if len(resp) < 12:
                raise CodebookError(f"Short response ({len(resp)} bytes) for cmd={cmd_id:#x}")
            r_cmd, r_seq, status = struct.unpack_from("<HQH", resp, 0)
            if r_cmd == CMD_CHECK_ALIVE and cmd_id != CMD_CHECK_ALIVE:
                # Server periodic heartbeat push — ignore and keep waiting for our reply
                continue
            if r_cmd != (cmd_id & 0xFFFF):
                raise CodebookError(
                    f"Unexpected cmd in response: got {r_cmd:#x}, expected {cmd_id:#x}",
                    cmd_id=r_cmd,
                    status=status,
                )
            return status, resp[12:]
        raise CodebookError(f"Too many heartbeats while waiting for cmd={cmd_id:#x}", cmd_id=cmd_id)


class LoginApiClient:
    """Client for Scream.Login.Api (`ul2ahv9ohheiyu3t.dblgnds.channel.or.jp:34210`)."""

    def __init__(
        self,
        host: str = LOGIN_HOST,
        port: int = LOGIN_PORT,
        *,
        timeout: float = 20.0,
        transport: Any | None = None,
    ):
        self.sock = transport if transport is not None else CodebookSocket(host, port, timeout=timeout)
        # Login server sequence starts at 1 in official client (first RPC gets seq=2 or 1)
        if hasattr(self.sock, "seq"):
            self.sock.seq = 1

    def close(self) -> None:
        self.sock.close()

    def __enter__(self) -> "LoginApiClient":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def send_capy_verification(self, encrypted: bytes, signature: bytes) -> int:
        if len(encrypted) != 256 or len(signature) != 256:
            raise ValueError(
                f"Capy verification expects 256-byte d and 256-byte s, got {len(encrypted)} and {len(signature)}"
            )
        st, _ = self.sock.rpc(CMD_LOGIN_SEND_CAPY_VERIFICATION, encrypted + signature)
        return st

    def request_login(
        self,
        guid_str: str,
        key_str: str,
        *,
        region: str = "EU",
        lang: str = "EN",
        api_version: int | None = None,
    ) -> dict[str, Any]:
        ver = get_configured_api_version() if api_version is None else int(api_version)
        payload = (
            uuid.UUID(guid_str).bytes_le
            + uuid.UUID(key_str).bytes_le
            + struct.pack("<H", ver)
            + encode_str(region)
            + encode_str(lang)
        )
        st, body = self.sock.rpc(CMD_LOGIN_REQUEST_LOGIN, payload)
        if st == LOGIN_STATUS_API_VERSION_UNMATCHED:
            raise ApiVersionMismatchError(ver, status=st)
        if st != 0:
            raise CodebookError(
                f"LoginAPI.RequestLogin failed with status={st}",
                cmd_id=CMD_LOGIN_REQUEST_LOGIN,
                status=st,
            )
        uid = struct.unpack_from("<Q", body, 0)[0]
        ip = body[8:12]
        port = struct.unpack_from("<I", body, 12)[0]
        token = body[16:32]
        host = f"{ip[0]}-{ip[1]}-{ip[2]}-{ip[3]}.dblgnds.channel.or.jp"
        return {
            "uid": uid,
            "host": host,
            "port": port,
            "token": token,
        }

    def request_user_info_with_sns(
        self,
        sns_type: int,
        token: str,
        token_secret: str = "",
        *,
        rom_region: int = ROM_REGION_WW,
    ) -> dict[str, Any]:
        """Step 1 of official Data Transfer: RequestUserInfoWithSnsId (0x0002).

        Verified against `RequestUserInfoWithSnsIdRequest.ToByteString` and
        `RequestUserInfoWithSnsIdResponse..ctor` in DBL v6.34.0 `libil2cpp.so`:
          Request:  uint8(romRegion=0) || uint8(snsT) || String1200(token) || String1200(tokenSecret)
          Response: uint8(_regionId) || String10(_playerId) || String10(_playerName) || int16_le(_remainingTime)
        """
        payload = (
            bytes([rom_region & 0xFF, sns_type & 0xFF])
            + encode_str(token)
            + encode_str(token_secret)
        )
        st, body = self.sock.rpc(CMD_LOGIN_REQUEST_USER_INFO_WITH_SNS, payload)
        if st != 0:
            raise CodebookError(
                f"LoginAPI.RequestUserInfoWithSnsId failed with status={st}",
                cmd_id=CMD_LOGIN_REQUEST_USER_INFO_WITH_SNS,
                status=st,
            )
        if not body:
            raise CodebookError(
                "Empty RequestUserInfoWithSnsIdResponse",
                cmd_id=CMD_LOGIN_REQUEST_USER_INFO_WITH_SNS,
                status=st,
            )
        region_id = body[0]
        pos = 1
        player_id, pos = decode_str(body, pos) if pos < len(body) else ("", pos)
        player_name, pos = decode_str(body, pos) if pos < len(body) else ("", pos)
        remaining_time = struct.unpack_from("<h", body, pos)[0] if pos + 2 <= len(body) else 0
        return {
            "regionId": region_id,
            "playerId": player_id,
            "playerName": player_name,
            "remainingTime": remaining_time,
        }

    def request_login_id(
        self,
        new_guid_str: str,
        new_key_str: str,
    ) -> dict[str, Any]:
        """Step 2 of official Data Transfer: RequestLoginId (0x0003) on the SAME open LoginAPI socket.

        Verified against `RequestLoginIdRequest.ToByteString` and `RequestLoginIdResponse..ctor`
        in DBL v6.34.0 `libil2cpp.so`:
          Request:  bytes16(newGuid.bytes_le) || bytes16(newKey.bytes_le)
          Response: uint64_le(_uid) || String2(_regionId) || String2(_languageId)
        """
        payload = uuid.UUID(new_guid_str).bytes_le + uuid.UUID(new_key_str).bytes_le
        st, body = self.sock.rpc(CMD_LOGIN_REQUEST_LOGIN_ID, payload)
        if st != 0:
            raise CodebookError(
                f"LoginAPI.RequestLoginId failed with status={st}",
                cmd_id=CMD_LOGIN_REQUEST_LOGIN_ID,
                status=st,
            )
        if len(body) < 8:
            raise CodebookError(
                f"Short RequestLoginIdResponse: {len(body)} bytes",
                cmd_id=CMD_LOGIN_REQUEST_LOGIN_ID,
                status=st,
            )
        uid = struct.unpack_from("<Q", body, 0)[0]
        pos = 8
        region, pos = decode_str(body, pos) if pos < len(body) else ("EU", pos)
        lang, pos = decode_str(body, pos) if pos < len(body) else ("EN", pos)
        return {
            "uid": uid,
            "region": region or "EU",
            "lang": lang or "EN",
        }

    def transfer_with_sns(
        self,
        sns_type: int,
        token: str,
        token_secret: str = "",
        *,
        rom_region: int = ROM_REGION_WW,
        new_guid: str | None = None,
        new_key: str | None = None,
    ) -> dict[str, Any]:
        """Complete official 2-step Data Transfer on one open LoginAPI connection:

        1. `RequestUserInfoWithSnsId (0x0002)` with `romRegion=0` (binds account to TCP session & previews metadata)
        2. Guard against Bandai's 24-hour transfer cooldown (`remainingTime >= 1`)
        3. `RequestLoginId (0x0003)` with freshly generated `(newGuid, newKey)` (rotates server credentials)
        """
        info = self.request_user_info_with_sns(
            sns_type,
            token,
            token_secret,
            rom_region=rom_region,
        )
        if info["remainingTime"] >= 1:
            raise TransferCooldownError(
                player_id=info["playerId"],
                player_name=info["playerName"],
                remaining_time=info["remainingTime"],
            )
        guid_str = str(uuid.UUID(new_guid)) if new_guid else str(uuid.uuid4())
        key_str = str(uuid.UUID(new_key)) if new_key else str(uuid.uuid4())
        res = self.request_login_id(guid_str, key_str)
        return {
            "guid": guid_str,
            "key": key_str,
            "uid": res["uid"],
            "region": res["region"],
            "lang": res["lang"],
            "regionId": info["regionId"],
            "playerId": info["playerId"],
            "playerName": info["playerName"],
        }

    @classmethod
    def probe_api_version(
        cls,
        guid_str: str,
        key_str: str,
        *,
        region: str = "EU",
        lang: str = "EN",
        start_version: int | None = None,
        max_ahead: int = 10,
        delay: float = 0.25,
        timeout: float = 15.0,
    ) -> dict[str, Any]:
        """Check if configured API_VERSION is accepted; if status=501, probe up to +max_ahead."""
        base = get_configured_api_version() if start_version is None else int(start_version)
        tried: list[int] = []
        for candidate in range(base, base + max_ahead + 1):
            tried.append(candidate)
            with cls(timeout=timeout) as login:
                try:
                    ep = login.request_login(
                        guid_str,
                        key_str,
                        region=region,
                        lang=lang,
                        api_version=candidate,
                    )
                    return {
                        "ok": True,
                        "current": base,
                        "detected": candidate,
                        "changed": candidate != base,
                        "uid": ep["uid"],
                        "tried": tried,
                    }
                except ApiVersionMismatchError:
                    if delay > 0 and candidate < base + max_ahead:
                        time.sleep(delay)
                    continue
        return {
            "ok": False,
            "current": base,
            "detected": None,
            "changed": False,
            "tried": tried,
        }


class HeadlessApiClient:
    """High-level pure-Python client for DBL Game Server (`Scream.Api.API`)."""

    def __init__(
        self,
        host: str,
        port: int,
        *,
        uid: int = 0,
        timeout: float = 25.0,
        transport: Any | None = None,
    ):
        self.host = host
        self.port = port
        self.uid = uid
        self.sock = transport if transport is not None else CodebookSocket(host, port, timeout=timeout)
        self._refreshing_version = False

    def _rpc(self, cmd_id: int, payload: bytes = b"") -> tuple[int, bytes]:
        """Send a game RPC; auto-refresh ResourceVersion via CheckNewDay once on 32752/32753."""
        st, body = self.sock.rpc(cmd_id, payload)
        if (
            st in VERSION_UP_STATUSES
            and not self._refreshing_version
            and cmd_id not in (CMD_HELLO, CMD_CREATE_USER, CMD_LOGIN_USER, CMD_GET_VERSION, CMD_CHECK_NEW_DAY)
        ):
            self._refreshing_version = True
            try:
                self.check_new_day_info()
            finally:
                self._refreshing_version = False
            st, body = self.sock.rpc(cmd_id, payload)
        return st, body

    def close(self) -> None:
        self.sock.close()

    def __enter__(self) -> "HeadlessApiClient":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    @classmethod
    def connect_existing(
        cls,
        guid: str,
        key: str,
        *,
        region: str = "EU",
        lang: str = "EN",
        platform_id: int = PLATFORM_ANDROID,
        platform_user_id: str = "0000000000000000",
        country: str = "US",
        currency: str = "USD",
        api_version: int | None = None,
        auto_update_version: bool = True,
        timeout: float = 25.0,
    ) -> "HeadlessApiClient":
        """Authenticate an existing account via LoginServer -> GameServer (Hello + LoginUser).

        When `api_version` is not explicitly pinned and Bandai returns status=501
        (APIVersionUnmatched), automatically probes +1..+10, persists the new
        version to `data/api/version.json`, and completes login seamlessly.
        """
        try:
            with LoginApiClient(timeout=timeout) as login:
                ep = login.request_login(guid, key, region=region, lang=lang, api_version=api_version)
        except ApiVersionMismatchError:
            if not auto_update_version or api_version is not None:
                raise
            probe = LoginApiClient.probe_api_version(
                guid,
                key,
                region=region,
                lang=lang,
                start_version=get_configured_api_version() + 1,
                max_ahead=10,
                timeout=timeout,
            )
            if not probe.get("ok") or not probe.get("detected"):
                raise
            new_ver = int(probe["detected"])
            save_api_version(new_ver)
            with LoginApiClient(timeout=timeout) as login:
                ep = login.request_login(guid, key, region=region, lang=lang, api_version=new_ver)
        api = cls(ep["host"], ep["port"], uid=ep["uid"], timeout=timeout)
        try:
            api.hello(ep["token"])
            api.login_user(
                platform_id=platform_id,
                platform_user_id=platform_user_id,
                country=country,
                currency=currency,
            )
            return api
        except Exception:
            api.close()
            raise

    @classmethod
    def connect_and_create(
        cls,
        guid: str,
        key: str,
        capy_d: bytes,
        capy_s: bytes,
        *,
        region: str = "EU",
        lang: str = "EN",
        platform_id: int = PLATFORM_ANDROID,
        platform_user_id: str,
        country: str = "US",
        currency: str = "USD",
        api_version: int | None = None,
        timeout: float = 25.0,
    ) -> "HeadlessApiClient":
        """Create a brand-new account using user-solved Capy `(d, s)`:
        SendCapyVerification -> RequestLogin -> Hello -> CreateUser."""
        with LoginApiClient(timeout=timeout) as login:
            st = login.send_capy_verification(capy_d, capy_s)
            if st != 0:
                raise CodebookError(
                    f"LoginAPI.SendCapyVerification failed with status={st}",
                    cmd_id=CMD_LOGIN_SEND_CAPY_VERIFICATION,
                    status=st,
                )
            ep = login.request_login(guid, key, region=region, lang=lang, api_version=api_version)
        api = cls(ep["host"], ep["port"], uid=ep["uid"], timeout=timeout)
        try:
            api.hello(ep["token"])
            api.create_user(
                platform_id=platform_id,
                platform_user_id=platform_user_id,
                country=country,
                currency=currency,
            )
            return api
        except Exception:
            api.close()
            raise

    # ------------------------------------------------------------------ session / auth RPCs

    def hello(self, token: bytes) -> dict[str, Any]:
        st, body = self.sock.rpc(CMD_HELLO, token)
        if st != 0:
            raise CodebookError(f"API.Hello failed with status={st}", cmd_id=CMD_HELLO, status=st)
        return {"status": st, "len": len(body)}

    def create_user(
        self,
        *,
        rom_type: int = 2,
        platform_id: int = 1,
        platform_user_id: str,
        country: str = "US",
        currency: str = "USD",
        ad_id: str = "",
        nonce: int | None = None,
    ) -> dict[str, Any]:
        payload = (
            bytes([rom_type & 0xFF, platform_id & 0xFF])
            + encode_str(platform_user_id)
            + encode_str(country)
            + encode_str(currency)
            + encode_str(ad_id)
            + struct.pack("<q", nonce if nonce is not None else _now_ms())
        )
        st, body = self.sock.rpc(CMD_CREATE_USER, payload)
        if st != 0:
            raise CodebookError(f"API.CreateUser failed with status={st}", cmd_id=CMD_CREATE_USER, status=st)
        common, _ = parse_common(body, 0) if len(body) >= 10 else ({}, 0)
        return {"status": st, "common": common}

    def login_user(
        self,
        *,
        rom_type: int = 2,
        platform_id: int = 1,
        platform_user_id: str = "0000000000000000",
        country: str = "US",
        currency: str = "USD",
        ad_id: str = "",
    ) -> dict[str, Any]:
        payload = (
            bytes([rom_type & 0xFF, platform_id & 0xFF])
            + encode_str(platform_user_id)
            + encode_str(country)
            + encode_str(currency)
            + encode_str(ad_id)
        )
        st, body = self.sock.rpc(CMD_LOGIN_USER, payload)
        if st != 0:
            raise CodebookError(f"API.LoginUser failed with status={st}", cmd_id=CMD_LOGIN_USER, status=st)
        common, _ = parse_common(body, 0) if len(body) >= 10 else ({}, 0)
        return {"status": st, "common": common}

    def get_user_code(self) -> dict[str, Any]:
        st, body = self.sock.rpc(CMD_GET_USER_CODE, b"")
        if st != 0:
            raise CodebookError(f"GetUserCode failed status={st}", cmd_id=CMD_GET_USER_CODE, status=st)
        common, pos = parse_common(body, 0)
        player_id, pos = decode_str(body, pos) if pos < len(body) else ("", pos)
        friend_code, pos = decode_str(body, pos) if pos < len(body) else ("", pos)
        return {"status": st, "playerId": player_id, "friendCode": friend_code, "common": common}

    def set_options(self, option_flag: int = 1, *, nonce: int | None = None) -> int:
        payload = bytes([option_flag & 0xFF]) + struct.pack("<q", nonce if nonce is not None else _now_ms())
        st, _ = self.sock.rpc(CMD_SET_OPTIONS, payload)
        return st

    def get_version_info(self) -> dict[str, int]:
        """Call GetVersion (0x1001) and return live `(master, asset, android_rom, ios_rom)` versions."""
        st, body = self.sock.rpc(CMD_GET_VERSION, b"")
        master = asset = android_rom = ios_rom = 0
        if st == 0 and len(body) >= 10:
            _common, pos = parse_common(body, 0)
            if pos + 16 <= len(body):
                master, asset, android_rom, ios_rom = struct.unpack_from("<iiii", body, pos)
            elif pos + 12 <= len(body):
                master, asset, android_rom = struct.unpack_from("<iii", body, pos)
                ios_rom = android_rom
        return {
            "status": st,
            "master": master,
            "asset": asset,
            "android_rom": android_rom,
            "ios_rom": ios_rom,
            "sound": android_rom,  # legacy key alias
        }

    def get_version(self) -> int:
        return int(self.get_version_info()["status"])

    def set_value(self, key: str, value: str, *, nonce: int | None = None) -> dict[str, Any]:
        payload = encode_str(key) + encode_str(value) + struct.pack("<q", nonce if nonce is not None else _now_ms())
        st, body = self.sock.rpc(CMD_SET_VALUE, payload)
        if st != 0:
            raise CodebookError(f"SetValue({key!r}) failed status={st}", cmd_id=CMD_SET_VALUE, status=st)
        common, _ = parse_common(body, 0) if len(body) >= 10 else ({}, 0)
        return {"status": st, "common": common}

    def set_value_reserved(self, pairs: list[tuple[str, str]]) -> dict[str, Any]:
        payload = encode_vlong(len(pairs)) + b"".join(encode_str(k) + encode_str(v) for k, v in pairs)
        st, body = self.sock.rpc(CMD_SET_VALUE_RESERVED, payload)
        if st != 0:
            raise CodebookError(f"SetValueReserved failed status={st}", cmd_id=CMD_SET_VALUE_RESERVED, status=st)
        common, _ = parse_common(body, 0) if len(body) >= 10 else ({}, 0)
        return {"status": st, "common": common}

    def update_user_name(self, name: str, *, nonce: int | None = None) -> dict[str, Any]:
        name = name[:10]
        payload = encode_str(name) + struct.pack("<q", nonce if nonce is not None else _now_ms())
        st, body = self._rpc(CMD_UPDATE_USER_NAME, payload)
        if st != 0:
            raise CodebookError(f"UpdateUserName({name!r}) failed status={st}", cmd_id=CMD_UPDATE_USER_NAME, status=st)
        common, _ = parse_common(body, 0) if len(body) >= 10 else ({}, 0)
        return {"status": st, "common": common}

    def check_new_day_info(
        self,
        *,
        nonce: int | None = None,
        resource_version: tuple[int, int, int, int] | None = None,
    ) -> dict[str, Any]:
        """Run CheckNewDay (0x1011) with live ResourceVersion from GetVersion (0x1001)."""
        if resource_version is None:
            ver = self.get_version_info()
            resource_version = (ver["master"], ver["asset"], ver["android_rom"], ver["ios_rom"])
        master, asset, android_rom, ios_rom = resource_version
        payload = struct.pack(
            "<qiiii",
            nonce if nonce is not None else _now_ms(),
            int(master),
            int(asset),
            int(android_rom),
            int(ios_rom),
        )
        st, body = self.sock.rpc(CMD_CHECK_NEW_DAY, payload)
        if st != 0:
            return {"ok": False, "status": st, "newDay": False, "totalLoginCount": 0, "continuousLoginCount": 0}
        common, pos = parse_common(body, 0) if len(body) >= 10 else ({}, 0)
        new_day = False
        total_cnt = 0
        cont_cnt = 0
        if pos + 9 <= len(body):
            nd, total_cnt, cont_cnt = struct.unpack_from("<Bii", body, pos)
            new_day = bool(nd)
        return {
            "ok": True,
            "status": 0,
            "newDay": new_day,
            "totalLoginCount": total_cnt,
            "continuousLoginCount": cont_cnt,
            "common": common,
        }

    def check_new_day(self, *, nonce: int | None = None) -> int:
        return int(self.check_new_day_info(nonce=nonce)["status"])

    def has_bnid(self, code: str, *, rom_region: int = ROM_REGION_WW) -> dict[str, Any]:
        """Check whether a Bandai Namco ID OAuth code is already linked (HasBnId 0xB011)."""
        payload = bytes([rom_region & 0xFF]) + encode_str(code)
        st, body = self._rpc(CMD_HAS_BN_ID, payload)
        if st != 0:
            raise CodebookError(f"HasBnId failed status={st}", cmd_id=CMD_HAS_BN_ID, status=st)
        common, pos = parse_common(body, 0) if len(body) >= 10 else ({}, 0)
        has_reg = bool(body[pos]) if pos < len(body) else False
        has_same = bool(body[pos + 1]) if pos + 1 < len(body) else False
        return {
            "ok": True,
            "status": 0,
            "hasRegister": has_reg,
            "hasSameAccount": has_same,
            "common": common,
        }

    def register_bnid(self, code: str, *, rom_region: int = ROM_REGION_WW) -> dict[str, Any]:
        """Link the currently logged-in account to a Bandai Namco ID (RegisterBnId 0xB006)."""
        payload = bytes([rom_region & 0xFF]) + encode_str(code)
        st, body = self._rpc(CMD_REGISTER_BN_ID, payload)
        if st != 0:
            raise CodebookError(f"RegisterBnId failed status={st}", cmd_id=CMD_REGISTER_BN_ID, status=st)
        common, _ = parse_common(body, 0) if len(body) >= 10 else ({}, 0)
        return {"ok": True, "status": 0, "common": common}

    def unregister_bnid(self, *, rom_region: int = ROM_REGION_WW) -> dict[str, Any]:
        """Unlink Bandai Namco ID from the currently logged-in account (UnregisterBnId 0xB007)."""
        payload = bytes([rom_region & 0xFF])
        st, body = self._rpc(CMD_UNREGISTER_BN_ID, payload)
        if st != 0:
            raise CodebookError(f"UnregisterBnId failed status={st}", cmd_id=CMD_UNREGISTER_BN_ID, status=st)
        common, _ = parse_common(body, 0) if len(body) >= 10 else ({}, 0)
        return {"ok": True, "status": 0, "common": common}

    # ------------------------------------------------------------------ state inspection RPCs

    def get_home_info(self) -> dict[str, Any]:
        st, body = self._rpc(CMD_GET_HOME_INFO, b"")
        if st != 0:
            raise CodebookError(f"GetHomeInfo failed status={st}", cmd_id=CMD_GET_HOME_INFO, status=st)
        common, pos = parse_common(body, 0)
        player_id, pos = decode_str(body, pos)
        player_name, pos = decode_str(body, pos)
        sparking_point, zlv = struct.unpack_from("<qi", body, pos)
        pos += 12
        cur_stamina, max_stamina, heal_interval, next_heal, cur_subtank, heal_cnt, max_heal_cnt = struct.unpack_from(
            "<hhhqihh", body, pos
        )
        return {
            "status": st,
            "playerId": player_id,
            "playerName": player_name,
            "sparkingPoint": sparking_point,
            "zlv": zlv,
            "stamina": cur_stamina,
            "maxStamina": max_stamina,
            "subtank": cur_subtank,
            "common": common,
        }

    def get_user_item_and_point(self, *, max_pages: int = 100) -> dict[str, Any]:
        """Fetch and decode ALL pages of GetUserItemAndPointProto (0x1033)."""
        chunks: list[bytes] = []
        common: dict[str, Any] = {}
        page = 1
        last_page = 1
        while page <= last_page and page <= max_pages:
            st, body = self._rpc(CMD_GET_USER_ITEM_AND_POINT_PROTO, struct.pack("<i", page))
            if st != 0:
                raise CodebookError(
                    f"GetUserItemAndPointProto(page={page}) failed status={st}",
                    cmd_id=CMD_GET_USER_ITEM_AND_POINT_PROTO,
                    status=st,
                )
            common, pos = parse_common(body, 0)
            _page, _page_size, last_page = struct.unpack_from("<iii", body, pos)
            pos += 12
            chunk, _ = decode_bytes_list(body, pos)
            chunks.append(chunk)
            page += 1
        raw = _maybe_gunzip(b"".join(chunks)) if chunks else b""
        zeni = 0
        paid_cc = 0
        free_cc = 0
        skip_tickets = 0
        rare_medals = 0
        for fn, wt, val in _proto_fields(raw):
            if fn == 1 and wt == 0:
                zeni = int(val)
            elif fn == 2 and wt == 2:
                for sf, sw, sv in _proto_fields(val):
                    if sf == 1 and sw == 0:
                        paid_cc = int(sv)
                    elif sf == 2 and sw == 0:
                        free_cc = int(sv)
            elif fn == 3 and wt == 2:
                # _skipticket submessage: f1=type (0=standard skip ticket), f2=count
                st_type = st_cnt = None
                for sf, sw, sv in _proto_fields(val):
                    if sf == 1 and sw == 0:
                        st_type = int(sv)
                    elif sf == 2 and sw == 0:
                        st_cnt = int(sv)
                if st_type == 0 and st_cnt is not None:
                    skip_tickets = st_cnt
            elif fn == 4 and wt == 2:
                it_type = it_id = it_cnt = None
                for sf, sw, sv in _proto_fields(val):
                    if sf == 1 and sw == 0:
                        it_type = int(sv)
                    elif sf == 2 and sw == 0:
                        it_id = int(sv)
                    elif sf == 3 and sw == 0:
                        it_cnt = int(sv)
                if it_type == 8 and it_id == 0 and it_cnt is not None:
                    rare_medals = it_cnt
        return {
            "status": 0,
            "zeni": zeni,
            "paidCC": paid_cc,
            "freeCC": free_cc,
            "cc": paid_cc + free_cc,
            "skipTickets": skip_tickets,
            "rareMedals": rare_medals,
            "common": common,
        }

    def get_items_state(
        self,
        *,
        categories: tuple[int, ...] = DEFAULT_ITEM_CATEGORIES,
        value_keys: tuple[str, ...] = (
            "tutorial_first",
            "introduction_end_flag",
            "tutorial_end_flag",
            "tutorial_end_flag1",
        ),
        max_pages: int = 100,
    ) -> dict[str, Any]:
        """Fetch live owned characters, Party 1 members/support, owned supports, and key-values."""
        owned_chars: list[int] = []
        char_zpower: dict[int, int] = {}
        char_awaken_zpower: dict[int, int] = {}
        char_level: dict[int, int] = {}
        owned_supports: list[int] = []
        values: dict[str, str] = {}
        parties: dict[int, dict[str, Any]] = {}
        equipped_equip_ids: set[int] = set()
        active_party_id = 0

        chunks: list[bytes] = []
        page = 1
        last_page = 1
        while page <= last_page and page <= max_pages:
            payload = (
                encode_vlong(len(categories))
                + b"".join(struct.pack("<i", c) for c in categories)
                + encode_vlong(len(value_keys))
                + b"".join(encode_str(k) for k in value_keys)
                + struct.pack("<i", page)
            )
            st, body = self._rpc(CMD_GET_ITEMS_PROTO, payload)
            if st != 0:
                raise CodebookError(f"GetItemsProto(page={page}) failed status={st}", cmd_id=CMD_GET_ITEMS_PROTO, status=st)
            _common, pos = parse_common(body, 0)
            _p, _ps, last_page = struct.unpack_from("<iii", body, pos)
            pos += 12
            chunk, _ = decode_bytes_list(body, pos)
            chunks.append(chunk)
            page += 1

        raw = _maybe_gunzip(b"".join(chunks))
        if raw:
            for fn, wt, val in _proto_fields(raw):
                if fn == 1 and wt == 2:
                    # Character Z-Power entry: f1=charId, f2=zPower (unlock requires >= 100 Z-Power)
                    cid = zpow = None
                    for sf, sw, sv in _proto_fields(val):
                        if sf == 1 and sw == 0:
                            cid = _to_signed32(int(sv))
                        elif sf == 2 and sw == 0:
                            zpow = int(sv)
                    if cid is not None and cid >= 0:
                        if zpow is not None:
                            char_zpower[cid] = zpow
                        if (zpow is None or zpow >= 100) and cid not in owned_chars:
                            owned_chars.append(cid)
                elif fn == 14 and wt == 2:
                    # Awakening Z-Power entry: f1=charId, f2=awakeningZPower (Zenkai I..VII requires 7* >= 3000 Z-Power)
                    cid = azp = None
                    for sf, sw, sv in _proto_fields(val):
                        if sf == 1 and sw == 0:
                            cid = _to_signed32(int(sv))
                        elif sf == 2 and sw == 0:
                            azp = int(sv)
                    if cid is not None and cid >= 0 and azp is not None and azp > 0:
                        char_awaken_zpower[cid] = azp
                elif fn == 20 and wt == 2:
                    # Character status entry: f1=charId, f2=exp, f3=level
                    cid = lvl = None
                    for sf, sw, sv in _proto_fields(val):
                        if sf == 1 and sw == 0:
                            cid = _to_signed32(int(sv))
                        elif sf == 3 and sw == 0:
                            lvl = int(sv)
                    if cid is not None and cid >= 0 and lvl is not None:
                        char_level[cid] = lvl
                elif fn == 15 and wt == 2:
                    # Key-Value store
                    vk = vv = None
                    for sf, sw, sv in _proto_fields(val):
                        if sf == 1 and sw == 2:
                            vk = sv.decode("utf-8", errors="replace")
                        elif sf == 2 and sw == 2:
                            vv = sv.decode("utf-8", errors="replace")
                    if vk is not None:
                        values[vk] = vv or ""
                elif fn == 21 and wt == 2:
                    # Party list wrapper: f1=activePartyId, repeated f2=PartyInfo proto
                    for sf, sw, sv in _proto_fields(val):
                        if sf == 1 and sw == 0:
                            active_party_id = int(sv)
                        elif sf == 2 and sw == 2:
                            pid = 0
                            pname = ""
                            slots: dict[int, int] = {}
                            supports: dict[int, int] = {}
                            for pf, pw, pv in _proto_fields(sv):
                                if pf == 1 and pw == 0:
                                    pid = int(pv)
                                elif pf == 2 and pw == 2:
                                    pname = pv.decode("utf-8", errors="replace")
                                elif pf == 3 and pw == 2:
                                    c_id = -1
                                    sl = 0
                                    for cf, cw, cv in _proto_fields(pv):
                                        if cf == 1 and cw == 0:
                                            c_id = _to_signed32(int(cv))
                                        elif cf == 2 and cw == 0:
                                            sl = int(cv)
                                        elif cf == 3 and cw == 0:
                                            eq_ins = _to_signed64(int(cv))
                                            if eq_ins >= 0:
                                                equipped_equip_ids.add(eq_ins)
                                        elif cf == 3 and cw == 2 and isinstance(cv, (bytes, bytearray)):
                                            # Packed repeated int64 equipment instance IDs
                                            ep = 0
                                            eb = bytes(cv)
                                            while ep < len(eb):
                                                ev_val = 0
                                                esh = 0
                                                while ep < len(eb):
                                                    eb0 = eb[ep]
                                                    ep += 1
                                                    ev_val |= (eb0 & 0x7F) << esh
                                                    esh += 7
                                                    if not (eb0 & 0x80):
                                                        break
                                                eq_ins = _to_signed64(ev_val)
                                                if eq_ins >= 0:
                                                    equipped_equip_ids.add(eq_ins)
                                    if 1 <= sl <= 6:
                                        slots[sl] = c_id
                                elif pf == 5 and pw == 2:
                                    s_id = -1
                                    sl = 0
                                    for cf, cw, cv in _proto_fields(pv):
                                        if cf == 1 and cw == 0:
                                            s_id = _to_signed32(int(cv))
                                        elif cf == 2 and cw == 0:
                                            sl = int(cv)
                                    if 1 <= sl <= 6:
                                        supports[sl] = s_id
                            parties[pid] = {
                                "partyId": pid,
                                "partyName": pname,
                                "members": [slots.get(i, -1) for i in range(1, 7)],
                                "supports": [supports.get(i, -1) for i in range(1, 7)],
                            }
                elif fn == 29 and wt == 2:
                    # Owned supporter list: f1=supportId
                    for sf, sw, sv in _proto_fields(val):
                        if sf == 1 and sw == 0:
                            sid = _to_signed32(int(sv))
                            if sid >= 0 and sid not in owned_supports:
                                owned_supports.append(sid)

        party = parties.get(active_party_id) or parties.get(0)
        if party is None or not any(m >= 0 for m in (party.get("members") or [])):
            # Active preset is empty or missing — pick the first non-empty saved party (prefer Party 1-7)
            non_empty = [
                p for _, p in sorted(parties.items(), key=lambda kv: (0 if 0 <= kv[0] <= 6 else 1, kv[0]))
                if any(m >= 0 for m in (p.get("members") or []))
            ]
            if non_empty:
                party = non_empty[0]
        if party is None:
            party = {
                "partyId": 0,
                "partyName": "Party1",
                "members": [9000, -1, -1, -1, -1, -1],
                "supports": [-1, -1, -1, -1, -1, -1],
            }
        active_support = next((s for s in party.get("supports", []) if s >= 0), -1)
        char_zenkai = {
            cid: min(7, azp // 1000)
            for cid, azp in char_awaken_zpower.items()
            if azp >= 1000 and char_zpower.get(cid, 0) >= 3000
        }
        return {
            "activePartyId": party["partyId"],
            "partyMembers": party["members"],
            "partySupport": active_support,
            "parties": parties,
            "equippedEquipIds": equipped_equip_ids,
            "ownedChars": owned_chars,
            "charZPower": char_zpower,
            "charZenkai": char_zenkai,
            "charLevel": char_level,
            "ownedSupports": owned_supports,
            "values": values,
        }

    def get_equipment_inventory(self, *, max_pages: int = 100) -> list[dict[str, Any]]:
        """On-demand fetch of user Equipment inventory (`GetItemsProto` category=7).

        Not requested during regular logins to keep veteran startup fast; called only
        when Bandai returns `status=11150` (Equipment inventory full).
        """
        chunks: list[bytes] = []
        page = 1
        last_page = 1
        while page <= last_page and page <= max_pages:
            payload = encode_vlong(1) + struct.pack("<i", 7) + encode_vlong(0) + struct.pack("<i", page)
            st, body = self._rpc(CMD_GET_ITEMS_PROTO, payload)
            if st != 0:
                raise CodebookError(
                    f"GetItemsProto(cat=7, page={page}) failed status={st}",
                    cmd_id=CMD_GET_ITEMS_PROTO,
                    status=st,
                )
            _common, pos = parse_common(body, 0)
            _p, _ps, last_page = struct.unpack_from("<iii", body, pos)
            pos += 12
            chunk, _ = decode_bytes_list(body, pos)
            chunks.append(chunk)
            page += 1

        raw = _maybe_gunzip(b"".join(chunks)) if chunks else b""
        equips: list[dict[str, Any]] = []
        for fn, wt, val in _proto_fields(raw):
            if fn != 4 or wt != 2:
                continue
            sub = {sf: int(sv) for sf, sw, sv in _proto_fields(val) if sw == 0}
            ins_id = _to_signed64(sub.get(1, -1))
            if ins_id < 0:
                continue
            equips.append(
                {
                    "insId": ins_id,
                    "equipmentId": _to_signed32(sub.get(2, -1)),
                    "lockFlag": int(sub.get(3, 0)),
                    "slot1AbilityId": _to_signed32(sub.get(4, -1)),
                    "slot1Lamp": int(sub.get(5, 0)),
                    "slot1Effect1": _to_signed32(sub.get(6, 0)),
                    "slot2AbilityId": _to_signed32(sub.get(11, -1)),
                    "slot3AbilityId": _to_signed32(sub.get(18, -1)),
                    "frameType": int(sub.get(25, 0)),
                    "unlockedOnce": int(sub.get(26, 0)),
                    "resetOnce": int(sub.get(27, 0)),
                    "upgradedOnce": int(sub.get(28, 0)),
                }
            )
        return equips

    def sell_equipment(
        self,
        equipment_ins_ids: list[int],
        *,
        nonce: int | None = None,
    ) -> dict[str, Any]:
        """Sell equipment instance IDs via SellEquipmentRequest (0x1308 / cmdId=4872)."""
        ids = [int(i) for i in equipment_ins_ids if int(i) >= 0]
        if not ids:
            return {"ok": True, "status": 0, "sold": 0, "common": {}}
        payload = (
            encode_vlong(len(ids))
            + b"".join(struct.pack("<q", i) for i in ids)
            + struct.pack("<q", nonce if nonce is not None else _now_ms())
        )
        st, body = self._rpc(CMD_SELL_EQUIPMENT, payload)
        common, _ = parse_common(body, 0) if (st == 0 and len(body) >= 10) else ({}, 0)
        return {
            "ok": st == 0,
            "status": st,
            "sold": len(ids) if st == 0 else 0,
            "common": common,
        }

    # ------------------------------------------------------------------ story & battle RPCs

    def get_story_mode_status(self, *, max_pages: int = 100) -> dict[int, dict[str, Any]]:
        """Fetch and decode ALL pages of GetStoryModeStatusProto (0x1178).

        The server gzip-compresses the full protobuf stream once and slices the
        compressed bytes across pages `1..lastPage`, so we concatenate chunks
        before decompressing.
        """
        chunks: list[bytes] = []
        page = 1
        last_page = 1
        while page <= last_page and page <= max_pages:
            st, body = self._rpc(CMD_GET_STORY_MODE_STATUS_PROTO, struct.pack("<i", page))
            if st != 0:
                raise CodebookError(
                    f"GetStoryModeStatusProto(page={page}) failed status={st}",
                    cmd_id=CMD_GET_STORY_MODE_STATUS_PROTO,
                    status=st,
                )
            _common, pos = parse_common(body, 0)
            _p, _ps, last_page = struct.unpack_from("<iii", body, pos)
            pos += 12
            chunk, _ = decode_bytes_list(body, pos)
            chunks.append(chunk)
            page += 1
        raw = _maybe_gunzip(b"".join(chunks))
        return decode_story_mode_status(raw) if raw else {}

    def get_story_info(self, story_type: int = 2, *, max_pages: int = 100) -> list[dict[str, Any]]:
        """Query GetStoryInfoProto (0x117A) for live active stories/events (`story_type=2` = Events)."""
        chunks: list[bytes] = []
        page = 1
        last_page = 1
        while page <= last_page and page <= max_pages:
            st, body = self._rpc(CMD_GET_STORY_INFO_PROTO, struct.pack("<Bi", int(story_type) & 0xFF, page))
            if st != 0:
                if page == 1:
                    raise CodebookError(
                        f"GetStoryInfoProto(type={story_type}) failed status={st}",
                        cmd_id=CMD_GET_STORY_INFO_PROTO,
                        status=st,
                    )
                break
            _common, pos = parse_common(body, 0)
            _p, _ps, last_page = struct.unpack_from("<iii", body, pos)
            pos += 12
            chunk, _ = decode_bytes_list(body, pos)
            chunks.append(chunk)
            page += 1
        raw = _maybe_gunzip(b"".join(chunks)) if chunks else b""
        out: list[dict[str, Any]] = []
        for _fnum, wt, val in _proto_fields(raw):
            if wt != 2:
                continue
            sub = {sf: sv for sf, _swt, sv in _proto_fields(val)}
            out.append(
                {
                    "storyType": int(sub.get(1, story_type)),
                    "id": int(sub.get(2, -1)),
                    "unlockStatus": int(sub.get(3, 0)),
                    "playTicketFlg": int(sub.get(4, 0)),
                }
            )
        return out

    def play_story_battle(
        self,
        story_id: int,
        *,
        party_id: int = 0,
        members: list[int] | tuple[int, ...] = (9000, -1, -1, -1, -1, -1),
        support_leader_id: int = -1,
        use_skip_ticket: int = 0,
        simple_battle: int = 0,
        nonce: int | None = None,
    ) -> dict[str, Any]:
        m = (list(members) + [-1] * 6)[:6]
        payload = struct.pack(
            "<iBiiiiiiiiiq",
            int(story_id),
            int(party_id) & 0xFF,
            int(m[0]),
            int(m[1]),
            int(m[2]),
            int(m[3]),
            int(m[4]),
            int(m[5]),
            int(support_leader_id),
            int(use_skip_ticket),
            int(simple_battle),
            nonce if nonce is not None else _now_ms(),
        )
        st, body = self._rpc(CMD_PLAY_STORY_BATTLE, payload)
        if st != 0:
            return {"ok": False, "status": st, "sessionKey": None, "common": {}}
        common, pos = parse_common(body, 0)
        # 8-byte _staminaFullDatetime immediately precedes _sessionInfo._sessionKey
        pos += 8
        session_key, _ = decode_str(body, pos)
        return {
            "ok": True,
            "status": 0,
            "sessionKey": session_key,
            "common": common,
        }

    def upload_mission_progress(self, payload_gz: bytes, *, page: int = 1) -> dict[str, Any]:
        req = struct.pack("<i", int(page)) + encode_bytes_list(payload_gz)
        st, body = self._rpc(CMD_UPLOAD_MISSION_PROGRESS_PROTO, req)
        common, _ = parse_common(body, 0) if (st == 0 and len(body) >= 10) else ({}, 0)
        return {"ok": st == 0, "status": st, "common": common}

    def get_result_story_battle(
        self,
        session_key: str,
        *,
        battle_result_kbn: int = 1,
        challenge_mask: int = 1111111,
        mission_upload_page_cnt: int = 1,
        nonce: int | None = None,
    ) -> dict[str, Any]:
        payload = (
            struct.pack("<Bi", int(battle_result_kbn) & 0xFF, int(challenge_mask))
            + encode_bytes_list(b"")
            + encode_str(session_key)
            + struct.pack("<iq", int(mission_upload_page_cnt), nonce if nonce is not None else _now_ms())
        )
        st, body = self._rpc(CMD_GET_RESULT_STORY_BATTLE_PROTO, payload)
        if st != 0:
            return {"ok": False, "status": st, "common": {}, "resultBytes": 0}
        common, pos = parse_common(body, 0)
        return {
            "ok": True,
            "status": 0,
            "common": common,
            "resultBytes": max(0, len(body) - pos),
        }

    def update_raid_story_status(
        self,
        story_ids: list[int],
        *,
        nonce: int | None = None,
    ) -> dict[str, Any]:
        payload = (
            encode_vlong(len(story_ids))
            + b"".join(struct.pack("<i", int(s)) for s in story_ids)
            + struct.pack("<q", nonce if nonce is not None else _now_ms())
        )
        st, body = self._rpc(CMD_UPDATE_RAID_STORY_STATUS_PROTO, payload)
        common, _ = parse_common(body, 0) if (st == 0 and len(body) >= 10) else ({}, 0)
        return {"ok": st == 0, "status": st, "common": common}

    def clear_story_stage(
        self,
        story_id: int,
        *,
        party_id: int = 0,
        members: list[int] | tuple[int, ...] = (9000, -1, -1, -1, -1, -1),
        support_leader_id: int = -1,
        upload_template: bytes | None = None,
        challenge_mask: int = 1111111,
        battle_delay: float = 0.0,
    ) -> dict[str, Any]:
        """Execute PlayStoryBattle -> (optional UploadMissionProgressProto) -> GetResultStoryBattleProto."""
        t0 = time.perf_counter()
        play = self.play_story_battle(
            story_id,
            party_id=party_id,
            members=members,
            support_leader_id=support_leader_id,
        )
        if not play["ok"]:
            return {
                "ok": False,
                "stage": "play",
                "status": play["status"],
                "elapsed_s": round(time.perf_counter() - t0, 3),
            }
        if battle_delay > 0:
            time.sleep(battle_delay)
        cnt = 0
        if upload_template is not None:
            patched = patch_upload_story(upload_template, story_id)
            up = self.upload_mission_progress(patched, page=1)
            if not up["ok"]:
                return {
                    "ok": False,
                    "stage": "upload",
                    "status": up["status"],
                    "elapsed_s": round(time.perf_counter() - t0, 3),
                }
            cnt = 1
        res = self.get_result_story_battle(
            play["sessionKey"],
            battle_result_kbn=1,
            challenge_mask=challenge_mask,
            mission_upload_page_cnt=cnt,
        )
        return {
            "ok": res["ok"],
            "stage": "result" if not res["ok"] else "ok",
            "status": res["status"],
            "achievedMissionFlg": res.get("common", {}).get("achievedMissionFlg", 0),
            "resultBytes": res.get("resultBytes", 0),
            "elapsed_s": round(time.perf_counter() - t0, 3),
        }

    # ------------------------------------------------------------------ tutorial & party RPCs

    def execute_free_tutorial_gasha(
        self,
        gasha_id: int = TUTORIAL_FREE_GASHA_ID,
        *,
        nonce: int | None = None,
    ) -> dict[str, Any]:
        """Execute ONLY the 0-CC Tutorial Summon (gashaId=101). Refuses any other banner to protect CC."""
        if int(gasha_id) != TUTORIAL_FREE_GASHA_ID:
            raise ValueError(
                f"Refusing gasha_id={gasha_id}: headless client only permits free tutorial gashaId={TUTORIAL_FREE_GASHA_ID} (0 CC)."
            )
        payload = struct.pack("<iq", int(gasha_id), nonce if nonce is not None else _now_ms())
        st, body = self._rpc(CMD_EXECUTE_GASHA, payload)
        if st != 0:
            raise CodebookError(f"ExecuteGasha({gasha_id}) failed status={st}", cmd_id=CMD_EXECUTE_GASHA, status=st)
        common, _ = parse_common(body, 0) if len(body) >= 10 else ({}, 0)
        return {"ok": True, "status": 0, "bytes": len(body), "common": common}

    def update_party_info(
        self,
        members: list[int],
        *,
        party_id: int = 0,
        party_name: str = "Party1",
        theme_tag_element_id: int = -1,
        nonce: int | None = None,
    ) -> dict[str, Any]:
        """Encode Scream.Api.PartyInfo exactly matching captured 189-byte UpdatePartyInfoRequest (0x1301)."""
        m = (list(members) + [-1] * 6)[:6]
        parts = [bytes([party_id & 0xFF]), encode_str(party_name), encode_vlong(6)]
        for slot_idx, char_id in enumerate(m, start=1):
            parts.append(struct.pack("<hB", int(char_id), slot_idx))
            parts.append(encode_vlong(3))
            parts.append(struct.pack("<qqq", -1, -1, -1))
        parts.append(struct.pack("<iq", int(theme_tag_element_id), nonce if nonce is not None else _now_ms()))
        st, body = self._rpc(CMD_UPDATE_PARTY_INFO, b"".join(parts))
        if st != 0:
            raise CodebookError(f"UpdatePartyInfo failed status={st}", cmd_id=CMD_UPDATE_PARTY_INFO, status=st)
        common, _ = parse_common(body, 0) if len(body) >= 10 else ({}, 0)
        return {"ok": True, "status": 0, "common": common}

    def update_favorite_character(self, char_id: int = 9000, *, nonce: int | None = None) -> dict[str, Any]:
        """Set favorite/home display character (UpdateFavoriteCharacter 0x1318)."""
        payload = struct.pack("<hq", int(char_id), nonce if nonce is not None else _now_ms())
        st, body = self._rpc(CMD_UPDATE_FAVORITE_CHARACTER, payload)
        if st != 0:
            raise CodebookError(
                f"UpdateFavoriteCharacter({char_id}) failed status={st}",
                cmd_id=CMD_UPDATE_FAVORITE_CHARACTER,
                status=st,
            )
        common, _ = parse_common(body, 0) if len(body) >= 10 else ({}, 0)
        return {"ok": True, "status": 0, "common": common}

    # ------------------------------------------------------------------ rewards & present box RPCs

    def sync_missions(self) -> dict[str, int]:
        """Call GetCompletedMissionProto + GetMissionInfoProto (0, 1, 10) to materialize lazy mission state.

        Required once on brand-new headless accounts so Z-Missions and milestone chains
        evaluate and become claimable via GetMissionRewardBulkProto.
        """
        out: dict[str, int] = {}
        try:
            st, body = self._rpc(CMD_GET_COMPLETED_MISSION_PROTO, struct.pack("<Bi", 0, 1))
            out["completed"] = len(body) if st == 0 else -st
        except Exception:
            out["completed"] = -1
        for mt in (0, 1, 10):
            try:
                pl = encode_vlong(1) + struct.pack("<ii", mt, 1)
                st, body = self._rpc(CMD_GET_MISSION_INFO_PROTO, pl)
                out[f"mt_{mt}"] = len(body) if st == 0 else -st
            except Exception:
                out[f"mt_{mt}"] = -1
        return out

    def claim_mission_bulk(
        self,
        banner_id: int,
        mission_type: int,
        *,
        nonce: int | None = None,
    ) -> dict[str, Any]:
        payload = struct.pack("<iiq", int(banner_id), int(mission_type), nonce if nonce is not None else _now_ms())
        st, body = self._rpc(CMD_GET_MISSION_REWARD_BULK_PROTO, payload)
        if st != 0:
            return {"ok": False, "status": st, "resultBytes": 0}
        common, pos = parse_common(body, 0)
        # _keyId(String?) or int + _totalPage + _resultInfo bytes — exact byte length after common
        return {
            "ok": True,
            "status": 0,
            "resultBytes": max(0, len(body) - pos),
            "common": common,
        }

    def get_present_box_ids(self, *, max_pages: int = 100) -> list[int]:
        chunks: list[bytes] = []
        page = 1
        last_page = 1
        while page <= last_page and page <= max_pages:
            st, body = self._rpc(CMD_GET_PRESENT_BOX_PROTO, struct.pack("<i", page))
            if st != 0:
                break
            _common, pos = parse_common(body, 0)
            _p, _ps, last_page = struct.unpack_from("<iii", body, pos)
            pos += 12
            chunk, _ = decode_bytes_list(body, pos)
            chunks.append(chunk)
            page += 1
        if not chunks:
            return []
        raw = _maybe_gunzip(b"".join(chunks))
        seen: set[int] = set()
        ids: list[int] = []
        for pid in decode_present_ids(raw):
            if pid not in seen:
                seen.add(pid)
                ids.append(pid)
        return ids

    def receive_present_box(self, present_ids: list[int], *, nonce: int | None = None) -> dict[str, Any]:
        if not present_ids:
            return {"ok": True, "status": 0, "claimed": 0}
        payload = (
            encode_vlong(len(present_ids))
            + b"".join(struct.pack("<q", int(pid)) for pid in present_ids)
            + struct.pack("<q", nonce if nonce is not None else _now_ms())
        )
        st, body = self._rpc(CMD_RECEIVE_PRESENT_BOX_PROTO, payload)
        common, _ = parse_common(body, 0) if (st == 0 and len(body) >= 10) else ({}, 0)
        return {"ok": st == 0, "status": st, "claimed": len(present_ids) if st == 0 else 0, "common": common}

    # ------------------------------------------------------------------ daily: stamps, adventures & skip-farm

    def get_stamp_status(self) -> list[dict[str, Any]]:
        """Query GetStampStatus (0x1562) and decode active stamp/mission-plan groups."""
        st, body = self._rpc(CMD_GET_STAMP_STATUS, b"")
        if st != 0 or len(body) < 10:
            return []
        _common, pos = parse_common(body, 0)
        if pos >= len(body):
            return []
        cnt, pos = decode_vlong(body, pos)
        out: list[dict[str, Any]] = []
        for _ in range(cnt):
            if pos + 30 > len(body):
                break
            group_id, plan_id, point, status, start_ts, end_ts, has_reward = struct.unpack_from(
                "<iiiBqqB", body, pos
            )
            pos += 30
            out.append(
                {
                    "missionPlanGroupId": group_id,
                    "missionPlanId": plan_id,
                    "point": point,
                    "status": status,
                    "startTime": start_ts,
                    "endTime": end_ts,
                    "hasUnreceivedReward": bool(has_reward),
                }
            )
        return out

    def claim_stamp_reward(self, mission_plan_group_id: int, *, nonce: int | None = None) -> dict[str, Any]:
        """Claim available Stamp card rewards via GetStampReward (0x1561)."""
        payload = struct.pack("<qi", nonce if nonce is not None else _now_ms(), int(mission_plan_group_id))
        st, body = self._rpc(CMD_GET_STAMP_REWARD, payload)
        common, pos = parse_common(body, 0) if (st == 0 and len(body) >= 10) else ({}, 0)
        return {
            "ok": st == 0,
            "status": st,
            "missionPlanGroupId": int(mission_plan_group_id),
            "resultBytes": max(0, len(body) - pos) if st == 0 else 0,
            "common": common,
        }

    def get_dispatch_info(self, *, ignore_resource_version_check: int = 1) -> dict[str, Any]:
        """Query GetDispatchInfo (0x1451) and decode all adventure slots (live-verified 33B layout)."""
        st, body = self._rpc(CMD_GET_DISPATCH_INFO, bytes([ignore_resource_version_check & 0xFF]))
        if st != 0 or len(body) < 10:
            return {"ok": False, "status": st, "serverTime": 0, "lines": [], "readyIds": [], "timeSaveRemaining": 0}
        common, pos = parse_common(body, 0)
        srv_time = int(common.get("serverTime") or 0)
        cnt, pos = decode_vlong(body, pos)
        lines: list[dict[str, Any]] = []
        ready_ids: list[int] = []
        for _ in range(cnt):
            if pos + 26 > len(body):
                break
            dl_id, dl_type, dl_status, use_cnt, rem_cnt, di_ins, di_id, arr_time = struct.unpack_from(
                "<hBBhhqhq", body, pos
            )
            pos += 26
            c_cnt, pos = decode_vlong(body, pos)
            chars = [struct.unpack_from("<h", body, pos + 2 * j)[0] for j in range(c_cnt)]
            pos += 2 * c_cnt
            box_id, sec_id = struct.unpack_from("<ih", body, pos)
            pos += 6
            is_ready = di_id >= 0 and arr_time > 0 and (srv_time == 0 or arr_time <= srv_time)
            if is_ready:
                ready_ids.append(dl_id)
            lines.append(
                {
                    "dlId": dl_id,
                    "dlType": dl_type,
                    "dlStatus": dl_status,
                    "usageCount": use_cnt,
                    "remainingUsageCount": rem_cnt,
                    "diInsId": di_ins,
                    "diId": di_id,
                    "arrivalTime": arr_time,
                    "characters": chars,
                    "dispatchBoxId": box_id,
                    "eventSectionId": sec_id,
                    "ready": is_ready,
                }
            )
        time_save = 0
        if pos + 4 <= len(body):
            time_save = struct.unpack_from("<i", body, len(body) - 4)[0]
        return {
            "ok": True,
            "status": 0,
            "serverTime": srv_time,
            "lines": lines,
            "readyIds": ready_ids,
            "timeSaveRemaining": time_save,
            "common": common,
        }

    def complete_dispatch(
        self,
        dl_ids: list[int],
        *,
        time_save_ids: list[int] | None = None,
        nonce: int | None = None,
    ) -> dict[str, Any]:
        """Complete finished adventures via CompleteDispatchProto (0x1456)."""
        if not dl_ids:
            return {"ok": True, "status": 0, "completed": 0}
        ts_list = list(time_save_ids or [])
        payload = (
            encode_vlong(len(dl_ids))
            + b"".join(struct.pack("<h", int(x)) for x in dl_ids)
            + encode_vlong(len(ts_list))
            + b"".join(struct.pack("<h", int(x)) for x in ts_list)
            + struct.pack("<q", nonce if nonce is not None else _now_ms())
        )
        st, body = self._rpc(CMD_COMPLETE_DISPATCH_PROTO, payload)
        common, _ = parse_common(body, 0) if (st == 0 and len(body) >= 10) else ({}, 0)
        return {"ok": st == 0, "status": st, "completed": len(dl_ids) if st == 0 else 0, "common": common}

    def skip_story_stage(self, story_id: int, *, skip_count: int = 1) -> dict[str, Any]:
        """Skip-ticket clear a previously cleared story stage (no upload needed; 0 CC)."""
        t0 = time.perf_counter()
        play = self.play_story_battle(
            story_id,
            party_id=0,
            members=[-1, -1, -1, -1, -1, -1],
            support_leader_id=-1,
            use_skip_ticket=max(1, int(skip_count)),
        )
        if not play["ok"]:
            return {
                "ok": False,
                "stage": "play",
                "status": play["status"],
                "elapsed_s": round(time.perf_counter() - t0, 3),
            }
        res = self.get_result_story_battle(
            play["sessionKey"],
            battle_result_kbn=1,
            challenge_mask=0,
            mission_upload_page_cnt=0,
        )
        return {
            "ok": res["ok"],
            "stage": "result" if not res["ok"] else "ok",
            "status": res["status"],
            "achievedMissionFlg": res.get("common", {}).get("achievedMissionFlg", 0),
            "resultBytes": res.get("resultBytes", 0),
            "elapsed_s": round(time.perf_counter() - t0, 3),
        }
