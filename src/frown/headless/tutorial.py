"""Pure-Python fresh-account tutorial completion (exact Phase 2 captured RPC sequence).

Replays the exact server RPCs observed during a clean fresh-account walkthrough
from CreateUser through Home screen (`tutorial_first`: 1 -> 18):
  - SetOptions + initial SetValue flags (tutorial_first=1..3, capy_status, GDPR)
  - Tutorial battles 10010101, 10010102, 10010103 with Shallot [9000,-1,-1,-1,-1,-1]
    and cnt=0 (no UploadMissionProgressProto, matching live capture)
  - Free Tutorial Consecutive Summon (gashaId=101, 0 CC!)
  - UpdatePartyInfo (Party1: Shallot in slot 1 + up to 5 summoned allies)
  - tutorial_end_flag1 + tutorial_first=16..18
  - UpdateUserName + CheckNewDay + GetHomeInfo

Idempotent: inspects current `tutorial_first` via GetItemsProto and resumes from
the next incomplete step if interrupted.
"""

from __future__ import annotations

import time
from typing import Any

from .protocol import HeadlessApiClient, TUTORIAL_FREE_GASHA_ID

GDPR_VER_JSON = '{"summary":"20180302","ad_targeting":"20180302","analytics":"20180301"}'
TUTORIAL_END_FLAG1_STEP1 = (
    "00000000000000000000000000100000000000000000000000"
    "00000000000000000000000000000000000000000000000000"
)
TUTORIAL_END_FLAG1_STEP2 = (
    "00000000000000000000000100100000000000000000000000"
    "00000000000000000000000000000000000000000000000000"
)
SHALLOT_SOLO = [9000, -1, -1, -1, -1, -1]


def _parse_int(val: str | None, default: int = 0) -> int:
    try:
        return int(str(val).strip())
    except Exception:
        return default


def complete_tutorial(
    api: HeadlessApiClient,
    *,
    player_name: str = "FrownBot",
    step_delay: float = 0.2,
) -> dict[str, Any]:
    """Complete the full new-account tutorial headlessly. Zero CC spent."""
    steps_done: list[str] = []

    def pause() -> None:
        if step_delay > 0:
            time.sleep(step_delay)

    # Probe current tutorial_first state so repeated calls are safe/idempotent
    state = api.get_items_state()
    tf = _parse_int(state["values"].get("tutorial_first"), 0)

    if tf >= 18:
        home = api.get_home_info()
        return {
            "status": "already_complete",
            "tutorial_first": tf,
            "steps": steps_done,
            "home": home,
        }

    # Step 1: Initial options + tutorial_first=1..3 (Broly intro + movie)
    if tf < 1:
        api.get_user_code()
        api.set_options(1)
        api.get_version()
        api.set_value("tutorial_first", "1")
        api.set_value("capy_status", "0")
        now_ms = str(int(time.time() * 1000))
        api.set_value("gdpr_last_date", now_ms)
        api.set_value("gdpr_last_ver", GDPR_VER_JSON)
        steps_done.append("init_flags")
        tf = 1
        pause()

    if tf < 2:
        api.set_value("tutorial_first", "2")
        steps_done.append("broly_intro")
        tf = 2
        pause()

    if tf < 3:
        api.set_value("tutorial_first", "3")
        steps_done.append("intro_movie")
        tf = 3
        pause()

    # Step 2: Tutorial Story Battles 10010101, 10010102, 10010103 (Shallot solo, cnt=0)
    tutorial_stages = [
        (10010101, None, 4, 5, 6),
        (10010102, 7, 8, 9, 10),
        (10010103, 11, 12, 13, 14),
    ]
    for story_id, pre_tf, mid_tf, post_tf, after_tf in tutorial_stages:
        if tf < after_tf:
            if pre_tf is not None and tf < pre_tf:
                api.set_value("tutorial_first", str(pre_tf))
                tf = pre_tf
                pause()
            if tf < post_tf:
                play = api.play_story_battle(
                    story_id,
                    party_id=0,
                    members=SHALLOT_SOLO,
                    support_leader_id=-1,
                )
                if not play["ok"]:
                    return {
                        "status": "failed",
                        "failed_step": f"play_{story_id}",
                        "error_status": play["status"],
                        "tutorial_first": tf,
                        "steps": steps_done,
                    }
                if tf < mid_tf:
                    api.set_value("tutorial_first", str(mid_tf))
                    tf = mid_tf
                pause()
                res = api.get_result_story_battle(
                    play["sessionKey"],
                    battle_result_kbn=1,
                    challenge_mask=1111111,
                    mission_upload_page_cnt=0,
                )
                if not res["ok"]:
                    return {
                        "status": "failed",
                        "failed_step": f"result_{story_id}",
                        "error_status": res["status"],
                        "tutorial_first": tf,
                        "steps": steps_done,
                    }
                api.set_value("tutorial_first", str(post_tf))
                tf = post_tf
                steps_done.append(f"clear_{story_id}")
                pause()
            api.set_value("tutorial_first", str(after_tf))
            tf = after_tf
            pause()

    # Step 3: Free Tutorial Summon (gashaId=101, 0 CC!)
    if tf < 15:
        api.set_value_reserved([("tutorial_first", "15")])
        api.execute_free_tutorial_gasha(TUTORIAL_FREE_GASHA_ID)
        steps_done.append("free_tutorial_summon")
        tf = 15
        pause()

    # Step 4: Party Formation (Shallot 9000 in slot 1 + up to 5 summoned allies)
    if tf < 16:
        state = api.get_items_state()
        others = [c for c in state["ownedChars"] if c != 9000]
        party_members = ([9000] + others[:5] + [-1] * 6)[:6]
        api.update_party_info(party_members, party_id=0, party_name="Party1")
        try:
            api.update_favorite_character(9000)
        except Exception:
            pass
        api.set_value("tutorial_first", "16")
        steps_done.append(f"update_party({party_members})")
        tf = 16
        pause()

    # Step 5: Character details / LF demo flags + tutorial_first=17..18
    if tf < 17:
        api.set_value("tutorial_end_flag1", TUTORIAL_END_FLAG1_STEP1)
        api.set_value_reserved([("tutorial_first", "17")])
        api.set_value("tutorial_end_flag1", TUTORIAL_END_FLAG1_STEP2)
        steps_done.append("tutorial_end_flags")
        tf = 17
        pause()

    if tf < 18:
        api.set_value("tutorial_first", "18")
        tf = 18
        pause()

    # Step 6: Player Name + CheckNewDay + GetHomeInfo
    home_pre = api.get_home_info()
    cur_name = (home_pre.get("playerName") or "").strip()
    if not cur_name or cur_name == "PLAYER":
        chosen = player_name[:10] or "FrownBot"
        try:
            api.update_user_name(chosen)
            steps_done.append(f"set_name({chosen})")
        except Exception:
            # Bandai NG-word filter (status=7001) rejects some substrings — fall back cleanly
            api.update_user_name("FrownBot")
            steps_done.append("set_name(FrownBot)")
        pause()

    api.check_new_day()
    try:
        api.sync_missions()
    except Exception:
        pass
    home = api.get_home_info()
    steps_done.append("home_ready")
    return {
        "status": "completed",
        "tutorial_first": tf,
        "steps": steps_done,
        "home": home,
    }
