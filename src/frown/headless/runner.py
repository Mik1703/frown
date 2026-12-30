"""Pure-Python headless Story, Event & Daily automation engine — zero emulator, zero Frida, zero CC spent."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import time
from pathlib import Path
from typing import Any, Callable

from .auth import AccountCredentials, account_lock, save_account
from .codec import (
    ALL_MISSION_TYPES,
    PERMANENT_MISSION_TYPES,
    build_party_from_slots,
    build_story_dag,
    filter_story_stages,
)
from .master_sync import sync_masters_from_cdn
from .protocol import CodebookError, HeadlessApiClient, resolve_platform_id

REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_STORY_MASTER = REPO_ROOT / "data" / "api" / "story_master_dump.json"
DEFAULT_EVENT_MASTER = REPO_ROOT / "data" / "api" / "event_master_dump.json"
DEFAULT_CHAR_TAGS = REPO_ROOT / "data" / "api" / "character_tags_dump.json"
DEFAULT_UPLOAD_TEMPLATE = REPO_ROOT / "data" / "api" / "templates" / "story_upload_template.gz"
DEFAULT_PERM_BANNERS = REPO_ROOT / "data" / "api" / "permanent_event_banners.json"

EVENT_TAB_LABELS: dict[int, str] = {
    0: "Recommended",
    1: "Original Series",
    2: "Upgrade",
    3: "Special",
}

# Grounded in live Phase 1 speed-ceiling benchmark (0.41s dialogue, 1.1-1.4s normal at delay=0.0s)
SPEED_PRESETS: dict[str, dict[str, float]] = {
    "safe": {"battle_delay": 0.8, "inter_stage_delay": 0.4},
    "fast": {"battle_delay": 0.25, "inter_stage_delay": 0.15},
    "turbo": {"battle_delay": 0.0, "inter_stage_delay": 0.05},
}

# Stamina-empty status codes (refuse to spend CC and stop cleanly)
STAMINA_EMPTY_STATUSES = {30101, 30102, 30103}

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


def load_story_master(path: Path | None = None) -> list[dict[str, Any]]:
    p = path or DEFAULT_STORY_MASTER
    if not p.exists():
        raise FileNotFoundError(
            f"Story master dump not found at {p}. Generate it once via the in-process driver "
            "or copy data/api/story_master_dump.json."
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
        if not force and self._masters_synced:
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

        presents = self.claim_all_presents()
        out: dict[str, Any] = {"missions": missions, "presents": presents}
        if event_banners:
            out["event_banners"] = event_banners
            if permanent_only and not include_events:
                out["permanent_event_banners"] = event_banners
        return out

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
        eff_sup = def_sup if int(row.get("supEnable", 0)) != 0 else -1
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
                    psup = next((s for s in psups if s >= 0), -1) if int(row.get("supEnable", 0)) != 0 else -1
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
            cands.append(("bel1_excl", def_pid, excl_1, eff_sup, True))
        elif bel == 2:
            cands.append(("bel2_lead", def_pid, [members_3[0], members_3[1], -1, -1, -1, -1], eff_sup, True))
            cands.append(("bel2_lead1", def_pid, [members_3[0], -1, -1, -1, -1, -1], eff_sup, True))
            cands.append(("bel2_excl", def_pid, excl_2, eff_sup, True))
        elif bel == 0:
            cands.append(("bel0_fixed", def_pid, [-1, -1, -1, -1, -1, -1], -1, True))
            cands.append(("bel0_fixed_sup", def_pid, [-1, -1, -1, -1, -1, -1], eff_sup, True))
        else:
            cands.append(("default", def_pid, members_3, eff_sup, True))
            if eff_sup != -1:
                cands.append(("default_nosup", def_pid, members_3, -1, True))
            cands.append(("excl_3", def_pid, excl_3, eff_sup, True))
            cands.append(("excl_1", def_pid, excl_1, eff_sup, True))
            cands.append(("solo_lead", def_pid, [members_3[0], -1, -1, -1, -1, -1], eff_sup, True))
            cands.append(("empty_fixed", def_pid, [-1, -1, -1, -1, -1, -1], -1, True))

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

        self.sync_master_data()

        diffs = tuple(d for d, flag in ((0, include_normal), (1, include_hard)) if flag)
        rows = load_story_master(self.story_master_path)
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
        learned_party: dict[tuple[int, int, int], tuple[int, list[int], int]] = {}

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

            _try_cands()
            # If all candidates failed on a long session (not stamina_empty), reconnect once and retry cleanly
            if not stage_res.get("ok") and summary["status"] != "stamina_empty" and not (
                first_fail and first_fail.get("status") == 15024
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
            elif summary["status"] != "stamina_empty" and row.get("prereqFor") is not None:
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
            elif summary["status"] != "stamina_empty":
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

            if summary["status"] == "stamina_empty":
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
        """Run one full daily routine: CheckNewDay -> Stamps -> Adventures -> Claims -> optional skip-farm -> receipt."""
        t0 = time.perf_counter()
        before = self.get_status()

        # 1. Daily login reset & streak
        checkin = self.api.check_new_day_info()

        # 2. Stamp card check & claim (only if deliverables exist)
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

        # 3. Complete any finished Adventures
        adv_summary: dict[str, Any] = {"ready": 0, "completed": 0, "status": "none"}
        if complete_adventures:
            disp = self.api.get_dispatch_info()
            ready_ids = list(disp.get("readyIds") or [])
            adv_summary["ready"] = len(ready_ids)
            if ready_ids:
                cr = self.api.complete_dispatch(ready_ids)
                adv_summary["completed"] = int(cr.get("completed") or 0)
                adv_summary["status"] = "ok" if cr.get("ok") else f"status={cr.get('status')}"

        # 4. Sweep all active unlocked missions (permanent + temporary Event banners + optional Daily) + Present Box
        first_claim = self.claim_all_rewards(permanent_only=False, include_daily=include_daily_missions)

        # 5. Optional skip-ticket farm (0 CC hard guard, respects EN & ticket reserve floors)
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
        self.sync_master_data()
        rows = load_story_master(self.story_master_path)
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
                        "sorty2": int(r[9]),
                        "sorty2Param1": int(r[10]),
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

        # Topological ordering within unlocked stages so intra-event chains (e.g. 580001010 -> 580002010, Normal -> Hard) run in order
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

        for node in sorted(unlocked_all, key=lambda x: (x["tabId"] if x["tabId"] is not None else 99, x["group"], x["storyId"])):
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
    ) -> tuple[bool, str, list[int] | None]:
        """Evaluate stage sorty1/sorty2 rules against the full `ownedChars` box.

        Returns `(possible, reason, chosen_sally_ids)`:
          - `possible=False`: account genuinely lacks a required character or tag in `ownedChars`.
          - `possible=True, chosen_sally_ids=None`: dialogue / guest-only or no roster restriction.
          - `possible=True, chosen_sally_ids=[c1, ...]`: valid 1-3 character deployment built from owned units.
        """
        if int(row.get("battleType", 1)) == 0 or int(row.get("bel", -1)) == 0:
            return True, "ok", None

        rules = [
            (int(row.get("sorty1", -1)), int(row.get("sorty1Param1", -1))),
            (int(row.get("sorty2", -1)), int(row.get("sorty2Param1", -1))),
        ]
        active_rules = [(s, p) for s, p in rules if s != -1]
        if not active_rules or not owned_chars:
            return True, "ok", None

        # Prioritize characters already in Party 1 (usually Lv 5,000), then remaining owned units
        ordered_owned: list[int] = []
        seen: set[int] = set()
        for c in list(default_slots) + list(owned_chars):
            ci = int(c)
            if ci >= 0 and ci not in seen and ci in owned_chars:
                seen.add(ci)
                ordered_owned.append(ci)

        pool = list(ordered_owned)
        has_tags = bool(char_tags)

        # 1. Exclusions: sorty=10 (exclude charId), sorty=11 (exclude element_id)
        for s, p in active_rules:
            if s == 10 and p >= 0:
                pool = [c for c in pool if c != p]
            elif s == 11 and p >= 0 and has_tags:
                pool = [c for c in pool if p not in char_tags.get(c, {}).get("e", set())]

        # 2. All-deployed must match tag: sorty=4 or sorty=7 (element_id)
        for s, p in active_rules:
            if s in (4, 7) and p >= 0 and has_tags:
                pool = [c for c in pool if p in char_tags.get(c, {}).get("e", set())]
                if not pool:
                    return False, f"missing_required_tag_{p}", None

        # 3. Must-include units: sorty=5 (exact charId), sorty=3 (at least 1 with element_id)
        chosen: list[int] = []
        for s, p in active_rules:
            if s == 5 and p >= 0:
                if p not in pool:
                    return False, f"missing_required_char_{p}", None
                if p not in chosen:
                    chosen.append(p)
            elif s == 3 and p >= 0 and has_tags:
                if not any(p in char_tags.get(c, {}).get("e", set()) for c in chosen):
                    cand = next((c for c in pool if p in char_tags.get(c, {}).get("e", set()) and c not in chosen), None)
                    if cand is None:
                        return False, f"missing_required_tag_{p}", None
                    chosen.append(cand)

        bel = int(row.get("bel", -1))
        max_size = bel if bel in (1, 2) else 3
        if len(chosen) > max_size:
            return False, "restriction_exceeds_bel", None

        for c in pool:
            if len(chosen) >= max_size:
                break
            if c not in chosen:
                chosen.append(c)

        if not chosen:
            return False, "no_eligible_units", None
        return True, "ok", chosen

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
        max_stages: int | None = None,
        on_progress: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        """Farm all unlocked live Event Story stages safely (roster-aware party staging, Story-prereq & 0-CC guards)."""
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
        owned_chars = [int(c) for c in (items_state.get("ownedChars") or []) if int(c) >= 0]
        char_tags = load_character_tags(self.char_tags_path)
        learned_party: dict[tuple[int, int, int], tuple[int, list[int], int]] = {}

        # Spare party slot (e.g. Party 7, id=6) for auto-staging owned chars without modifying Party 1
        non_active_pids = [pid for pid in sorted(all_parties) if pid != default_party[0]]
        spare_pid = non_active_pids[-1] if non_active_pids else (6 if default_party[0] != 6 else 5)
        last_staged_slots: list[int] | None = None

        closed_groups: dict[int, str] = {}
        skipped_sids: set[int] = set()
        skipped_reasons: dict[int, str] = {}
        last_cleared_grp: int | None = None

        stages_since_claim = 0
        t_start = time.perf_counter()

        for idx, row in enumerate(stages):
            sid = int(row["storyId"])
            grp = int(row["group"])

            def _emit_skip() -> None:
                if on_progress:
                    on_progress(
                        {
                            "idx": idx + 1,
                            "total": len(stages),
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

            # 1. Whole group closed / key-gated / daily-limit-exhausted
            if grp in closed_groups:
                skipped_sids.add(sid)
                summary["skipped_restricted"] += 1
                _emit_skip()
                continue

            # 2. Direct intra-event prerequisite stage was skipped (cannot enter chained stage)
            if any(dep in skipped_sids for dep in (row.get("eventPrereqs") or [])):
                skipped_sids.add(sid)
                summary["skipped_restricted"] += 1
                _emit_skip()
                continue

            # 3. Roster-aware pre-check & auto-party builder (checks full ownedChars box!)
            possible, roster_reason, chosen_sally = self._build_roster_party_for_stage(
                row, owned_chars, char_tags, default_party[1]
            )
            # Only sweep & refresh ownedChars if a required char/tag is ACTUALLY missing right after clearing
            # earlier stages in this group (e.g. an F2P Event character just dropped from mission/stage rewards!).
            if not possible and last_cleared_grp == grp:
                if auto_claim and stages_since_claim > 0:
                    self.claim_all_rewards(permanent_only=False)
                    summary["claim_sweeps"] += 1
                    stages_since_claim = 0
                refreshed = self.api.get_items_state()
                owned_chars = [int(c) for c in (refreshed.get("ownedChars") or []) if int(c) >= 0]
                last_cleared_grp = None
                possible, roster_reason, chosen_sally = self._build_roster_party_for_stage(
                    row, owned_chars, char_tags, default_party[1]
                )
            if not possible:
                skipped_sids.add(sid)
                skipped_reasons.setdefault(grp, roster_reason)
                summary["skipped_restricted"] += 1
                _emit_skip()
                continue

            chal_mask = int(row.get("challengeMask") or 0)
            bel_key = (int(row.get("bel", -1)), int(row.get("sorty1", -1)), int(row.get("sorty1Param1", -1)))
            cands = self._candidate_parties(row, default_party, all_parties, learned_party)

            # If roster builder chose specific units for a restricted stage, prioritize them (staging into spare party if needed)
            if chosen_sally:
                eff_sup = default_party[2] if int(row.get("supEnable", 0)) != 0 else -1
                deploy_6 = (chosen_sally + [-1] * 6)[:6]
                # Check if an existing saved party already contains all chosen units
                matched_pid: int | None = None
                if all(c in default_party[1] for c in chosen_sally):
                    matched_pid = default_party[0]
                else:
                    for pid, pinfo in sorted(all_parties.items()):
                        pslots = list(pinfo.get("members") or [])
                        if all(c in pslots for c in chosen_sally):
                            matched_pid = int(pid)
                            break

                if matched_pid is None and hasattr(self.api, "update_party_info"):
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
                    extra_roster: list[tuple[str, int, list[int], int, bool]] = [
                        ("roster_auto", matched_pid, deploy_6, eff_sup, True)
                    ]
                    # Stages with a guest/NPC ally (e.g. bel=2 on 30294003) reject 2 player fighters with
                    # status=15017 and require deploying only the single required character.
                    if len(chosen_sally) > 1:
                        solo_6 = [chosen_sally[0], -1, -1, -1, -1, -1]
                        extra_roster.append(("roster_auto_solo", matched_pid, solo_6, eff_sup, True))
                    if eff_sup != -1:
                        extra_roster.append(("roster_auto_nosup", matched_pid, deploy_6, -1, True))
                    seen_keys = {(c[1], tuple(c[2]), c[3], c[4]) for c in extra_roster}
                    cands = extra_roster + [c for c in cands if (c[1], tuple(c[2]), c[3], c[4]) not in seen_keys]

            stage_res: dict[str, Any] = {"ok": False, "status": -1}
            first_fail: dict[str, Any] | None = None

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
                    if bel_key != (-1, -1, -1) and needs_up:
                        learned_party[bel_key] = (pid, members, sup)
                    break
                if first_fail is None:
                    first_fail = res
                st_code = res.get("status")
                if st_code in STAMINA_EMPTY_STATUSES:
                    summary["status"] = "stamina_empty"
                    summary["stopped_at"] = sid
                    break
                # Fast-exit candidate loop on event closed / key required / limit-gated / prereq locked
                if st_code in (15006, 15019, 15020, 15024, 30300):
                    break

            if not stage_res.get("ok") and first_fail is not None:
                stage_res = first_fail

            summary["ran"] += 1
            st_code = stage_res.get("status")
            if stage_res.get("ok"):
                summary["cleared"] += 1
                last_cleared_grp = grp
            elif summary["status"] == "stamina_empty":
                pass
            elif st_code in EVENT_SKIP_STATUSES:
                reason = f"{EVENT_SKIP_STATUSES[st_code]} (status={st_code})"
                skipped_sids.add(sid)
                skipped_reasons.setdefault(grp, reason)
                # Only close the whole group on closed/key/daily-limit; per-stage skip on unit/tag/prereq!
                if st_code in (15006, 15019, 15020, 30300):
                    closed_groups[grp] = reason
                summary["skipped_restricted"] += 1
            else:
                summary["failed"].append({"id": sid, "group": grp, "status": st_code, "stage": stage_res.get("stage")})

            if on_progress:
                on_progress(
                    {
                        "idx": idx + 1,
                        "total": len(stages),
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

            if summary["status"] == "stamina_empty":
                break

            stages_since_claim += 1
            if auto_claim and stages_since_claim >= 35:
                self.claim_all_rewards(permanent_only=False)
                summary["claim_sweeps"] += 1
                stages_since_claim = 0
                refreshed = self.api.get_items_state()
                owned_chars = [int(c) for c in (refreshed.get("ownedChars") or []) if int(c) >= 0]

            if s_delay > 0 and idx + 1 < len(stages):
                time.sleep(s_delay)

        if auto_claim:
            self.claim_all_rewards(permanent_only=False)
            summary["claim_sweeps"] += 1

        merged_skipped = dict(skipped_reasons)
        merged_skipped.update(closed_groups)
        summary["skipped_groups"] = merged_skipped
        summary["elapsed_s"] = round(time.perf_counter() - t_start, 2)
        return summary
