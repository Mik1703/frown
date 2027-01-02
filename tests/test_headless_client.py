"""Unit tests for the pure-Python headless DBL client (zero network / zero emulator)."""

from __future__ import annotations

import base64
import gzip
import json
import struct
from pathlib import Path
from typing import Any

import pytest

from frown.headless.auth import (
    AccountCredentials,
    build_bnid_login_url,
    build_capy_url,
    extract_bnid_code,
    import_ecd_file,
    list_accounts,
    load_account,
    parse_capy_payload,
    save_account,
)
from frown.headless.protocol import (
    CMD_CHECK_NEW_DAY,
    CMD_EXECUTE_GASHA,
    CMD_GET_HOME_INFO,
    CMD_GET_ITEMS_PROTO,
    CMD_GET_MISSION_REWARD_BULK_PROTO,
    CMD_GET_PRESENT_BOX_PROTO,
    CMD_GET_RESULT_STORY_BATTLE_PROTO,
    CMD_GET_STORY_MODE_STATUS_PROTO,
    CMD_GET_USER_CODE,
    CMD_GET_VERSION,
    CMD_PLAY_STORY_BATTLE,
    CMD_RECEIVE_PRESENT_BOX_PROTO,
    CMD_SET_OPTIONS,
    CMD_SET_VALUE,
    CMD_SET_VALUE_RESERVED,
    CMD_UPDATE_PARTY_INFO,
    CMD_UPDATE_RAID_STORY_STATUS_PROTO,
    CMD_UPDATE_USER_NAME,
    CMD_UPLOAD_MISSION_PROGRESS_PROTO,
    HeadlessApiClient,
    calc_crc,
    decode_vlong,
    encode_bytes_list,
    encode_str,
    encode_vlong,
    frame_packet,
)
from frown.headless.runner import HeadlessRunner
from frown.headless.tutorial import complete_tutorial


def _make_common(achieved: int = 0) -> bytes:
    return struct.pack("<Q", 1797530000000) + encode_vlong(0) + bytes([achieved & 0xFF])


def _proto_varint(n: int) -> bytes:
    if n < 0:
        n &= (1 << 64) - 1
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _pf_varint(fn: int, v: int) -> bytes:
    return _proto_varint((fn << 3) | 0) + _proto_varint(v)


def _pf_bytes(fn: int, b: bytes) -> bytes:
    return _proto_varint((fn << 3) | 2) + _proto_varint(len(b)) + b


class FakeTransport:
    """In-memory RPC mock for HeadlessApiClient."""

    def __init__(self, handler):
        self.handler = handler
        self.calls: list[tuple[int, bytes]] = []
        self.closed = False

    def rpc(self, cmd_id: int, payload: bytes = b"") -> tuple[int, bytes]:
        self.calls.append((cmd_id, payload))
        return self.handler(cmd_id, payload)

    def close(self) -> None:
        self.closed = True


# ------------------------------------------------------------------ Wire protocol tests


def test_vlong_and_crc_match_live_captures():
    assert encode_vlong(0) == b"\x80"
    assert encode_vlong(114) == bytes([0x32, 0x81])
    assert encode_vlong(4536) == bytes([0x38, 0xC6])
    for v in (0, 1, 63, 64, 114, 255, 4536, 16384, 999999):
        enc = encode_vlong(v)
        dec, pos = decode_vlong(enc, 0)
        assert dec == v and pos == len(enc)

    # Verified SendCapyVerification response body: 0500 0200000000000000 0000 -> CRC = 0xfff8 (f8 ff)
    body = bytes.fromhex("050002000000000000000000")
    assert calc_crc(body) == 0xFFF8
    pkt = frame_packet(body)
    assert pkt == bytes.fromhex("8c050002000000000000000000f8ff")


# ------------------------------------------------------------------ Auth & onboarding tests


def test_capy_url_and_payload_parsing():
    # Verified against CapyDialog.GetHashBase64 (base64(sha1(guid)))
    url1 = build_capy_url("00000000-0000-4000-8000-000000000001", lang="en")
    assert url1 == "https://li2vou0jaeghu5al.dblgnds.channel.or.jp/login.php?u=Mp7E9EPp3XUxn3cIFsXB7jN/ITQ=&lang=en"
    url2 = build_capy_url("11111111-2222-3333-4444-555555555555", lang="en")
    assert url2 == "https://li2vou0jaeghu5al.dblgnds.channel.or.jp/login.php?u=l9IvhlJXHEKslNZJNrp406vOEoI=&lang=en"

    raw_obj = {
        "region": "EU",
        "status": 0,
        "d": base64.b64encode(b"A" * 256).decode(),
        "s": base64.b64encode(b"B" * 256).decode(),
    }
    raw_json = json.dumps(raw_obj)
    b64_json = base64.b64encode(raw_json.encode()).decode()

    p1 = parse_capy_payload(raw_json)
    p2 = parse_capy_payload(b64_json)
    assert p1 == p2
    assert p1["region"] == "EU"
    assert p1["d"] == b"A" * 256
    assert p1["s"] == b"B" * 256


def test_bnid_url_and_code_extraction():
    url = build_bnid_login_url()
    assert "account.bandainamcoid.com/login.html" in url
    assert "client_id=lgndsdt_ww" in url
    assert extract_bnid_code("https://dble.bn-ent.net/?code=abc123XYZ&state=1") == "abc123XYZ"
    assert extract_bnid_code("bare_code_999") == "bare_code_999"


def test_account_store_isolation_and_ecd_import(tmp_path: Path):
    c1 = AccountCredentials(name="acc1", guid="11111111-1111-1111-1111-111111111111", key="22222222-2222-2222-2222-222222222222")
    c2 = AccountCredentials(name="acc2", guid="33333333-3333-3333-3333-333333333333", key="44444444-4444-4444-4444-444444444444")
    save_account(c1, accounts_dir=tmp_path)
    save_account(c2, accounts_dir=tmp_path)
    assert [a.name for a in list_accounts(accounts_dir=tmp_path)] == ["acc1", "acc2"]
    assert load_account("acc1", accounts_dir=tmp_path).guid == c1.guid
    assert load_account("acc2", accounts_dir=tmp_path).guid == c2.guid

    # Test bitwise-NOT ecd file import
    ecd_json = json.dumps({
        "guid_": "11111111-2222-3333-4444-555555555555",
        "key_": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
        "region_": "EU",
        "loginLanguage_": "EN",
        "uid_": 12345,
        "playerId_": "1234567890",
        "playerName_": "FrownFresh",
    }).encode("utf-8")
    ecd_path = tmp_path / "ecd_sample"
    ecd_path.write_bytes(bytes(b ^ 0xFF for b in ecd_json))
    imp = import_ecd_file("fresh_imp", ecd_path, accounts_dir=tmp_path)
    assert imp.guid == "11111111-2222-3333-4444-555555555555"
    assert imp.player_name == "FrownFresh"


# ------------------------------------------------------------------ CC Guard & PartyInfo wire encoding


def test_gasha_cc_guard_refuses_paid_banners():
    tr = FakeTransport(lambda cid, pl: (0, _make_common()))
    api = HeadlessApiClient("fake", 34210, transport=tr)
    with pytest.raises(ValueError, match="only permits free tutorial gashaId=101"):
        api.execute_free_tutorial_gasha(99999)
    assert tr.calls == []
    res = api.execute_free_tutorial_gasha(101)
    assert res["ok"] is True
    assert tr.calls[0][0] == CMD_EXECUTE_GASHA


def test_update_party_info_exact_wire_length():
    captured: list[bytes] = []

    def handler(cid: int, pl: bytes):
        captured.append(pl)
        return 0, _make_common()

    api = HeadlessApiClient("fake", 34210, transport=FakeTransport(handler))
    api.update_party_info([9000, 191, -1, -1, -1, -1], party_id=0, party_name="Party1", nonce=1797529080054)
    # Exact byte length verified against live Phase 2 capture (189 bytes payload = 199 total with 10B header)
    assert len(captured[0]) == 189
    assert captured[0].startswith(bytes.fromhex("008650617274793186282301"))


# ------------------------------------------------------------------ Tutorial replay tests


def test_complete_tutorial_full_and_idempotent():
    state = {"tutorial_first": "0", "player_name": "", "owned": [9000]}

    def make_items_body() -> bytes:
        proto = b"".join(_pf_bytes(1, _pf_varint(1, c) + _pf_varint(2, 100)) for c in state["owned"])
        proto += _pf_bytes(15, _pf_bytes(1, b"tutorial_first") + _pf_bytes(2, state["tutorial_first"].encode()))
        gz = gzip.compress(proto)
        return _make_common() + struct.pack("<iii", 1, 100, 1) + encode_bytes_list(gz)

    def make_home_body() -> bytes:
        return (
            _make_common()
            + encode_str("1234567890")
            + encode_str(state["player_name"])
            + struct.pack("<qihhhqihh", 0, 1, 10, 10, 1200, 0, 10, 0, 11)
        )

    def handler(cid: int, pl: bytes):
        if cid == CMD_GET_ITEMS_PROTO:
            return 0, make_items_body()
        if cid == CMD_GET_HOME_INFO:
            return 0, make_home_body()
        if cid == CMD_GET_USER_CODE:
            return 0, _make_common() + encode_str("1234567890") + encode_str("abcd1234")
        if cid in (CMD_SET_OPTIONS, CMD_GET_VERSION, CMD_CHECK_NEW_DAY):
            return 0, _make_common()
        if cid == CMD_SET_VALUE:
            # decode key & value
            kl, pos = decode_vlong(pl, 0)
            k = pl[pos : pos + kl].decode()
            pos += kl
            vl, pos = decode_vlong(pl, pos)
            v = pl[pos : pos + vl].decode()
            if k == "tutorial_first":
                state["tutorial_first"] = v
            return 0, _make_common()
        if cid == CMD_SET_VALUE_RESERVED:
            cnt, pos = decode_vlong(pl, 0)
            for _ in range(cnt):
                kl, pos = decode_vlong(pl, pos)
                k = pl[pos : pos + kl].decode()
                pos += kl
                vl, pos = decode_vlong(pl, pos)
                v = pl[pos : pos + vl].decode()
                pos += vl
                if k == "tutorial_first":
                    state["tutorial_first"] = v
            return 0, _make_common()
        if cid == CMD_PLAY_STORY_BATTLE:
            return 0, _make_common() + struct.pack("<q", 0) + encode_str("SESS_TUT")
        if cid == CMD_GET_RESULT_STORY_BATTLE_PROTO:
            return 0, _make_common() + b"\x00" * 16
        if cid == CMD_EXECUTE_GASHA:
            state["owned"].extend([191, 0, 6, 41, 23])
            return 0, _make_common()
        if cid == CMD_UPDATE_PARTY_INFO:
            return 0, _make_common()
        if cid == CMD_UPDATE_USER_NAME:
            nl, pos = decode_vlong(pl, 0)
            state["player_name"] = pl[pos : pos + nl].decode()
            return 0, _make_common()
        raise AssertionError(f"Unexpected cmd {cid:#x}")

    tr = FakeTransport(handler)
    api = HeadlessApiClient("fake", 34210, transport=tr)
    res = complete_tutorial(api, player_name="TestHero", step_delay=0.0)
    assert res["status"] == "completed"
    assert state["tutorial_first"] == "18"
    assert state["player_name"] == "TestHero"
    assert "free_tutorial_summon" in res["steps"]

    # Calling a second time is idempotent and does nothing
    tr.calls.clear()
    res2 = complete_tutorial(api, player_name="TestHero", step_delay=0.0)
    assert res2["status"] == "already_complete"
    assert all(c in (CMD_GET_ITEMS_PROTO, CMD_GET_HOME_INFO) for c, _ in tr.calls)


# ------------------------------------------------------------------ Runner storyfarm tests


def test_headless_storyfarm_handles_dialogue_normal_raidsync_and_stamina_stop(tmp_path: Path):
    # Tiny synthetic story master (real 17-element tuple format from story_master_dump.json)
    # 10010103 requires 30503703 (dialogue) which requires raid boss 30503702 via p1_id=5!
    master = [
        [10010101, 1, 0, 6, -1, -1, -1, -1, -1, -1, -1, 0, 1111111, 7, -1, -1, 1],
        [10010102, 0, 0, 6, -1, 0, 10010101, -1, -1, -1, -1, 0, 0, 0, -1, -1, 0],
        [30503702, 1, 0, -1, -1, -1, -1, -1, -1, -1, -1, 0, 0, 0, -1, -1, 0],
        [30503703, 0, 0, -1, -1, -1, -1, -1, -1, -1, -1, 0, 0, 0, 5, 30503702, 0],
        [10010103, 1, 0, 6, -1, 0, 10010102, -1, -1, -1, -1, 0, 111, 3, 0, 30503703, 1],
    ]
    master_path = tmp_path / "story_master.json"
    master_path.write_text(json.dumps(master), encoding="utf-8")

    # Minimal valid gzipped mission upload template (copied from real repo template)
    real_tpl = Path("data/api/templates/story_upload_template.gz")
    assert real_tpl.exists()

    raid_synced: list[int] = []
    played: list[int] = []
    claim_calls: list[tuple[int, int]] = []

    def make_items_body() -> bytes:
        proto = _pf_bytes(1, _pf_varint(1, 9000) + _pf_varint(2, 100))
        gz = gzip.compress(proto)
        return _make_common() + struct.pack("<iii", 1, 100, 1) + encode_bytes_list(gz)

    def handler(cid: int, pl: bytes):
        if cid == CMD_GET_STORY_MODE_STATUS_PROTO:
            return 0, _make_common() + struct.pack("<iii", 1, 100, 1) + encode_bytes_list(gzip.compress(b""))
        if cid == CMD_GET_ITEMS_PROTO:
            return 0, make_items_body()
        if cid == CMD_GET_MISSION_REWARD_BULK_PROTO:
            bid, mt, _ = struct.unpack_from("<iiq", pl, 0)
            claim_calls.append((bid, mt))
            return 0, _make_common() + b"\x00" * 10
        if cid == CMD_GET_PRESENT_BOX_PROTO:
            return 0, _make_common() + struct.pack("<iii", 1, 100, 1) + encode_bytes_list(gzip.compress(b""))
        if cid == CMD_RECEIVE_PRESENT_BOX_PROTO:
            return 0, _make_common()
        if cid == CMD_UPDATE_RAID_STORY_STATUS_PROTO:
            cnt, pos = decode_vlong(pl, 0)
            ids = [struct.unpack_from("<i", pl, pos + 4 * i)[0] for i in range(cnt)]
            raid_synced.extend(ids)
            return 0, _make_common()
        if cid == CMD_PLAY_STORY_BATTLE:
            sid = struct.unpack_from("<i", pl, 0)[0]
            if sid == 10010103:
                return 30101, b""  # Stamina empty -> must stop cleanly with 0 CC spent!
            played.append(sid)
            return 0, _make_common() + struct.pack("<q", 0) + encode_str(f"SESS_{sid}")
        if cid == CMD_UPLOAD_MISSION_PROGRESS_PROTO:
            return 0, _make_common()
        if cid == CMD_GET_RESULT_STORY_BATTLE_PROTO:
            return 0, _make_common(achieved=1) + b"\x00" * 32
        raise AssertionError(f"Unexpected cmd {cid:#x}")

    tr = FakeTransport(handler)
    api = HeadlessApiClient("fake", 34210, transport=tr)
    creds = AccountCredentials(name="unit1", guid="11111111-1111-1111-1111-111111111111", key="22222222-2222-2222-2222-222222222222")
    runner = HeadlessRunner(creds, api=api, story_master_path=master_path, upload_template_path=real_tpl)
    summary = runner.farm_story(only_incomplete=False, speed="turbo", battle_delay=0.0, inter_stage_delay=0.0)

    assert played == [10010101, 10010102, 30503703]
    assert raid_synced == [30503702]
    assert summary["status"] == "stamina_empty"
    assert summary["stopped_at"] == 10010103
    assert summary["cleared"] == 4
    assert summary["raid_synced"] == 1
    # Verify Story Farm sweeps normal missions, Z Missions (bannerId=1), and full active missions on final sweep
    assert any(mt == 0 for _, mt in claim_calls)
    assert any(bid == 1 and mt == 2 for bid, mt in claim_calls)
    assert any(bid == -1 and mt == 2 for bid, mt in claim_calls)
    assert any(mt == 3 for _, mt in claim_calls)

    # Verify explicit permanent_only=True still skips temporary Event (-1, mt=2) and Daily (mt=3)
    claim_calls.clear()
    runner.claim_all_rewards(permanent_only=True, include_daily=False, include_events=False)
    assert any(bid == 1 and mt == 2 for bid, mt in claim_calls)
    assert all(not (bid == -1 and mt == 2) for bid, mt in claim_calls)
    assert all(mt != 3 for _, mt in claim_calls)


