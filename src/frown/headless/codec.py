"""Pure-Python protobuf wire helpers, Story DAG builder, and party/challenge utilities."""

from __future__ import annotations

import gzip
import heapq
from typing import Any, Sequence

# Permanent mission types (excludes temporary Events=2, Daily=3, limited/seasonal)
PERMANENT_MISSION_TYPES: tuple[int, ...] = (0, 1, 6, 10, 11)
ALL_MISSION_TYPES: tuple[int, ...] = (0, 1, 2, 3, 5, 6, 7, 9, 10, 11)


def _proto_varint(buf: bytes, i: int) -> tuple[int, int]:
    shift = 0
    val = 0
    while True:
        b = buf[i]
        i += 1
        val |= (b & 0x7F) << shift
        shift += 7
        if not (b & 0x80):
            return val, i


def _proto_fields(buf: bytes) -> list[tuple[int, int, Any]]:
    """Minimal protobuf wire parser returning `[(field_no, wire_type, value)]`."""
    out: list[tuple[int, int, Any]] = []
    i = 0
    while i < len(buf):
        try:
            tag, i = _proto_varint(buf, i)
        except IndexError:
            break
        fn, wt = tag >> 3, tag & 7
        if wt == 0:
            v, i = _proto_varint(buf, i)
            out.append((fn, wt, v))
        elif wt == 2:
            ln, i = _proto_varint(buf, i)
            out.append((fn, wt, buf[i : i + ln]))
            i += ln
        elif wt == 5:
            out.append((fn, wt, buf[i : i + 4]))
            i += 4
        elif wt == 1:
            out.append((fn, wt, buf[i : i + 8]))
            i += 8
        else:
            break
    return out


def _encode_varint(value: int) -> bytes:
    value &= (1 << 64) - 1
    out = b""
    while True:
        b = value & 0x7F
        value >>= 7
        if value:
            out += bytes([b | 0x80])
        else:
            out += bytes([b])
            return out


def patch_upload_story(gzip_payload: bytes, new_story_id: int) -> bytes:
    """Rewrite storyMasterId references inside a captured upload mission payload."""
    try:
        raw = gzip.decompress(gzip_payload)
    except OSError:
        return gzip_payload
    out = b""
    old_id: int | None = None
    for fn, wt, val in _proto_fields(raw):
        if fn == 1 and wt == 0:
            old_id = val
            out += _encode_varint((fn << 3) | 0) + _encode_varint(new_story_id)
        elif fn == 2 and wt == 2 and isinstance(val, (bytes, bytearray)):
            entry = b""
            for sfn, swt, sval in _proto_fields(bytes(val)):
                if sfn == 3 and swt == 0 and old_id is not None and sval == old_id:
                    sval = new_story_id
                if swt == 0:
                    entry += _encode_varint((sfn << 3) | 0) + _encode_varint(sval)
                elif swt == 2:
                    entry += _encode_varint((sfn << 3) | 2) + _encode_varint(len(sval)) + bytes(sval)
                else:
                    entry += _encode_varint((sfn << 3) | swt) + bytes(sval)
            out += _encode_varint((fn << 3) | 2) + _encode_varint(len(entry)) + entry
        elif wt == 0:
            out += _encode_varint((fn << 3) | 0) + _encode_varint(val)
        elif wt == 2:
            out += _encode_varint((fn << 3) | 2) + _encode_varint(len(val)) + bytes(val)
        else:
            out += _encode_varint((fn << 3) | wt) + bytes(val)
    return gzip.compress(out, mtime=0)


def decode_present_ids(blob: bytes | bytearray) -> list[int]:
    """Extract `_presentBoxId` (Int64) list from a `GetPresentBoxMessage` protobuf stream."""
    if not blob:
        return []
    raw = bytes(blob)
    if len(raw) >= 2 and raw[0] == 0x1F and raw[1] == 0x8B:
        try:
            raw = gzip.decompress(raw)
        except OSError:
            return []
    ids: list[int] = []
    for _fn, wt, val in _proto_fields(raw):
        if wt != 2 or not isinstance(val, (bytes, bytearray)):
            continue
        for sfn, swt, sval in _proto_fields(bytes(val)):
            if sfn == 1 and swt == 0:
                ids.append(int(sval))
                break
    return ids


