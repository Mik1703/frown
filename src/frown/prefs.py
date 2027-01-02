"""Persistent user preferences for FROWN (stored in gitignored `accounts/prefs.json`)."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from frown.headless.auth import DEFAULT_ACCOUNTS_DIR

VALID_SPEEDS = ("safe", "fast", "turbo")


@dataclass
class FrownPrefs:
    active_account: str | None = None
    speed: str = "fast"
    auto_claim: bool = True
    include_daily_missions: bool = True
    auto_sell_junk_equip: bool = False
    auto_update: bool = True
    skip_stage: int = 10010101
    skip_runs: int = 1
    skip_batch: int = 1
    en_floor: int = 0
    ticket_floor: int = 50

    def __post_init__(self) -> None:
        if self.speed not in VALID_SPEEDS:
            self.speed = "fast"
        self.skip_stage = max(1, int(self.skip_stage or 10010101))
        self.skip_runs = max(1, int(self.skip_runs or 1))
        self.skip_batch = max(1, min(10, int(self.skip_batch or 1)))
        self.en_floor = max(0, int(self.en_floor or 0))
        self.ticket_floor = max(0, int(self.ticket_floor or 0))

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "FrownPrefs":
        active = data.get("active_account")
        return cls(
            active_account=str(active) if active else None,
            speed=str(data.get("speed") or "fast"),
            auto_claim=bool(data.get("auto_claim", True)),
            include_daily_missions=bool(data.get("include_daily_missions", True)),
            auto_sell_junk_equip=bool(data.get("auto_sell_junk_equip", False)),
            auto_update=bool(data.get("auto_update", True)),
            skip_stage=int(data.get("skip_stage", 10010101) or 10010101),
            skip_runs=int(data.get("skip_runs", 1) or 1),
            skip_batch=int(data.get("skip_batch", 1) or 1),
            en_floor=int(data.get("en_floor", 0) or 0),
            ticket_floor=int(data.get("ticket_floor", 50) or 50),
        )


def prefs_path(accounts_dir: Path | None = None) -> Path:
    base = accounts_dir or DEFAULT_ACCOUNTS_DIR
    return base / "prefs.json"


def load_prefs(*, accounts_dir: Path | None = None) -> FrownPrefs:
    p = prefs_path(accounts_dir)
    if not p.exists():
        return FrownPrefs()
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return FrownPrefs.from_dict(raw)
    except Exception:
        pass
    return FrownPrefs()


def save_prefs(prefs: FrownPrefs, *, accounts_dir: Path | None = None) -> Path:
    p = prefs_path(accounts_dir)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(prefs.to_dict(), indent=2) + "\n", encoding="utf-8")
    tmp.replace(p)
    return p