def test_multipage_split_gzip_reassembly():
    """Server slices one gzip stream across pages 1..lastPage; client must concatenate before gunzip."""
    entry1 = _pf_bytes(1, _pf_varint(7, 10010101) + _pf_varint(8, 2))
    entry2 = _pf_bytes(1, _pf_varint(7, 10010102) + _pf_varint(8, 2))
    full_gz = gzip.compress(entry1 + entry2)
    mid = len(full_gz) // 2
    chunks = [full_gz[:mid], full_gz[mid:]]

    def handler(cid: int, pl: bytes):
        assert cid == CMD_GET_STORY_MODE_STATUS_PROTO
        page = struct.unpack_from("<i", pl, 0)[0]
        return 0, _make_common() + struct.pack("<iii", page, 4500, 2) + encode_bytes_list(chunks[page - 1])

    api = HeadlessApiClient("fake", 34210, transport=FakeTransport(handler))
    res = api.get_story_mode_status()
    assert set(res.keys()) == {10010101, 10010102}
    assert res[10010101]["isClear"] is True
    assert res[10010102]["isClear"] is True


def test_candidate_parties_handles_shallot_exclusion_and_bel0():
    creds = AccountCredentials(name="u", guid="11111111-1111-1111-1111-111111111111", key="22222222-2222-2222-2222-222222222222")
    runner = HeadlessRunner(creds, api=HeadlessApiClient("fake", 34210, transport=FakeTransport(lambda c, p: (0, b""))))
    default_party = (0, [9000, 191, 0, 6, 41, 23], -1)
    all_parties = {0: {"partyId": 0, "members": [9000, 191, 0, 6, 41, 23], "supports": [-1] * 6}}

    # sorty1=10, sorty1Param1=9000 (e.g. 10060201): MUST exclude 9000 on first candidate
    row_excl = {"storyId": 10060201, "battleType": 1, "bel": -1, "sorty1": 10, "sorty1Param1": 9000, "supEnable": 0}
    cands = runner._candidate_parties(row_excl, default_party, all_parties, {})
    assert cands[0][0] == "excl_3"
    assert cands[0][2] == [191, 0, 6, -1, -1, -1]
    assert 9000 not in cands[0][2]

    # bel=0 (e.g. 10190705): fixed empty party WITH mission upload (needs_upload=True)
    row_bel0 = {"storyId": 10190705, "battleType": 1, "bel": 0, "sorty1": -1, "sorty1Param1": -1, "supEnable": 1}
    cands0 = runner._candidate_parties(row_bel0, default_party, all_parties, {})
    assert cands0[0][0] == "bel0_fixed"
    assert cands0[0][2] == [-1, -1, -1, -1, -1, -1]
    assert cands0[0][4] is True


def test_bnid_link_and_check_new_day_rpcs():
    from frown.headless.auth import link_bnid_account
    from frown.headless.protocol import CMD_HAS_BN_ID, CMD_REGISTER_BN_ID, CMD_UNREGISTER_BN_ID, ROM_REGION_WW

    calls = []

    def handler(cid: int, pl: bytes):
        calls.append((cid, pl))
        if cid == CMD_HAS_BN_ID:
            return 0, _make_common() + bytes([1, 0])
        if cid == CMD_REGISTER_BN_ID:
            return 0, _make_common()
        if cid == CMD_UNREGISTER_BN_ID:
            return 0, _make_common()
        if cid == CMD_GET_VERSION:
            return 0, _make_common() + struct.pack("<iii", 581807, 582510, 34822)
        if cid == CMD_CHECK_NEW_DAY:
            assert struct.unpack_from("<iii", pl, 8) == (581807, 582510, 34822)
            return 0, _make_common() + struct.pack("<Bii", 1, 14, 7)
        raise AssertionError(f"Unexpected cmd {cid:#x}")

    api = HeadlessApiClient("fake", 34210, transport=FakeTransport(handler))
    h = api.has_bnid("code_abc")
    assert h["ok"] is True and h["hasRegister"] is True and h["hasSameAccount"] is False
    assert calls[0][1][0] == ROM_REGION_WW

    lnk = link_bnid_account(api, "https://dble.bn-ent.net/?code=oauth_xyz_99")
    assert lnk["ok"] is True
    assert calls[1][0] == CMD_REGISTER_BN_ID
    assert b"oauth_xyz_99" in calls[1][1]

    unlnk = api.unregister_bnid()
    assert unlnk["ok"] is True

    nd = api.check_new_day_info()
    assert nd["ok"] is True
    assert nd["newDay"] is True
    assert nd["totalLoginCount"] == 14
    assert nd["continuousLoginCount"] == 7


def test_browser_auth_cdp_helpers_and_cli_parsing():
    from frown.cli import build_parser, format_stage_label
    from frown.headless.browser_auth import (
        CAPY_CONSOLE_PREFIX,
        _extract_bnid_code_from_url,
        _extract_capy_from_cdp_event,
        encode_ws_client_frame,
    )

    # RFC 6455 masked client frame
    frame = encode_ws_client_frame("hi", mask_key=b"\x01\x02\x03\x04")
    assert frame[0] == 0x81
    assert frame[1] == (0x80 | 2)
    assert frame[2:6] == b"\x01\x02\x03\x04"
    assert bytes(b ^ m for b, m in zip(frame[6:], b"\x01\x02")) == b"hi"

    # Capy console event extraction + `unity:<b64>` navigation/HTML extraction
    ev = {
        "method": "Runtime.consoleAPICalled",
        "params": {"args": [{"type": "string", "value": CAPY_CONSOLE_PREFIX + "eyJzdGF0dXMiOjB9"}]},
    }
    assert _extract_capy_from_cdp_event(ev) == "eyJzdGF0dXMiOjB9"
    nav_ev = {
        "method": "Page.frameRequestedNavigation",
        "params": {"url": "unity:eyJyZWdpb24iOiJFVSIsInN0YXR1cyI6MH0="},
    }
    assert _extract_capy_from_cdp_event(nav_ev) == "eyJyZWdpb24iOiJFVSIsInN0YXR1cyI6MH0="
    assert _extract_capy_from_cdp_event({"method": "Page.loadEventFired"}) is None

    # BNID redirect URL code extraction
    assert _extract_bnid_code_from_url("https://dble.bn-ent.net/?code=BNID_777&state=1") == "BNID_777"
    assert _extract_bnid_code_from_url("https://account.bandainamcoid.com/login.html") is None

    # CLI parser & stage label formatting
    ap = build_parser()
    a1 = ap.parse_args(["-a", "demo", "story", "resume", "--speed", "turbo", "--parts", "1-3"])
    assert a1.account == "demo" and a1.cmd == "story" and a1.scope == "resume" and a1.speed == "turbo"
    a2 = ap.parse_args(["new", "fresh2", "--player-name", "Frown", "--farm"])
    assert a2.cmd == "new" and a2.name == "fresh2" and a2.farm is True
    a3 = ap.parse_args(["-a", "demo", "link", "--code", "abc"])
    assert a3.cmd == "link" and a3.code == "abc"

    assert format_stage_label(10060201, 6, "NORMAL") == "Part 6 Bk2 Ch1"
    assert format_stage_label(10010101, 1, "HARD") == "Part 1 Bk1 Ch1 [HARD]"
    assert format_stage_label(30503710, 19, "NORMAL") == "Brutal #10"


def test_cli_defensive_guards_and_unlink(tmp_path):
    import pytest
    from frown.cli import FrownController, _format_error, _parse_parts, build_parser
    from frown.headless.protocol import CodebookError

    ctrl = FrownController(accounts_dir=tmp_path)

    # Guard: logout when not logged into any account
    with pytest.raises(ValueError, match="No account is currently selected"):
        ctrl.do_logout()

    # Guard: resolve_account when no accounts exist
    with pytest.raises(ValueError, match="No accounts saved yet"):
        ctrl.resolve_account()

    # Guard: add rejects bad UUIDs
    with pytest.raises(ValueError, match="Invalid guid"):
        ctrl.do_add("acc1", "not-a-uuid", "22222222-2222-2222-2222-222222222222")

    # Add a valid guest account & linked account
    save_account(
        AccountCredentials(
            name="guest1",
            guid="11111111-1111-1111-1111-111111111111",
            key="22222222-2222-2222-2222-222222222222",
            bnid_linked=False,
            auth_source="guest",
        ),
        accounts_dir=tmp_path,
    )
    save_account(
        AccountCredentials(
            name="linked1",
            guid="33333333-3333-3333-3333-333333333333",
            key="44444444-4444-4444-4444-444444444444",
            bnid_linked=True,
            auth_source="bnid",
        ),
        accounts_dir=tmp_path,
    )

    # Guard: duplicate alias refused without --overwrite
    with pytest.raises(ValueError, match="already exists"):
        ctrl.do_new("guest1")
    with pytest.raises(ValueError, match="already exists"):
        ctrl.do_login("linked1")

    # Guard: cannot combine --farm with --skip-tutorial
    with pytest.raises(ValueError, match="Cannot combine"):
        ctrl.do_new("brandnew", skip_tutorial=True, farm_after=True)

    # Guard: link refuses if already linked; unlink refuses if not linked
    with pytest.raises(ValueError, match="already linked"):
        ctrl.do_link("linked1")
    with pytest.raises(ValueError, match="not linked"):
        ctrl.do_unlink("guest1", yes=True)

    # Guard: use / logout roundtrip
    ctrl.do_use("guest1", show_status=False)
    assert ctrl.active_account == "guest1"
    ctrl.do_logout()
    assert ctrl.active_account is None
    with pytest.raises(ValueError, match="does not exist"):
        ctrl.do_use("ghost", show_status=False)

    # Guard: parts & max-stages validation
    assert _parse_parts("1-3,19") == {1, 2, 3, 19}
    with pytest.raises(ValueError):
        _parse_parts("5-2")
    with pytest.raises(ValueError):
        _parse_parts("0")
    with pytest.raises(ValueError, match="--max-stages"):
        ctrl.do_story("guest1", max_stages=0)

    # Guard: delete removes local file and clears active_account
    ctrl.active_account = "guest1"
    ctrl.do_delete("guest1", yes=True)
    assert ctrl.active_account is None
    assert not (tmp_path / "guest1.json").exists()

    # Parser covers unlink, logout, delete
    ap = build_parser()
    assert ap.parse_args(["unlink", "--yes", "--force"]).cmd == "unlink"
    assert ap.parse_args(["logout"]).cmd == "logout"
    assert ap.parse_args(["delete", "foo", "-y"]).cmd == "delete"

    # Friendly error formatting
    assert "already linked" in _format_error(CodebookError("err", status=6)).lower()
    assert "out of energy" in _format_error(CodebookError("err", status=30101)).lower()


def test_api_version_mismatch_and_daily_routine(tmp_path):
    import pytest
    from frown.cli import build_parser
    from frown.headless.protocol import (
        CMD_COMPLETE_DISPATCH_PROTO,
        CMD_GET_DISPATCH_INFO,
        CMD_GET_STAMP_REWARD,
        CMD_GET_STAMP_STATUS,
        CMD_GET_USER_ITEM_AND_POINT_PROTO,
        CMD_LOGIN_REQUEST_LOGIN,
        ApiVersionMismatchError,
        LoginApiClient,
        save_api_version,
    )

    # 1. LoginApiClient raises ApiVersionMismatchError on status=501
    def login_handler(cid: int, pl: bytes):
        assert cid == CMD_LOGIN_REQUEST_LOGIN
        return 501, b""

    lg = LoginApiClient(transport=FakeTransport(login_handler))
    with pytest.raises(ApiVersionMismatchError) as ei:
        lg.request_login(
            "11111111-1111-1111-1111-111111111111",
            "22222222-2222-2222-2222-222222222222",
            api_version=276,
        )
    assert ei.value.tried_version == 276
    assert ei.value.status == 501

    vp = save_api_version(278, path=tmp_path / "version.json")
    assert json.loads(vp.read_text(encoding="utf-8"))["api_version"] == 278

    # 2. Full daily routine: CheckNewDay -> Stamp -> Adventures -> Claims -> Skip-farm (ticket floor)
    calls = []
    server_now = 1_797_900_000_000

    def game_handler(cid: int, pl: bytes):
        calls.append(cid)
        if cid == CMD_GET_HOME_INFO:
            return 0, _make_common() + encode_str("12345") + encode_str("Frown") + struct.pack(
                "<qihhhqihh", 0, 150, 10, 10, 1200, 0, 50, 0, 10
            )
        if cid == CMD_GET_USER_ITEM_AND_POINT_PROTO:
            pb = (
                _pf_varint(1, 500000)
                + _pf_bytes(2, _pf_varint(2, 12000))
                + _pf_bytes(3, _pf_varint(1, 0) + _pf_varint(2, 100))
                + _pf_bytes(4, _pf_varint(1, 8) + _pf_varint(2, 0) + _pf_varint(3, 2500))
            )
            return 0, _make_common() + struct.pack("<iii", 1, 100, 1) + encode_bytes_list(gzip.compress(pb))
        if cid == CMD_GET_ITEMS_PROTO:
            pb = _pf_bytes(15, _pf_bytes(1, b"tutorial_first") + _pf_bytes(2, b"18"))
            return 0, _make_common() + struct.pack("<iii", 1, 100, 1) + encode_bytes_list(gzip.compress(pb))
        if cid == CMD_GET_STORY_MODE_STATUS_PROTO:
            return 0, _make_common() + struct.pack("<iii", 1, 100, 1) + encode_bytes_list(b"")
        if cid == CMD_GET_VERSION:
            return 0, _make_common() + struct.pack("<iii", 581807, 582510, 34822)
        if cid == CMD_CHECK_NEW_DAY:
            return 0, _make_common() + struct.pack("<Bii", 1, 5, 5)
        if cid == CMD_GET_STAMP_STATUS:
            entry = struct.pack("<iiiBqqB", 100, 100, 3, 2, 1000, 2000, 1)
            return 0, _make_common() + encode_vlong(1) + entry
        if cid == CMD_GET_STAMP_REWARD:
            return 0, _make_common() + b"\x00" * 16
        if cid == CMD_GET_DISPATCH_INFO:
            # 1 ready slot (dlId=0, diId=5, arr <= _make_common().serverTime) + 1 idle slot (dlId=1)
            slot0 = struct.pack("<hBBhhqhq", 0, 0, 2, -1, -1, 999, 5, 1_699_000_000_000) + encode_vlong(0) + struct.pack("<ih", -1, -1)
            slot1 = struct.pack("<hBBhhqhq", 1, 0, 1, -1, -1, 0, -1, 0) + encode_vlong(0) + struct.pack("<ih", -1, -1)
            return 0, _make_common() + encode_vlong(2) + slot0 + slot1 + encode_vlong(0) + struct.pack("<i", 30)
        if cid == CMD_COMPLETE_DISPATCH_PROTO:
            return 0, _make_common()
        if cid in (CMD_GET_MISSION_REWARD_BULK_PROTO, CMD_GET_PRESENT_BOX_PROTO, CMD_RECEIVE_PRESENT_BOX_PROTO):
            if cid == CMD_GET_PRESENT_BOX_PROTO:
                return 0, _make_common() + struct.pack("<iii", 1, 100, 1) + encode_bytes_list(b"")
            return 0, _make_common()
        if cid == CMD_PLAY_STORY_BATTLE:
            return 0, _make_common() + struct.pack("<q", 0) + encode_str("SKIP_KEY_1")
        if cid == CMD_GET_RESULT_STORY_BATTLE_PROTO:
            return 0, _make_common() + b"\x00" * 16
        return 0, _make_common()

    api = HeadlessApiClient("fake", 34210, transport=FakeTransport(game_handler))
    creds = AccountCredentials(
        name="daily1",
        guid="11111111-1111-1111-1111-111111111111",
        key="22222222-2222-2222-2222-222222222222",
    )
    runner = HeadlessRunner(creds, api=api, accounts_dir=tmp_path)
    res = runner.run_daily(skip_stage=10010104, max_runs=2, ticket_floor=50, run_delay=0.0)

    assert res["checkin"]["newDay"] is True
    assert res["stamps"]["claimed"] == 1
    assert res["adventures"]["ready"] == 1 and res["adventures"]["completed"] == 1
    assert res["skipFarm"]["runs"] == 2
    assert CMD_COMPLETE_DISPATCH_PROTO in calls
    assert CMD_GET_STAMP_REWARD in calls

    ap = build_parser()
    a_d = ap.parse_args(["daily", "--skip-stage", "10010104", "--max-runs", "3", "--ticket-floor", "100"])
    assert a_d.cmd == "daily" and a_d.skip_stage == 10010104 and a_d.max_runs == 3
    a_cv = ap.parse_args(["check-version", "--save"])
    assert a_cv.cmd == "check-version" and a_cv.save is True
    a_sv = ap.parse_args(["set-version", "278"])
    assert a_sv.cmd == "set-version" and a_sv.version == 278