def compute_challenge_mask(challenge_ids: Sequence[int]) -> int:
    """Compute `GetResultStoryBattleProto.challengeDetailIdField` from `story_challenge_master`.

    Slot c in 1..7 maps to decimal digit 10^(c-1) (c1 = 1s place, c7 = 10^6 place).
    """
    mask = 0
    for idx, cid in enumerate(challenge_ids[:7]):
        if int(cid) > 0:
            mask += 10**idx
    return mask


def build_party_from_slots(
    slots: Sequence[int],
    *,
    exclude_id: int | None = None,
    size: int = 3,
) -> list[int]:
    """Build a 6-slot PlayStoryBattle member list preserving slot order and padding with -1."""
    chosen: list[int] = []
    for raw in slots:
        cid = int(raw)
        if cid < 0:
            continue
        if exclude_id is not None and cid == int(exclude_id):
            continue
        if cid not in chosen:
            chosen.append(cid)
        if len(chosen) >= size:
            break
    return (chosen + [-1] * 6)[:6]


def decode_story_mode_status(blob: bytes) -> dict[int, dict[str, Any]]:
    """Decode concatenated `GetStoryModeStatusProto` gzip payload into per-storyId status."""
    if not blob:
        return {}
    try:
        raw = gzip.decompress(blob)
    except OSError:
        raw = blob
    status_by_id: dict[int, dict[str, Any]] = {}
    for fn, wt, val in _proto_fields(raw):
        if fn != 1 or wt != 2 or not isinstance(val, (bytes, bytearray)):
            continue
        story_id: int | None = None
        story_type = 0
        part_id = 0
        chapter_id = 0
        episode_id = 0
        difficulty = 0
        progress = 0
        clear_total = 0
        chal_bits: list[int] = []
        for sfn, swt, sval in _proto_fields(bytes(val)):
            if swt != 0:
                continue
            if sfn == 1:
                story_type = int(sval)
            elif sfn == 2:
                part_id = int(sval)
            elif sfn == 3:
                chapter_id = int(sval)
            elif sfn == 5:
                episode_id = int(sval)
            elif sfn == 6:
                difficulty = int(sval)
            elif sfn == 7:
                story_id = int(sval)
            elif sfn == 8:
                progress = int(sval)
            elif sfn == 10:
                chal_bits.append(1 if int(sval) > 0 else 0)
            elif sfn == 12:
                clear_total = int(sval)
        if story_id is None:
            continue
        # GetStoryModeStatusProto stores 7 challenge flags MSB-first ([c7..c1]);
        # challengeDetailIdField and story_challenge_master are LSB-first ([c1..c7]).
        raw7 = (chal_bits + [0] * 7)[:7]
        bits7 = list(reversed(raw7))
        chal_mask = sum((10**idx) for idx, b in enumerate(bits7) if b)
        status_by_id[story_id] = {
            "storyId": story_id,
            "storyType": story_type,
            "partId": part_id,
            "chapterId": chapter_id,
            "episodeId": episode_id,
            "difficulty": difficulty,
            "progressStatus": progress,
            "isClear": bool(progress >= 2 or clear_total > 0),
            "challengeBits": bits7,
            "challengeMask": chal_mask,
            "clearCountTotal": clear_total,
        }
    return status_by_id


def _row_to_stage_dict(
    r: Sequence[int],
    *,
    part: int,
    prereq_for: int | None = None,
    raid_boss: bool = False,
) -> dict[str, Any]:
    bt = int(r[1])
    chal_mask = int(r[12]) if len(r) >= 13 else (1111111 if bt > 0 else 0)
    chal_count = int(r[13]) if len(r) >= 14 else (7 if bt > 0 else 0)
    stamina = int(r[16]) if len(r) >= 17 else (1 if bt > 0 else 0)
    st: dict[str, Any] = {
        "storyId": int(r[0]),
        "battleType": bt,
        "difficulty": int(r[2]),
        "part": int(part),
        "bel": int(r[4]),
        "sorty1": int(r[7]),
        "sorty1Param1": int(r[8]),
        "supEnable": int(r[11]),
        "challengeMask": chal_mask,
        "challengeCount": chal_count,
        "stamina": max(0, stamina),
    }
    if prereq_for is not None:
        st["prereqFor"] = int(prereq_for)
    if raid_boss:
        st["raidBoss"] = True
    return st


