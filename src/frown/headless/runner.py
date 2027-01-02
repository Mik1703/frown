"""Pure-Python headless Story, Event & Daily automation engine — zero emulator, zero Frida, zero CC spent."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import time
from pathlib import Path
from typing import Any, Callable

from ..paths import DEFAULT_DATA_DIR, DEFAULT_UPLOAD_TEMPLATE, REPO_ROOT
from .auth import AccountCredentials, account_lock, save_account
from .codec import (
    ALL_MISSION_TYPES,
    PERMANENT_MISSION_TYPES,
    build_party_from_slots,
    build_story_dag,
    filter_story_stages,
)
from .master_sync import sync_masters_from_cdn
from .protocol import CodebookError, EQUIPMENT_LAMP_GREEN, HeadlessApiClient, resolve_platform_id

DEFAULT_STORY_MASTER = DEFAULT_DATA_DIR / "story_master_dump.json"
DEFAULT_EVENT_MASTER = DEFAULT_DATA_DIR / "event_master_dump.json"
DEFAULT_CHAR_TAGS = DEFAULT_DATA_DIR / "character_tags_dump.json"
DEFAULT_PERM_BANNERS = DEFAULT_DATA_DIR / "permanent_event_banners.json"

EVENT_TAB_LABELS: dict[int, str] = {
    0: "Recommended",
    1: "Original Series",
    2: "Upgrade",
    3: "Special",
}

# Optimal unlock-first tab priority: F2P character-granting events before Upgrade/resource events
_EVENT_TAB_UNLOCK_ORDER: dict[int, int] = {
    1: 0,  # Original Series (grants F2P characters & Z-Power)
    0: 1,  # Recommended (grants F2P campaign characters & Z-Power)
    3: 2,  # Special (grants F2P characters & trial rewards)
    2: 3,  # Upgrade (Equipment / Bonus Battle / Zenkai Souls)
}

# Standard DBL Limit Break star thresholds (1..14) -> minimum Z-Power (verified live: 6*=2400, 7*=3000, 14*=9999)
_LIMIT_BREAK_ZPOW: dict[int, int] = {
    1: 100,
    2: 200,
    3: 600,
    4: 1000,
    5: 1400,
    6: 2400,
    7: 3000,
    8: 4000,
    9: 5000,
    10: 6000,
    11: 7000,
    12: 8000,
    13: 9000,
    14: 9999,
}

# Default fallback unlocked Special-tab (mt=6) banners + Story Special Missions (5010)
_DEFAULT_SPECIAL_BANNERS: tuple[int, ...] = (
    900, 1005, 1267, 3500, 5010, 15001, 24800, 29400, 58001, 100035, 101003, 2302152, 2406263, 2607296,
)

# Grounded in live Phase 1 speed-ceiling benchmark (0.41s dialogue, 1.1-1.4s normal at delay=0.0s)
SPEED_PRESETS: dict[str, dict[str, float]] = {
    "safe": {"battle_delay": 0.8, "inter_stage_delay": 0.4},
    "fast": {"battle_delay": 0.25, "inter_stage_delay": 0.15},
    "turbo": {"battle_delay": 0.0, "inter_stage_delay": 0.05},
}

# Stamina-empty status codes (live-verified: 13001; refuse to spend CC and stop cleanly)
STAMINA_EMPTY_STATUSES = {13001, 30101, 30102, 30103}

# Equipment-inventory-full status code (live-verified: 11150 on PlayStoryBattle when > max_equipment_num)
EQUIPMENT_FULL_STATUSES = {11150}


def select_junk_equipments(
    equips: list[dict[str, Any]],
    *,
    equipped_ids: set[int] | None = None,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    """Return strictly untouched low-roll green-slot-1 junk equipment safe to sell.

    All 6 safety conditions MUST hold:
      1. `lockFlag == 0` (unlocked)
      2. `frameType == 0` (main inventory, never Equipment Archive/vault)
      3. `insId` not equipped on any saved party
      4. `slot2AbilityId < 0` and `slot3AbilityId < 0` (only 1 slot — never upgraded)
      5. `unlockedOnce == 0`, `resetOnce == 0`, `upgradedOnce == 0` (untouched raw drop)
      6. `slot1Lamp == EQUIPMENT_LAMP_GREEN (2)` (green slot 1 ONLY — never touches
         fixed/unique `1`, yellow/gold `3`, or red `4` slot-1 drops)

    Sorted weakest slot-1 roll first so lowest-value drops are sold first.
    """
    eq_set = equipped_ids or set()
    junk = [
        e
        for e in equips
        if int(e.get("lockFlag", 1)) == 0
        and int(e.get("frameType", 1)) == 0
        and int(e.get("insId", -1)) >= 0
        and int(e.get("insId", -1)) not in eq_set
        and int(e.get("slot2AbilityId", 0)) < 0
        and int(e.get("slot3AbilityId", 0)) < 0
        and int(e.get("unlockedOnce", 1)) == 0
        and int(e.get("resetOnce", 1)) == 0
        and int(e.get("upgradedOnce", 1)) == 0
        and int(e.get("slot1Lamp", 0)) == EQUIPMENT_LAMP_GREEN
    ]
    junk.sort(key=lambda e: (int(e.get("slot1Effect1", 0)), int(e.get("insId", 0))))
    if limit is not None:
        return junk[: max(0, int(limit))]
    return junk

# Event-level skip statuses (event key/restriction/expired/locked — skip cleanly)
EVENT_SKIP_STATUSES = {
    15006: "restricted_or_key_required",
    15008: "unit_or_tag_restriction_unmet",
    15014: "roster_restriction_unmet",
    15019: "event_closed",
    15020: "stage_limit_or_ticket_gated",
    15024: "prereq_locked",
    30300: "missing_event_key_or_cost_item",
}


def _event_group_id(sid: int) -> int:
    return (sid // 1000) if sid >= 500_000_000 else (sid // 100)


def _event_group_label(grp: int, tab_id: int | None = None) -> str:
    if tab_id is not None and tab_id in EVENT_TAB_LABELS:
        return f"{EVENT_TAB_LABELS[tab_id]} ({grp})"
    if grp in (8002, 8003, 80050):
        return f"Equipment / Upgrade ({grp})"
    if grp in (580001, 580002):
        return f"Battle Basics ({grp})"
    if 305000 <= grp < 306000:
        return f"Original Series ({grp})"
    if 311000 <= grp < 312000:
        return f"Special Trial ({grp})"
    return f"Event ({grp})"


def _main_story_prereq_label(sid: int) -> str:
    diff = " [HARD]" if 11_000_000 <= sid < 12_000_000 else ""
    p = (sid // 10000) % 100
    bk = (sid // 100) % 100
    ch = sid % 100
    return f"Main Story Part {p} Bk{bk} Ch{ch}{diff}"


def load_story_master(path: Path | None = None, *, sync_error: str | None = None) -> list[dict[str, Any]]:
    p = path or DEFAULT_STORY_MASTER
    if not p.exists():
        if sync_error:
            raise FileNotFoundError(
                f"Failed to download DBL master data to {p} ({sync_error}). "
                "Check your internet connection or run `frown sync-masters --force`."
            )
        raise FileNotFoundError(
            f"DBL master data not found at {p}. "
            "Check your internet connection and run `frown sync-masters --force`."
        )
    return json.loads(p.read_text(encoding="utf-8"))


def load_event_master(path: Path | None = None) -> dict[str, Any] | None:
    p = path or DEFAULT_EVENT_MASTER
    if p is None or not p.exists():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None


def load_character_tags(path: Path | None = None) -> dict[int, dict[str, Any]]:
    p = path or DEFAULT_CHAR_TAGS
    if p is None or not p.exists():
        return {}
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}
    out: dict[int, dict[str, Any]] = {}
    for k, v in raw.items():
        try:
            cid = int(k)
        except (TypeError, ValueError):
            continue
        out[cid] = {
            "r": int(v.get("r", 0)),
            "a": int(v.get("a", 0)),
            "g": int(v.get("g", 0)),
            "ll": int(v.get("ll", 0)),
            "ev": int(v.get("ev", 0)),
            "e": {int(x) for x in (v.get("e") or [])},
        }
    return out


_JST = timezone(timedelta(hours=9))


def _parse_jst_date(val: Any) -> datetime | None:
    s = " ".join(str(val or "").strip().split())
    if not s:
        return None
    try:
        return datetime.strptime(s, "%Y/%m/%d %H:%M:%S").replace(tzinfo=_JST)
    except ValueError:
        return None


def load_permanent_event_banner_ids(path: Path | None = None) -> list[int]:
    p = path or DEFAULT_PERM_BANNERS
    if p.exists():
        data = json.loads(p.read_text(encoding="utf-8"))
        ids = data.get("banner_ids") if isinstance(data, dict) else data
        if isinstance(ids, list):
            return [int(x) for x in ids]
    return [1, 10, 500]


def load_active_event_banner_ids(
    path: Path | None = None,
    *,
    include_temporary: bool = True,
    now: datetime | None = None,
) -> list[int]:
    """Return unlocked Event-tab (mission_type=2) banner IDs active right now (JST).

    Always includes permanent banners (`2100/1/1`). When `include_temporary=True`,
    also includes every dated campaign/event banner whose `[start, end]` window
    contains the current JST time (zero hardcoded temporary IDs).
    """
    if not include_temporary:
        return load_permanent_event_banner_ids(path)
    p = path or DEFAULT_PERM_BANNERS
    if not p.exists():
        return [1, 10, 500]
    data = json.loads(p.read_text(encoding="utf-8"))
    if isinstance(data, dict) and isinstance(data.get("all_banners"), list):
        cur = now.astimezone(_JST) if now is not None else datetime.now(_JST)
        active: list[int] = []
        for entry in data["all_banners"]:
            if not isinstance(entry, dict) or "id" not in entry:
                continue
            bid = int(entry["id"])
            if entry.get("permanent"):
                active.append(bid)
                continue
            ds = _parse_jst_date(entry.get("start"))
            de = _parse_jst_date(entry.get("end"))
            if ds is not None and de is not None and ds <= cur <= de:
                active.append(bid)
        if active:
            return sorted(set(active))
    return load_permanent_event_banner_ids(path)


def load_active_special_banner_ids(
    path: Path | None = None,
    *,
    now: datetime | None = None,
) -> list[int]:
    """Return active free Special-tab (mission_type=6) banners plus Story Special Missions (5010)."""
    p = path or DEFAULT_PERM_BANNERS
    if p.exists():
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            data = None
        if isinstance(data, dict) and isinstance(data.get("special_banners"), list):
            cur = now.astimezone(_JST) if now is not None else datetime.now(_JST)
            active: list[int] = []
            for entry in data["special_banners"]:
                if not isinstance(entry, dict) or "id" not in entry:
                    continue
                bid = int(entry["id"])
                if entry.get("permanent"):
                    active.append(bid)
                    continue
                ds = _parse_jst_date(entry.get("start"))
                de = _parse_jst_date(entry.get("end"))
                if ds is not None and de is not None and ds <= cur <= de:
                    active.append(bid)
            if active:
                return sorted(set(active))
    return list(_DEFAULT_SPECIAL_BANNERS)


def _party_equipped_support(
    pid: int,
    default_party: tuple[int, list[int], int],
    all_parties: dict[int, dict[str, Any]],
) -> int:
    """Return the actual support leader equipped on `pid` (matching Bandai's PlayStoryBattle validation)."""
    if int(pid) == int(default_party[0]):
        return int(default_party[2])
    pinfo = all_parties.get(int(pid))
    if isinstance(pinfo, dict):
        return next((int(s) for s in (pinfo.get("supports") or []) if int(s) >= 0), -1)
    return -1


class HeadlessRunner:
    """Orchestrates headless login, status checks, permanent reward sweeps, and full Story Farm."""

    PERMANENT_MISSION_TYPES = PERMANENT_MISSION_TYPES  # (0, 1, 6, 10, 11)
    ALL_MISSION_TYPES = ALL_MISSION_TYPES

    def __init__(
        self,
        creds: AccountCredentials,
        *,
        api: HeadlessApiClient | None = None,
        story_master_path: Path | None = None,
        event_master_path: Path | None = None,
        char_tags_path: Path | None = None,
        upload_template_path: Path | None = None,
        perm_banners_path: Path | None = None,
        accounts_dir: Path | None = None,
    ):
        self.creds = creds
        self._api = api
        self._owns_api = api is None
        self.story_master_path = story_master_path or DEFAULT_STORY_MASTER
        self.event_master_path = event_master_path if event_master_path is not None else DEFAULT_EVENT_MASTER
        self.char_tags_path = char_tags_path if char_tags_path is not None else DEFAULT_CHAR_TAGS
        self.upload_template_path = upload_template_path or DEFAULT_UPLOAD_TEMPLATE
        self.perm_banners_path = perm_banners_path or DEFAULT_PERM_BANNERS
        self.accounts_dir = accounts_dir
        self._missions_synced = False
        self._masters_synced = False
        self._lock_cm: Any = None

    @property
    def api(self) -> HeadlessApiClient:
        if self._api is None:
            self._api = HeadlessApiClient.connect_existing(
                self.creds.guid,
                self.creds.key,
                region=self.creds.region,
                lang=self.creds.lang,
                platform_id=resolve_platform_id(self.creds.platform),
                platform_user_id=self.creds.platform_user_id,
                country=self.creds.country,
                currency=self.creds.currency,
            )
            self._owns_api = True
        return self._api

    def reconnect(self) -> HeadlessApiClient:
        self.close()
        return self.api

    def close(self) -> None:
        if self._api is not None and self._owns_api:
            self._api.close()
            self._api = None
        if self._lock_cm is not None:
            try:
                self._lock_cm.__exit__(None, None, None)
            finally:
                self._lock_cm = None

    def __enter__(self) -> "HeadlessRunner":
        if self._owns_api and self.creds.name:
            self._lock_cm = account_lock(self.creds.name, accounts_dir=self.accounts_dir)
            self._lock_cm.__enter__()
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def sync_master_data(self, *, force: bool = False) -> dict[str, Any]:
        """Auto-sync story, event, and character masters from Bandai's HTTPS CDN if master_version changed.

        No-ops in <1ms when already up to date or when using custom/test master paths.
        Never raises during automatic calls so temporary CDN hiccups cannot block farming.
        """
        if not force and self._masters_synced and (
            self.story_master_path != DEFAULT_STORY_MASTER or self.story_master_path.exists()
        ):
            return {"ok": True, "updated": False, "skipped": "already_checked"}
        if not force and self.story_master_path != DEFAULT_STORY_MASTER:
            self._masters_synced = True
            return {"ok": True, "updated": False, "skipped": "custom_master_path"}
        try:
            ver_info = self.api.get_version_info()
            master_ver = int(ver_info.get("master") or 0)
        except Exception as exc:
            if force:
                raise
            return {"ok": False, "updated": False, "error": str(exc)}
        if master_ver <= 0:
            self._masters_synced = True
            return {"ok": False, "updated": False, "skipped": "no_master_version"}
        try:
            res = sync_masters_from_cdn(
                master_ver,
                data_dir=self.story_master_path.parent,
                force=force,
            )
            self._masters_synced = True
            return res
        except Exception as exc:
            if force:
                raise
            return {"ok": False, "updated": False, "masterVersion": master_ver, "error": str(exc)}

    def get_status(self) -> dict[str, Any]:
        """Fetch live account summary (ZLv, CC, EN, Party, Tutorial, Story completion)."""
        home = self.api.get_home_info()
        items_pt = self.api.get_user_item_and_point()
        state = self.api.get_items_state()
        story_status = self.api.get_story_mode_status()

        # Persist refreshed playerId/playerName/uid if we loaded from accounts/
        if self.creds.name and (
            home.get("playerId") != self.creds.player_id
            or home.get("playerName") != self.creds.player_name
            or (self.api.uid and self.api.uid != self.creds.uid)
        ):
            self.creds.uid = self.api.uid or self.creds.uid
            self.creds.player_id = home.get("playerId") or self.creds.player_id
            self.creds.player_name = home.get("playerName") or self.creds.player_name
            try:
                save_account(self.creds, accounts_dir=self.accounts_dir)
            except Exception:
                pass

        if self.story_master_path == DEFAULT_STORY_MASTER and not self.story_master_path.exists():
            self.sync_master_data()

        rows = load_story_master(self.story_master_path) if self.story_master_path.exists() else []
        all_stages = build_story_dag(rows, difficulties=(0, 1)) if rows else []
        pending = filter_story_stages(all_stages, story_status, replay_all=False) if all_stages else []

        return {
            "account": self.creds.name,
            "platform": self.creds.platform,
            "uid": self.api.uid or self.creds.uid,
            "playerId": home.get("playerId"),
            "playerName": home.get("playerName"),
            "bnidLinked": self.creds.bnid_linked,
            "authSource": self.creds.auth_source or None,
            "zlv": home.get("zlv"),
            "cc": items_pt.get("cc"),
            "zeni": items_pt.get("zeni"),
            "skipTickets": items_pt.get("skipTickets"),
            "rareMedals": items_pt.get("rareMedals"),
            "stamina": home.get("stamina"),
            "maxStamina": home.get("maxStamina"),
            "subtank": home.get("subtank"),
            "tutorialFirst": state["values"].get("tutorial_first"),
            "partyMembers": state["partyMembers"],
            "partySupport": state["partySupport"],
            "ownedCharCount": len(state["ownedChars"]),
            "storyClearedRecords": sum(1 for v in story_status.values() if v.get("isClear")),
            "storyTotalMainStages": len(all_stages),
            "storyPendingStages": len(pending),
        }

    def claim_all_presents(self) -> dict[str, Any]:
        total_claimed = 0
        batches = 0
        for _ in range(25):
            ids = self.api.get_present_box_ids(max_pages=5)
            if not ids:
                break
            batch = ids[:50]
            res = self.api.receive_present_box(batch)
            if not res["ok"] or res["claimed"] == 0:
                break
            total_claimed += res["claimed"]
            batches += 1
            if len(ids) <= len(batch):
                break
        return {"claimed": total_claimed, "batches": batches}

    def claim_all_rewards(
        self,
        *,
        permanent_only: bool = False,
        include_daily: bool = True,
        include_events: bool = True,
    ) -> dict[str, Any]:
        """Claim unlocked missions (Story/Normal, Z-Missions, Special, Intermediate, Daily, and active Event banners) + Present Box."""
        # Always sync mission state before claiming: Bandai's server lazy-evaluates
        # Z-Missions (bannerId=1) only when GetMissionInfoProto(mt=1) is queried!
        try:
            self.api.sync_missions()
        except Exception:
            pass

        if permanent_only:
            extra: list[int] = []
            if include_events:
                extra.append(2)
            if include_daily:
                extra.append(3)
            types_to_claim = self.PERMANENT_MISSION_TYPES + tuple(extra)
        else:
            types_to_claim = tuple(
                mt for mt in self.ALL_MISSION_TYPES if (include_daily or mt != 3) and (include_events or mt != 2)
            )
        missions: dict[int, int] = {}
        for mt in types_to_claim:
            res = self.api.claim_mission_bulk(-1, mt)
            missions[mt] = res.get("resultBytes", 0) if res.get("ok") else -1

        # Banner-grouped Event-tab missions (mission_type=2) require explicit bannerId RPCs
        # (bannerId=-1 does not claim Z-Missions or campaign event banners!).
        if self.perm_banners_path == DEFAULT_PERM_BANNERS:
            self.sync_master_data()
        sweep_temp_banners = (not permanent_only) or include_events
        banner_ids = load_active_event_banner_ids(
            self.perm_banners_path,
            include_temporary=sweep_temp_banners,
        )
        event_banners: dict[int, int] = {}
        z_jumped = False
        for bid in banner_ids:
            res = self.api.claim_mission_bulk(bid, 2)
            n_bytes = res.get("resultBytes", 0) if res.get("ok") else 0
            event_banners[bid] = n_bytes
            # Claiming Z Missions can jump Z-Level and unlock chained "Reach Z Level N" milestones;
            # run quick follow-up passes until the chain settles.
            if bid in (1, 10) and n_bytes > 100:
                z_jumped = True
                for _ in range(6):
                    res2 = self.api.claim_mission_bulk(bid, 2)
                    n2 = res2.get("resultBytes", 0) if res2.get("ok") else 0
                    event_banners[bid] += n2
                    if n2 <= 100:
                        break
        if z_jumped:
            # Re-sweep Special/Intermediate/Normal once after a Z-Level jump
            for mt in (0, 1, 6, 10):
                r_extra = self.api.claim_mission_bulk(-1, mt)
                if r_extra.get("ok"):
                    missions[mt] = max(missions.get(mt, 0), r_extra.get("resultBytes", 0))

        # Banner-grouped Special-tab missions (mission_type=6, e.g. Story Special Missions 5010 & free Special banners)
        # plus Mission Plan (mt=5, banner=10100) and Intermediate Missions (mt=10, banner=5000).
        special_banners: dict[int, int] = {}
        special_ids = (
            load_active_special_banner_ids(self.perm_banners_path)
            if sweep_temp_banners
            else [5010]
        )
        for sbid in special_ids:
            sres = self.api.claim_mission_bulk(sbid, 6)
            special_banners[sbid] = sres.get("resultBytes", 0) if sres.get("ok") else 0
        if sweep_temp_banners:
            for extra_bid, extra_mt in ((10100, 5), (5000, 10)):
                eres = self.api.claim_mission_bulk(extra_bid, extra_mt)
                if eres.get("ok"):
                    missions[extra_mt] = max(missions.get(extra_mt, 0), eres.get("resultBytes", 0))

        presents = self.claim_all_presents()
        out: dict[str, Any] = {"missions": missions, "presents": presents}
        if event_banners:
            out["event_banners"] = event_banners
            if permanent_only and not include_events:
                out["permanent_event_banners"] = event_banners
        if special_banners:
            out["special_banners"] = special_banners
        return out

    def inspect_junk_equipments(
        self,
        *,
        equipped_ids: set[int] | None = None,
        max_sell: int = 60,
    ) -> dict[str, Any]:
        """Fetch Equipment inventory on-demand and count safe green-slot-1 junk equips."""
        if not hasattr(self.api, "get_equipment_inventory"):
            return {"totalEquips": 0, "junkCount": 0, "sellCount": 0, "candidates": []}
        equips = self.api.get_equipment_inventory()
        all_junk = select_junk_equipments(equips, equipped_ids=equipped_ids)
        batch = all_junk[: max(1, int(max_sell))]
        return {
            "totalEquips": len(equips),
            "junkCount": len(all_junk),
            "sellCount": len(batch),
            "candidates": batch,
        }

    def sell_junk_equipments(
        self,
        candidates: list[dict[str, Any]] | None = None,
        *,
        equipped_ids: set[int] | None = None,
        max_sell: int = 60,
        batch_size: int = 30,
    ) -> dict[str, Any]:
        """Sell safe green-slot-1 junk equipment in batches of 30 (bisecting on partial rejection)."""
        if not hasattr(self.api, "sell_equipment"):
            return {"ok": False, "sold": 0, "attempted": 0}
        if candidates is None:
            info = self.inspect_junk_equipments(equipped_ids=equipped_ids, max_sell=max_sell)
            candidates = list(info["candidates"])
        ids = [int(e["insId"]) for e in candidates[: max(0, int(max_sell))] if int(e.get("insId", -1)) >= 0]
        if not ids:
            return {"ok": True, "sold": 0, "attempted": 0}

        sold_total = 0

        def _sell_chunk(chunk: list[int]) -> None:
            nonlocal sold_total
            if not chunk:
                return
            r = self.api.sell_equipment(chunk)
            if r.get("ok"):
                sold_total += int(r.get("sold") or len(chunk))
                return
            # If one equip in the batch is equipped in Co-Op/ToP/GvG, bisect so the rest still sell safely
            if len(chunk) > 1:
                mid = len(chunk) // 2
                _sell_chunk(chunk[:mid])
                _sell_chunk(chunk[mid:])

        step = max(1, min(30, int(batch_size)))
        for i in range(0, len(ids), step):
            _sell_chunk(ids[i : i + step])
        return {"ok": sold_total > 0, "sold": sold_total, "attempted": len(ids)}

    def _try_resolve_equipment_full(
        self,
        *,
        auto_sell_junk_equip: bool,
        on_equipment_full: Callable[[dict[str, Any]], bool] | None,
        equipped_ids: set[int] | None,
        max_sell: int = 60,
    ) -> tuple[bool, int, str]:
        """Handle Bandai `status=11150` (Equipment inventory full) safely.

        Returns `(resolved_and_retry, sold_count, reason)`. Never sells anything unless
        `auto_sell_junk_equip=True` or `on_equipment_full(info)` returns `True`.
        """
        try:
            info = self.inspect_junk_equipments(equipped_ids=equipped_ids, max_sell=max_sell)
        except Exception:
            return False, 0, "inspect_failed"
        if info["junkCount"] <= 0:
            return False, 0, "no_safe_junk"

        if auto_sell_junk_equip:
            should_sell = True
        elif on_equipment_full is not None:
            should_sell = bool(
                on_equipment_full(
                    {
                        "totalEquips": info["totalEquips"],
                        "junkCount": info["junkCount"],
                        "sellCount": info["sellCount"],
                    }
                )
            )
        else:
            should_sell = False

        if not should_sell:
            return False, 0, "declined"

        res = self.sell_junk_equipments(info["candidates"], max_sell=max_sell)
        sold = int(res.get("sold") or 0)
        return (sold > 0, sold, "sold" if sold > 0 else "sell_failed")

    def _candidate_parties(
        self,
        row: dict[str, Any],
        default_party: tuple[int, list[int], int],
        all_parties: dict[int, dict[str, Any]],
        learned_party: dict[tuple[int, int, int], tuple[int, list[int], int]],
    ) -> list[tuple[str, int, list[int], int, bool]]:
        """Return ordered `(label, party_id, members, support_id, needs_upload)` attempts for a stage.

        Applies the full live-verified party restriction matrix:
          - `battleType == 0`: dialogue-style (`[-1]*6`, no upload) first
          - `sorty1 == 5`: required characterId `sorty1Param1` (searches all saved parties)
          - `sorty1 == 4, sorty1Param1 == 50000`: Game Originals tag (Shallot `9000`)
          - `sorty1 == 10`: character exclusion `sorty1Param1` (e.g. 169 stages forbidding Shallot `9000`)
          - `bel == 0 / 1 / 2`: exact 0-, 1-, or 2-fighter deployments (e.g. `10190704`, `10190705`)
          - Always deploys at most 3 sally characters (`sally1..3`, slots 4..6 = `-1`)
        """
        def_pid, full_slots, def_sup = default_party
        is_dialogue = int(row.get("battleType", 1)) == 0
        bel = int(row.get("bel", -1))
        s1 = int(row.get("sorty1", -1))
        s1p1 = int(row.get("sorty1Param1", -1))
        # If the active party is empty (e.g. blank preset slot), promote the first non-empty saved party
        if not any(c >= 0 for c in full_slots) and all_parties:
            for pid, pinfo in sorted(all_parties.items(), key=lambda kv: (0 if 0 <= int(kv[0]) <= 6 else 1, int(kv[0]))):
                pslots = list(pinfo.get("members") or [])
                if any(c >= 0 for c in pslots):
                    def_pid = int(pid)
                    full_slots = pslots
                    psups = list(pinfo.get("supports") or [])
                    def_sup = next((int(s) for s in psups if int(s) >= 0), -1)
                    break
        # Bandai validates support_leader_id against the party's actual equipped support even when
        # supEnable == 0 (mismatch returns status=16110). Always try the party's equipped support
        # first and keep -1 as an explicit fallback.
        eff_sup = int(def_sup)
        key = (bel, s1, s1p1)

        members_3 = build_party_from_slots(full_slots, size=3)

        cands: list[tuple[str, int, list[int], int, bool]] = []
        if is_dialogue:
            cands.append(("dialogue", 0, [-1, -1, -1, -1, -1, -1], -1, False))
            cands.append(("default", def_pid, members_3, eff_sup, True))
            return cands

        if key in learned_party:
            lpid, lm, lsup = learned_party[key]
            cands.append(("learned", lpid, lm, lsup, True))

        def _party_with_char(cid: int) -> tuple[int, list[int], int] | None:
            if cid in full_slots:
                return (def_pid, full_slots, eff_sup)
            for pid, pinfo in sorted(all_parties.items()):
                pslots = list(pinfo.get("members") or [])
                if cid in pslots:
                    psups = list(pinfo.get("supports") or [])
                    psup = next((int(s) for s in psups if int(s) >= 0), -1)
                    return (int(pid), pslots, psup)
            return None

        # Exclusion pools (for sorty1 == 10 or general lead-excluded fallback)
        if s1 == 10 and s1p1 >= 0:
            excl_pool = [c for c in full_slots if c >= 0 and c != s1p1]
            if not excl_pool:
                for pinfo in all_parties.values():
                    alt = [c for c in (pinfo.get("members") or []) if c >= 0 and c != s1p1]
                    if alt:
                        excl_pool = alt
                        break
            excl_3 = build_party_from_slots(excl_pool, size=3)
            excl_2 = build_party_from_slots(excl_pool, size=2)
            excl_1 = build_party_from_slots(excl_pool, size=1)
        else:
            lead_id = members_3[0]
            excl_3 = build_party_from_slots(full_slots, exclude_id=lead_id if lead_id >= 0 else None, size=3)
            excl_2 = build_party_from_slots(full_slots, exclude_id=lead_id if lead_id >= 0 else None, size=2)
            excl_1 = build_party_from_slots(full_slots, exclude_id=lead_id if lead_id >= 0 else None, size=1)

        # Required character (s1==5 -> exact charId; s1==4, s1p1==50000 -> Shallot 9000)
        req_cid: int | None = None
        if s1 == 5 and s1p1 >= 0:
            req_cid = s1p1
        elif s1 == 4 and s1p1 == 50000:
            req_cid = 9000

        if req_cid is not None:
            found_p = _party_with_char(req_cid)
            if found_p is not None:
                r_pid, r_slots, r_sup = found_p
                others = [c for c in r_slots if c >= 0 and c != req_cid]
                req_1 = [req_cid, -1, -1, -1, -1, -1]
                req_2 = ([req_cid] + others[:1] + [-1] * 6)[:6]
                req_3 = ([req_cid] + others[:2] + [-1] * 6)[:6]
                if bel == 1:
                    cands.append(("req_1", r_pid, req_1, r_sup, True))
                    cands.append(("req_1_nosup", r_pid, req_1, -1, True))
                elif bel == 2:
                    cands.append(("req_2", r_pid, req_2, r_sup, True))
                    cands.append(("req_1", r_pid, req_1, r_sup, True))
                    cands.append(("req_1_nosup", r_pid, req_1, -1, True))
                else:
                    cands.append(("req_3", r_pid, req_3, r_sup, True))
                    cands.append(("req_2", r_pid, req_2, r_sup, True))
                    cands.append(("req_1", r_pid, req_1, r_sup, True))

        if s1 == 10 and s1p1 >= 0:
            if bel == 1:
                cands.append(("excl_1", def_pid, excl_1, eff_sup, True))
                cands.append(("excl_1_nosup", def_pid, excl_1, -1, True))
            elif bel == 2:
                cands.append(("excl_2", def_pid, excl_2, eff_sup, True))
                cands.append(("excl_1", def_pid, excl_1, eff_sup, True))
            else:
                cands.append(("excl_3", def_pid, excl_3, eff_sup, True))
                cands.append(("excl_2", def_pid, excl_2, eff_sup, True))
                cands.append(("excl_1", def_pid, excl_1, eff_sup, True))
                cands.append(("excl_3_nosup", def_pid, excl_3, -1, True))

        if bel == 1:
            cands.append(("bel1_lead", def_pid, [members_3[0], -1, -1, -1, -1, -1], eff_sup, True))
            if eff_sup != -1:
                cands.append(("bel1_lead_nosup", def_pid, [members_3[0], -1, -1, -1, -1, -1], -1, True))
            cands.append(("bel1_excl", def_pid, excl_1, eff_sup, True))
        elif bel == 2:
            cands.append(("bel2_lead", def_pid, [members_3[0], members_3[1], -1, -1, -1, -1], eff_sup, True))
            if eff_sup != -1:
                cands.append(("bel2_lead_nosup", def_pid, [members_3[0], members_3[1], -1, -1, -1, -1], -1, True))
            cands.append(("bel2_lead1", def_pid, [members_3[0], -1, -1, -1, -1, -1], eff_sup, True))
            cands.append(("bel2_excl", def_pid, excl_2, eff_sup, True))
        elif bel == 0:
            cands.append(("bel0_fixed", def_pid, [-1, -1, -1, -1, -1, -1], -1, True))
            if eff_sup != -1:
                cands.append(("bel0_fixed_sup", def_pid, [-1, -1, -1, -1, -1, -1], eff_sup, True))
        else:
            cands.append(("default", def_pid, members_3, eff_sup, True))
            if eff_sup != -1:
                cands.append(("default_nosup", def_pid, members_3, -1, True))
            cands.append(("excl_3", def_pid, excl_3, eff_sup, True))
            cands.append(("excl_1", def_pid, excl_1, eff_sup, True))
            cands.append(("solo_lead", def_pid, [members_3[0], -1, -1, -1, -1, -1], eff_sup, True))
            cands.append(("empty_fixed", def_pid, [-1, -1, -1, -1, -1, -1], -1, True))

        # Fallback across other non-empty saved parties (e.g. if activePartyId is an expired Legends Pass slot >= 7
        # or contains a restricted unit). Prefer standard Party 1-7 slots first.
        if all_parties:
            alt_size = bel if bel in (1, 2) else 3
            alt_excl = s1p1 if (s1 == 10 and s1p1 >= 0) else None
            alt_added = 0
            for pid, pinfo in sorted(all_parties.items(), key=lambda kv: (0 if 0 <= int(kv[0]) <= 6 else 1, int(kv[0]))):
                apid = int(pid)
                if apid == def_pid:
                    continue
                pslots = [int(c) for c in (pinfo.get("members") or []) if int(c) >= 0 and (alt_excl is None or int(c) != alt_excl)]
                if not pslots:
                    continue
                alt_m = build_party_from_slots(pslots, size=alt_size)
                psups = list(pinfo.get("supports") or [])
                alt_sup = next((int(s) for s in psups if int(s) >= 0), -1)
                cands.append((f"alt_p{apid}", apid, alt_m, alt_sup, True))
                if alt_sup != -1:
                    cands.append((f"alt_p{apid}_nosup", apid, alt_m, -1, True))
                alt_added += 1
                if alt_added >= 2:
                    break

        # Final dialogue-style fallback (for unflagged story cutscenes)
        cands.append(("dialogue_fallback", 0, [-1, -1, -1, -1, -1, -1], -1, False))

        # Deduplicate preserving order
        seen: set[tuple[int, tuple[int, ...], int, bool]] = set()
        uniq: list[tuple[str, int, list[int], int, bool]] = []
        for c in cands:
            sig = (c[1], tuple(c[2]), c[3], c[4])
            if sig not in seen:
                seen.add(sig)
                uniq.append(c)
        return uniq

    def farm_story(
        self,
        *,
        only_incomplete: bool = False,
        include_normal: bool = True,
        include_hard: bool = True,
        parts: set[int] | None = None,
        speed: str = "safe",
        battle_delay: float | None = None,
        inter_stage_delay: float | None = None,
        auto_claim: bool = True,
        auto_sell_junk_equip: bool = False,
        on_equipment_full: Callable[[dict[str, Any]], bool] | None = None,
        max_stages: int | None = None,
        on_progress: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        """Farm the story headlessly (all stages by default, or only incomplete with `only_incomplete=True`).

        - Resolves exact per-stage challenge bitmasks from story master data.
        - Auto-handles Brutal Rematch raid-sync prerequisites via UpdateRaidStoryStatusProto.
        - Auto-claims active missions & Present Box (fast mid-run sweeps + full active sweep at finish).
        - Hard zero-CC guard: stops cleanly with `status="stamina_empty"` if out of EN.
        """
        preset = SPEED_PRESETS.get(speed, SPEED_PRESETS["safe"])
        b_delay = preset["battle_delay"] if battle_delay is None else float(battle_delay)
        s_delay = preset["inter_stage_delay"] if inter_stage_delay is None else float(inter_stage_delay)

        sync_res = self.sync_master_data()

        diffs = tuple(d for d, flag in ((0, include_normal), (1, include_hard)) if flag)
        rows = load_story_master(
            self.story_master_path,
            sync_error=sync_res.get("error") if isinstance(sync_res, dict) and not sync_res.get("ok") else None,
        )
        upload_tpl = self.upload_template_path.read_bytes()
        all_stages = build_story_dag(rows, difficulties=diffs)
        story_status = self.api.get_story_mode_status()
        stages = filter_story_stages(all_stages, story_status, replay_all=not only_incomplete)

        if parts is not None:
            stages = [s for s in stages if int(s.get("part") or 0) in parts]

        if max_stages is not None:
            stages = stages[: int(max_stages)]

        summary: dict[str, Any] = {
            "account": self.creds.name,
            "mode": "incomplete" if only_incomplete else "full",
            "speed": speed,
            "total_in_dag": len(all_stages),
            "pending_count": len(stages),
            "ran": 0,
            "cleared": 0,
            "raid_synced": 0,
            "failed": [],
            "claim_sweeps": 0,
            "equips_sold": 0,
            "status": "ok",
        }

        if not stages:
            if auto_claim:
                self.claim_all_rewards(permanent_only=False)
                summary["claim_sweeps"] += 1
            summary["status"] = "up_to_date"
            return summary

        items_state = self.api.get_items_state()
        default_party = (
            int(items_state["activePartyId"]),
            list(items_state["partyMembers"]),
            int(items_state["partySupport"]),
        )
        all_parties = dict(items_state.get("parties") or {})
        equipped_equip_ids = set(items_state.get("equippedEquipIds") or set())
        learned_party: dict[tuple[int, int, int], tuple[int, list[int], int]] = {}
        eq_sell_approved = bool(auto_sell_junk_equip)

        if auto_claim:
            self.claim_all_rewards(permanent_only=True, include_daily=False, include_events=False)
            summary["claim_sweeps"] += 1

        stages_since_claim = 0
        claimed_prev = False
        sticky_achieved = False
        sticky_interval = 50
        locked_streak_by_diff: dict[int, int] = {}

        t_start = time.perf_counter()

        for idx, row in enumerate(stages):
            sid = int(row["storyId"])
            diff = int(row.get("difficulty", 0))
            if locked_streak_by_diff.get(diff, 0) >= 3:
                # Avoid spamming hundreds of downstream locked (15024) stages if a prereq failed
                continue
            is_raid_boss = bool(row.get("raidBoss"))
            chal_mask = int(row.get("challengeMask") or 0)
            bel_key = (int(row.get("bel", -1)), int(row.get("sorty1", -1)), int(row.get("sorty1Param1", -1)))
            mode_lbl = "HARD" if diff == 1 else "NORMAL"

            # Handle Brutal Rematch raid boss sync prerequisite (e.g. 30503702/06/10)
            if is_raid_boss:
                try:
                    rr = self.api.update_raid_story_status([sid])
                except (EOFError, OSError, CodebookError):
                    self.reconnect()
                    rr = self.api.update_raid_story_status([sid])
                summary["ran"] += 1
                if rr.get("ok"):
                    summary["raid_synced"] += 1
                    summary["cleared"] += 1
                    locked_streak_by_diff[diff] = 0
                else:
                    summary["failed"].append({"id": sid, "kind": "raid_sync", "status": rr.get("status")})
                if on_progress:
                    on_progress({
                        "idx": idx + 1,
                        "total": len(stages),
                        "id": sid,
                        "part": row.get("part"),
                        "mode": mode_lbl,
                        "ok": rr.get("ok"),
                        "kind": "raid_sync",
                        "cleared": summary["cleared"],
                        "failed": len(summary["failed"]),
                        "claim_sweeps": summary["claim_sweeps"],
                    })
                continue

            cands = self._candidate_parties(row, default_party, all_parties, learned_party)
            stage_res: dict[str, Any] = {"ok": False, "status": -1}
            first_fail: dict[str, Any] | None = None
            used_cand = None

            def _try_cands() -> None:
                nonlocal stage_res, first_fail, used_cand
                for label, pid, members, sup, needs_up in cands:
                    try:
                        res = self.api.clear_story_stage(
                            sid,
                            party_id=pid,
                            members=members,
                            support_leader_id=sup,
                            upload_template=upload_tpl if needs_up else None,
                            challenge_mask=chal_mask if needs_up else 0,
                            battle_delay=b_delay if needs_up else min(b_delay, 0.1),
                        )
                    except (EOFError, OSError):
                        self.reconnect()
                        res = self.api.clear_story_stage(
                            sid,
                            party_id=pid,
                            members=members,
                            support_leader_id=sup,
                            upload_template=upload_tpl if needs_up else None,
                            challenge_mask=chal_mask if needs_up else 0,
                            battle_delay=b_delay if needs_up else min(b_delay, 0.1),
                        )
                    stage_res = res
                    used_cand = (label, pid, members, sup, needs_up)
                    if res.get("ok"):
                        if bel_key != (-1, -1, -1) and needs_up:
                            learned_party[bel_key] = (pid, members, sup)
                        return
                    if first_fail is None:
                        first_fail = res
                    if res.get("status") in STAMINA_EMPTY_STATUSES:
                        summary["status"] = "stamina_empty"
                        summary["stopped_at"] = sid
                        return
                    if res.get("status") in EQUIPMENT_FULL_STATUSES:
                        summary["status"] = "equipment_full"
                        summary["stopped_at"] = sid
                        return

            for _eq_attempt in range(4):
                _try_cands()
                if summary["status"] != "equipment_full":
                    break
                resolved, sold_n, eq_reason = self._try_resolve_equipment_full(
                    auto_sell_junk_equip=eq_sell_approved,
                    on_equipment_full=on_equipment_full,
                    equipped_ids=equipped_equip_ids,
                )
                if not resolved:
                    summary["equipment_full_reason"] = eq_reason
                    break
                summary["equips_sold"] += sold_n
                summary["status"] = "ok"
                summary.pop("stopped_at", None)
                summary.pop("equipment_full_reason", None)
                first_fail = None
                stage_res = {"ok": False, "status": -1}

            # If all candidates failed on a long session (not stamina_empty/equipment_full), reconnect once and retry cleanly
            if (
                not stage_res.get("ok")
                and summary["status"] not in ("stamina_empty", "equipment_full")
                and not (first_fail and first_fail.get("status") == 15024)
            ):
                try:
                    self.reconnect()
                    first_fail = None
                    _try_cands()
                except Exception:
                    pass
            if not stage_res.get("ok") and first_fail is not None:
                stage_res = first_fail

            summary["ran"] += 1
            if stage_res.get("ok"):
                summary["cleared"] += 1
                locked_streak_by_diff[diff] = 0
            elif summary["status"] not in ("stamina_empty", "equipment_full") and row.get("prereqFor") is not None:
                # Fallback raid sync for side-story prereq nodes that reject normal Play
                rr = self.api.update_raid_story_status([sid])
                if rr.get("ok"):
                    summary["raid_synced"] += 1
                    summary["cleared"] += 1
                    locked_streak_by_diff[diff] = 0
                    stage_res = {"ok": True, "status": 0}
                else:
                    summary["failed"].append(
                        {
                            "id": sid,
                            "part": row.get("part"),
                            "mode": mode_lbl,
                            "stage": stage_res.get("stage"),
                            "status": stage_res.get("status"),
                        }
                    )
            elif summary["status"] not in ("stamina_empty", "equipment_full"):
                if stage_res.get("status") == 15024:
                    locked_streak_by_diff[diff] = locked_streak_by_diff.get(diff, 0) + 1
                else:
                    locked_streak_by_diff[diff] = 0
                summary["failed"].append(
                    {
                        "id": sid,
                        "part": row.get("part"),
                        "mode": mode_lbl,
                        "stage": stage_res.get("stage"),
                        "status": stage_res.get("status"),
                    }
                )

            if on_progress:
                on_progress(
                    {
                        "idx": idx + 1,
                        "total": len(stages),
                        "id": sid,
                        "part": row.get("part"),
                        "mode": mode_lbl,
                        "ok": stage_res.get("ok"),
                        "status": stage_res.get("status"),
                        "elapsed_s": stage_res.get("elapsed_s"),
                        "cand": used_cand[0] if used_cand else None,
                        "cleared": summary["cleared"],
                        "failed": len(summary["failed"]),
                        "claim_sweeps": summary["claim_sweeps"],
                    }
                )

            if summary["status"] in ("stamina_empty", "equipment_full"):
                break

            # Periodic + sticky-flag permanent reward sweep (~every 50-60 stages or part boundary for fast pacing)
            stages_since_claim += 1
            ach = int(stage_res.get("achievedMissionFlg") or 0)
            next_row = stages[idx + 1] if idx + 1 < len(stages) else None
            part_boundary = next_row is not None and (
                next_row.get("part") != row.get("part") or next_row.get("difficulty") != row.get("difficulty")
            )
            periodic_due = stages_since_claim >= 60 or (part_boundary and stages_since_claim >= 20)
            if auto_claim and (ach == 1 or periodic_due):
                if ach == 1 and claimed_prev:
                    sticky_achieved = True
                if (not sticky_achieved) or (part_boundary and stages_since_claim >= 20) or stages_since_claim >= sticky_interval or periodic_due:
                    self.claim_all_rewards(permanent_only=True, include_daily=False, include_events=False)
                    summary["claim_sweeps"] += 1
                    stages_since_claim = 0
                    claimed_prev = True
                else:
                    claimed_prev = False
            else:
                claimed_prev = False

            if s_delay > 0 and idx + 1 < len(stages):
                time.sleep(s_delay)

        if auto_claim:
            self.claim_all_rewards(permanent_only=False)
            summary["claim_sweeps"] += 1

        summary["elapsed_s"] = round(time.perf_counter() - t_start, 2)
        return summary

    def run_daily(
        self,
        *,
        include_daily_missions: bool = True,
        claim_stamps: bool = True,
        complete_adventures: bool = True,
        skip_stage: int | None = None,
        max_runs: int = 10,
        skip_batch: int = 1,
        en_floor: int = 0,
        ticket_floor: int = 50,
        run_delay: float = 0.25,
    ) -> dict[str, Any]:
        """Run one full daily routine: CheckNewDay -> Adventures -> Claims -> optional skip-farm -> Stamps -> receipt."""
        t0 = time.perf_counter()
        self.sync_master_data()
        before = self.get_status()

        # 1. Daily login reset & streak
        checkin = self.api.check_new_day_info()

        # 2. Complete any finished Adventures
        adv_summary: dict[str, Any] = {"ready": 0, "completed": 0, "status": "none"}
        if complete_adventures:
            disp = self.api.get_dispatch_info()
            ready_ids = list(disp.get("readyIds") or [])
            adv_summary["ready"] = len(ready_ids)
            if ready_ids:
                cr = self.api.complete_dispatch(ready_ids)
                adv_summary["completed"] = int(cr.get("completed") or 0)
                adv_summary["status"] = "ok" if cr.get("ok") else f"status={cr.get('status')}"

        # 3. Sweep all active unlocked missions (permanent + temporary Event/Special banners + optional Daily) + Present Box
        first_claim = self.claim_all_rewards(permanent_only=False, include_daily=include_daily_missions)

        # 4. Optional skip-ticket farm (0 CC hard guard, respects EN & ticket reserve floors)
        skip_summary: dict[str, Any] | None = None
        if skip_stage is not None:
            skip_summary = {
                "storyId": int(skip_stage),
                "runs": 0,
                "ticketsUsed": 0,
                "stopReason": "max_runs",
            }
            cur_st = self.get_status()
            cur_en = int(cur_st.get("stamina") or 0) + int(cur_st.get("subtank") or 0)
            cur_tix = int(cur_st.get("skipTickets") or 0)
            batch = max(1, min(10, int(skip_batch)))
            for _ in range(max(1, int(max_runs))):
                if cur_en - batch < en_floor:
                    skip_summary["stopReason"] = "en_floor"
                    break
                if cur_tix - batch < ticket_floor:
                    skip_summary["stopReason"] = "ticket_floor"
                    break
                sr = self.api.skip_story_stage(int(skip_stage), skip_count=batch)
                if not sr.get("ok"):
                    if sr.get("status") in STAMINA_EMPTY_STATUSES:
                        skip_summary["stopReason"] = "stamina_empty"
                    else:
                        skip_summary["stopReason"] = f"status={sr.get('status')}"
                    break
                skip_summary["runs"] += 1
                skip_summary["ticketsUsed"] += batch
                cur_en = max(0, cur_en - batch)
                cur_tix = max(0, cur_tix - batch)
                if run_delay > 0:
                    time.sleep(run_delay)

            # Final claim sweep after farming
            self.claim_all_rewards(permanent_only=False, include_daily=include_daily_missions)

        # 5. Stamp / Mission Plan rewards check & claim AFTER missions/adventures/skips earn points
        stamps_summary: dict[str, Any] = {"groups": 0, "claimed": 0, "results": []}
        if claim_stamps:
            groups = self.api.get_stamp_status()
            stamps_summary["groups"] = len(groups)
            for g in groups:
                if g.get("hasUnreceivedReward"):
                    r = self.api.claim_stamp_reward(int(g["missionPlanGroupId"]))
                    stamps_summary["results"].append(r)
                    if r.get("ok"):
                        stamps_summary["claimed"] += 1
            if stamps_summary["claimed"] > 0:
                self.claim_all_presents()

        after = self.get_status()
        deltas = {
            "zlv": int(after.get("zlv") or 0) - int(before.get("zlv") or 0),
            "cc": int(after.get("cc") or 0) - int(before.get("cc") or 0),
            "zeni": int(after.get("zeni") or 0) - int(before.get("zeni") or 0),
            "skipTickets": int(after.get("skipTickets") or 0) - int(before.get("skipTickets") or 0),
            "stamina": int(after.get("stamina") or 0) - int(before.get("stamina") or 0),
            "subtank": int(after.get("subtank") or 0) - int(before.get("subtank") or 0),
        }
        return {
            "account": self.creds.name,
            "elapsed_s": round(time.perf_counter() - t0, 2),
            "checkin": {
                "ok": checkin.get("ok"),
                "newDay": checkin.get("newDay"),
                "totalLoginCount": checkin.get("totalLoginCount"),
                "continuousLoginCount": checkin.get("continuousLoginCount"),
            },
            "stamps": stamps_summary,
            "adventures": adv_summary,
            "claim": first_claim,
            "skipFarm": skip_summary,
            "before": before,
            "after": after,
            "deltas": deltas,
        }

    # ------------------------------------------------------------------ live Event Story discovery & farming

    def discover_live_events(
        self,
        *,
        only_incomplete: bool = True,
        zero_en_only: bool = False,
        group_ids: set[int] | None = None,
    ) -> dict[str, Any]:
        """Query live open Events via GetStoryInfoProto(storyType=2), join story_event_group + story_master, and check Story prerequisites."""
        sync_res = self.sync_master_data()
        rows = load_story_master(
            self.story_master_path,
            sync_error=sync_res.get("error") if isinstance(sync_res, dict) and not sync_res.get("ok") else None,
        )
        by_id: dict[int, list[Any]] = {int(r[0]): r for r in rows}
        by_div10: dict[int, list[int]] = {}
        for r in rows:
            sid = int(r[0])
            by_div10.setdefault(sid // 10, []).append(sid)

        ev_master = load_event_master(self.event_master_path)
        seg_by_id: dict[int, list[Any]] = {}
        tab_by_gid: dict[int, int] = {}
        if ev_master:
            for sr in ev_master.get("story_event") or []:
                tab_by_gid[int(sr[0])] = int(sr[1])
            for gr in ev_master.get("story_event_group") or []:
                seg_by_id[int(gr[0])] = gr

        live_info = self.api.get_story_info(story_type=2)
        story_status = self.api.get_story_mode_status()
        cleared_ids = {int(sid) for sid, v in story_status.items() if v.get("isClear")}

        seen_sids: set[int] = set()
        resolved_rows: list[dict[str, Any]] = []

        for entry in live_info:
            lid = int(entry["id"])
            if lid <= 0:
                continue

            cands: list[tuple[int, int | None, int | None]] = []
            gr = seg_by_id.get(lid)
            if gr is not None:
                gid = int(gr[1])
                tab_id = tab_by_gid.get(gid)
                for sid_raw in gr[3:7]:
                    sid_i = int(sid_raw)
                    if sid_i > 0 and sid_i in by_id:
                        cands.append((sid_i, gid, tab_id))

            # Fallback heuristics for brand-new weekly events not yet in event_master_dump or synthetic tests
            if not cands:
                if lid in by_id:
                    cands = [(lid, None, None)]
                elif lid in by_div10:
                    cands = [(s, None, None) for s in sorted(by_div10[lid])]
                elif (30_000_000 + lid) in by_id:
                    cands = [(30_000_000 + lid, None, None)]

            for sid, official_gid, tab_id in cands:
                if sid in seen_sids:
                    continue
                # Skip Main Story Brutal Rematches (305037xx) — farmed under Main Story
                if 30503700 <= sid <= 30503799:
                    continue
                seen_sids.add(sid)
                r = by_id[sid]
                grp = official_gid if official_gid is not None else _event_group_id(sid)
                if group_ids is not None and grp not in group_ids:
                    continue
                stam = max(0, int(r[16]))
                if zero_en_only and stam > 0:
                    continue

                # Extract prerequisite stage IDs from (unlock_id, unlock_param1) and (playable1_id, playable1_param1)
                prereqs: list[int] = []
                for cid_i, cval_i in ((5, 6), (14, 15)):
                    if int(r[cid_i]) == 0 and int(r[cval_i]) > 0:
                        prereqs.append(int(r[cval_i]))

                main_prereqs = [p for p in prereqs if 10_000_000 <= p < 12_000_000]
                missing_main = [p for p in main_prereqs if p not in cleared_ids]
                event_prereqs = [p for p in prereqs if p not in main_prereqs]

                st_rec = story_status.get(sid) or {}
                is_clear = bool(st_rec.get("isClear"))
                chal_mask = int(r[12])
                cur_mask = int(st_rec.get("challengeMask") or 0)
                needs_clear = (not is_clear) or (chal_mask > 0 and cur_mask != chal_mask)

                resolved_rows.append(
                    {
                        "storyId": sid,
                        "group": grp,
                        "tabId": tab_id,
                        "groupLabel": _event_group_label(grp, tab_id=tab_id),
                        "battleType": int(r[1]),
                        "difficulty": int(r[2]),
                        "pel": int(r[3]),
                        "bel": int(r[4]),
                        "sorty1": int(r[7]),
                        "sorty1Param1": int(r[8]),
                        "sorty1Param2": int(r[17]) if len(r) > 17 else -1,
                        "sorty2": int(r[9]),
                        "sorty2Param1": int(r[10]),
                        "sorty2Param2": int(r[18]) if len(r) > 18 else -1,
                        "sorty3": int(r[19]) if len(r) > 19 else -1,
                        "sorty3Param1": int(r[20]) if len(r) > 20 else -1,
                        "supEnable": int(r[11]),
                        "challengeMask": chal_mask,
                        "challengeCount": int(r[13]),
                        "stamina": stam,
                        "unlockStatus": int(entry.get("unlockStatus") or 0),
                        "playTicketFlg": int(entry.get("playTicketFlg") or 0),
                        "mainPrereqs": main_prereqs,
                        "missingMainPrereqs": missing_main,
                        "eventPrereqs": event_prereqs,
                        "isClear": is_clear,
                        "needsClear": needs_clear,
                    }
                )

        # Optimal unlock-first topological ordering:
        #   1. Unlocked stages before key/ticket-locked groups (unlockStatus in (2, 3))
        #   2. Unrestricted stages before roster-restricted stages (earns F2P units & Z-Power first!)
        #   3. F2P-granting tabs (Original Series -> Recommended -> Special) before Upgrade
        #   4. Intra-event prerequisite dependencies always respected via DFS (_visit)
        unlocked_all = [x for x in resolved_rows if not x["missingMainPrereqs"]]
        locked_by_story = [x for x in resolved_rows if x["missingMainPrereqs"]]

        unlocked_map = {x["storyId"]: x for x in unlocked_all}
        ordered: list[dict[str, Any]] = []
        visited: set[int] = set()

        def _visit(sid: int) -> None:
            if sid in visited or sid not in unlocked_map:
                return
            visited.add(sid)
            node = unlocked_map[sid]
            for dep in sorted(node["eventPrereqs"]):
                if dep in unlocked_map and dep != sid:
                    _visit(dep)
            ordered.append(node)

        def _order_key(x: dict[str, Any]) -> tuple[int, int, int, int, int]:
            key_locked = 1 if int(x.get("unlockStatus") or 0) in (2, 3) else 0
            restricted = (
                1
                if (int(x["sorty1"]) != -1 or int(x["sorty2"]) != -1 or int(x.get("sorty3", -1)) != -1)
                else 0
            )
            tab_rank = _EVENT_TAB_UNLOCK_ORDER.get(x["tabId"], 99) if x["tabId"] is not None else 99
            return (key_locked, restricted, tab_rank, int(x["group"]), int(x["storyId"]))

        for node in sorted(unlocked_all, key=_order_key):
            _visit(node["storyId"])

        playable = [x for x in ordered if (x["needsClear"] if only_incomplete else True)]

        # Build compact per-group summary for UI / CLI inspection
        grp_map: dict[int, dict[str, Any]] = {}
        for x in resolved_rows:
            g = x["group"]
            info = grp_map.setdefault(
                g,
                {
                    "group": g,
                    "tabId": x["tabId"],
                    "label": x["groupLabel"],
                    "total": 0,
                    "cleared": 0,
                    "pending": 0,
                    "stamina": set(),
                    "lockedByStory": set(),
                    "hasRosterRestriction": False,
                },
            )
            info["total"] += 1
            if x["isClear"] and not x["needsClear"]:
                info["cleared"] += 1
            elif not x["missingMainPrereqs"]:
                info["pending"] += 1
            info["stamina"].add(x["stamina"])
            for mp in x["missingMainPrereqs"]:
                info["lockedByStory"].add(mp)
            if x["sorty1"] != -1 or x["sorty2"] != -1:
                info["hasRosterRestriction"] = True

        groups_out: list[dict[str, Any]] = []
        for g in sorted(grp_map, key=lambda k: (grp_map[k]["tabId"] if grp_map[k]["tabId"] is not None else 99, k)):
            info = grp_map[g]
            locked_ids = sorted(info["lockedByStory"])
            groups_out.append(
                {
                    "group": g,
                    "tabId": info["tabId"],
                    "label": info["label"],
                    "total": info["total"],
                    "cleared": info["cleared"],
                    "pending": info["pending"],
                    "stamina": sorted(info["stamina"]),
                    "unlocked": len(locked_ids) == 0,
                    "lockedReason": (
                        "Requires " + ", ".join(_main_story_prereq_label(m) for m in locked_ids[:2])
                        if locked_ids
                        else None
                    ),
                    "hasRosterRestriction": info["hasRosterRestriction"],
                }
            )

        return {
            "totalLiveEntries": len(live_info),
            "resolvedTotal": len(resolved_rows),
            "playable": playable,
            "lockedByStory": locked_by_story,
            "groups": groups_out,
        }

    @staticmethod
    def _build_roster_party_for_stage(
        row: dict[str, Any],
        owned_chars: list[int],
        char_tags: dict[int, dict[str, Any]],
        default_slots: list[int],
        char_zpower: dict[int, int] | None = None,
        char_zenkai: dict[int, int] | None = None,
        char_level: dict[int, int] | None = None,
    ) -> tuple[bool, str, list[int] | None, bool, set[int]]:
        """Evaluate IL2CPP StorySortyType rules (sorty1/2/3) against the full `ownedChars` box.

        Exact IL2CPP `eStoryCondition` / `StorySortyType` semantics (live-verified):
          - `0`  (`LevelUpper`): all party members Level >= param1 (requires clean bench)
          - `3`  (`OnlyElementParty`): ALL party members (bench included!) must match element param1;
                                       multiple `sorty=3` rules on one stage are OR'd (e.g. 30502005, 31093004)
          - `4`  (`OneOrMoreElementParty`): AT LEAST ONE party member must match element param1
          - `5`  (`CharacterBattle`): exact charId == param1 (and param2 if a second charId)
          - `6`  (`OneOrMoreCharacterGroupParty`): AT LEAST ONE party member has character_group_id == param1
          - `7`  (`OnlyElementBattle`): ALL deployed battle members must match element param1 (multiple `7`s OR'd)
          - `8`  (`BanCharacterParty`) / `9` (`BanElementParty`): banned from ENTIRE party (clean bench)
          - `10` (`BanCharacterBattle`) / `11` (`BanElementBattle`): banned from deployed battle members
          - `12 / 14 / 16` (`RankUpper1/2/3`): Limit Break stars >= param1 (clean bench)

        Returns `(possible, reason, chosen_sally_ids, clean_bench, eligible_pool_set)`:
          - `possible=False`: account genuinely lacks a required character, tag, or star level.
          - `possible=True, chosen_sally_ids=None`: dialogue / guest-only or no roster restriction.
          - `possible=True, chosen_sally_ids=[c1, ...]`: valid 1-3 character deployment built from owned units.
          - `clean_bench=True`: whole-party rule active — spare Party 7 must NOT be padded with default_slots!
        """
        if int(row.get("battleType", 1)) == 0 or int(row.get("bel", -1)) == 0:
            return True, "ok", None, False, set()

        rules = [
            (int(row.get("sorty1", -1)), int(row.get("sorty1Param1", -1)), int(row.get("sorty1Param2", -1))),
            (int(row.get("sorty2", -1)), int(row.get("sorty2Param1", -1)), int(row.get("sorty2Param2", -1))),
            (int(row.get("sorty3", -1)), int(row.get("sorty3Param1", -1)), -1),
        ]
        active_rules = [(s, p1, p2) for s, p1, p2 in rules if s != -1]
        if not active_rules or not owned_chars:
            return True, "ok", None, False, set()

        zmap = char_zpower or {}
        min_stars = max((p1 for s, p1, _ in active_rules if s in (12, 14, 16) and p1 > 0), default=0)
        min_zpow = _LIMIT_BREAK_ZPOW.get(min_stars, 0)
        whole_party_rule = any(s in (0, 3, 8, 9, 12, 14, 16) for s, _, _ in active_rules)

        # Build prioritized owned list:
        #   - When Limit Break stars are required and zPower is known, highest-Z-Power units first.
        #   - Otherwise Party 1 members first (highest level), then remaining owned units (highest Z-Power first).
        owned_set = {int(c) for c in owned_chars if int(c) >= 0}
        default_rank = {int(c): i for i, c in enumerate(default_slots) if int(c) >= 0}
        if min_zpow > 0 and zmap:
            ordered_owned = sorted(
                owned_set,
                key=lambda c: (-int(zmap.get(c, 0)), default_rank.get(c, 999), c),
            )
        else:
            ordered_owned = []
            seen_o: set[int] = set()
            for c in default_slots:
                ci = int(c)
                if ci >= 0 and ci in owned_set and ci not in seen_o:
                    seen_o.add(ci)
                    ordered_owned.append(ci)
            rest = sorted(
                (c for c in owned_set if c not in seen_o),
                key=lambda c: (-int(zmap.get(c, 0)), c),
            )
            ordered_owned.extend(rest)

        pool = list(ordered_owned)
        has_tags = bool(char_tags)

        # 1. Exclusions: party-wide (8=char, 9=element) and battle-member (10=char, 11=element)
        for s, p1, _ in active_rules:
            if s in (8, 10) and p1 >= 0:
                pool = [c for c in pool if c != p1]
            elif s in (9, 11) and p1 >= 0 and has_tags:
                pool = [c for c in pool if p1 not in char_tags.get(c, {}).get("e", set())]

        # 2. Limit Break stars (12/14/16) & LevelUpper (0): filter when live stats are known
        if min_zpow > 0 and zmap:
            pool = [c for c in pool if int(zmap.get(c, 0)) >= min_zpow]
            if not pool:
                return False, f"requires_{min_stars}_stars", None, True, set()

        if char_level:
            min_lvl = max((p1 for s, p1, _ in active_rules if s == 0 and p1 > 0), default=0)
            if min_lvl > 0:
                pool = [c for c in pool if int(char_level.get(c, 0)) >= min_lvl]
                if not pool:
                    return False, f"requires_level_{min_lvl}", None, True, set()

        def _meets_zenkai(cid: int, p2: int) -> bool:
            if not (16000 <= p2 <= 16006):
                return True
            if char_zenkai is None:
                return True
            return int(char_zenkai.get(cid, 0)) >= (p2 - 15999)

        # 3. Whole-party element restriction (sorty=3 OnlyElementParty — multiple sorty=3 rules are OR'd!)
        s3_rules = [(p1, p2) for s, p1, p2 in active_rules if s == 3 and p1 >= 0]
        if s3_rules and has_tags:
            pool = [
                c
                for c in pool
                if any(p1 in char_tags.get(c, {}).get("e", set()) and _meets_zenkai(c, p2) for p1, p2 in s3_rules)
            ]
            if not pool:
                return False, f"missing_required_tag_{'_or_'.join(str(p1) for p1, _ in s3_rules)}", None, True, set()

        # 4. Deployed battle-member element restriction (sorty=7 OnlyElementBattle — multiple sorty=7 rules are OR'd!)
        s7_rules = [(p1, p2) for s, p1, p2 in active_rules if s == 7 and p1 >= 0]
        if s7_rules and has_tags:
            pool = [
                c
                for c in pool
                if any(p1 in char_tags.get(c, {}).get("e", set()) and _meets_zenkai(c, p2) for p1, p2 in s7_rules)
            ]
            if not pool:
                return (
                    False,
                    f"missing_required_tag_{'_or_'.join(str(p1) for p1, _ in s7_rules)}",
                    None,
                    whole_party_rule,
                    set(),
                )

        # 5. Must-include units: sorty=5 (exact charId), sorty=4 (OneOrMoreElementParty), sorty=6 (char group)
        chosen: list[int] = []
        for s, p1, p2 in active_rules:
            if s == 5 and p1 >= 0:
                if p1 not in pool or not _meets_zenkai(p1, p2):
                    return False, f"missing_required_char_{p1}", None, whole_party_rule, set()
                if p1 not in chosen:
                    chosen.append(p1)
                if 0 <= p2 < 16000 and p2 in pool and p2 not in chosen:
                    chosen.append(p2)
            elif s == 4 and p1 >= 0 and has_tags:
                if not any(p1 in char_tags.get(c, {}).get("e", set()) and _meets_zenkai(c, p2) for c in chosen):
                    cand = next(
                        (
                            c
                            for c in pool
                            if p1 in char_tags.get(c, {}).get("e", set()) and _meets_zenkai(c, p2) and c not in chosen
                        ),
                        None,
                    )
                    if cand is None:
                        lbl = f"requires_zenkai_{p2 - 15999}_tag_{p1}" if 16000 <= p2 <= 16006 else f"missing_required_tag_{p1}"
                        return False, lbl, None, whole_party_rule, set()
                    chosen.append(cand)
            elif s == 6 and p1 >= 0 and has_tags:
                if not any(char_tags.get(c, {}).get("g", -1) == p1 for c in chosen):
                    cand = next((c for c in pool if char_tags.get(c, {}).get("g", -1) == p1 and c not in chosen), None)
                    if cand is None:
                        return False, f"missing_required_group_{p1}", None, whole_party_rule, set()
                    chosen.append(cand)

        bel = int(row.get("bel", -1))
        max_size = bel if bel in (1, 2) else 3
        if len(chosen) > max_size:
            return False, "restriction_exceeds_bel", None, whole_party_rule, set()

        for c in pool:
            if len(chosen) >= max_size:
                break
            if c not in chosen:
                chosen.append(c)

        if not chosen:
            return False, "no_eligible_units", None, whole_party_rule, set()
        return True, "ok", chosen, whole_party_rule, set(pool)

    def farm_events(
        self,
        *,
        only_incomplete: bool = True,
        zero_en_only: bool = False,
        group_ids: set[int] | None = None,
        speed: str = "fast",
        battle_delay: float | None = None,
        inter_stage_delay: float | None = None,
        auto_claim: bool = True,
        auto_sell_junk_equip: bool = False,
        on_equipment_full: Callable[[dict[str, Any]], bool] | None = None,
        max_stages: int | None = None,
        on_progress: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        """Farm all unlocked live Event Story stages safely (unlock-first order, clean-bench staging, Pass-2 re-check, 0-CC guard)."""
        preset = SPEED_PRESETS.get(speed, SPEED_PRESETS["safe"])
        b_delay = preset["battle_delay"] if battle_delay is None else float(battle_delay)
        s_delay = preset["inter_stage_delay"] if inter_stage_delay is None else float(inter_stage_delay)

        disc = self.discover_live_events(
            only_incomplete=only_incomplete,
            zero_en_only=zero_en_only,
            group_ids=group_ids,
        )
        stages = list(disc["playable"])
        if max_stages is not None:
            stages = stages[: int(max_stages)]

        summary: dict[str, Any] = {
            "account": self.creds.name,
            "mode": "incomplete" if only_incomplete else "full",
            "zero_en_only": zero_en_only,
            "speed": speed,
            "pending_count": len(stages),
            "locked_by_story_count": len(disc["lockedByStory"]),
            "ran": 0,
            "cleared": 0,
            "skipped_restricted": 0,
            "skipped_groups": {},
            "failed": [],
            "claim_sweeps": 0,
            "equips_sold": 0,
            "status": "ok",
        }

        if not stages:
            if auto_claim:
                self.claim_all_rewards(permanent_only=False)
                summary["claim_sweeps"] += 1
            summary["status"] = "up_to_date"
            summary["elapsed_s"] = 0.0
            return summary

        upload_tpl = self.upload_template_path.read_bytes()
        items_state = self.api.get_items_state()
        default_party = (
            int(items_state["activePartyId"]),
            list(items_state["partyMembers"]),
            int(items_state["partySupport"]),
        )
        all_parties = dict(items_state.get("parties") or {})
        equipped_equip_ids = set(items_state.get("equippedEquipIds") or set())
        owned_chars = [int(c) for c in (items_state.get("ownedChars") or []) if int(c) >= 0]
        char_zpower: dict[int, int] = {int(k): int(v) for k, v in (items_state.get("charZPower") or {}).items()}
        char_zenkai: dict[int, int] | None = (
            {int(k): int(v) for k, v in items_state["charZenkai"].items()}
            if "charZenkai" in items_state
            else None
        )
        char_level: dict[int, int] = {int(k): int(v) for k, v in (items_state.get("charLevel") or {}).items()}
        char_tags = load_character_tags(self.char_tags_path)
        learned_party: dict[tuple[int, int, int], tuple[int, list[int], int]] = {}

        # Spare party slot (e.g. Party 7, id=6) for auto-staging owned chars without modifying Party 1
        non_active_pids = [pid for pid in sorted(all_parties) if pid != default_party[0]]
        spare_pid = non_active_pids[-1] if non_active_pids else (6 if default_party[0] != 6 else 5)
        last_staged_slots: list[int] | None = None

        closed_groups: dict[int, str] = {}
        skipped_sids: set[int] = set()
        skipped_reasons: dict[int, str] = {}
        roster_skipped_rows: list[dict[str, Any]] = []
        last_cleared_grp: int | None = None
        cleared_since_refresh = 0
        refreshed_for_restricted = False

        stages_since_claim = 0
        t_start = time.perf_counter()

        def _refresh_roster(*, sweep_first: bool = True, fast_sweep: bool = False) -> tuple[set[int], dict[int, int]]:
            nonlocal owned_chars, char_zpower, char_zenkai, char_level, stages_since_claim, cleared_since_refresh
            if sweep_first and auto_claim and stages_since_claim > 0:
                if fast_sweep:
                    self.claim_all_rewards(permanent_only=True, include_daily=False, include_events=False)
                else:
                    self.claim_all_rewards(permanent_only=False)
                summary["claim_sweeps"] += 1
                stages_since_claim = 0
            refreshed = self.api.get_items_state()
            owned_chars = [int(c) for c in (refreshed.get("ownedChars") or []) if int(c) >= 0]
            char_zpower = {int(k): int(v) for k, v in (refreshed.get("charZPower") or {}).items()}
            if "charZenkai" in refreshed:
                char_zenkai = {int(k): int(v) for k, v in refreshed["charZenkai"].items()}
            char_level = {int(k): int(v) for k, v in (refreshed.get("charLevel") or {}).items()}
            cleared_since_refresh = 0
            return set(owned_chars), dict(char_zpower)

        def _run_stage_batch(batch: list[dict[str, Any]], *, is_pass2: bool = False) -> None:
            nonlocal last_staged_slots, last_cleared_grp, cleared_since_refresh, refreshed_for_restricted, stages_since_claim

            for idx, row in enumerate(batch):
                sid = int(row["storyId"])
                grp = int(row["group"])
                is_restricted = (
                    int(row.get("sorty1", -1)) != -1
                    or int(row.get("sorty2", -1)) != -1
                    or int(row.get("sorty3", -1)) != -1
                )

                def _emit_skip() -> None:
                    if on_progress and not is_pass2:
                        on_progress(
                            {
                                "idx": idx + 1,
                                "total": len(batch),
                                "id": sid,
                                "group": grp,
                                "label": row["groupLabel"],
                                "ok": False,
                                "skipped": True,
                                "cleared": summary["cleared"],
                                "skipped_restricted": summary["skipped_restricted"],
                                "claim_sweeps": summary["claim_sweeps"],
                            }
                        )

                # 1. Whole group closed / key-gated
                if grp in closed_groups:
                    skipped_sids.add(sid)
                    if not is_pass2:
                        summary["skipped_restricted"] += 1
                    _emit_skip()
                    continue

                # 2. Direct intra-event prerequisite stage was skipped (cannot enter chained stage)
                if any(dep in skipped_sids for dep in (row.get("eventPrereqs") or [])):
                    skipped_sids.add(sid)
                    if not is_pass2:
                        roster_skipped_rows.append(row)
                        summary["skipped_restricted"] += 1
                    _emit_skip()
                    continue

                # Transition from unrestricted F2P events -> restricted phase: sweep rewards & refresh box ONCE
                # so every F2P character/Z-Power dropped during unrestricted farming is immediately usable!
                if is_restricted and not refreshed_for_restricted and cleared_since_refresh > 0:
                    _refresh_roster(sweep_first=True)
                    refreshed_for_restricted = True

                # 3. Roster-aware pre-check & auto-party builder (checks ownedChars, Z-Power, Zenkai, & Level!)
                possible, roster_reason, chosen_sally, clean_bench, eligible_set = self._build_roster_party_for_stage(
                    row, owned_chars, char_tags, default_party[1], char_zpower, char_zenkai, char_level
                )
                # Refresh if a required char/tag is missing right after clearing earlier stages in this group
                if not possible and last_cleared_grp == grp:
                    _refresh_roster(sweep_first=True)
                    last_cleared_grp = None
                    possible, roster_reason, chosen_sally, clean_bench, eligible_set = self._build_roster_party_for_stage(
                        row, owned_chars, char_tags, default_party[1], char_zpower, char_zenkai, char_level
                    )
                if not possible:
                    skipped_sids.add(sid)
                    skipped_reasons.setdefault(grp, roster_reason)
                    if not is_pass2:
                        roster_skipped_rows.append(row)
                        summary["skipped_restricted"] += 1
                    _emit_skip()
                    continue

                chal_mask = int(row.get("challengeMask") or 0)
                bel_key = (int(row.get("bel", -1)), int(row.get("sorty1", -1)), int(row.get("sorty1Param1", -1)))
                cands = self._candidate_parties(row, default_party, all_parties, learned_party)

                # If roster builder chose specific units for a restricted stage, prioritize them (staging into spare party if needed)
                if chosen_sally:
                    deploy_6 = (chosen_sally + [-1] * 6)[:6]

                    def _party_compliant(pslots: list[int]) -> bool:
                        if not all(c in pslots for c in chosen_sally):
                            return False
                        if clean_bench and eligible_set:
                            return all(int(c) in eligible_set for c in pslots if int(c) >= 0)
                        return True

                    matched_pid: int | None = None
                    if _party_compliant(default_party[1]):
                        matched_pid = default_party[0]
                    else:
                        for pid, pinfo in sorted(all_parties.items()):
                            pslots = list(pinfo.get("members") or [])
                            if _party_compliant(pslots):
                                matched_pid = int(pid)
                                break

                    if matched_pid is None and hasattr(self.api, "update_party_info"):
                        if clean_bench:
                            # Whole-party rule (e.g. sorty=3 OnlyElementParty, 0 LevelUpper, 8/9 Ban, 12/14/16 Stars):
                            # NEVER pollute bench with non-compliant default_party units!
                            staged_6 = (chosen_sally + [-1] * 6)[:6]
                        else:
                            bench = [c for c in default_party[1] if c >= 0 and c not in chosen_sally]
                            staged_6 = (chosen_sally + bench + [-1] * 6)[:6]
                        if staged_6 != last_staged_slots:
                            try:
                                up = self.api.update_party_info(
                                    staged_6, party_id=spare_pid, party_name=f"Party{spare_pid + 1}"
                                )
                                if up.get("ok"):
                                    last_staged_slots = staged_6
                                    all_parties[spare_pid] = {
                                        "partyId": spare_pid,
                                        "partyName": f"Party{spare_pid + 1}",
                                        "members": staged_6,
                                        "supports": [-1] * 6,
                                    }
                                    matched_pid = spare_pid
                            except Exception:
                                matched_pid = None
                        else:
                            matched_pid = spare_pid

                    if matched_pid is not None:
                        matched_sup = _party_equipped_support(matched_pid, default_party, all_parties)
                        extra_roster: list[tuple[str, int, list[int], int, bool]] = [
                            ("roster_auto", matched_pid, deploy_6, matched_sup, True)
                        ]
                        # Stages with a guest/NPC ally (e.g. bel=2 on 30294003) reject 2 player fighters with
                        # status=15017 and require deploying only the single required character.
                        if len(chosen_sally) > 1:
                            solo_6 = [chosen_sally[0], -1, -1, -1, -1, -1]
                            extra_roster.append(("roster_auto_solo", matched_pid, solo_6, matched_sup, True))
                        if matched_sup != -1:
                            extra_roster.append(("roster_auto_nosup", matched_pid, deploy_6, -1, True))
                        elif default_party[2] != -1 and matched_pid == default_party[0]:
                            extra_roster.append(("roster_auto_sup", matched_pid, deploy_6, default_party[2], True))
                        seen_keys = {(c[1], tuple(c[2]), c[3], c[4]) for c in extra_roster}
                        cands = extra_roster + [c for c in cands if (c[1], tuple(c[2]), c[3], c[4]) not in seen_keys]

                stage_res: dict[str, Any] = {"ok": False, "status": -1}
                first_fail: dict[str, Any] | None = None

                for _eq_attempt in range(4):
                    for _label, pid, members, sup, needs_up in cands:
                        try:
                            res = self.api.clear_story_stage(
                                sid,
                                party_id=pid,
                                members=members,
                                support_leader_id=sup,
                                upload_template=upload_tpl if needs_up else None,
                                challenge_mask=chal_mask if needs_up else 0,
                                battle_delay=b_delay if needs_up else min(b_delay, 0.1),
                            )
                        except (EOFError, OSError):
                            self.reconnect()
                            res = self.api.clear_story_stage(
                                sid,
                                party_id=pid,
                                members=members,
                                support_leader_id=sup,
                                upload_template=upload_tpl if needs_up else None,
                                challenge_mask=chal_mask if needs_up else 0,
                                battle_delay=b_delay if needs_up else min(b_delay, 0.1),
                            )
                        stage_res = res
                        if res.get("ok"):
                            if bel_key != (-1, -1, -1) and needs_up and not clean_bench:
                                learned_party[bel_key] = (pid, members, sup)
                            break
                        if first_fail is None:
                            first_fail = res
                        st_code = res.get("status")
                        if st_code in STAMINA_EMPTY_STATUSES:
                            summary["status"] = "stamina_empty"
                            summary["stopped_at"] = sid
                            break
                        if st_code in EQUIPMENT_FULL_STATUSES:
                            summary["status"] = "equipment_full"
                            summary["stopped_at"] = sid
                            break
                        # Fast-exit candidate loop on event closed / key required / limit-gated / prereq locked
                        if st_code in (15006, 15019, 15020, 15024, 30300):
                            break

                    if summary["status"] != "equipment_full":
                        break
                    resolved, sold_n, eq_reason = self._try_resolve_equipment_full(
                        auto_sell_junk_equip=bool(auto_sell_junk_equip),
                        on_equipment_full=on_equipment_full,
                        equipped_ids=equipped_equip_ids,
                    )
                    if not resolved:
                        summary["equipment_full_reason"] = eq_reason
                        break
                    summary["equips_sold"] += sold_n
                    summary["status"] = "ok"
                    summary.pop("stopped_at", None)
                    summary.pop("equipment_full_reason", None)
                    first_fail = None
                    stage_res = {"ok": False, "status": -1}

                if not stage_res.get("ok") and first_fail is not None:
                    stage_res = first_fail

                summary["ran"] += 1
                st_code = stage_res.get("status")
                if stage_res.get("ok"):
                    summary["cleared"] += 1
                    if is_pass2 and summary["skipped_restricted"] > 0:
                        summary["skipped_restricted"] -= 1
                    skipped_sids.discard(sid)
                    last_cleared_grp = grp
                    cleared_since_refresh += 1
                elif summary["status"] in ("stamina_empty", "equipment_full"):
                    pass
                elif st_code in EVENT_SKIP_STATUSES:
                    reason = f"{EVENT_SKIP_STATUSES[st_code]} (status={st_code})"
                    skipped_sids.add(sid)
                    skipped_reasons.setdefault(grp, reason)
                    # Only close the whole group on closed/key-locked; NEVER on per-stage 15020 daily cap!
                    if st_code in (15006, 15019, 30300):
                        closed_groups[grp] = reason
                    if not is_pass2:
                        summary["skipped_restricted"] += 1
                else:
                    summary["failed"].append({"id": sid, "group": grp, "status": st_code, "stage": stage_res.get("stage")})

                if on_progress and not is_pass2:
                    on_progress(
                        {
                            "idx": idx + 1,
                            "total": len(batch),
                            "id": sid,
                            "group": grp,
                            "label": row["groupLabel"],
                            "ok": stage_res.get("ok"),
                            "skipped": sid in skipped_sids,
                            "status": st_code,
                            "elapsed_s": stage_res.get("elapsed_s"),
                            "cleared": summary["cleared"],
                            "skipped_restricted": summary["skipped_restricted"],
                            "claim_sweeps": summary["claim_sweeps"],
                        }
                    )

                if summary["status"] in ("stamina_empty", "equipment_full"):
                    break

                stages_since_claim += 1
                if auto_claim and stages_since_claim >= 60:
                    _refresh_roster(sweep_first=True, fast_sweep=True)

                if s_delay > 0 and idx + 1 < len(batch):
                    time.sleep(s_delay)

        initial_owned = set(owned_chars)
        initial_zpow = dict(char_zpower)
        _run_stage_batch(stages, is_pass2=False)

        if auto_claim:
            self.claim_all_rewards(permanent_only=False)
            summary["claim_sweeps"] += 1

        # Pass 2: if new characters or Z-Power unlocked during Pass 1, immediately re-attempt roster-skipped stages!
        if summary["status"] not in ("stamina_empty", "equipment_full") and roster_skipped_rows and summary["cleared"] > 0:
            new_owned, new_zpow = _refresh_roster(sweep_first=False)
            roster_grew = bool(new_owned - initial_owned) or any(
                int(new_zpow.get(c, 0)) > int(initial_zpow.get(c, 0)) for c in new_zpow
            )
            if roster_grew:
                retry_sids = {int(r["storyId"]) for r in roster_skipped_rows}
                skipped_sids.difference_update(retry_sids)
                _run_stage_batch(roster_skipped_rows, is_pass2=True)
                if auto_claim and cleared_since_refresh > 0:
                    self.claim_all_rewards(permanent_only=False)
                    summary["claim_sweeps"] += 1

        merged_skipped = dict(skipped_reasons)
        merged_skipped.update(closed_groups)
        summary["skipped_groups"] = merged_skipped
        summary["elapsed_s"] = round(time.perf_counter() - t_start, 2)
        return summary