def test_prefs_store_and_tui_navigation(tmp_path):
    from io import StringIO
    from rich.console import Console
    from frown.prefs import FrownPrefs, load_prefs, save_prefs
    from frown.tui import FrownTUI, MenuItem, _move_cursor, build_card

    # 1. Preferences roundtrip & list_accounts skips prefs.json
    p = FrownPrefs(active_account="main1", speed="turbo", auto_claim=False, skip_runs=3, ticket_floor=100)
    save_prefs(p, accounts_dir=tmp_path)
    loaded = load_prefs(accounts_dir=tmp_path)
    assert loaded.active_account == "main1"
    assert loaded.speed == "turbo"
    assert loaded.auto_claim is False
    assert loaded.skip_runs == 3
    assert loaded.ticket_floor == 100
    assert list_accounts(accounts_dir=tmp_path) == []

    # 2. Cursor skips dividers and disabled items cleanly
    items = [
        MenuItem("Story", value="story"),
        MenuItem("", divider=True),
        MenuItem("Events", hint="Coming soon", value="events", disabled=True),
        MenuItem("Exit", value="exit"),
    ]
    assert _move_cursor(items, 0, 1) == 3
    assert _move_cursor(items, 3, -1) == 0

    # 3. First-time user (0 accounts) opens Setup -> Help -> Back -> Exit cleanly
    keys_first = iter(["down", "down", "down", "enter", "esc", "esc"])
    buf1 = StringIO()
    con1 = Console(file=buf1, width=80, force_terminal=False)
    app1 = FrownTUI(accounts_dir=tmp_path, console=con1, key_reader=lambda: next(keys_first))
    assert app1.run() == 0

    # 4. Returning user (1 account) opens Main -> Settings -> cycle speed -> auto-claim toggle -> Back -> Exit
    save_account(
        AccountCredentials(
            name="hero1",
            guid="11111111-1111-1111-1111-111111111111",
            key="22222222-2222-2222-2222-222222222222",
            player_name="Frown",
            player_id="6651928137",
            bnid_linked=True,
            auth_source="bnid",
        ),
        accounts_dir=tmp_path,
    )
    # Main: cursor 0=Start, 1=Accounts, 2=Settings -> enter -> speed (enter) -> down -> auto_claim (enter) -> esc -> esc
    keys_ret = iter(["down", "down", "enter", "enter", "down", "enter", "esc", "esc"])
    buf2 = StringIO()
    con2 = Console(file=buf2, width=80, force_terminal=False)
    app2 = FrownTUI(accounts_dir=tmp_path, console=con2, key_reader=lambda: next(keys_ret))
    assert app2.run() == 0

    # Preferences persisted to disk!
    reloaded = load_prefs(accounts_dir=tmp_path)
    assert reloaded.active_account == "hero1"
    assert reloaded.speed == "safe"  # cycled from turbo -> safe
    assert reloaded.auto_claim is True  # toggled from False -> True

    # 5. Card render smoke check
    card = build_card(title="FROWN", subtitle="Test", badge=("READY", "success"), items=items, cursor=0)
    out_buf = StringIO()
    Console(file=out_buf, width=80).print(card)
    rendered = out_buf.getvalue()
    assert "FROWN" in rendered and "READY" in rendered and "Story" in rendered


def test_per_account_lock_prevents_same_account_collision(tmp_path):
    import os
    import pytest
    from frown.headless.auth import AccountBusyError, account_lock

    # Reclaiming stale lock from a dead PID succeeds cleanly
    lock_dir = tmp_path / ".locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    (lock_dir / "multi1.lock").write_text("99999999", encoding="utf-8")

    with account_lock("multi1", accounts_dir=tmp_path) as lf:
        assert lf.exists()
        assert lf.read_text(encoding="utf-8") == str(os.getpid())
        # Two different accounts lock concurrently with zero collision!
        with account_lock("multi2", accounts_dir=tmp_path) as lf2:
            assert lf2.exists()
    assert not lf.exists()

    # Active lock owned by another live PID raises AccountBusyError
    # Simulate another live PID by writing parent PID (which is alive and != current PID)
    ppid = os.getppid()
    if ppid and ppid != os.getpid():
        (lock_dir / "multi1.lock").write_text(str(ppid), encoding="utf-8")
        with pytest.raises(AccountBusyError, match="already running"):
            with account_lock("multi1", accounts_dir=tmp_path):
                pass


def test_event_discovery_story_prereqs_and_farm_events(tmp_path):
    from frown.cli import _format_error, build_parser
    from frown.headless.protocol import CMD_GET_STORY_INFO_PROTO, CodebookError

    assert "already linked" in _format_error(CodebookError("err", status=701)).lower()

    # Fake master with:
    # - 800211: requires Main Story 10010707 (NOT cleared -> MUST be locked_by_story!)
    # - 580001010: requires Main Story 10010206 (cleared -> unlocked!)
    # - 580002010: requires Event 580001010 (chained -> MUST run AFTER 580001010!)
    # - 31100101, 31100102: restricted group returning 15006 -> skips entire group cleanly!
    master_rows = [
        [800211, 1, 0, 6, -1, -1, -1, -1, -1, -1, -1, 0, 1, 1, 0, 10010707, 1],
        [580001010, 1, 0, 6, -1, -1, -1, -1, -1, -1, -1, 0, 0, 0, 0, 10010206, 0],
        [580002010, 1, 0, 6, -1, -1, -1, -1, -1, -1, -1, 0, 0, 0, 0, 580001010, 0],
        [31100101, 1, 0, 6, -1, -1, -1, 4, 60127, -1, -1, 0, 11, 2, -1, -1, 3],
        [31100102, 1, 0, 6, -1, 0, 31100101, 4, 60127, -1, -1, 0, 11, 2, 0, 31100101, 3],
        [31100201, 1, 0, 6, -1, -1, -1, 4, 60128, -1, -1, 0, 11, 2, -1, -1, 3],
        [31560502, 1, 0, 6, -1, -1, -1, -1, -1, -1, -1, 0, 1, 1, -1, -1, 1],
    ]
    master_path = tmp_path / "story_master_dump.json"
    master_path.write_text(json.dumps(master_rows), encoding="utf-8")
    real_tpl = Path(__file__).resolve().parents[1] / "data" / "api" / "templates" / "story_upload_template.gz"

    played = []

    def handler(cid: int, pl: bytes):
        if cid == CMD_GET_STORY_INFO_PROTO:
            # Return 800211, 58000201 (out of order!), 58000101, 31100101, 31100102
            pb = b"".join(
                _pf_bytes(1, _pf_varint(1, 2) + _pf_varint(2, lid) + _pf_varint(3, 0) + _pf_varint(4, 0))
                for lid in (800211, 58000201, 58000101, 31100101, 31100102, 31100201, 31560502)
            )
            return 0, _make_common() + struct.pack("<iii", 1, 100, 1) + encode_bytes_list(gzip.compress(pb))
        if cid == CMD_GET_STORY_MODE_STATUS_PROTO:
            # Only Main Story 10010206 is cleared (10010707 is NOT cleared!)
            pb = _pf_bytes(1, _pf_varint(7, 10010206) + _pf_varint(8, 2))
            return 0, _make_common() + struct.pack("<iii", 1, 100, 1) + encode_bytes_list(gzip.compress(pb))
        if cid == CMD_GET_ITEMS_PROTO:
            party = _pf_varint(1, 0) + _pf_varint(3, 9000) + _pf_varint(3, 0)
            pb = _pf_bytes(21, party)
            return 0, _make_common() + struct.pack("<iii", 1, 100, 1) + encode_bytes_list(gzip.compress(pb))
        if cid == CMD_PLAY_STORY_BATTLE:
            sid = struct.unpack_from("<i", pl, 0)[0]
            played.append(sid)
            if sid == 31100101:
                return 15006, b""
            if sid == 31100201:
                return 15008, b""
            if sid == 31560502:
                return 15020, b""
            return 0, _make_common() + struct.pack("<q", 0) + encode_str(f"EV_{sid}")
        if cid in (CMD_UPLOAD_MISSION_PROGRESS_PROTO, CMD_GET_RESULT_STORY_BATTLE_PROTO, CMD_GET_MISSION_REWARD_BULK_PROTO):
            return 0, _make_common() + b"\x00" * 16
        if cid == CMD_GET_PRESENT_BOX_PROTO:
            return 0, _make_common() + struct.pack("<iii", 1, 100, 1) + encode_bytes_list(b"")
        return 0, _make_common()

    api = HeadlessApiClient("fake", 34210, transport=FakeTransport(handler))
    creds = AccountCredentials(name="ev1", guid="11111111-1111-1111-1111-111111111111", key="22222222-2222-2222-2222-222222222222")
    runner = HeadlessRunner(creds, api=api, story_master_path=master_path, upload_template_path=real_tpl, accounts_dir=tmp_path)

    disc = runner.discover_live_events(only_incomplete=True)
    # 800211 must be locked behind Main Story 10010707
    assert [x["storyId"] for x in disc["lockedByStory"]] == [800211]
    # 580001010 MUST come before 580002010 in topological order
    playable_ids = [x["storyId"] for x in disc["playable"]]
    assert playable_ids.index(580001010) < playable_ids.index(580002010)
    assert 800211 not in playable_ids

    res = runner.farm_events(only_incomplete=True, speed="turbo", battle_delay=0.0, inter_stage_delay=0.0)
    assert res["cleared"] == 2  # 580001010 + 580002010
    assert res["skipped_restricted"] == 4  # 31100101+02 (15006), 31100201 (15008), 31560502 (15020)
    assert res["locked_by_story_count"] == 1
    assert res["failed"] == []
    assert 800211 not in played
    assert 31100102 not in played  # never even sent Play for stage 2 of restricted group!

    ap = build_parser()
    a = ap.parse_args(["events", "list", "--zero-en"])
    assert a.cmd == "events" and a.action == "list" and a.zero_en is True


def test_event_master_join_and_roster_aware_staging(tmp_path):
    from frown.headless.protocol import CMD_GET_STORY_INFO_PROTO, CMD_UPDATE_PARTY_INFO

    # Synthetic story_master:
    # - 30220000 (normal) + 31220000 (hard, requires 30220000): mapped via story_event_group.id_ = 90171 (Original Series)
    # - 31100301: requires char 183 (NOT owned -> skip with 0 Play calls!)
    # - 31100303: same group, requires char 191 (OWNED in box, NOT in Party 1 -> auto-stages Party 7 & CLEARS!)
    # - 30502005: requires tag 50010 AND tag 50044 (account owns char 0 with 50010 and char 87 with 50044 -> stages & CLEARS!)
    master_rows = [
        [30220000, 1, 0, 6, -1, -1, -1, -1, -1, -1, -1, 0, 0, 0, -1, -1, 1],
        [31220000, 1, 1, 6, -1, 0, 30220000, -1, -1, -1, -1, 0, 0, 0, -1, -1, 1],
        [31100301, 1, 0, 6, -1, -1, -1, 5, 183, -1, -1, 0, 0, 0, -1, -1, 1],
        [31100303, 1, 0, 6, -1, -1, -1, 5, 191, -1, -1, 0, 0, 0, -1, -1, 1],
        [30502005, 1, 0, 6, -1, -1, -1, 3, 50010, 3, 50044, 0, 0, 0, -1, -1, 1],
    ]
    event_master = {
        "story_event": [[22000, 1, 20, 22000], [101003, 3, 24, 101003], [50020, 3, 20, 50020]],
        "story_event_group": [
            [90171, 22000, 1, 30220000, 31220000, -1, -1],
            [31100301, 101003, 1, 31100301, -1, -1, -1],
            [31100303, 101003, 3, 31100303, -1, -1, -1],
            [502005, 50020, 5, 30502005, -1, -1, -1],
        ],
    }
    char_tags = {
        "9000": {"r": 1, "a": 6, "g": 0, "ll": 0, "ev": 0, "e": [50000]},
        "0": {"r": 2, "a": 4, "g": 10, "ll": 0, "ev": 0, "e": [50010]},
        "87": {"r": 3, "a": 1, "g": 20, "ll": 0, "ev": 0, "e": [50044]},
        "191": {"r": 3, "a": 0, "g": 30, "ll": 0, "ev": 0, "e": [50010]},
    }
    master_p = tmp_path / "sm.json"
    ev_p = tmp_path / "em.json"
    ct_p = tmp_path / "ct.json"
    master_p.write_text(json.dumps(master_rows), encoding="utf-8")
    ev_p.write_text(json.dumps(event_master), encoding="utf-8")
    ct_p.write_text(json.dumps(char_tags), encoding="utf-8")
    real_tpl = Path(__file__).resolve().parents[1] / "data" / "api" / "templates" / "story_upload_template.gz"

    played = []
    staged_calls = []

    def handler(cid: int, pl: bytes):
        if cid == CMD_GET_STORY_INFO_PROTO:
            pb = b"".join(
                _pf_bytes(1, _pf_varint(1, 2) + _pf_varint(2, lid) + _pf_varint(3, 0) + _pf_varint(4, 0))
                for lid in (90171, 31100301, 31100303, 502005)
            )
            return 0, _make_common() + struct.pack("<iii", 1, 100, 1) + encode_bytes_list(gzip.compress(pb))
        if cid == CMD_GET_STORY_MODE_STATUS_PROTO:
            return 0, _make_common() + struct.pack("<iii", 1, 100, 1) + encode_bytes_list(b"")
        if cid == CMD_GET_ITEMS_PROTO:
            # Party 0 only has [9000, 0], Party 6 is spare; ownedChars has [9000, 0, 87, 191] (NO 183!)
            p0 = _pf_varint(1, 0) + _pf_bytes(3, _pf_varint(1, 9000) + _pf_varint(2, 1)) + _pf_bytes(3, _pf_varint(1, 0) + _pf_varint(2, 2))
            p6 = _pf_varint(1, 6) + _pf_bytes(3, _pf_varint(1, 9000) + _pf_varint(2, 1))
            parties = _pf_varint(1, 0) + _pf_bytes(2, p0) + _pf_bytes(2, p6)
            chars = b"".join(_pf_bytes(1, _pf_varint(1, c) + _pf_varint(2, 100)) for c in (9000, 0, 87, 191))
            pb = chars + _pf_bytes(21, parties)
            return 0, _make_common() + struct.pack("<iii", 1, 100, 1) + encode_bytes_list(gzip.compress(pb))
        if cid == CMD_UPDATE_PARTY_INFO:
            staged_calls.append(pl)
            return 0, _make_common()
        if cid == CMD_PLAY_STORY_BATTLE:
            sid = struct.unpack_from("<i", pl, 0)[0]
            played.append(sid)
            return 0, _make_common() + struct.pack("<q", 0) + encode_str(f"EV_{sid}")
        if cid in (CMD_UPLOAD_MISSION_PROGRESS_PROTO, CMD_GET_RESULT_STORY_BATTLE_PROTO, CMD_GET_MISSION_REWARD_BULK_PROTO):
            return 0, _make_common() + b"\x00" * 16
        if cid == CMD_GET_PRESENT_BOX_PROTO:
            return 0, _make_common() + struct.pack("<iii", 1, 100, 1) + encode_bytes_list(b"")
        return 0, _make_common()

    api = HeadlessApiClient("fake", 34210, transport=FakeTransport(handler))
    creds = AccountCredentials(name="ev2", guid="11111111-1111-1111-1111-111111111111", key="22222222-2222-2222-2222-222222222222")
    runner = HeadlessRunner(
        creds,
        api=api,
        story_master_path=master_p,
        event_master_path=ev_p,
        char_tags_path=ct_p,
        upload_template_path=real_tpl,
        accounts_dir=tmp_path,
    )

    disc = runner.discover_live_events(only_incomplete=True)
    p_ids = [x["storyId"] for x in disc["playable"]]
    assert p_ids.index(30220000) < p_ids.index(31220000)  # Normal before Hard via seg.id_ = 90171!
    assert any(g["label"] == "Original Series (22000)" for g in disc["groups"])

    res = runner.farm_events(only_incomplete=True, speed="turbo", battle_delay=0.0, inter_stage_delay=0.0)
    assert res["cleared"] == 4  # 30220000, 31220000, 31100303 (staged 191!), 30502005 (staged 0+87!)
    assert res["skipped_restricted"] == 1  # ONLY 31100301 (missing char 183)
    assert 31100301 not in played  # 0 wasted Play calls for missing char!
    assert 31100303 in played and 30502005 in played
    assert len(staged_calls) >= 2  # auto-staged spare Party 7 for 191 and 0+87!
    assert res["failed"] == []