def build_story_dag(
    rows: Sequence[Sequence[int]],
    *,
    difficulties: Sequence[int] = (0, 1),
    from_part: int | None = None,
    to_part: int | None = None,
    include_prereqs: bool = True,
) -> list[dict[str, Any]]:
    """Build the playable Story DAG (NORMAL and/or HARD) from `story_master` rows."""
    all_by_id: dict[int, Sequence[int]] = {int(r[0]): r for r in rows}
    stages: list[dict[str, Any]] = []
    emitted_prereqs: set[int] = set()

    def _emit_prereq(
        pid: int,
        *,
        part: int,
        gated_id: int,
        main_ids: set[int],
        visiting: set[int],
        is_raid_boss: bool = False,
    ) -> None:
        if pid in emitted_prereqs or pid in visiting or pid in main_ids:
            return
        pr = all_by_id.get(pid)
        if pr is None:
            return
        visiting.add(pid)
        up1 = int(pr[6])
        if up1 > 0 and up1 != pid and up1 in all_by_id:
            _emit_prereq(up1, part=part, gated_id=gated_id, main_ids=main_ids, visiting=visiting)
        if len(pr) >= 16:
            p1_id, p1_p1 = int(pr[14]), int(pr[15])
            if p1_id in (0, 5) and p1_p1 > 0 and p1_p1 != pid and p1_p1 in all_by_id:
                _emit_prereq(
                    p1_p1,
                    part=part,
                    gated_id=gated_id,
                    main_ids=main_ids,
                    visiting=visiting,
                    is_raid_boss=(p1_id == 5),
                )
        visiting.discard(pid)
        if pid not in emitted_prereqs:
            emitted_prereqs.add(pid)
            stages.append(_row_to_stage_dict(pr, part=part, prereq_for=gated_id, raid_boss=is_raid_boss))

    for diff in difficulties:
        base = 10_000_000 if int(diff) == 0 else 11_000_000
        by_id: dict[int, Sequence[int]] = {
            int(r[0]): r
            for r in rows
            if base + 10_000 <= int(r[0]) < base + 1_000_000
            and int(r[2]) == int(diff)
            and int(r[6]) != int(r[0])
        }
        if not by_id:
            continue
        main_ids = set(by_id.keys())
        children: dict[int, list[int]] = {}
        for rid, r in by_id.items():
            children.setdefault(int(r[6]), []).append(rid)
        roots = sorted(rid for rid, r in by_id.items() if int(r[6]) not in by_id)
        ordered_ids: list[int] = []
        seen: set[int] = set()
        heap = list(roots)
        heapq.heapify(heap)
        while heap:
            cur = heapq.heappop(heap)
            if cur in seen:
                continue
            seen.add(cur)
            ordered_ids.append(cur)
            for nxt in children.get(cur, ()):
                if nxt not in seen:
                    heapq.heappush(heap, nxt)
        for rid in sorted(by_id):
            if rid not in seen:
                ordered_ids.append(rid)

        for rid in ordered_ids:
            part = (rid - base) // 10_000
            if from_part is not None and part < int(from_part):
                continue
            if to_part is not None and part > int(to_part):
                continue
            r = by_id[rid]
            if include_prereqs and len(r) >= 16 and int(r[14]) == 0 and int(r[15]) > 0:
                target_prereq = int(r[15])
                if target_prereq not in main_ids and target_prereq in all_by_id:
                    _emit_prereq(target_prereq, part=part, gated_id=rid, main_ids=main_ids, visiting=set())
            stages.append(_row_to_stage_dict(r, part=part))
    return stages


def _has_all_required_stars(required_mask: int, cleared_bits: Sequence[int]) -> bool:
    if required_mask <= 0:
        return True
    bits = (list(cleared_bits) + [0] * 7)[:7]
    m = int(required_mask)
    for idx in range(7):
        if (m % 10) > 0 and bits[idx] <= 0:
            return False
        m //= 10
    return True


def filter_story_stages(
    stages: Sequence[dict[str, Any]],
    status_by_id: dict[int, dict[str, Any]],
    *,
    replay_all: bool = False,
    top_up_stars: bool = True,
) -> list[dict[str, Any]]:
    """Filter DAG stages against live server clear status."""
    pending: list[dict[str, Any]] = []
    for st in stages:
        sid = int(st["storyId"])
        info = status_by_id.get(sid)
        is_clear = bool(info and info.get("isClear"))
        if replay_all:
            if st.get("prereqFor") is not None and is_clear:
                continue
            pending.append(st)
            continue
        if not is_clear:
            pending.append(st)
            continue
        if top_up_stars and int(st.get("battleType", 1)) > 0:
            req_mask = int(st.get("challengeMask", 0))
            if req_mask > 0 and not _has_all_required_stars(req_mask, info.get("challengeBits", [])):
                pending.append(st)
    return pending