def test_guest_ally_15017_solo_fallback_and_32753_auto_refresh(tmp_path):
    from frown.headless.protocol import CMD_GET_STORY_INFO_PROTO, CMD_UPDATE_PARTY_INFO

    # 1. GetHomeInfo auto-recovers from BOTH status=32752 (ROM version) and status=32753 (master/asset version)
    for err_code in (32752, 32753):
        home_calls = {"n": 0, "checked": 0, "sent_rv": None}

        def h_ver_up(cid: int, pl: bytes, _err=err_code, _hc=home_calls):
            if cid == CMD_GET_HOME_INFO:
                _hc["n"] += 1
                if _hc["n"] == 1:
                    return _err, b""
                return 0, _make_common() + encode_str("999") + encode_str("Hero") + struct.pack(
                    "<qihhhqihh", 0, 155, 10, 10, 1200, 0, 1592, 0, 10
                )
            if cid == CMD_GET_VERSION:
                return 0, _make_common() + struct.pack("<iiii", 583654, 583660, 34822, 34822)
            if cid == CMD_CHECK_NEW_DAY:
                _hc["checked"] += 1
                _hc["sent_rv"] = struct.unpack_from("<iiii", pl, 8)
                return 0, _make_common() + struct.pack("<Bii", 1, 2, 1)
            return 0, _make_common()

        api_h = HeadlessApiClient("fake", 34210, transport=FakeTransport(h_ver_up))
        info = api_h.get_home_info()
        assert home_calls["checked"] == 1
        assert home_calls["sent_rv"] == (583654, 583660, 34822, 34822)
        assert info["zlv"] == 155 and info["subtank"] == 1592

    # 2. bel=2 stage with guest ally (like 30294003): 2-fighter deploy returns 15017 -> solo [191] succeeds!
    master_rows = [[30294003, 1, 0, 6, 2, -1, -1, 5, 191, -1, -1, 0, 0, 0, -1, -1, 1]]
    master_p = tmp_path / "sm.json"
    ev_p = tmp_path / "em.json"
    ct_p = tmp_path / "ct.json"
    master_p.write_text(json.dumps(master_rows), encoding="utf-8")
    ev_p.write_text(json.dumps({"story_event": [[29400, 3, 24, 29400]], "story_event_group": [[30294003, 29400, 3, 30294003, -1, -1, -1]]}), encoding="utf-8")
    ct_p.write_text(json.dumps({"9000": {"r": 1, "a": 6, "g": 0, "ll": 0, "ev": 0, "e": []}, "191": {"r": 3, "a": 0, "g": 30, "ll": 1, "ev": 0, "e": []}}), encoding="utf-8")
    real_tpl = Path(__file__).resolve().parents[1] / "data" / "api" / "templates" / "story_upload_template.gz"

    attempts = []

    def h_ev(cid: int, pl: bytes):
        if cid == CMD_GET_STORY_INFO_PROTO:
            pb = _pf_bytes(1, _pf_varint(1, 2) + _pf_varint(2, 30294003) + _pf_varint(3, 0) + _pf_varint(4, 0))
            return 0, _make_common() + struct.pack("<iii", 1, 100, 1) + encode_bytes_list(gzip.compress(pb))
        if cid == CMD_GET_STORY_MODE_STATUS_PROTO:
            return 0, _make_common() + struct.pack("<iii", 1, 100, 1) + encode_bytes_list(b"")
        if cid == CMD_GET_ITEMS_PROTO:
            p0 = _pf_varint(1, 0) + _pf_bytes(3, _pf_varint(1, 9000) + _pf_varint(2, 1))
            p6 = _pf_varint(1, 6) + _pf_bytes(3, _pf_varint(1, 9000) + _pf_varint(2, 1))
            parties = _pf_varint(1, 0) + _pf_bytes(2, p0) + _pf_bytes(2, p6)
            chars = b"".join(_pf_bytes(1, _pf_varint(1, c) + _pf_varint(2, 100)) for c in (9000, 191))
            return 0, _make_common() + struct.pack("<iii", 1, 100, 1) + encode_bytes_list(gzip.compress(chars + _pf_bytes(21, parties)))
        if cid == CMD_UPDATE_PARTY_INFO:
            return 0, _make_common()
        if cid == CMD_PLAY_STORY_BATTLE:
            # payload: storyId(i), partyId(B), 6*i members...
            m_list = list(struct.unpack_from("<6i", pl, 5))
            attempts.append(m_list)
            active = [m for m in m_list if m >= 0]
            if len(active) > 1:
                return 15017, b""
            return 0, _make_common() + struct.pack("<q", 0) + encode_str("EV_SOLO")
        if cid in (CMD_UPLOAD_MISSION_PROGRESS_PROTO, CMD_GET_RESULT_STORY_BATTLE_PROTO, CMD_GET_MISSION_REWARD_BULK_PROTO):
            return 0, _make_common() + b"\x00" * 16
        if cid == CMD_GET_PRESENT_BOX_PROTO:
            return 0, _make_common() + struct.pack("<iii", 1, 100, 1) + encode_bytes_list(b"")
        return 0, _make_common()

    api_ev = HeadlessApiClient("fake", 34210, transport=FakeTransport(h_ev))
    creds = AccountCredentials(name="ev3", guid="11111111-1111-1111-1111-111111111111", key="22222222-2222-2222-2222-222222222222")
    runner = HeadlessRunner(creds, api=api_ev, story_master_path=master_p, event_master_path=ev_p, char_tags_path=ct_p, upload_template_path=real_tpl, accounts_dir=tmp_path)
    res = runner.farm_events(only_incomplete=True, speed="turbo", battle_delay=0.0, inter_stage_delay=0.0)
    assert res["cleared"] == 1
    assert res["failed"] == []
    assert attempts[0][:2] == [191, 9000] and attempts[1][:2] == [191, -1]


def test_bnid_rom_region_zero_and_transfer_preview():
    from frown.headless.protocol import (
        CMD_LOGIN_REQUEST_USER_INFO_WITH_SNS,
        ROM_REGION_WW,
        ROM_TYPE_WW,
        SNS_BNID,
        LoginApiClient,
    )

    assert ROM_TYPE_WW == 2
    assert ROM_REGION_WW == 0  # ClientRequest.kLoginAPISnsIdLoginRomRegion = 0

    seen = []

    def login_handler(cid: int, pl: bytes):
        seen.append((cid, pl))
        assert cid == CMD_LOGIN_REQUEST_USER_INFO_WITH_SNS
        assert pl[0] == 0  # romRegion=0 (WW)
        assert pl[1] == SNS_BNID
        # Exact IL2CPP RequestUserInfoWithSnsIdResponse layout: ReadByte + String10 + String10 + ReadShortLE
        body = bytes([2]) + encode_str("9999999999") + encode_str("player1") + struct.pack("<h", 0)
        return 0, body

    login = LoginApiClient(transport=FakeTransport(login_handler))
    info = login.request_user_info_with_sns(SNS_BNID, "oauth_code_123")
    assert info["regionId"] == 2
    assert info["playerId"] == "9999999999"
    assert info["playerName"] == "player1"
    assert info["remainingTime"] == 0
    assert len(seen) == 1


def test_master_sync_cdn_decode_and_incremental_update(tmp_path):
    import zlib
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    from frown.headless.master_sync import (
        _AES_IV,
        _AES_KEY,
        build_master_url,
        master_dir_hash,
        master_file_hash,
        sync_masters_from_cdn,
    )

    # Live-verified CDN hash parity (master=583654)
    assert master_dir_hash(583654) == "c420b9237f36ae3474cb9e43efc533a90497b422"
    assert master_file_hash("story_event_group") == "d6d7f66b90aee4ab3855555598a4fb8d"
    assert build_master_url(583654, "StoryGroup").endswith(
        "/c420b9237f36ae3474cb9e43efc533a90497b422/m/" + master_file_hash("StoryGroup")
    )

    def _enc_group(obj: dict) -> bytes:
        gz = gzip.compress(json.dumps(obj).encode("utf-8"))
        pad = 16 - (len(gz) % 16)
        padded = gz + bytes([pad]) * pad
        enc = Cipher(algorithms.AES(_AES_KEY), modes.CBC(_AES_IV)).encryptor()
        return enc.update(padded) + enc.finalize()

    def _enc_manifest(obj: dict) -> bytes:
        raw = json.dumps(obj).encode("utf-8")
        return zlib.compress(bytes(b ^ 0xFF for b in raw))

    manifest_blob = _enc_manifest(
        {
            "data_": {
                "masterversion_": {"version_": 583654},
                "storygroup_": {"version_": 583654},
                "charactergroup_": {"version_": 583464},
                "missiongroup_": {"version_": 583654},
            }
        }
    )
    sg_blob = _enc_group(
        {
            "data_": {
                "story_challenge_master_": {
                    "data_": [
                        {
                            "challenge_master_id_": 30000101,
                            "challenge1_id_": 1,
                            "challenge2_id_": 2,
                            "challenge3_id_": -1,
                            "challenge4_id_": -1,
                            "challenge5_id_": -1,
                            "challenge6_id_": -1,
                            "challenge7_id_": -1,
                        }
                    ]
                },
                "story_master_": {
                    "data_": [
                        {
                            "story_master_id_": 30000101,
                            "battle_type_": 1,
                            "difficulty_type_": 0,
                            "party_entry_person_limit_": 6,
                            "battle_entry_person_limit_": -1,
                            "story_unlock_id_": -1,
                            "story_unlock_param1_": -1,
                            "story_sorty1_id_": -1,
                            "story_sorty1_param1_": -1,
                            "story_sorty2_id_": -1,
                            "story_sorty2_param1_": -1,
                            "support_ability_use_enable_": 0,
                            "story_challenge_master_id_": 30000101,
                            "story_playable1_id_": -1,
                            "story_playable1_param1_": -1,
                            "consumption_stamina_": 1,
                        }
                    ]
                },
                "story_event_": {
                    "data_": [
                        {
                            "story_event_id_": 1,
                            "story_event_group_id_": 1,
                            "story_event_tab_group_id_": 1,
                            "story_event_mode_id_": 20,
                        }
                    ]
                },
                "story_event_group_": {
                    "data_": [
                        {
                            "id_": 0,
                            "story_event_group_id_": 1,
                            "story_event_episode_id_": 1,
                            "story_event_story_master_normal_id_": 30000101,
                            "story_event_story_master_hard_id_": -1,
                            "story_event_story_master_scream_id_": -1,
                            "story_event_story_master_despair_id_": -1,
                        }
                    ]
                },
            }
        }
    )
    cg_blob = _enc_group(
        {
            "data_": {
                "character_property_master_": {
                    "data_": [
                        {
                            "character_id_": 9000,
                            "character_rarity_": 1,
                            "character_attribute_id_": 6,
                            "character_group_id_": 0,
                            "legends_limited_flag_": 0,
                            "event_character_flag_": 0,
                        }
                    ]
                },
                "character_element_correlation_master_": {
                    "data_": [
                        {"character_id_": 9000, "element_id_": 10000},
                        {"character_id_": 9000, "element_id_": 1},
                    ]
                },
            }
        }
    )

    mg_blob = _enc_group(
        {
            "data_": {
                "mission_set_master_": {
                    "data_": [
                        {
                            "mission_set_id_": 1,
                            "mission_type_": 2,
                            "release_flag_": 1,
                            "mission_unlock_id_": -1,
                            "mission_end_date_": "2100/1/1  0:00:00",
                        },
                        {
                            "mission_set_id_": 500,
                            "mission_type_": 2,
                            "release_flag_": 1,
                            "mission_unlock_id_": -1,
                            "mission_end_date_": "2100/1/1  0:00:00",
                        },
                        {
                            "mission_set_id_": 3201,
                            "mission_type_": 2,
                            "release_flag_": 1,
                            "mission_unlock_id_": -1,
                            "mission_start_date_": "2020/9/16  15:00:00",
                            "mission_end_date_": "2100/1/1  0:00:00",
                        },
                        {
                            "mission_set_id_": 8371,
                            "mission_type_": 2,
                            "release_flag_": 1,
                            "mission_unlock_id_": -1,
                            "mission_start_date_": "2026/12/23  15:00:00",
                            "mission_end_date_": "2026/12/31  15:00:00",
                        },
                        {
                            "mission_set_id_": 9999,
                            "mission_type_": 2,
                            "release_flag_": 1,
                            "mission_unlock_id_": 55,  # locked paid/key set -> ignored
                            "mission_start_date_": "2026/12/23  15:00:00",
                            "mission_end_date_": "2027/1/13  15:00:00",
                        },
                    ]
                },
                "mission_master_": {
                    "data_": [
                        {"mission_set_id_": 1, "banner_id_": 1},
                        {"mission_set_id_": 500, "banner_id_": 500},
                        {"mission_set_id_": 3201, "banner_id_": 22000},
                        {"mission_set_id_": 8371, "banner_id_": 2612231},
                        {"mission_set_id_": 9999, "banner_id_": 999999},
                    ]
                },
            }
        }
    )

    urls_by_hash = {
        master_file_hash("OriginalMasterVersion"): manifest_blob,
        master_file_hash("StoryGroup"): sg_blob,
        master_file_hash("CharacterGroup"): cg_blob,
        master_file_hash("MissionGroup"): mg_blob,
    }
    fetched = []

    def fake_fetch(url: str) -> bytes:
        fetched.append(url)
        fh = url.rsplit("/", 1)[-1]
        return urls_by_hash[fh]

    # 1. Cold sync downloads manifest + StoryGroup + CharacterGroup + MissionGroup
    r1 = sync_masters_from_cdn(583654, data_dir=tmp_path, fetcher=fake_fetch)
    assert r1["ok"] is True and r1["updated"] is True
    assert r1["updatedGroups"] == ["StoryGroup", "CharacterGroup", "MissionGroup"]
    assert len(fetched) == 4

    sm = json.loads((tmp_path / "story_master_dump.json").read_text(encoding="utf-8"))
    assert sm == [[30000101, 1, 0, 6, -1, -1, -1, -1, -1, -1, -1, 0, 11, 2, -1, -1, 1, -1, -1, -1, -1]]
    em = json.loads((tmp_path / "event_master_dump.json").read_text(encoding="utf-8"))
    assert em == {"story_event": [[1, 1, 20, 1]], "story_event_group": [[0, 1, 1, 30000101, -1, -1, -1]]}
    ct = json.loads((tmp_path / "character_tags_dump.json").read_text(encoding="utf-8"))
    assert ct == {"9000": {"r": 1, "a": 6, "g": 0, "ll": 0, "ev": 0, "e": [1, 10000]}}
    pb = json.loads((tmp_path / "permanent_event_banners.json").read_text(encoding="utf-8"))
    assert pb["banner_ids"] == [1, 500, 22000]
    assert [b["id"] for b in pb["all_banners"]] == [1, 500, 22000, 2612231]

    # Dynamic JST date filtering: active during Dec 29 2026, dropped after Dec 31 2026
    from datetime import datetime, timedelta, timezone
    from frown.headless.runner import load_active_event_banner_ids

    jst = timezone(timedelta(hours=9))
    during = datetime(2026, 12, 29, 12, 0, 0, tzinfo=jst)
    after_end = datetime(2027, 1, 2, 12, 0, 0, tzinfo=jst)
    assert load_active_event_banner_ids(tmp_path / "permanent_event_banners.json", now=during) == [1, 500, 22000, 2612231]
    assert load_active_event_banner_ids(tmp_path / "permanent_event_banners.json", now=after_end) == [1, 500, 22000]
    assert load_active_event_banner_ids(tmp_path / "permanent_event_banners.json", include_temporary=False, now=during) == [1, 500, 22000]

    # 2. Same master_version -> 0 HTTP requests (instant no-op)
    r2 = sync_masters_from_cdn(583654, data_dir=tmp_path, fetcher=fake_fetch)
    assert r2["ok"] is True and r2["updated"] is False
    assert len(fetched) == 4

    # 3. Minor server bump (583655) where group versions unchanged -> only manifest fetched!
    r3 = sync_masters_from_cdn(583655, data_dir=tmp_path, fetcher=fake_fetch)
    assert r3["ok"] is True and r3["updated"] is False
    assert len(fetched) == 5


def test_decode_present_ids_raw_and_gzip_protobuf():
    from frown.headless.codec import compute_challenge_mask, decode_present_ids

    # Build a real GetPresentBoxMessage protobuf (repeated f1 -> entry{f1=presentBoxId})
    raw = _pf_bytes(1, _pf_varint(1, 9000111)) + _pf_bytes(1, _pf_varint(1, 9000222))
    assert decode_present_ids(raw) == [9000111, 9000222]
    assert decode_present_ids(gzip.compress(raw)) == [9000111, 9000222]
    assert decode_present_ids(b"") == []
    assert compute_challenge_mask([1, 3, 13, -1, -1, -1, -1]) == 111
    assert compute_challenge_mask([1, 2, 3, 4, 5, 6, 7]) == 1111111


def test_bnid_two_step_transfer_wire_format_cooldown_and_errors(tmp_path: Path):
    import uuid
    from frown.cli import _format_error
    from frown.headless.auth import import_bnid_account
    from frown.headless.protocol import (
        CMD_LOGIN_REQUEST_LOGIN_ID,
        CMD_LOGIN_REQUEST_USER_INFO_WITH_SNS,
        CodebookError,
        LoginApiClient,
        ROM_REGION_WW,
        SNS_BNID,
        TransferCooldownError,
    )

    # 1. Exact 2-step official transfer on ONE LoginApiClient socket:
    #    Step 1: RequestUserInfoWithSnsId (0x0002) -> uint8 regionId + String10 playerId + String10 playerName + int16 remainingTime
    #    Step 2: RequestLoginId (0x0003) -> 16B newGuid.bytes_le + 16B newKey.bytes_le -> uint64 uid + String2 region + String2 lang
    seen: list[tuple[int, bytes]] = []

    def ok_handler(cid: int, pl: bytes):
        seen.append((cid, pl))
        if cid == CMD_LOGIN_REQUEST_USER_INFO_WITH_SNS:
            assert pl == bytes([ROM_REGION_WW, SNS_BNID]) + encode_str("OAUTH_CODE_42") + encode_str("")
            body = bytes([2]) + encode_str("12345678901") + encode_str("ExistingAcc") + struct.pack("<h", 0)
            return 0, body
        if cid == CMD_LOGIN_REQUEST_LOGIN_ID:
            assert len(pl) == 32
            # Verify both 16-byte slices decode cleanly as valid little-endian UUIDs
            assert uuid.UUID(bytes_le=pl[:16]) != uuid.UUID(bytes_le=pl[16:32])
            body = struct.pack("<Q", 987654321012345) + encode_str("US") + encode_str("EN")
            return 0, body
        raise AssertionError(f"Unexpected cmdId {cid:#x}")

    tr = FakeTransport(ok_handler)
    login = LoginApiClient(transport=tr)
    creds = import_bnid_account(
        "existing1",
        "https://dble.bn-ent.net/?code=OAUTH_CODE_42&state=ok",
        accounts_dir=tmp_path,
        login_client=login,
    )
    assert [c for c, _ in seen] == [CMD_LOGIN_REQUEST_USER_INFO_WITH_SNS, CMD_LOGIN_REQUEST_LOGIN_ID]
    assert creds.uid == 987654321012345
    assert creds.player_id == "12345678901"
    assert creds.player_name == "ExistingAcc"
    assert creds.region == "US"
    assert creds.lang == "EN"
    assert creds.bnid_linked is True
    assert creds.auth_source == "bnid"
    # Verify exact bytes sent in Step 2 match the saved (guid, key)
    assert seen[1][1] == uuid.UUID(creds.guid).bytes_le + uuid.UUID(creds.key).bytes_le
    assert load_account("existing1", accounts_dir=tmp_path).player_name == "ExistingAcc"

    # 2. Active 24-hour transfer cooldown (remainingTime >= 1) stops before RequestLoginId (0x0003)
    cd_calls: list[int] = []

    def cooldown_handler(cid: int, pl: bytes):
        cd_calls.append(cid)
        assert cid == CMD_LOGIN_REQUEST_USER_INFO_WITH_SNS
        return 0, bytes([2]) + encode_str("111222333") + encode_str("CooldownAcc") + struct.pack("<h", 12)

    cd_login = LoginApiClient(transport=FakeTransport(cooldown_handler))
    with pytest.raises(TransferCooldownError) as ei:
        import_bnid_account("cd_acc", "CODE_CD", accounts_dir=tmp_path, login_client=cd_login)
    assert cd_calls == [CMD_LOGIN_REQUEST_USER_INFO_WITH_SNS]
    assert "24 hours" in _format_error(ei.value)
    assert not (tmp_path / "cd_acc.json").exists()

    # 3. NotFound (1003) on RequestUserInfoWithSnsId & InvalidRequest (1006) friendly error messages
    nf_login = LoginApiClient(transport=FakeTransport(lambda c, p: (1003, b"")))
    with pytest.raises(CodebookError) as nf_ei:
        import_bnid_account("nf_acc", "CODE_NF", accounts_dir=tmp_path, login_client=nf_login)
    assert nf_ei.value.status == 1003
    assert "No Global DB Legends account found" in _format_error(nf_ei.value)
    assert "24-hour transfer cooldown" in _format_error(CodebookError("err", status=1006))


def test_global_ios_platform_wire_format_and_existing_account_warning(tmp_path: Path):
    from frown.cli import FrownController, build_parser
    from frown.headless.auth import import_bnid_account
    from frown.headless.protocol import (
        CMD_CREATE_USER,
        CMD_LOGIN_REQUEST_LOGIN_ID,
        CMD_LOGIN_REQUEST_USER_INFO_WITH_SNS,
        CMD_LOGIN_USER,
        LoginApiClient,
        PLATFORM_ANDROID,
        PLATFORM_IOS,
        ROM_TYPE_WW,
        normalize_platform,
        platform_label,
        resolve_platform_id,
    )

    # 1. Platform normalization and Bandai platformId byte mapping (live-verified via GetShopItemListProto)
    assert normalize_platform(None) == "android"
    assert normalize_platform("Android") == "android"
    assert normalize_platform("iOS") == "ios"
    assert resolve_platform_id("android") == PLATFORM_ANDROID == 1
    assert resolve_platform_id("ios") == PLATFORM_IOS == 2
    assert platform_label("android") == "Android"
    assert platform_label("ios") == "iOS"
    with pytest.raises(ValueError):
        normalize_platform("windows_phone")

    # 2. Legacy accounts JSON without "platform" defaults cleanly to "android"
    legacy_path = tmp_path / "legacy1.json"
    legacy_path.write_text(
        json.dumps({"name": "legacy1", "guid": "11111111-1111-1111-1111-111111111111", "key": "22222222-2222-2222-2222-222222222222"}),
        encoding="utf-8",
    )
    leg = load_account("legacy1", accounts_dir=tmp_path)
    assert leg.platform == "android"

    # 3. iOS credentials generate uppercase UUID device ID and send platform_id=2 on CreateUser & LoginUser
    ios_creds = AccountCredentials(
        name="ios1",
        guid="11111111-1111-1111-1111-111111111111",
        key="22222222-2222-2222-2222-222222222222",
        platform="ios",
    )
    assert ios_creds.platform == "ios"
    assert len(ios_creds.platform_user_id) == 36 and "-" in ios_creds.platform_user_id
    save_account(ios_creds, accounts_dir=tmp_path)
    assert load_account("ios1", accounts_dir=tmp_path).platform == "ios"

    wire_seen: list[tuple[int, bytes]] = []

    def game_handler(cid: int, pl: bytes):
        wire_seen.append((cid, pl))
        return 0, _make_common()

    api = HeadlessApiClient("fake", 34210, transport=FakeTransport(game_handler))
    api.create_user(platform_id=PLATFORM_IOS, platform_user_id=ios_creds.platform_user_id)
    api.login_user(platform_id=PLATFORM_IOS, platform_user_id=ios_creds.platform_user_id)
    assert wire_seen[0][0] == CMD_CREATE_USER and wire_seen[0][1][0] == ROM_TYPE_WW and wire_seen[0][1][1] == PLATFORM_IOS
    assert wire_seen[1][0] == CMD_LOGIN_USER and wire_seen[1][1][0] == ROM_TYPE_WW and wire_seen[1][1][1] == PLATFORM_IOS

    # 4. import_bnid_account persists platform="ios" cleanly
    def ios_login_handler(cid: int, pl: bytes):
        if cid == CMD_LOGIN_REQUEST_USER_INFO_WITH_SNS:
            return 0, bytes([2]) + encode_str("555666777") + encode_str("IosPlayer") + struct.pack("<h", 0)
        if cid == CMD_LOGIN_REQUEST_LOGIN_ID:
            return 0, struct.pack("<Q", 444555666) + encode_str("US") + encode_str("EN")
        raise AssertionError(f"Unexpected {cid:#x}")

    imp = import_bnid_account(
        "ios_imp",
        "CODE_IOS",
        platform="ios",
        accounts_dir=tmp_path,
        login_client=LoginApiClient(transport=FakeTransport(ios_login_handler)),
    )
    assert imp.platform == "ios" and imp.player_name == "IosPlayer"
    assert load_account("ios_imp", accounts_dir=tmp_path).platform == "ios"

    # 5. CLI parser accepts --platform ios and login --yes; cancelling transfer warning aborts cleanly
    ap = build_parser()
    a_new = ap.parse_args(["new", "ios_fresh", "--platform", "ios"])
    assert a_new.platform == "ios"
    a_lg = ap.parse_args(["login", "ios_main", "--platform", "ios", "--yes"])
    assert a_lg.platform == "ios" and a_lg.yes is True

    import frown.cli as cli_mod
    ctrl = FrownController(accounts_dir=tmp_path)
    orig_confirm = cli_mod._confirm
    try:
        cli_mod._confirm = lambda prompt, **kw: False
        rc = ctrl.do_login("cancel_me", platform="ios")
        assert rc == 0
        assert not (tmp_path / "cancel_me.json").exists()
    finally:
        cli_mod._confirm = orig_confirm


def test_event_farming_fixes_support_16110_zpow_100_sorty3_clean_bench_15020_and_pass2(tmp_path: Path):
    from frown.headless.protocol import CMD_GET_STORY_INFO_PROTO, CMD_UPDATE_PARTY_INFO

    # Synthetic 21-column story master exercising all live-proven fixes:
    # 1. 702302 (Recommended 7024, unrestricted, supEnable=0): requires Party 0's equipped support 8022 (else 16110!)
    # 2. 30220001 (Original Series 22000, unrestricted): clears FIRST (unlocks char 614 via mission/stage drop!)
    # 3. 30220002 (Original Series 22000, daily 1/day cap -> returns 15020) + 30220003 (sibling in same group -> MUST STILL CLEAR!)
    # 4. 31093004 (Special 100093, s1=(3,50034) OR s2=(3,50011)): char 47 has zpow=45 (<100, unowned!), char 191 has 50011 ->
    #    MUST ignore char 47, MUST match OR rule with 191 alone, and MUST stage CLEAN Party 7 ([191, -1...], NO 9000 bench!)
    # 5. 35011609 (Recommended 100116, s1=(4,60759), s2=(14,14)): char 759 has 5065 < 9999 -> pre-skipped cleanly!
    # 6. 31035010 (Special 100035, s1=(4,60614)): locked initially until char 614 unlocks during Pass 1 -> MUST clear in Pass 1/2!
    master_rows = [
        [702302, 1, 0, 6, -1, -1, -1, -1, -1, -1, -1, 0, 1, 1, -1, -1, 1, -1, -1, -1, -1],
        [30220001, 1, 0, 6, -1, -1, -1, -1, -1, -1, -1, 0, 1, 1, -1, -1, 1, -1, -1, -1, -1],
        [30220002, 1, 0, 6, -1, -1, -1, -1, -1, -1, -1, 0, 1, 1, -1, -1, 1, -1, -1, -1, -1],
        [30220003, 1, 0, 6, -1, -1, -1, -1, -1, -1, -1, 0, 1, 1, -1, -1, 1, -1, -1, -1, -1],
        [31093004, 1, 0, 6, -1, -1, -1, 3, 50034, 3, 50011, 0, 1, 1, -1, -1, 1, -1, -1, -1, -1],
        [35011609, 1, 0, 6, 2, -1, -1, 4, 60759, 14, 14, 0, 1, 1, -1, -1, 1, -1, -1, -1, -1],
        [31035010, 1, 0, 6, 2, -1, -1, 4, 60614, -1, -1, 0, 1, 1, -1, -1, 1, -1, -1, -1, -1],
    ]
    event_master = {
        "story_event": [
            [7024, 0, 21, 7024],
            [22000, 1, 20, 22000],
            [100093, 3, 21, 100093],
            [100116, 0, 21, 100116],
            [100035, 3, 21, 100035],
        ],
        "story_event_group": [
            [702302, 7024, 1, 702302, -1, -1, -1],
            [220001, 22000, 1, 30220001, -1, -1, -1],
            [220002, 22000, 2, 30220002, -1, -1, -1],
            [220003, 22000, 3, 30220003, -1, -1, -1],
            [109304, 100093, 4, 31093004, -1, -1, -1],
            [101169, 100116, 9, 35011609, -1, -1, -1],
            [103510, 100035, 10, 31035010, -1, -1, -1],
        ],
    }
    char_tags = {
        "9000": {"r": 1, "a": 6, "g": 0, "ll": 0, "ev": 0, "e": [50000]},
        "47": {"r": 2, "a": 0, "g": 5, "ll": 0, "ev": 0, "e": [50034]},
        "191": {"r": 3, "a": 0, "g": 30, "ll": 1, "ev": 0, "e": [50011]},
        "759": {"r": 3, "a": 1, "g": 40, "ll": 0, "ev": 1, "e": [60759]},
        "614": {"r": 3, "a": 2, "g": 50, "ll": 0, "ev": 1, "e": [60614]},
    }
    master_p = tmp_path / "sm.json"
    ev_p = tmp_path / "em.json"
    ct_p = tmp_path / "ct.json"
    master_p.write_text(json.dumps(master_rows), encoding="utf-8")
    ev_p.write_text(json.dumps(event_master), encoding="utf-8")
    ct_p.write_text(json.dumps(char_tags), encoding="utf-8")
    real_tpl = Path(__file__).resolve().parents[1] / "data" / "api" / "templates" / "story_upload_template.gz"

    state = {"unlocked_614": False, "party6": [-1] * 6}
    played_order: list[int] = []
    claim_calls: list[tuple[int, int]] = []

    def handler(cid: int, pl: bytes):
        if cid == CMD_GET_STORY_INFO_PROTO:
            pb = b"".join(
                _pf_bytes(1, _pf_varint(1, 2) + _pf_varint(2, lid) + _pf_varint(3, 0) + _pf_varint(4, 0))
                for lid in (101169, 103510, 109304, 702302, 220001, 220002, 220003)
            )
            return 0, _make_common() + struct.pack("<iii", 1, 100, 1) + encode_bytes_list(gzip.compress(pb))
        if cid == CMD_GET_STORY_MODE_STATUS_PROTO:
            return 0, _make_common() + struct.pack("<iii", 1, 100, 1) + encode_bytes_list(b"")
        if cid == CMD_GET_ITEMS_PROTO:
            # Party 0 has [9000, 191] + Support 8022! Party 6 is spare with no support.
            p0 = (
                _pf_varint(1, 0)
                + _pf_bytes(3, _pf_varint(1, 9000) + _pf_varint(2, 1))
                + _pf_bytes(3, _pf_varint(1, 191) + _pf_varint(2, 2))
                + _pf_bytes(5, _pf_varint(1, 8022) + _pf_varint(2, 1))
            )
            p6 = _pf_varint(1, 6) + _pf_bytes(3, _pf_varint(1, 9000) + _pf_varint(2, 1))
            parties = _pf_varint(1, 0) + _pf_bytes(2, p0) + _pf_bytes(2, p6)
            char_list = [(9000, 5000), (47, 45), (191, 1200), (759, 5065)]
            if state["unlocked_614"]:
                char_list.append((614, 1000))
            chars = b"".join(_pf_bytes(1, _pf_varint(1, c) + _pf_varint(2, zp)) for c, zp in char_list)
            return 0, _make_common() + struct.pack("<iii", 1, 100, 1) + encode_bytes_list(gzip.compress(chars + _pf_bytes(21, parties)))
        if cid == CMD_UPDATE_PARTY_INFO:
            # Decode party_id + 6 member charIds
            pid = pl[0]
            nl, pos = decode_vlong(pl, 1)
            pos += nl
            cnt, pos = decode_vlong(pl, pos)
            members = []
            for _ in range(cnt):
                c_id, _sl = struct.unpack_from("<hB", pl, pos)
                pos += 3
                ec, pos = decode_vlong(pl, pos)
                pos += ec * 8
                members.append(c_id)
            assert 47 not in members, "Unowned <100 Z-Power shard char 47 must never be staged!"
            if pid == 6:
                state["party6"] = members
            return 0, _make_common()
        if cid == CMD_PLAY_STORY_BATTLE:
            sid, pid = struct.unpack_from("<iB", pl, 0)
            members = list(struct.unpack_from("<6i", pl, 5))
            sup_id = struct.unpack_from("<i", pl, 29)[0]
            played_order.append(sid)
            if sid == 30220002:
                return 15020, b""  # Per-stage daily cap — must NOT close group 22000!
            if sid == 702302:
                # Bandai requires matching Party 0's equipped support 8022 even though supEnable=0!
                if pid == 0 and sup_id != 8022:
                    return 16110, b""
            if sid == 31093004:
                # Bandai enforces WHOLE-PARTY sorty=3 (50034 OR 50011): bench must contain ZERO non-matching units!
                assert pid == 6 and sup_id == -1
                assert 9000 not in state["party6"], f"Dirty bench {state['party6']} would fail with 15008!"
                assert [c for c in state["party6"] if c >= 0] == [191]
            if sid == 30220001:
                state["unlocked_614"] = True
            return 0, _make_common() + struct.pack("<q", 0) + encode_str(f"EV_{sid}")
        if cid == CMD_GET_MISSION_REWARD_BULK_PROTO:
            bid, mt, _ = struct.unpack_from("<iiq", pl, 0)
            claim_calls.append((bid, mt))
            return 0, _make_common() + b"\x00" * 16
        if cid in (CMD_UPLOAD_MISSION_PROGRESS_PROTO, CMD_GET_RESULT_STORY_BATTLE_PROTO):
            return 0, _make_common() + b"\x00" * 16
        if cid == CMD_GET_PRESENT_BOX_PROTO:
            return 0, _make_common() + struct.pack("<iii", 1, 100, 1) + encode_bytes_list(b"")
        return 0, _make_common()

    api = HeadlessApiClient("fake", 34210, transport=FakeTransport(handler))
    items_st = api.get_items_state()
    # Char 47 (zpow=45 < 100) MUST NOT be in ownedChars, while charZPower tracks exact zPower!
    assert 47 not in items_st["ownedChars"]
    assert items_st["charZPower"][47] == 45 and items_st["charZPower"][759] == 5065

    creds = AccountCredentials(name="evfix", guid="11111111-1111-1111-1111-111111111111", key="22222222-2222-2222-2222-222222222222")
    runner = HeadlessRunner(
        creds,
        api=api,
        story_master_path=master_p,
        event_master_path=ev_p,
        char_tags_path=ct_p,
        upload_template_path=real_tpl,
        accounts_dir=tmp_path,
    )

    disc = runner.discover_live_events(only_incomplete=True)
    order = [x["storyId"] for x in disc["playable"]]
    # Unlock-first ordering: unrestricted Original Series (22000) & Recommended (7024) BEFORE restricted stages!
    assert order.index(30220001) < order.index(702302)
    assert order.index(702302) < order.index(31093004)
    assert order.index(702302) < order.index(31035010)

    res = runner.farm_events(only_incomplete=True, speed="turbo", battle_delay=0.0, inter_stage_delay=0.0)
    assert res["cleared"] == 5  # 30220001, 30220003 (despite 30220002=15020!), 702302 (sup=8022!), 31093004 (clean Party7!), 31035010 (unlocked 614!)
    assert res["skipped_restricted"] == 2  # ONLY 30220002 (15020) and 35011609 (14★ = 9999 > 5065)
    assert 35011609 not in played_order  # 0 wasted Play calls for 14★ unit below 9999 Z-Power!
    assert 30220003 in played_order  # sibling in group 22000 was NOT closed by 15020!
    assert 702302 in played_order and 31093004 in played_order and 31035010 in played_order
    assert (5010, 6) in claim_calls  # Story Special Missions (mt=6, banner=5010) auto-swept!
    assert res["failed"] == []


def test_zenkai_and_level_roster_selection_picks_zenkai_unit_over_party1(tmp_path: Path):
    from frown.headless.protocol import CMD_GET_STORY_INFO_PROTO, CMD_UPDATE_PARTY_INFO

    # 31226011: s1=(4, 50020, 16000) -> requires Zenkai I+ on tag 50020.
    #   Party 0 has char 46 (tag 50020, Lv 5000, zpow=700, NO Zenkai);
    #   Box has char 138 (tag 50020, zpow=2400 = 6*, awaken=1105 -> NOT 7*, NOT Zenkai!)
    #   Box has char 287 (tag 50020, zpow=3000 = 7*, awaken=7000 -> ZENKAI VII!).
    #   Bot MUST pick char 287 instead of Party 0's char 46 or 6* char 138!
    # 35011502: s1=(5, 252), s2=(0, 5000) -> char 252 is Lv 1 -> MUST pre-skip with 0 Play calls!
    master_rows = [
        [31226011, 1, 1, 6, -1, -1, -1, 4, 50020, -1, -1, 0, 1, 1, -1, -1, 1, 16000, -1, -1, -1],
        [35011502, 1, 0, 6, 1, -1, -1, 5, 252, 0, 5000, 0, 1, 1, -1, -1, 1, -1, -1, -1, -1],
    ]
    event_master = {
        "story_event": [[22600, 1, 20, 22600], [100115, 0, 21, 100115]],
        "story_event_group": [
            [226011, 22600, 11, -1, 31226011, -1, -1],
            [101152, 100115, 2, 35011502, -1, -1, -1],
        ],
    }
    char_tags = {
        "46": {"r": 3, "a": 1, "g": 10, "ll": 0, "ev": 0, "e": [50020]},
        "138": {"r": 2, "a": 2, "g": 10, "ll": 0, "ev": 1, "e": [50020]},
        "287": {"r": 3, "a": 3, "g": 10, "ll": 0, "ev": 1, "e": [50020]},
        "252": {"r": 3, "a": 0, "g": 20, "ll": 0, "ev": 1, "e": [50010]},
    }
    master_p = tmp_path / "sm.json"
    ev_p = tmp_path / "em.json"
    ct_p = tmp_path / "ct.json"
    master_p.write_text(json.dumps(master_rows), encoding="utf-8")
    ev_p.write_text(json.dumps(event_master), encoding="utf-8")
    ct_p.write_text(json.dumps(char_tags), encoding="utf-8")
    real_tpl = Path(__file__).resolve().parents[1] / "data" / "api" / "templates" / "story_upload_template.gz"

    played: list[tuple[int, list[int]]] = []

    def handler(cid: int, pl: bytes):
        if cid == CMD_GET_STORY_INFO_PROTO:
            pb = b"".join(
                _pf_bytes(1, _pf_varint(1, 2) + _pf_varint(2, lid) + _pf_varint(3, 0) + _pf_varint(4, 0))
                for lid in (226011, 101152)
            )
            return 0, _make_common() + struct.pack("<iii", 1, 100, 1) + encode_bytes_list(gzip.compress(pb))
        if cid == CMD_GET_STORY_MODE_STATUS_PROTO:
            return 0, _make_common() + struct.pack("<iii", 1, 100, 1) + encode_bytes_list(b"")
        if cid == CMD_GET_ITEMS_PROTO:
            p0 = _pf_varint(1, 0) + _pf_bytes(3, _pf_varint(1, 46) + _pf_varint(2, 1))
            p6 = _pf_varint(1, 6) + _pf_bytes(3, _pf_varint(1, 46) + _pf_varint(2, 1))
            parties = _pf_varint(1, 0) + _pf_bytes(2, p0) + _pf_bytes(2, p6)
            chars = b"".join(
                _pf_bytes(1, _pf_varint(1, c) + _pf_varint(2, zp))
                for c, zp in ((46, 700), (138, 2400), (287, 3000), (252, 600))
            )
            awaken = b"".join(
                _pf_bytes(14, _pf_varint(1, c) + _pf_varint(2, az))
                for c, az in ((138, 1105), (287, 7000))
            )
            levels = b"".join(
                _pf_bytes(20, _pf_varint(1, c) + _pf_varint(3, lv))
                for c, lv in ((46, 5000), (138, 1), (287, 547), (252, 1))
            )
            pb = chars + awaken + levels + _pf_bytes(21, parties)
            return 0, _make_common() + struct.pack("<iii", 1, 100, 1) + encode_bytes_list(gzip.compress(pb))
        if cid == CMD_UPDATE_PARTY_INFO:
            return 0, _make_common()
        if cid == CMD_PLAY_STORY_BATTLE:
            sid = struct.unpack_from("<i", pl, 0)[0]
            members = list(struct.unpack_from("<6i", pl, 5))
            played.append((sid, members))
            assert sid == 31226011 and 287 in members
            return 0, _make_common() + struct.pack("<q", 0) + encode_str("EV_ZK")
        if cid in (CMD_UPLOAD_MISSION_PROGRESS_PROTO, CMD_GET_RESULT_STORY_BATTLE_PROTO, CMD_GET_MISSION_REWARD_BULK_PROTO):
            return 0, _make_common() + b"\x00" * 16
        if cid == CMD_GET_PRESENT_BOX_PROTO:
            return 0, _make_common() + struct.pack("<iii", 1, 100, 1) + encode_bytes_list(b"")
        return 0, _make_common()

    api = HeadlessApiClient("fake", 34210, transport=FakeTransport(handler))
    st = api.get_items_state()
    assert st["charZenkai"] == {287: 7}  # 138 is only 6* (2400 < 3000), so NOT Zenkai!
    assert st["charLevel"] == {46: 5000, 138: 1, 287: 547, 252: 1}

    creds = AccountCredentials(name="zk1", guid="11111111-1111-1111-1111-111111111111", key="22222222-2222-2222-2222-222222222222")
    runner = HeadlessRunner(
        creds,
        api=api,
        story_master_path=master_p,
        event_master_path=ev_p,
        char_tags_path=ct_p,
        upload_template_path=real_tpl,
        accounts_dir=tmp_path,
    )
    res = runner.farm_events(only_incomplete=True, speed="turbo", battle_delay=0.0, inter_stage_delay=0.0)
    assert res["cleared"] == 1
    assert res["skipped_restricted"] == 1
    assert [sid for sid, _ in played] == [31226011]  # 35011502 pre-skipped with 0 Play calls!
    assert res["failed"] == []


def test_multipage_user_item_and_point_and_post_claim_stamp_order(tmp_path: Path):
    from frown.headless.protocol import (
        CMD_GET_STAMP_REWARD,
        CMD_GET_STAMP_STATUS,
        CMD_GET_USER_ITEM_AND_POINT_PROTO,
    )

    # 1. Split one gzipped GetUserItemAndPointProto payload across 2 pages -> must reassemble cleanly!
    pb = (
        _pf_varint(1, 777_000)
        + _pf_bytes(2, _pf_varint(1, 500) + _pf_varint(2, 12_345))
        + _pf_bytes(3, _pf_varint(1, 0) + _pf_varint(2, 420))
        + _pf_bytes(4, _pf_varint(1, 8) + _pf_varint(2, 0) + _pf_varint(3, 999))
    )
    full_gz = gzip.compress(pb)
    mid = len(full_gz) // 2
    chunks = [full_gz[:mid], full_gz[mid:]]

    def mp_handler(cid: int, pl: bytes):
        assert cid == CMD_GET_USER_ITEM_AND_POINT_PROTO
        page = struct.unpack_from("<i", pl, 0)[0]
        return 0, _make_common() + struct.pack("<iii", page, 4500, 2) + encode_bytes_list(chunks[page - 1])

    api_mp = HeadlessApiClient("fake", 34210, transport=FakeTransport(mp_handler))
    pts = api_mp.get_user_item_and_point()
    assert pts["zeni"] == 777_000
    assert pts["paidCC"] == 500 and pts["freeCC"] == 12_345 and pts["cc"] == 12_845
    assert pts["skipTickets"] == 420
    assert pts["rareMedals"] == 999

    # 2. run_daily() checks & claims Stamp/Mission Plan rewards AFTER mission claims unlock them!
    events_log: list[str] = []
    state = {"missions_claimed": False}

    def daily_handler(cid: int, pl: bytes):
        if cid == CMD_GET_HOME_INFO:
            return 0, _make_common() + encode_str("1") + encode_str("Hero") + struct.pack("<qihhhqihh", 0, 10, 10, 10, 1200, 0, 50, 0, 10)
        if cid == CMD_GET_USER_ITEM_AND_POINT_PROTO:
            return 0, _make_common() + struct.pack("<iii", 1, 100, 1) + encode_bytes_list(full_gz)
        if cid == CMD_GET_ITEMS_PROTO:
            return 0, _make_common() + struct.pack("<iii", 1, 100, 1) + encode_bytes_list(b"")
        if cid == CMD_GET_STORY_MODE_STATUS_PROTO:
            return 0, _make_common() + struct.pack("<iii", 1, 100, 1) + encode_bytes_list(b"")
        if cid == CMD_GET_VERSION:
            return 0, _make_common() + struct.pack("<iiii", 583654, 583660, 34822, 34822)
        if cid == CMD_CHECK_NEW_DAY:
            return 0, _make_common() + struct.pack("<Bii", 1, 1, 1)
        if cid == CMD_GET_MISSION_REWARD_BULK_PROTO:
            state["missions_claimed"] = True
            if "claim" not in events_log:
                events_log.append("claim")
            return 0, _make_common()
        if cid == CMD_GET_STAMP_STATUS:
            events_log.append("stamp_check")
            # Reward only becomes available AFTER missions are claimed!
            has_r = 1 if state["missions_claimed"] else 0
            entry = struct.pack("<iiiBqqB", 100, 100, 10, 2, 1000, 2000, has_r)
            return 0, _make_common() + encode_vlong(1) + entry
        if cid == CMD_GET_STAMP_REWARD:
            events_log.append("stamp_claim")
            return 0, _make_common()
        if cid == CMD_GET_PRESENT_BOX_PROTO:
            return 0, _make_common() + struct.pack("<iii", 1, 100, 1) + encode_bytes_list(b"")
        return 0, _make_common()

    api_d = HeadlessApiClient("fake", 34210, transport=FakeTransport(daily_handler))
    creds = AccountCredentials(name="d2", guid="11111111-1111-1111-1111-111111111111", key="22222222-2222-2222-2222-222222222222")
    runner = HeadlessRunner(creds, api=api_d, story_master_path=tmp_path / "none.json", accounts_dir=tmp_path)
    out = runner.run_daily(complete_adventures=False, run_delay=0.0)
    assert out["stamps"]["claimed"] == 1
    assert events_log == ["claim", "stamp_check", "stamp_claim"]


def test_veteran_get_items_lean_categories_pagination_and_empty_party_fallback(tmp_path):
    """Verify lean 6-category GetItemsProto, >20-page pagination, and non-empty party fallback."""
    import gzip

    from frown.headless.protocol import (
        CMD_GET_ITEMS_PROTO,
        DEFAULT_ITEM_CATEGORIES,
        HeadlessApiClient,
        encode_bytes_list,
    )
    from frown.headless.runner import HeadlessRunner

    # 1. DEFAULT_ITEM_CATEGORIES only requests the 6 categories FROWN actually parses (excludes Equipment cat=7, etc.)
    assert DEFAULT_ITEM_CATEGORIES == (3, 29, 51, 103, 1000, 1001)
    assert 7 not in DEFAULT_ITEM_CATEGORIES

    def _varint(n: int) -> bytes:
        n &= 0xFFFFFFFFFFFFFFFF
        out = bytearray()
        while True:
            b = n & 0x7F
            n >>= 7
            if n:
                out.append(b | 0x80)
            else:
                out.append(b)
                break
        return bytes(out)

    def _pf_varint(fn: int, v: int) -> bytes:
        return _varint((fn << 3) | 0) + _varint(v)

    def _pf_bytes(fn: int, b: bytes) -> bytes:
        return _varint((fn << 3) | 2) + _varint(len(b)) + b

    # Build PartyInfo proto: activePartyId=2 (EMPTY!), Party 0 has [9000, 191, 46] + support 8022, Party 8 has [500]
    p2_empty = _pf_varint(1, 2) + _pf_bytes(2, b"EmptyPreset")
    p0_valid = (
        _pf_varint(1, 0)
        + _pf_bytes(2, b"Party1")
        + _pf_bytes(3, _pf_varint(1, 9000) + _pf_varint(2, 1))
        + _pf_bytes(3, _pf_varint(1, 191) + _pf_varint(2, 2))
        + _pf_bytes(3, _pf_varint(1, 46) + _pf_varint(2, 3))
        + _pf_bytes(5, _pf_varint(1, 8022) + _pf_varint(2, 1))
    )
    p8_pass = (
        _pf_varint(1, 8)
        + _pf_bytes(2, b"PassParty")
        + _pf_bytes(3, _pf_varint(1, 500) + _pf_varint(2, 1))
    )
    parties_msg = _pf_varint(1, 2) + _pf_bytes(2, p2_empty) + _pf_bytes(2, p0_valid) + _pf_bytes(2, p8_pass)
    pb = _pf_bytes(1, _pf_varint(1, 9000) + _pf_varint(2, 3000)) + _pf_bytes(21, parties_msg)
    full_gz = gzip.compress(pb)

    # Slice across 25 pages (> old hardcoded cap of 20!) to verify high-page veteran payloads never truncate
    n_pages = 25
    step = max(1, len(full_gz) // n_pages)
    chunks = [full_gz[i * step : (i + 1) * step] for i in range(n_pages - 1)]
    chunks.append(full_gz[(n_pages - 1) * step :])

    def items_handler(cid: int, pl: bytes):
        assert cid == CMD_GET_ITEMS_PROTO
        page = struct.unpack_from("<i", pl, len(pl) - 4)[0]
        return 0, _make_common() + struct.pack("<iii", page, 4500, n_pages) + encode_bytes_list(chunks[page - 1])

    api = HeadlessApiClient("fake", 34210, transport=FakeTransport(items_handler))
    st = api.get_items_state()
    assert st["activePartyId"] == 0  # Promoted from empty Party 2 to non-empty Party 0!
    assert st["partyMembers"][:3] == [9000, 191, 46]
    assert st["partySupport"] == 8022
    assert 9000 in st["ownedChars"]

    # 2. _candidate_parties promotes non-empty party when default_party is empty AND adds alt_party fallbacks
    creds = AccountCredentials(name="vet", guid="11111111-1111-1111-1111-111111111111", key="22222222-2222-2222-2222-222222222222")
    runner = HeadlessRunner(creds, api=api, story_master_path=tmp_path / "none.json", accounts_dir=tmp_path)
    all_parties = {
        0: {"partyId": 0, "members": [191, 46, 23, -1, -1, -1], "supports": [8022, -1, -1, -1, -1, -1]},
        2: {"partyId": 2, "members": [-1, -1, -1, -1, -1, -1], "supports": [-1, -1, -1, -1, -1, -1]},
        7: {"partyId": 7, "members": [500, 501, 502, -1, -1, -1], "supports": [-1, -1, -1, -1, -1, -1]},
    }
    row = {"storyId": 10080101, "battleType": 1, "bel": -1, "sorty1": -1, "sorty1Param1": -1}
    # Empty active party -> promotes Party 0 immediately
    cands_empty = runner._candidate_parties(row, (2, [-1] * 6, -1), all_parties, {})
    assert cands_empty[0][1] == 0
    assert cands_empty[0][2][:3] == [191, 46, 23]
    # Active Legends Pass party 7 -> includes Party 0 fallback (preferred over other slots >= 7)
    cands_pass = runner._candidate_parties(row, (7, [500, 501, 502, -1, -1, -1], -1), all_parties, {})
    alt_pids = [c[1] for c in cands_pass if c[0].startswith("alt_p")]
    assert 0 in alt_pids


def test_unlink_not_found_1003_syncs_guest_and_tui_receipt_errors(tmp_path, monkeypatch):
    """Verify command-aware 1003 hints, graceful unlink 1003 sync, and failed-stage receipt formatting."""
    from frown.cli import FrownController, _format_error, _format_failed_summary
    from frown.headless.protocol import (
        CMD_LOGIN_REQUEST_USER_INFO_WITH_SNS,
        CMD_UNREGISTER_BN_ID,
        CodebookError,
    )
    from frown.tui import FrownTUI

    # 1. Command-aware 1003 hints: UnregisterBnId vs Login
    unreg_err = CodebookError("UnregisterBnId failed status=1003", cmd_id=CMD_UNREGISTER_BN_ID, status=1003)
    login_err = CodebookError("RequestUserInfoWithSnsId failed status=1003", cmd_id=CMD_LOGIN_REQUEST_USER_INFO_WITH_SNS, status=1003)
    assert "No Bandai Namco ID is currently linked" in _format_error(unreg_err)
    assert "No Global DB Legends account found" in _format_error(login_err)
    assert "11151" in _format_error(CodebookError("err", status=11151))
    assert "17001" in _format_error(CodebookError("err", status=17001))

    # 2. Failed-stage summary helper formats story & event failures cleanly
    s_txt = _format_failed_summary(
        [
            {"id": 10080101, "part": 8, "mode": "NORMAL", "stage": "play", "status": 11150},
            {"id": 10080102, "part": 8, "mode": "NORMAL", "stage": "play", "status": 15024},
        ]
    )
    assert "Part 8 NORMAL (10080101)" in s_txt and "step=play" in s_txt and "status=11150" in s_txt and "+1 more" in s_txt

    # 3. CLI do_unlink syncs bnid_linked=False and returns 0 when Bandai returns status=1003 (NotFound)
    creds = AccountCredentials(
        name="linked1",
        guid="11111111-1111-1111-1111-111111111111",
        key="22222222-2222-2222-2222-222222222222",
        bnid_linked=True,
        auth_source="bnid",
    )
    save_account(creds, accounts_dir=tmp_path)

    class _FakeRunner:
        def __init__(self, *a, **kw):
            self.api = object()

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return None

    def _raise_1003(api, *, rom_region=0):
        raise CodebookError("UnregisterBnId failed status=1003", cmd_id=CMD_UNREGISTER_BN_ID, status=1003)

    import frown.cli as cli_mod
    import frown.tui as tui_mod

    monkeypatch.setattr(cli_mod, "HeadlessRunner", _FakeRunner)
    monkeypatch.setattr(cli_mod, "unlink_bnid_account", _raise_1003)
    ctrl = FrownController(accounts_dir=tmp_path)
    rc = ctrl.do_unlink("linked1", yes=True)
    assert rc == 0
    assert load_account("linked1", accounts_dir=tmp_path).bnid_linked is False

    # 4. TUI _flow_unlink_bnid syncs bnid_linked=False on 1003 with warning toast
    creds.bnid_linked = True
    save_account(creds, accounts_dir=tmp_path)
    monkeypatch.setattr(tui_mod, "HeadlessRunner", _FakeRunner)
    monkeypatch.setattr(tui_mod, "unlink_bnid_account", _raise_1003)
    tui = FrownTUI(accounts_dir=tmp_path)
    monkeypatch.setattr(tui, "_confirm", lambda *a, **kw: True)
    monkeypatch.setattr(tui, "_clear_and_header", lambda *a, **kw: None)
    tui._flow_unlink_bnid(creds)
    assert load_account("linked1", accounts_dir=tmp_path).bnid_linked is False
    assert tui.toast is not None and tui.toast[1] == "warning" and "Guest" in tui.toast[0]

    # 5. TUI _flow_login_bnid preserves _refresh_status error toast instead of overwriting with success
    monkeypatch.setattr(tui, "_prompt_text", lambda *a, **kw: "existing1")
    monkeypatch.setattr(tui, "_pick_platform", lambda *a, **kw: "android")
    monkeypatch.setattr(tui, "_confirm", lambda *a, **kw: True)
    monkeypatch.setattr(tui_mod, "find_chromium_browser", lambda: "chrome")
    monkeypatch.setattr(tui_mod, "capture_bnid_code", lambda url: "fake-code")

    def _fake_import(alias, code, **kw):
        c = AccountCredentials(
            name=alias,
            guid="33333333-3333-3333-3333-333333333333",
            key="44444444-4444-4444-4444-444444444444",
            bnid_linked=True,
        )
        save_account(c, accounts_dir=tmp_path)
        return c

    def _fail_refresh(c, *, show_card=False):
        tui.toast = ("Session key invalidated — ... (status=1006)", "error")
        return None

    monkeypatch.setattr(tui_mod, "import_bnid_account", _fake_import)
    monkeypatch.setattr(tui, "_refresh_status", _fail_refresh)
    tui._flow_login_bnid()
    assert tui.toast is not None and tui.toast[1] == "error" and "1006" in tui.toast[0]


def test_runtime_paths_non_editable_fallback_and_cross_platform_browsers(tmp_path, monkeypatch):
    """Verify safe runtime root resolution, bundled upload template, and Linux/macOS browser detection."""
    from frown.headless import browser_auth
    from frown.paths import BUNDLED_UPLOAD_TEMPLATE, resolve_runtime_root, resolve_upload_template

    # 1. Bundled template exists and matches repo data/api/templates/story_upload_template.gz byte-for-byte
    assert BUNDLED_UPLOAD_TEMPLATE.is_file()
    repo_tpl = Path(__file__).resolve().parents[1] / "data" / "api" / "templates" / "story_upload_template.gz"
    assert BUNDLED_UPLOAD_TEMPLATE.read_bytes() == repo_tpl.read_bytes()

    # 2. Non-editable install (simulated inside site-packages) never writes into site-packages
    fake_site_pkg = tmp_path / "venv" / "lib" / "python3.12" / "site-packages" / "frown" / "paths.py"
    fake_site_pkg.parent.mkdir(parents=True)
    fake_home = tmp_path / "userhome"
    fake_cwd = tmp_path / "random_dir"
    fake_home.mkdir()
    fake_cwd.mkdir()
    monkeypatch.delenv("FROWN_HOME", raising=False)
    resolved = resolve_runtime_root(package_file=fake_site_pkg, cwd=fake_cwd, home=fake_home)
    assert resolved == fake_home.resolve() / ".frown"
    # Template resolves to bundled copy even when runtime_root has no data/api/templates/
    assert resolve_upload_template(resolved) == BUNDLED_UPLOAD_TEMPLATE

    # 3. Non-editable install launched from inside a frown folder picks cwd cleanly
    (fake_cwd / "accounts").mkdir()
    assert resolve_runtime_root(package_file=fake_site_pkg, cwd=fake_cwd, home=fake_home) == fake_cwd.resolve()

    # 4. FROWN_HOME env override takes priority
    custom_home = tmp_path / "custom_frown"
    monkeypatch.setenv("FROWN_HOME", str(custom_home))
    assert resolve_runtime_root(package_file=fake_site_pkg, cwd=fake_cwd, home=fake_home) == custom_home.resolve()
    monkeypatch.delenv("FROWN_HOME", raising=False)

    # 5. Browser detection covers Linux Edge/Brave and macOS Brave
    monkeypatch.setattr(browser_auth.os, "name", "posix")
    monkeypatch.setattr(browser_auth.os.path, "isfile", lambda p: "Brave Browser.app" in p)
    assert "Brave Browser.app" in (browser_auth.find_chromium_browser() or "")

    monkeypatch.setattr(browser_auth.os.path, "isfile", lambda p: False)
    monkeypatch.setattr(
        browser_auth.shutil,
        "which",
        lambda name: "/usr/bin/microsoft-edge" if name == "microsoft-edge" else None,
    )
    assert browser_auth.find_chromium_browser() == "/usr/bin/microsoft-edge"

    monkeypatch.setattr(
        browser_auth.shutil,
        "which",
        lambda name: "/usr/bin/brave-browser" if name == "brave-browser" else None,
    )
    assert browser_auth.find_chromium_browser() == "/usr/bin/brave-browser"


def test_equipment_junk_filter_sell_wire_and_11150_13001_recovery(tmp_path):
    """Verify strict 6-point green-slot-1 junk filter, SellEquipment (0x1308) bisect, and 11150/13001 handling."""
    from frown.cli import _format_error, build_parser
    from frown.headless.protocol import (
        CMD_GET_STORY_INFO_PROTO,
        CMD_SELL_EQUIPMENT,
        EQUIPMENT_LAMP_FIXED,
        EQUIPMENT_LAMP_GREEN,
        EQUIPMENT_LAMP_RED,
        EQUIPMENT_LAMP_YELLOW,
        CodebookError,
        decode_vlong,
    )
    from frown.headless.runner import select_junk_equipments
    from frown.prefs import FrownPrefs, load_prefs, save_prefs

    # 1. Strict 6-point junk filter: ONLY untouched unlocked unequipped main-box green-slot-1 (lamp==2)
    def _mk_eq(ins_id: int, **kw):
        base = {
            "insId": ins_id,
            "equipmentId": 30001,
            "lockFlag": 0,
            "slot1AbilityId": 1001,
            "slot1Lamp": EQUIPMENT_LAMP_GREEN,
            "slot1Effect1": 500,
            "slot2AbilityId": -1,
            "slot3AbilityId": -1,
            "frameType": 0,
            "unlockedOnce": 0,
            "resetOnce": 0,
            "upgradedOnce": 0,
        }
        base.update(kw)
        return base

    equips = [
        _mk_eq(101, slot1Effect1=500),  # safe junk
        _mk_eq(102, slot1Effect1=200),  # safe junk (weaker -> sorted first!)
        _mk_eq(103, slot1Lamp=EQUIPMENT_LAMP_FIXED),   # fixed/special -> NEVER sell
        _mk_eq(104, slot1Lamp=EQUIPMENT_LAMP_YELLOW),  # yellow/gold -> NEVER sell
        _mk_eq(105, slot1Lamp=EQUIPMENT_LAMP_RED),     # red -> NEVER sell
        _mk_eq(106, lockFlag=1),                       # locked -> NEVER sell
        _mk_eq(107, frameType=1),                      # archive/vault -> NEVER sell
        _mk_eq(108),                                   # equipped in Party -> NEVER sell
        _mk_eq(109, slot2AbilityId=2001),              # slot 2 unlocked -> NEVER sell
        _mk_eq(110, slot3AbilityId=3001),              # slot 3 unlocked -> NEVER sell
        _mk_eq(111, upgradedOnce=1),                   # upgraded -> NEVER sell
        _mk_eq(112, resetOnce=1),                      # rerolled -> NEVER sell
        _mk_eq(113, unlockedOnce=1),                   # unlocked once -> NEVER sell
    ]
    junk = select_junk_equipments(equips, equipped_ids={108})
    assert [e["insId"] for e in junk] == [102, 101]

    # 2. Helper to build EquipmentInfo protobuf bytes for GetItemsProto(cat=7)
    def _enc_eq_proto(e: dict) -> bytes:
        neg1 = (1 << 64) - 1
        s2 = neg1 if e["slot2AbilityId"] < 0 else e["slot2AbilityId"]
        s3 = neg1 if e["slot3AbilityId"] < 0 else e["slot3AbilityId"]
        body = (
            _pf_varint(1, e["insId"])
            + _pf_varint(2, e["equipmentId"])
            + _pf_varint(3, e["lockFlag"])
            + _pf_varint(4, e["slot1AbilityId"])
            + _pf_varint(5, e["slot1Lamp"])
            + _pf_varint(6, e["slot1Effect1"])
            + _pf_varint(11, s2)
            + _pf_varint(18, s3)
            + _pf_varint(25, e["frameType"])
            + _pf_varint(26, e["unlockedOnce"])
            + _pf_varint(27, e["resetOnce"])
            + _pf_varint(28, e["upgradedOnce"])
        )
        return _pf_bytes(4, body)

    # 3. SellEquipment (0x1308) wire encoding + bisect fallback when one equip is rejected
    box_equips = [_mk_eq(201, slot1Effect1=100), _mk_eq(202, slot1Effect1=200), _mk_eq(203, slot1Effect1=300), _mk_eq(204, slot1Lamp=EQUIPMENT_LAMP_YELLOW)]
    sold_ids_log: list[int] = []

    def _bisect_handler(cid: int, pl: bytes):
        if cid == CMD_GET_ITEMS_PROTO:
            pb = b"".join(_enc_eq_proto(e) for e in box_equips)
            return 0, _make_common() + struct.pack("<iii", 1, 100, 1) + encode_bytes_list(gzip.compress(pb))
        if cid == CMD_SELL_EQUIPMENT:
            cnt, pos = decode_vlong(pl, 0)
            ids = list(struct.unpack_from(f"<{cnt}q", pl, pos))
            assert pos + cnt * 8 + 8 == len(pl)  # exact int64[] + int64 nonce layout
            if 202 in ids:
                return 11101, b""  # simulated Co-Op/ToP equipped rejection
            sold_ids_log.extend(ids)
            return 0, _make_common()
        return 0, _make_common()

    api_b = HeadlessApiClient("fake", 34210, transport=FakeTransport(_bisect_handler))
    creds = AccountCredentials(name="eq1", guid="11111111-1111-1111-1111-111111111111", key="22222222-2222-2222-2222-222222222222")
    runner_b = HeadlessRunner(creds, api=api_b, story_master_path=tmp_path / "none.json", accounts_dir=tmp_path)
    inv = api_b.get_equipment_inventory()
    assert len(inv) == 4 and inv[3]["slot1Lamp"] == EQUIPMENT_LAMP_YELLOW and inv[0]["slot2AbilityId"] == -1
    sell_res = runner_b.sell_junk_equipments()
    assert sell_res["ok"] is True and sell_res["sold"] == 2
    assert sorted(sold_ids_log) == [201, 203]

    # 4. Story + Event 11150 flow: declined stops cleanly; approved/auto-sell sells & resumes; 13001 stops cleanly
    master_rows = [
        [10010101, 1, 0, 6, -1, -1, -1, -1, -1, -1, -1, 0, 0, 0, -1, -1, 1],
        [10010102, 1, 0, 6, -1, 0, 10010101, -1, -1, -1, -1, 0, 0, 0, -1, -1, 1],
        [31430108, 1, 0, 6, -1, -1, -1, -1, -1, -1, -1, 0, 0, 0, -1, -1, 1],
    ]
    master_p = tmp_path / "sm.json"
    master_p.write_text(json.dumps(master_rows), encoding="utf-8")
    real_tpl = Path(__file__).resolve().parents[1] / "data" / "api" / "templates" / "story_upload_template.gz"

    def _make_11150_runner(*, start_full: bool = True, stamina_13001: bool = False):
        state = {"full": start_full, "plays": [], "sold": []}

        def h(cid: int, pl: bytes):
            if cid == CMD_GET_STORY_MODE_STATUS_PROTO:
                return 0, _make_common() + struct.pack("<iii", 1, 100, 1) + encode_bytes_list(b"")
            if cid == CMD_GET_STORY_INFO_PROTO:
                pb = _pf_bytes(1, _pf_varint(1, 2) + _pf_varint(2, 31430108) + _pf_varint(3, 0) + _pf_varint(4, 0))
                return 0, _make_common() + struct.pack("<iii", 1, 100, 1) + encode_bytes_list(gzip.compress(pb))
            if cid == CMD_GET_ITEMS_PROTO:
                cnt_cat, pos = decode_vlong(pl, 0)
                cats = list(struct.unpack_from(f"<{cnt_cat}i", pl, pos))
                if cats == [7]:
                    eqs = [_mk_eq(301), _mk_eq(302), _mk_eq(303, slot1Lamp=EQUIPMENT_LAMP_RED)]
                    pb = b"".join(_enc_eq_proto(e) for e in eqs if e["insId"] not in state["sold"])
                else:
                    p0 = _pf_varint(1, 0) + _pf_bytes(3, _pf_varint(1, 9000) + _pf_varint(2, 1) + _pf_varint(3, 999))
                    pb = _pf_bytes(1, _pf_varint(1, 9000) + _pf_varint(2, 1000)) + _pf_bytes(21, _pf_varint(1, 0) + _pf_bytes(2, p0))
                return 0, _make_common() + struct.pack("<iii", 1, 100, 1) + encode_bytes_list(gzip.compress(pb))
            if cid == CMD_SELL_EQUIPMENT:
                cnt, pos = decode_vlong(pl, 0)
                ids = list(struct.unpack_from(f"<{cnt}q", pl, pos))
                state["sold"].extend(ids)
                if len(state["sold"]) >= 2:
                    state["full"] = False
                return 0, _make_common()
            if cid == CMD_PLAY_STORY_BATTLE:
                sid = struct.unpack_from("<i", pl, 0)[0]
                state["plays"].append(sid)
                if stamina_13001:
                    return 13001, b""
                if state["full"]:
                    return 11150, b""
                return 0, _make_common() + struct.pack("<q", 0) + encode_str(f"KEY_{sid}")
            if cid in (CMD_UPLOAD_MISSION_PROGRESS_PROTO, CMD_GET_RESULT_STORY_BATTLE_PROTO, CMD_GET_MISSION_REWARD_BULK_PROTO):
                return 0, _make_common() + b"\x00" * 16
            if cid == CMD_GET_PRESENT_BOX_PROTO:
                return 0, _make_common() + struct.pack("<iii", 1, 100, 1) + encode_bytes_list(b"")
            return 0, _make_common()

        api = HeadlessApiClient("fake", 34210, transport=FakeTransport(h))
        r = HeadlessRunner(creds, api=api, story_master_path=master_p, upload_template_path=real_tpl, accounts_dir=tmp_path)
        return r, state

    # 4a. Default OFF + user clicks No -> stops cleanly, 0 sold, does NOT spam stage 2
    r_no, st_no = _make_11150_runner()
    prompted = []
    res_no = r_no.farm_story(
        only_incomplete=True,
        speed="turbo",
        battle_delay=0.0,
        inter_stage_delay=0.0,
        auto_claim=False,
        auto_sell_junk_equip=False,
        on_equipment_full=lambda info: (prompted.append(info), False)[1],
    )
    assert res_no["status"] == "equipment_full"
    assert res_no["equipment_full_reason"] == "declined"
    assert res_no["equips_sold"] == 0 and res_no["failed"] == []
    assert len(prompted) == 1 and prompted[0]["totalEquips"] == 3 and prompted[0]["junkCount"] == 2
    assert st_no["plays"] == [10010101] and st_no["sold"] == []

    # 4b. Default OFF + user clicks Yes -> sells 2 green equips, retries 10010101, clears BOTH stages!
    r_yes, st_yes = _make_11150_runner()
    res_yes = r_yes.farm_story(
        only_incomplete=True,
        speed="turbo",
        battle_delay=0.0,
        inter_stage_delay=0.0,
        auto_claim=False,
        auto_sell_junk_equip=False,
        on_equipment_full=lambda info: True,
    )
    assert res_yes["status"] == "ok" and res_yes["cleared"] == 2 and res_yes["equips_sold"] == 2
    assert res_yes["failed"] == [] and sorted(st_yes["sold"]) == [301, 302]

    # 4c. Auto-sell ON on Events -> sells silently without prompting & clears event!
    r_ev, st_ev = _make_11150_runner()
    cb_called = []
    res_ev = r_ev.farm_events(
        only_incomplete=True,
        speed="turbo",
        battle_delay=0.0,
        inter_stage_delay=0.0,
        auto_claim=False,
        auto_sell_junk_equip=True,
        on_equipment_full=lambda info: (cb_called.append(info), False)[1],
    )
    assert res_ev["status"] == "ok" and res_ev["cleared"] == 1 and res_ev["equips_sold"] == 2
    assert cb_called == [] and sorted(st_ev["sold"]) == [301, 302]

    # 4d. Out of Energy (status=13001) stops cleanly with 0 CC spent
    r_en, _ = _make_11150_runner(start_full=False, stamina_13001=True)
    res_en = r_en.farm_story(only_incomplete=True, speed="turbo", battle_delay=0.0, inter_stage_delay=0.0, auto_claim=False)
    assert res_en["status"] == "stamina_empty" and res_en["failed"] == []

    # 5. Prefs default False + roundtrip, CLI --auto-sell-junk flag, and 11150/13001 error hints
    assert FrownPrefs().auto_sell_junk_equip is False
    save_prefs(FrownPrefs(auto_sell_junk_equip=True), accounts_dir=tmp_path)
    assert load_prefs(accounts_dir=tmp_path).auto_sell_junk_equip is True
    assert "Equipment inventory is full" in _format_error(CodebookError("err", status=11150))
    assert "Out of Energy" in _format_error(CodebookError("err", status=13001))
    ap = build_parser()
    assert ap.parse_args(["story", "--auto-sell-junk"]).auto_sell_junk is True
    assert ap.parse_args(["events", "--auto-sell-junk"]).auto_sell_junk is True


def test_master_sync_macos_ssl_fallback_and_clear_missing_error(tmp_path, monkeypatch):
    """Verify macOS SSL cert handling (certifi -> system bundle -> CDN-only fallback) and clear error messaging."""
    import builtins
    import ssl
    import urllib.error

    from frown.headless import master_sync
    from frown.headless.runner import load_story_master

    # 1. When certifi is absent and default SSL store has 0 CAs (macOS python.org), fall back to /etc/ssl/cert.pem
    real_import = builtins.__import__

    def _no_certifi(name, *a, **kw):
        if name == "certifi":
            raise ImportError("no certifi")
        return real_import(name, *a, **kw)

    seen_cafiles: list[str | None] = []

    class _FakeCtx:
        def cert_store_stats(self):
            return {"x509_ca": 0}

    def _fake_create_ctx(*, cafile=None):
        seen_cafiles.append(cafile)
        return _FakeCtx()

    monkeypatch.setattr(builtins, "__import__", _no_certifi)
    monkeypatch.setattr(master_sync.ssl, "create_default_context", _fake_create_ctx)
    monkeypatch.setattr(master_sync.os.path, "isfile", lambda p: p == "/etc/ssl/cert.pem")
    master_sync._build_ssl_context()
    assert seen_cafiles == [None, "/etc/ssl/cert.pem"]

    # 2. _http_get retries Bandai CDN host on SSLCertVerificationError, but never bypasses SSL for other hosts
    calls: list[object] = []

    class _FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return None

        def read(self):
            return b"OK_CDN"

    def _fake_urlopen(req, *, timeout=None, context=None):
        calls.append(context)
        if len(calls) == 1:
            raise urllib.error.URLError(ssl.SSLCertVerificationError(1, "CERTIFICATE_VERIFY_FAILED"))
        return _FakeResp()

    monkeypatch.setattr(master_sync.urllib.request, "urlopen", _fake_urlopen)
    cdn_url = f"{master_sync.MASTER_CDN_BASE}/abc/m/def"
    assert master_sync._http_get(cdn_url) == b"OK_CDN"
    assert len(calls) == 2

    calls.clear()
    with pytest.raises(urllib.error.URLError):
        master_sync._http_get("https://example.com/other")
    assert len(calls) == 1

    # 3. load_story_master reports clear actionable error (never mentions "in-process driver")
    missing = tmp_path / "story_master_dump.json"
    with pytest.raises(FileNotFoundError) as ei:
        load_story_master(missing, sync_error="SSL: CERTIFICATE_VERIFY_FAILED")
    msg = str(ei.value)
    assert "SSL: CERTIFICATE_VERIFY_FAILED" in msg
    assert "sync-masters --force" in msg
    assert "in-process driver" not in msg


def test_self_updater_version_security_locks_prefs_and_cli(tmp_path, monkeypatch):
    """Verify updater semver comparison, HTTPS enforcement, Zip Slip & SHA-256 guards, lock deferral, prefs, and CLI."""
    import hashlib
    import os
    import zipfile

    from frown import __version__
    from frown.cli import build_parser
    from frown.prefs import FrownPrefs, load_prefs, save_prefs
    from frown.updater import (
        _validate_download_url,
        _verify_and_validate_wheel,
        check_and_apply_update,
        detect_install_mode,
        is_newer_version,
        parse_version,
        perform_self_check,
    )

    # 1. Semver parsing & multi-version jump comparison
    assert parse_version("v0.3.1") == (0, 3, 1)
    assert is_newer_version("0.3.2", "0.3.1") is True
    assert is_newer_version("1.0.0", "0.3.1") is True
    assert is_newer_version("0.3.1", "0.3.1") is False
    assert is_newer_version("0.3.0", "0.3.1") is False

    # 2. HTTPS-only URL guard (allows http only for localhost when explicitly testing)
    assert _validate_download_url("https://github.com/Mik1703/frown/releases/latest/download/release.json").startswith("https://")
    with pytest.raises(ValueError, match="insecure"):
        _validate_download_url("http://evil.example.com/frown.whl", allow_localhost_http=True)
    with pytest.raises(ValueError, match="insecure"):
        _validate_download_url("http://127.0.0.1:8080/release.json", allow_localhost_http=False)
    assert _validate_download_url("http://127.0.0.1:8080/release.json", allow_localhost_http=True).startswith("http://127.0.0.1")

    # 3. Install mode detection across git, editable ZIP, and wheel installs
    git_pkg = tmp_path / "git_repo" / "src" / "frown" / "updater.py"
    git_pkg.parent.mkdir(parents=True)
    (tmp_path / "git_repo" / ".git").mkdir()
    assert detect_install_mode(package_file=git_pkg) == ("git", (tmp_path / "git_repo").resolve())

    zip_pkg = tmp_path / "zip_repo" / "src" / "frown" / "updater.py"
    zip_pkg.parent.mkdir(parents=True)
    (tmp_path / "zip_repo" / "pyproject.toml").write_text('[project]\nname="frown"\n', encoding="utf-8")
    assert detect_install_mode(package_file=zip_pkg) == ("editable_zip", (tmp_path / "zip_repo").resolve())

    whl_pkg = tmp_path / "venv" / "site-packages" / "frown" / "updater.py"
    whl_pkg.parent.mkdir(parents=True)
    assert detect_install_mode(package_file=whl_pkg) == ("wheel", (tmp_path / "venv" / "site-packages").resolve())

    # 4. SHA-256 mismatch and Zip Slip path traversal are rejected before touching anything
    good_whl = tmp_path / "good.whl"
    with zipfile.ZipFile(good_whl, "w") as zf:
        zf.writestr("frown/__init__.py", '__version__ = "9.9.9"\n')
        zf.writestr("frown-9.9.9.dist-info/METADATA", "Metadata-Version: 2.1\nName: frown\nVersion: 9.9.9\nRequires-Dist: rich>=13.0\nRequires-Dist: pytest>=8.0; extra == \"dev\"\n")
    good_sha = hashlib.sha256(good_whl.read_bytes()).hexdigest()
    deps = _verify_and_validate_wheel(good_whl, good_sha)
    assert deps == ["rich>=13.0"]
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        _verify_and_validate_wheel(good_whl, "a" * 64)

    evil_whl = tmp_path / "evil.whl"
    with zipfile.ZipFile(evil_whl, "w") as zf:
        zf.writestr("../escape.txt", "pwn")
        zf.writestr("frown/__init__.py", '__version__ = "9.9.9"\n')
    evil_sha = hashlib.sha256(evil_whl.read_bytes()).hexdigest()
    with pytest.raises(ValueError, match="Unsafe path"):
        _verify_and_validate_wheel(evil_whl, evil_sha)

    # 5. Active lock from another live PID defers update cleanly without modifying anything
    acc_dir = tmp_path / "accounts"
    locks_dir = acc_dir / ".locks"
    locks_dir.mkdir(parents=True)
    ppid = os.getppid()
    if ppid and ppid != os.getpid():
        (locks_dir / "other.lock").write_text(str(ppid), encoding="utf-8")
        monkeypatch.setattr(
            "frown.updater.fetch_latest_manifest",
            lambda **kw: {
                "version": "99.0.0",
                "tag": "v99.0.0",
                "wheel": "frown-99.0.0-py3-none-any.whl",
                "sha256": good_sha,
                "wheel_url": "https://github.com/Mik1703/frown/releases/download/v99.0.0/frown-99.0.0-py3-none-any.whl",
                "allow_localhost_http": False,
            },
        )
        res = check_and_apply_update(force_check=True, accounts_dir=acc_dir, data_dir=tmp_path / "data")
        assert res.status == "notice" and "deferred" in res.message.lower()

    # 6. Prefs default auto_update=True, CLI parser flags, and --self-check passes cleanly
    assert FrownPrefs().auto_update is True
    save_prefs(FrownPrefs(auto_update=False), accounts_dir=tmp_path / "pdir")
    assert load_prefs(accounts_dir=tmp_path / "pdir").auto_update is False
    ap = build_parser()
    assert ap.parse_args(["--no-update", "accounts"]).no_update is True
    assert ap.parse_args(["--version"]).version is True
    assert ap.parse_args(["--self-check"]).self_check is True
    a_up = ap.parse_args(["update", "--check"])
    assert a_up.cmd == "update" and a_up.check is True
    assert perform_self_check() == 0
    from frown.updater import DEFAULT_CHECK_INTERVAL_S
    assert DEFAULT_CHECK_INTERVAL_S == 0
    assert parse_version(__version__) >= (0, 3, 2)
