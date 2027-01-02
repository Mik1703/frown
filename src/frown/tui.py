"""FROWN Keyboard-Driven Terminal UI (↑↓ Navigate · ENTER Select · ESC Back).

Uses `rich` + stdlib raw key reading (`msvcrt` on Windows, `termios` on POSIX)
for an instant, zero-flicker, non-technical-friendly interface over the existing
FROWN headless engine.
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from rich import box
from rich.console import Console, Group, RenderableType
from rich.live import Live
from rich.panel import Panel
from rich.progress import (
    BarColumn,
    MofNCompleteColumn,
    Progress,
    SpinnerColumn,
    TaskProgressColumn,
    TextColumn,
    TimeElapsedColumn,
    TimeRemainingColumn,
)
from rich.rule import Rule
from rich.table import Table
from rich.text import Text

from frown import __version__
from frown.headless.auth import (
    AccountCredentials,
    account_exists,
    build_bnid_login_url,
    create_account_from_capy,
    delete_account,
    generate_fresh_identity,
    import_bnid_account,
    import_ecd_file,
    link_bnid_account,
    list_accounts,
    load_account,
    save_account,
    unlink_bnid_account,
    validate_account_name,
)
from frown.headless.browser_auth import (
    BrowserAuthCancelled,
    BrowserAuthError,
    capture_bnid_code,
    capture_capy_payload,
    find_chromium_browser,
)
from frown.headless.protocol import (
    CMD_UNREGISTER_BN_ID,
    CodebookError,
    LoginApiClient,
    ROM_REGION_WW,
    get_configured_api_version,
    platform_label,
    save_api_version,
)
from frown.headless.runner import HeadlessRunner
from frown.headless.tutorial import complete_tutorial
from frown.prefs import VALID_SPEEDS, FrownPrefs, load_prefs, save_prefs


# --------------------------------------------------------------------------- keyboard reader


def read_key() -> str:
    """Read a single navigation keypress without echoing ('up','down','enter','esc','ctrl_c')."""
    if os.name == "nt":
        import msvcrt

        ch = msvcrt.getwch()
        if ch == "\x03":
            return "ctrl_c"
        if ch in ("\r", "\n"):
            return "enter"
        if ch == "\x1b":
            return "esc"
        if ch in ("\x00", "\xe0"):
            code = msvcrt.getwch()
            return {"H": "up", "P": "down", "K": "left", "M": "right"}.get(code, "")
        low = ch.lower()
        if low in ("w", "k"):
            return "up"
        if low in ("s", "j"):
            return "down"
        if low == "q":
            return "esc"
        return ch

    import select
    import termios
    import tty

    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    try:
        tty.setraw(fd)
        # Read raw bytes directly from the OS fd (NOT buffered sys.stdin.read),
        # otherwise Python's TextIOWrapper consumes the full arrow escape sequence
        # (`\x1b[B`) on the first read and select() sees an empty fd -> fake ESC!
        raw = os.read(fd, 1)
        if not raw:
            return "esc"
        if raw == b"\x03":
            return "ctrl_c"
        if raw in (b"\r", b"\n"):
            return "enter"
        if raw == b"\x1b":
            seq = bytearray()
            while len(seq) < 2 and select.select([fd], [], [], 0.04)[0]:
                nxt = os.read(fd, 1)
                if not nxt:
                    break
                seq.extend(nxt)
            if not seq:
                return "esc"
            seq_s = seq.decode("latin1", errors="ignore")
            arrow_map = {
                "[A": "up",
                "[B": "down",
                "[C": "right",
                "[D": "left",
                "OA": "up",
                "OB": "down",
                "OC": "right",
                "OD": "left",
            }
            if seq_s in arrow_map:
                return arrow_map[seq_s]
            # Drain any remaining bytes of longer CSI sequences (e.g. `[1;5A`, `[5~`)
            extra = bytearray(seq)
            for _ in range(8):
                if not select.select([fd], [], [], 0.005)[0]:
                    break
                nxt = os.read(fd, 1)
                if not nxt:
                    break
                extra.extend(nxt)
                if 0x40 <= nxt[0] <= 0x7E:
                    break
            if extra[:1] == b"[" and extra[-1:] in (b"A", b"B", b"C", b"D"):
                return {b"A": "up", b"B": "down", b"C": "right", b"D": "left"}[bytes(extra[-1:])]
            return "esc"
        ch = raw.decode("utf-8", errors="ignore")
        low = ch.lower()
        if low in ("w", "k"):
            return "up"
        if low in ("s", "j"):
            return "down"
        if low == "q":
            return "esc"
        return ch
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)


# --------------------------------------------------------------------------- menu primitives


@dataclass
class MenuItem:
    label: str
    hint: str = ""
    value: Any = None
    disabled: bool = False
    divider: bool = False


def _move_cursor(items: list[MenuItem], cursor: int, delta: int) -> int:
    n = len(items)
    if n == 0:
        return 0
    idx = cursor
    for _ in range(n):
        idx = (idx + delta) % n
        if not items[idx].disabled and not items[idx].divider:
            return idx
    return cursor


def _first_selectable(items: list[MenuItem], preferred: int = 0) -> int:
    if not items:
        return 0
    if 0 <= preferred < len(items) and not items[preferred].disabled and not items[preferred].divider:
        return preferred
    for i, it in enumerate(items):
        if not it.disabled and not it.divider:
            return i
    return 0


def _badge_markup(text: str, tone: str = "primary") -> str:
    styles = {
        "success": "bold green",
        "warning": "bold yellow",
        "error": "bold red",
        "primary": "bold bright_cyan",
        "dim": "dim",
    }
    st = styles.get(tone, "bold bright_cyan")
    return f"[{st}][ {text} ][/{st}]"


def build_card(
    *,
    title: str,
    subtitle: str = "",
    badge: tuple[str, str] = ("READY", "success"),
    items: list[MenuItem] | None = None,
    cursor: int = 0,
    extra: RenderableType | None = None,
    toast: tuple[str, str] | None = None,
    footer_left: str = "↑↓ Move · ENTER Select · ESC Back",
    border_style: str = "bright_blue",
    width: int = 76,
) -> Panel:
    """Render a consistent FROWN card for any screen."""
    api_ver = get_configured_api_version()
    parts: list[RenderableType] = []

    # Header row (Title left, Status badge right)
    hdr = Table.grid(expand=True)
    hdr.add_column(ratio=1)
    hdr.add_column(justify="right", no_wrap=True)
    hdr.add_row(f"[bold white]{title}[/bold white]", _badge_markup(badge[0], badge[1]))
    parts.append(hdr)

    if subtitle:
        parts.append(Text.from_markup(f"[dim]{subtitle}[/dim]"))

    parts.append(Rule(style="grey37"))

    if extra is not None:
        parts.append(extra)
        if items:
            parts.append(Text(""))

    if items:
        menu_tbl = Table.grid(expand=True, padding=(0, 1))
        menu_tbl.add_column(ratio=1)
        menu_tbl.add_column(justify="right")

        for idx, it in enumerate(items):
            if it.divider:
                menu_tbl.add_row(Rule(style="grey30"), "")
                continue
            if it.disabled:
                menu_tbl.add_row(f"   [dim]{it.label}[/dim]", f"[dim]{it.hint}[/dim]")
                continue
            if idx == cursor:
                menu_tbl.add_row(
                    f"[bold bright_cyan on grey19] ❯ {it.label} [/bold bright_cyan on grey19]",
                    f"[bright_white on grey19] {it.hint} [/bright_white on grey19]" if it.hint else "",
                )
            else:
                menu_tbl.add_row(f"   [white]{it.label}[/white]", f"[dim]{it.hint}[/dim]")
        parts.append(menu_tbl)

    if toast is not None:
        t_msg, t_tone = toast
        t_style = {"success": "green", "warning": "yellow", "error": "red"}.get(t_tone, "cyan")
        icon = {"success": "✓", "warning": "!", "error": "✗"}.get(t_tone, "•")
        parts.append(Text(""))
        parts.append(Text.from_markup(f"[{t_style}] {icon} {t_msg}[/{t_style}]"))

    parts.append(Rule(style="grey37"))

    ftr = Table.grid(expand=True)
    ftr.add_column(ratio=1)
    ftr.add_column(justify="right", no_wrap=True)
    ftr.add_row(
        f"[dim]{footer_left}[/dim]",
        f"[dim]v{__version__} · Global · API {api_ver}[/dim]",
    )
    parts.append(ftr)

    return Panel(
        Group(*parts),
        box=box.ROUNDED,
        border_style=border_style,
        padding=(1, 2),
        width=width,
    )


# --------------------------------------------------------------------------- TUI application


class FrownTUI:
    """Full interactive arrow-key terminal application for FROWN."""

    def __init__(
        self,
        *,
        accounts_dir: Path | None = None,
        initial_account: str | None = None,
        console: Console | None = None,
        key_reader: Callable[[], str] | None = None,
    ):
        self.accounts_dir = accounts_dir
        self.console = console or Console()
        self.read_key = key_reader or read_key
        self.prefs: FrownPrefs = load_prefs(accounts_dir=accounts_dir)
        self.explicit_account = initial_account
        self.status_cache: dict[str, dict[str, Any]] = {}
        self.toast: tuple[str, str] | None = None
        self._restart_requested: bool = False

        # Sync active account against saved accounts
        self._sync_active_account()
        self._update_window_title()

    def _update_window_title(self) -> None:
        if not sys.stdout.isatty():
            return
        title = f"FROWN · {self.active_name}" if self.active_name else "FROWN"
        try:
            sys.stdout.write(f"\033]0;{title}\007")
            sys.stdout.flush()
        except Exception:
            pass

    def _sync_active_account(self) -> None:
        accs = list_accounts(accounts_dir=self.accounts_dir)
        names = {a.name for a in accs}
        if self.explicit_account and self.explicit_account in names:
            self.active_name: str | None = self.explicit_account
            return
        if self.prefs.active_account and self.prefs.active_account in names:
            self.active_name = self.prefs.active_account
            return
        self.active_name = accs[0].name if accs else None
        if self.active_name and self.prefs.active_account != self.active_name:
            self.prefs.active_account = self.active_name
            save_prefs(self.prefs, accounts_dir=self.accounts_dir)

    def _set_active(self, alias: str | None, *, persist: bool = True) -> None:
        self.active_name = alias
        if persist and not self.explicit_account:
            self.prefs.active_account = alias
            save_prefs(self.prefs, accounts_dir=self.accounts_dir)
        self._update_window_title()

    def _save_prefs(self) -> None:
        save_prefs(self.prefs, accounts_dir=self.accounts_dir)

    def _active_creds(self) -> AccountCredentials | None:
        if not self.active_name:
            return None
        try:
            return load_account(self.active_name, accounts_dir=self.accounts_dir)
        except FileNotFoundError:
            self._sync_active_account()
            return load_account(self.active_name, accounts_dir=self.accounts_dir) if self.active_name else None

    def _bnid_short(self, creds: AccountCredentials) -> str:
        if creds.bnid_linked is True:
            return "[green]Linked[/green]"
        if creds.bnid_linked is False:
            return "[yellow]Guest[/yellow]"
        return "[dim]Unknown[/dim]"

    def _active_subtitle(self) -> str:
        creds = self._active_creds()
        if not creds:
            return "Welcome! Add an account to get started — zero emulator needed."
        cached = self.status_cache.get(creds.name)
        ign = (cached.get("playerName") if cached else None) or creds.player_name or creds.name
        bnid = self._bnid_short(creds)
        os_lbl = platform_label(creds.platform)
        if cached:
            zlv = cached.get("zlv", 0)
            cc = int(cached.get("cc") or 0)
            tot = int(cached.get("storyTotalMainStages") or 0)
            pend = int(cached.get("storyPendingStages") or 0)
            done = max(0, tot - pend)
            return (
                f"Active: [bold white]{ign}[/bold white] ({creds.name} · {os_lbl}) · "
                f"ZLv [yellow]{zlv}[/yellow] · [magenta]{cc:,} CC[/magenta] · "
                f"Story {done:,}/{tot:,} · BNID: {bnid}"
            )
        pid = creds.player_id or "-"
        return f"Active: [bold white]{ign}[/bold white] ({creds.name} · {os_lbl}, ID {pid}) · BNID: {bnid}"

    # ------------------------------------------------------------------ interactive helpers

    def _menu(
        self,
        *,
        title: str,
        subtitle: str = "",
        badge: tuple[str, str] = ("READY", "success"),
        items: list[MenuItem],
        extra: RenderableType | None = None,
        initial_cursor: int = 0,
        footer_left: str = "↑↓ Move · ENTER Select · ESC Back",
        border_style: str = "bright_blue",
    ) -> tuple[str, Any]:
        """Run a flicker-free arrow-key menu screen. Returns `('select', value)` or `('back', None)`."""
        cursor = _first_selectable(items, initial_cursor)
        toast = self.toast
        self.toast = None

        with Live(
            build_card(
                title=title,
                subtitle=subtitle,
                badge=badge,
                items=items,
                cursor=cursor,
                extra=extra,
                toast=toast,
                footer_left=footer_left,
                border_style=border_style,
            ),
            console=self.console,
            auto_refresh=False,
            screen=True,
        ) as live:
            while True:
                key = self.read_key()
                if key == "up":
                    cursor = _move_cursor(items, cursor, -1)
                    toast = None
                elif key == "down":
                    cursor = _move_cursor(items, cursor, 1)
                    toast = None
                elif key == "enter":
                    if items and not items[cursor].disabled and not items[cursor].divider:
                        return "select", items[cursor].value
                elif key in ("esc", "ctrl_c"):
                    return "back", None
                live.update(
                    build_card(
                        title=title,
                        subtitle=subtitle,
                        badge=badge,
                        items=items,
                        cursor=cursor,
                        extra=extra,
                        toast=toast,
                        footer_left=footer_left,
                        border_style=border_style,
                    ),
                    refresh=True,
                )

    def _clear_and_header(self, title: str, subtitle: str, badge: tuple[str, str] = ("WORKING", "primary")) -> None:
        self.console.clear()
        hdr = Table.grid(expand=True)
        hdr.add_column(ratio=1)
        hdr.add_column(justify="right", no_wrap=True)
        hdr.add_row(f"[bold white]{title}[/bold white]", _badge_markup(badge[0], badge[1]))
        body = Group(hdr, Text.from_markup(f"[dim]{subtitle}[/dim]"))
        self.console.print(Panel(body, box=box.ROUNDED, border_style="bright_blue", padding=(0, 2), width=76))

    def _prompt_text(self, title: str, subtitle: str, prompt_label: str, *, default: str = "") -> str | None:
        """Simple clean text prompt; returns None if user cancels (Ctrl+C / empty when no default)."""
        self._clear_and_header(title, subtitle, badge=("INPUT", "primary"))
        hint = f" [dim](default: {default})[/dim]" if default else " [dim](leave blank or Ctrl+C to cancel)[/dim]"
        self.console.print(f"  {prompt_label}{hint}")
        try:
            val = input("  > ").strip()
        except (KeyboardInterrupt, EOFError):
            return None
        if not val:
            return default if default else None
        return val

    def _confirm(
        self,
        title: str,
        message: str,
        *,
        warning: str = "",
        danger: bool = False,
        confirm_label: str = "Confirm",
        confirm_hint: str = "Proceed",
        subtitle: str = "Please confirm this action.",
        badge_text: str = "CONFIRM",
    ) -> bool:
        extra_lines: list[RenderableType] = [Text.from_markup(f"[white]{message}[/white]")]
        if warning:
            extra_lines.append(Text(""))
            extra_lines.append(Text.from_markup(f"[bold yellow]! {warning}[/bold yellow]"))
        items = [
            MenuItem("Cancel", "Go back safely", value=False),
            MenuItem(confirm_label, confirm_hint, value=True),
        ]
        ev, val = self._menu(
            title=title,
            subtitle=subtitle,
            badge=(badge_text, "error" if danger else "warning"),
            items=items,
            extra=Group(*extra_lines),
            border_style="red" if danger else "yellow",
        )
        return ev == "select" and val is True

    def _pick_platform(self, title: str, subtitle: str) -> str | None:
        ev, val = self._menu(
            title=title,
            subtitle=subtitle,
            badge=("OS PROFILE", "primary"),
            items=[
                MenuItem("Android", "Global Android (Google Play / Android phone or emulator)", value="android"),
                MenuItem("iOS (Beta)", "Global iOS (iPhone / iPad — preserves Chrono Crystals on iOS)", value="ios"),
            ],
        )
        if ev == "back":
            return None
        return str(val)

    def _show_message_screen(
        self,
        *,
        title: str,
        subtitle: str,
        badge: tuple[str, str],
        extra: RenderableType,
        border_style: str = "green",
    ) -> None:
        self._menu(
            title=title,
            subtitle=subtitle,
            badge=badge,
            items=[MenuItem("Done", "Press ENTER or ESC to continue", value="ok")],
            extra=extra,
            footer_left="ENTER / ESC Continue",
            border_style=border_style,
        )

    def _fmt_err(self, exc: Exception) -> str:
        from frown.cli import _format_error

        return _format_error(exc)

    def _refresh_status(self, creds: AccountCredentials, *, show_card: bool = False) -> dict[str, Any] | None:
        self._clear_and_header(
            f"CONNECTING · {creds.name}",
            "Fetching live account state from Bandai servers...",
            badge=("LOADING", "primary"),
        )
        try:
            with self.console.status("[cyan]Connecting...[/cyan]", spinner="dots"):
                with HeadlessRunner(creds, accounts_dir=self.accounts_dir) as runner:
                    st = runner.get_status()
            self.status_cache[creds.name] = st
            if show_card:
                self._show_status_card(creds, st)
            return st
        except Exception as exc:
            self.toast = (self._fmt_err(exc), "error")
            return None

    def _show_status_card(self, creds: AccountCredentials, st: dict[str, Any]) -> None:
        total = int(st.get("storyTotalMainStages") or 0)
        pending = int(st.get("storyPendingStages") or 0)
        done = max(0, total - pending)
        pct = (100.0 * done / total) if total else 0.0
        party = [x for x in (st.get("partyMembers") or []) if x is not None and x >= 0]

        grid = Table.grid(padding=(0, 2), expand=True)
        grid.add_column(style="bold cyan", justify="right")
        grid.add_column()
        grid.add_column(style="bold cyan", justify="right")
        grid.add_column()
        grid.add_row(
            "Player",
            f"[bold white]{st.get('playerName') or '-'}[/bold white] [dim](ID {st.get('playerId') or '-'})[/dim]",
            "Z Level",
            f"[bold yellow]{st.get('zlv', 0)}[/bold yellow]",
        )
        grid.add_row(
            "Chrono Crystals",
            f"[bold magenta]{int(st.get('cc') or 0):,}[/bold magenta]",
            "Zeni",
            f"{int(st.get('zeni') or 0):,}",
        )
        grid.add_row(
            "Energy",
            f"{st.get('stamina', 0)}/{st.get('maxStamina', 10)} [dim](tank {int(st.get('subtank') or 0):,})[/dim]",
            "Skip Tickets",
            f"{int(st.get('skipTickets') or 0):,}",
        )
        sc = "green" if pending == 0 and total > 0 else "yellow"
        grid.add_row(
            "Story",
            f"[{sc}]{done:,}/{total:,} ({pct:.1f}%)[/{sc}] [dim]({pending} left)[/dim]",
            "Roster",
            f"{st.get('ownedCharCount', 0)} chars · tutorial={st.get('tutorialFirst') or '-'}",
        )
        grid.add_row(
            "Party 1",
            f"[dim]{party or 'none'}[/dim]",
            "Bandai ID",
            self._bnid_short(creds),
        )
        self._show_message_screen(
            title=f"LIVE STATUS · {creds.name}",
            subtitle=f"OS: {platform_label(creds.platform)} · Region: {creds.region} · Language: {creds.lang}",
            badge=("ONLINE", "success"),
            extra=grid,
            border_style="bright_blue",
        )

    # ------------------------------------------------------------------ screens

    def run(self) -> int:
        while True:
            if self._restart_requested:
                return 0
            self._sync_active_account()
            accs = list_accounts(accounts_dir=self.accounts_dir)
            if not accs:
                if not self._screen_welcome():
                    return 0
            else:
                if not self._screen_main():
                    return 0

    def _screen_welcome(self) -> bool:
        items = [
            MenuItem("Create New Account", "Official Capy popup + automatic tutorial", value="new"),
            MenuItem("Login with Bandai ID", "Import an existing Bandai Namco ID account", value="login"),
            MenuItem("Import Save File (.ecd)", "Import local ecd1bb8b... save file", value="ecd"),
            MenuItem("Help", "Quick 30-second guide & controls", value="help"),
            MenuItem("Exit", "Close FROWN", value="exit"),
        ]
        ev, val = self._menu(
            title="FROWN",
            subtitle="Welcome! Add an account to get started — zero emulator needed.",
            badge=("SETUP", "warning"),
            items=items,
            footer_left="↑↓ Move · ENTER Select · ESC Exit",
        )
        if ev == "back" or val == "exit":
            return False
        if val == "new":
            self._flow_create_account()
        elif val == "login":
            self._flow_login_bnid()
        elif val == "ecd":
            self._flow_import_ecd()
        elif val == "help":
            self._screen_help()
        return True

    def _screen_main(self) -> bool:
        accs = list_accounts(accounts_dir=self.accounts_dir)
        items = [
            MenuItem("Start Farming", "Story, Events, Daily Routine, Claim Rewards", value="farm"),
            MenuItem("Accounts", f"{len(accs)} saved · Switch, Create, Link / Unlink", value="accounts"),
            MenuItem(
                "Settings",
                f"Speed: {self.prefs.speed} · Auto-Claim: {'ON' if self.prefs.auto_claim else 'OFF'}",
                value="settings",
            ),
            MenuItem("Help", "Controls & quick guide", value="help"),
            MenuItem("Exit", "Close FROWN", value="exit"),
        ]
        ev, val = self._menu(
            title="FROWN",
            subtitle=self._active_subtitle(),
            badge=("READY", "success"),
            items=items,
            footer_left="↑↓ Move · ENTER Select · ESC Exit",
        )
        if ev == "back" or val == "exit":
            return False
        if val == "farm":
            self._screen_farm_menu()
        elif val == "accounts":
            self._screen_accounts()
        elif val == "settings":
            self._screen_settings()
        elif val == "help":
            self._screen_help()
        return not self._restart_requested

    def _screen_farm_menu(self) -> None:
        while True:
            creds = self._active_creds()
            if not creds:
                self.toast = ("Select or create an account first.", "warning")
                self._screen_accounts()
                return
            cached = self.status_cache.get(creds.name)
            pending_hint = (
                f"{cached['storyPendingStages']} stages left · Resume or replay all"
                if cached and "storyPendingStages" in cached
                else "Resume uncleared or replay full story"
            )
            items = [
                MenuItem("Story Farming", pending_hint, value="story"),
                MenuItem("Event Farming", "Live open events (auto-skips Story-locked/restricted)", value="events"),
                MenuItem("Daily Routine", "Daily Login, Stamps, Adventures, Daily Claims & Skip", value="daily"),
                MenuItem("Claim Rewards", "All active missions (Story, Z, Events, Daily) + Present Box", value="claim"),
                MenuItem("Adventures Auto-Loop", "Coming soon", value="adv", disabled=True),
            ]
            ev, val = self._menu(
                title="NEW FARMING SESSION",
                subtitle=f"Account: {creds.name} · Speed: {self.prefs.speed} · Auto-Claim: {'ON' if self.prefs.auto_claim else 'OFF'}",
                badge=(creds.name, "primary"),
                items=items,
            )
            if ev == "back":
                return
            if val == "story":
                self._screen_story_picker(creds)
            elif val == "events":
                self._screen_event_picker(creds)
            elif val == "daily":
                self._screen_daily_picker(creds)
            elif val == "claim":
                self._run_claim(creds)

    def _screen_story_picker(self, creds: AccountCredentials) -> None:
        cached = self.status_cache.get(creds.name)
        rem_txt = f"{cached['storyPendingStages']} pending" if cached and "storyPendingStages" in cached else "uncleared only"
        total_stages = int(cached.get("storyTotalMainStages") or 0) if cached else 0
        all_hint = (
            f"Replay all {total_stages:,} stages (NORMAL + Brutal + HARD)"
            if total_stages > 0
            else "Replay all Story stages (NORMAL + Brutal + HARD)"
        )
        items = [
            MenuItem("Farm Incomplete (Resume)", f"Only uncleared stages ({rem_txt})", value="resume"),
            MenuItem("Farm Full Story (All)", all_hint, value="all"),
            MenuItem("Custom Filter", "Choose Mode (All/Normal/Hard) & Parts (e.g. 1-4)", value="custom"),
        ]
        ev, val = self._menu(
            title="STORY FARMING",
            subtitle=f"Account: {creds.name} · Speed: {self.prefs.speed} · Auto-Claim: {'ON' if self.prefs.auto_claim else 'OFF'}",
            badge=("0 CC GUARD", "success"),
            items=items,
        )
        if ev == "back":
            return
        if val == "resume":
            self._run_story(creds, incomplete=True)
        elif val == "all":
            self._run_story(creds, incomplete=False)
        elif val == "custom":
            mode_ev, mode_val = self._menu(
                title="STORY FILTER · MODE",
                subtitle="Select which difficulty to include.",
                badge=("CUSTOM", "primary"),
                items=[
                    MenuItem("All (NORMAL + HARD)", "Default full difficulty coverage", value="all"),
                    MenuItem("NORMAL Only", "Parts 1-19 + Brutal Rematches", value="normal"),
                    MenuItem("HARD Only", "Parts 1-4 HARD", value="hard"),
                ],
            )
            if mode_ev == "back":
                return
            parts_str = self._prompt_text(
                "STORY FILTER · PARTS",
                "Enter part range (e.g. 1-4 or 1,2,19) or leave default 'all'.",
                "Parts",
                default="all",
            )
            if parts_str is None:
                return
            parts_arg = None if parts_str.lower() == "all" else parts_str
            scope_ev, scope_val = self._menu(
                title="STORY FILTER · SCOPE",
                subtitle=f"Mode: {mode_val} · Parts: {parts_arg or 'all'}",
                badge=("CUSTOM", "primary"),
                items=[
                    MenuItem("Incomplete Only (Resume)", "Skip already-cleared stages", value=True),
                    MenuItem("Full Replay (All)", "Run every matching stage", value=False),
                ],
            )
            if scope_ev == "back":
                return
            self._run_story(creds, incomplete=bool(scope_val), mode=str(mode_val), parts=parts_arg)

    def _screen_event_picker(self, creds: AccountCredentials) -> None:
        items = [
            MenuItem("Farm All Unlocked Events", "Clears all open events (auto-skips Story-locked & restricted)", value="all"),
            MenuItem("Farm 0-EN Events Only", "Zero Energy spent (Battle Basics & free events)", value="zero_en"),
            MenuItem("View Live Events & Unlock Status", "See which events are unlocked vs locked behind Main Story", value="list"),
        ]
        ev, val = self._menu(
            title="EVENT FARMING",
            subtitle=f"Account: {creds.name} · Speed: {self.prefs.speed} · Auto-Claim: {'ON' if self.prefs.auto_claim else 'OFF'}",
            badge=("LIVE EVENTS", "primary"),
            items=items,
        )
        if ev == "back":
            return
        if val == "all":
            self._run_events(creds, zero_en_only=False)
        elif val == "zero_en":
            self._run_events(creds, zero_en_only=True)
        elif val == "list":
            self._show_live_events(creds)

    def _screen_daily_picker(self, creds: AccountCredentials) -> None:
        items = [
            MenuItem("Standard Daily", "Daily Login + Stamps + Adventures + Missions & Presents", value="std"),
            MenuItem(
                "Daily + Skip-Ticket Farm",
                f"Stage {self.prefs.skip_stage} · {self.prefs.skip_runs} run(s) · floor {self.prefs.ticket_floor} tix",
                value="skip",
            ),
        ]
        ev, val = self._menu(
            title="DAILY ROUTINE",
            subtitle=f"Account: {creds.name} · Daily Missions: {'ON' if self.prefs.include_daily_missions else 'OFF'}",
            badge=("DAILY", "primary"),
            items=items,
        )
        if ev == "back":
            return
        if val == "std":
            self._run_daily(creds, with_skip=False)
        elif val == "skip":
            self._run_daily(creds, with_skip=True)

    def _screen_accounts(self) -> None:
        while True:
            accs = list_accounts(accounts_dir=self.accounts_dir)
            items: list[MenuItem] = []
            for a in accs:
                mark = "● " if a.name == self.active_name else "  "
                ign = a.player_name or "-"
                bnid = "Linked" if a.bnid_linked is True else ("Guest" if a.bnid_linked is False else "Unknown")
                items.append(
                    MenuItem(
                        f"{mark}{a.name}  ({ign})",
                        f"ID {a.player_id or '-'} · {platform_label(a.platform)} · BNID: {bnid}",
                        value=("acc", a.name),
                    )
                )
            if accs:
                items.append(MenuItem("", divider=True))
            items.append(MenuItem("+ Create New Account", "Official Capy popup + auto tutorial", value=("cmd", "new")))
            items.append(MenuItem("+ Login with Bandai ID", "Import an existing Bandai Namco ID", value=("cmd", "login")))
            items.append(MenuItem("+ Import Save File (.ecd)", "Import local ecd1bb8b... save", value=("cmd", "ecd")))

            ev, val = self._menu(
                title="ACCOUNTS",
                subtitle="Select an account to switch, inspect, or link/unlink Bandai ID.",
                badge=(f"{len(accs)} SAVED", "primary"),
                items=items,
            )
            if ev == "back":
                return
            kind, target = val
            if kind == "acc":
                self._screen_account_detail(target)
            elif target == "new":
                self._flow_create_account()
            elif target == "login":
                self._flow_login_bnid()
            elif target == "ecd":
                self._flow_import_ecd()

    def _screen_account_detail(self, alias: str) -> None:
        while True:
            try:
                creds = load_account(alias, accounts_dir=self.accounts_dir)
            except FileNotFoundError:
                return
            is_active = creds.name == self.active_name
            is_linked = creds.bnid_linked is True
            cached = self.status_cache.get(creds.name)
            sub_parts = [
                f"IGN: {creds.player_name or '-'}",
                f"ID: {creds.player_id or '-'}",
                f"OS: {platform_label(creds.platform)}",
                f"Region: {creds.region}",
            ]
            if cached:
                sub_parts.append(f"ZLv {cached.get('zlv', 0)}")
                sub_parts.append(f"{int(cached.get('cc') or 0):,} CC")

            items = [
                MenuItem(
                    "Active Account (Current)" if is_active else "Set as Active Account",
                    "Remembered automatically across launches",
                    value="activate",
                    disabled=is_active,
                ),
                MenuItem("View Live Status", "Fetch live ZLv, CC, EN, Party & Story %", value="status"),
                MenuItem(
                    "Unlink Bandai Namco ID" if is_linked else "Link Bandai Namco ID",
                    "Remove Bandai ID link (keeps local save)" if is_linked else "Back up via official Bandai ID popup",
                    value="unlink" if is_linked else "link",
                ),
                MenuItem("Run / Resume Tutorial", "Idempotent tutorial completion (0 CC)", value="tutorial"),
                MenuItem("", divider=True),
                MenuItem(
                    "Delete Local Account",
                    "Warning: Guest account!" if creds.bnid_linked is False else "Removes local JSON only",
                    value="delete",
                ),
            ]
            bnid_badge = ("BNID: LINKED", "success") if is_linked else (
                ("BNID: GUEST", "warning") if creds.bnid_linked is False else ("BNID: UNKNOWN", "dim")
            )
            ev, val = self._menu(
                title=f"ACCOUNT · {creds.name}",
                subtitle=" · ".join(sub_parts),
                badge=bnid_badge,
                items=items,
            )
            if ev == "back":
                return
            if val == "activate":
                self._set_active(creds.name)
                self._refresh_status(creds, show_card=False)
                self.toast = (f"Active account switched to {creds.name}.", "success")
            elif val == "status":
                self._refresh_status(creds, show_card=True)
            elif val == "link":
                self._flow_link_bnid(creds)
            elif val == "unlink":
                self._flow_unlink_bnid(creds)
            elif val == "tutorial":
                self._run_tutorial(creds)
            elif val == "delete":
                if self._confirm(
                    f"DELETE · {creds.name}",
                    f"Remove local saved file for '{creds.name}' ({creds.player_name or 'no IGN'})?",
                    warning=(
                        "This is an UNLINKED Guest account — deleting its local file loses access permanently!"
                        if creds.bnid_linked is False
                        else "Server account data is untouched; only the local JSON file is removed."
                    ),
                    danger=creds.bnid_linked is False,
                ):
                    delete_account(creds.name, accounts_dir=self.accounts_dir)
                    self.status_cache.pop(creds.name, None)
                    if self.active_name == creds.name:
                        self._sync_active_account()
                    self.toast = (f"Removed local account '{creds.name}'.", "success")
                    return

    def _screen_settings(self) -> None:
        while True:
            api_ver = get_configured_api_version()
            items = [
                MenuItem(f"Farming Speed          [ {self.prefs.speed} ]", "ENTER cycles: safe → fast → turbo", value="speed"),
                MenuItem(
                    f"Auto-Claim Rewards     [ {'ON' if self.prefs.auto_claim else 'OFF'} ]",
                    "Sweep active missions & Present Box while farming",
                    value="auto_claim",
                ),
                MenuItem(
                    f"Daily Mission Claims   [ {'ON' if self.prefs.include_daily_missions else 'OFF'} ]",
                    "Include Daily (type=3) in Daily Routine",
                    value="daily_m",
                ),
                MenuItem(
                    f"Auto-Sell Junk Equip   [ {'ON' if self.prefs.auto_sell_junk_equip else 'OFF'} ]",
                    "On full box (11150): ON auto-sells, OFF asks first (green slot-1)",
                    value="auto_sell_eq",
                ),
                MenuItem(
                    f"Auto-Update            [ {'ON' if self.prefs.auto_update else 'OFF'} ]",
                    "Automatically install new GitHub releases on startup",
                    value="auto_update",
                ),
                MenuItem(
                    f"Skip-Farm Defaults     [ {self.prefs.skip_stage} · {self.prefs.skip_runs}x ]",
                    f"Ticket floor: {self.prefs.ticket_floor} · EN floor: {self.prefs.en_floor}",
                    value="skip_cfg",
                ),
                MenuItem("", divider=True),
                MenuItem(
                    f"Check for Updates      [ v{__version__} ]",
                    "Check GitHub Releases and update FROWN now",
                    value="check_upd",
                ),
                MenuItem(
                    f"Check Game Version     [ API {api_ver} ]",
                    "Verify or auto-detect new API_VERSION after update",
                    value="check_ver",
                ),
            ]
            ev, val = self._menu(
                title="SETTINGS",
                subtitle="Saved automatically to accounts/prefs.json — press ENTER to toggle.",
                badge=("AUTO-SAVED", "success"),
                items=items,
            )
            if ev == "back":
                return
            if val == "speed":
                idx = VALID_SPEEDS.index(self.prefs.speed)
                self.prefs.speed = VALID_SPEEDS[(idx + 1) % len(VALID_SPEEDS)]
                self._save_prefs()
                self.toast = (f"Farming speed set to {self.prefs.speed}.", "success")
            elif val == "auto_claim":
                self.prefs.auto_claim = not self.prefs.auto_claim
                self._save_prefs()
                self.toast = (f"Auto-Claim set to {'ON' if self.prefs.auto_claim else 'OFF'}.", "success")
            elif val == "daily_m":
                self.prefs.include_daily_missions = not self.prefs.include_daily_missions
                self._save_prefs()
                self.toast = (f"Daily Mission Claims set to {'ON' if self.prefs.include_daily_missions else 'OFF'}.", "success")
            elif val == "auto_sell_eq":
                self.prefs.auto_sell_junk_equip = not self.prefs.auto_sell_junk_equip
                self._save_prefs()
                mode_lbl = "ON (auto-sells green slot-1 junk on full box)" if self.prefs.auto_sell_junk_equip else "OFF (asks before selling)"
                self.toast = (f"Auto-Sell Junk Equip set to {mode_lbl}.", "success")
            elif val == "auto_update":
                self.prefs.auto_update = not self.prefs.auto_update
                self._save_prefs()
                self.toast = (f"Auto-Update on startup set to {'ON' if self.prefs.auto_update else 'OFF'}.", "success")
            elif val == "check_upd":
                if self._run_check_update():
                    return
            elif val == "skip_cfg":
                st_s = self._prompt_text(
                    "SKIP-FARM SETTINGS",
                    "Enter cleared Story Stage ID to skip-ticket farm.",
                    "Story ID",
                    default=str(self.prefs.skip_stage),
                )
                if st_s is None:
                    continue
                runs_s = self._prompt_text(
                    "SKIP-FARM SETTINGS",
                    "How many skip runs per Daily Routine?",
                    "Max Runs",
                    default=str(self.prefs.skip_runs),
                )
                if runs_s is None:
                    continue
                floor_s = self._prompt_text(
                    "SKIP-FARM SETTINGS",
                    "Stop skip-farming if Skip Tickets would drop below this reserve.",
                    "Ticket Floor",
                    default=str(self.prefs.ticket_floor),
                )
                if floor_s is None:
                    continue
                try:
                    self.prefs.skip_stage = max(1, int(st_s))
                    self.prefs.skip_runs = max(1, int(runs_s))
                    self.prefs.ticket_floor = max(0, int(floor_s))
                    self._save_prefs()
                    self.toast = (f"Saved skip defaults: stage {self.prefs.skip_stage} · {self.prefs.skip_runs}x.", "success")
                except ValueError:
                    self.toast = ("Invalid number — settings unchanged.", "error")
            elif val == "check_ver":
                self._run_check_version()

    def _screen_help(self) -> None:
        tbl = Table.grid(padding=(0, 2))
        tbl.add_column(style="bold cyan", justify="right", no_wrap=True)
        tbl.add_column()
        tbl.add_row("Controls", "↑ / ↓ move · ENTER select · ESC go back · Ctrl+C stop safely")
        tbl.add_row("0 CC Guard", "FROWN never spends Chrono Crystals and stops cleanly if Energy runs out.")
        tbl.add_row("Bandai ID", "Create accounts directly, farm 0→100%, then Link to move to your phone.")
        tbl.add_row("Popups", "Official Capy & Bandai ID pages open in Edge/Chrome and auto-close.")
        tbl.add_row("Multi-Account", "Run parallel terminals with `frown -a <alias> story resume`.")
        self._show_message_screen(
            title="HELP & CONTROLS",
            subtitle="Everything is keyboard-driven — no commands to memorize.",
            badge=("GUIDE", "primary"),
            extra=tbl,
            border_style="bright_blue",
        )

    # ------------------------------------------------------------------ flows & live runners

    def _flow_create_account(self) -> None:
        alias = self._prompt_text(
            "CREATE NEW ACCOUNT (1/3)",
            "Choose a short local nickname for this account (e.g. main1, fresh1).",
            "Account Alias",
        )
        if not alias:
            return
        try:
            validate_account_name(alias)
            if account_exists(alias, accounts_dir=self.accounts_dir):
                self.toast = (f"Alias '{alias}' already exists. Pick a different name.", "error")
                return
        except ValueError as exc:
            self.toast = (str(exc), "error")
            return

        ign = self._prompt_text(
            "CREATE NEW ACCOUNT (2/3)",
            "Choose your in-game display name (max 10 characters).",
            "In-Game Name",
            default="Frown",
        )
        if ign is None:
            return
        ign = ign[:10]

        plat = self._pick_platform(
            "CREATE NEW ACCOUNT (3/3)",
            "Pick the device OS you plan to transfer this account to later (keeps Chrono Crystals).",
        )
        if not plat:
            return

        ident = generate_fresh_identity(alias, lang="en", platform=plat)
        self._clear_and_header(
            f"CREATE ACCOUNT · {alias} ({platform_label(plat)})",
            "Opening Bandai's official Capy CAPTCHA popup — solve the puzzle and tap OK.",
            badge=("CAPY POPUP", "primary"),
        )
        try:
            if not find_chromium_browser():
                raise BrowserAuthError("Edge/Chrome not found — run `frown new <alias> --no-window` for manual mode.")
            raw_capy = capture_capy_payload(ident["capy_url"])
        except BrowserAuthCancelled:
            self.toast = ("Account creation cancelled.", "warning")
            return
        except Exception as exc:
            self.toast = (self._fmt_err(exc), "error")
            return

        self._clear_and_header(
            f"CREATING ACCOUNT · {alias} ({platform_label(plat)})",
            "Registering account and completing tutorial automatically (0 CC spent)...",
            badge=("WORKING", "primary"),
        )
        try:
            with self.console.status("[cyan]Creating account on Bandai servers...[/cyan]", spinner="dots"):
                creds, api = create_account_from_capy(
                    alias,
                    ident["guid"],
                    ident["key"],
                    raw_capy,
                    platform=plat,
                    platform_user_id=ident["platform_user_id"],
                    lang="EN",
                    accounts_dir=self.accounts_dir,
                )
            try:
                with self.console.status("[cyan]Completing tutorial headlessly (0 CC spent)...[/cyan]", spinner="dots"):
                    tut = complete_tutorial(api, player_name=ign)
                home = tut.get("home") or {}
                if home:
                    creds.player_id = home.get("playerId") or creds.player_id
                    creds.player_name = home.get("playerName") or creds.player_name
                    save_account(creds, accounts_dir=self.accounts_dir)
            finally:
                api.close()
        except Exception as exc:
            self.toast = (self._fmt_err(exc), "error")
            return

        self._set_active(creds.name)
        st = self._refresh_status(creds, show_card=False)
        pending = st.get("storyPendingStages", 1036) if st else 1036

        # Post-create onboarding menu (1-key next step!)
        ev, choice = self._menu(
            title=f"ACCOUNT READY · {creds.name}",
            subtitle=f"Tutorial complete! IGN: {creds.player_name or ign} (ID {creds.player_id}) · 0 CC spent",
            badge=("CREATED", "success"),
            items=[
                MenuItem("Start Story Farming Now", f"Resume {pending} stages · Speed: {self.prefs.speed}", value="farm"),
                MenuItem("Link Bandai Namco ID Now", "Back up account via official login popup", value="link"),
                MenuItem("Go to Main Menu", "Explore Accounts, Daily Routine, or Settings", value="home"),
            ],
            border_style="green",
        )
        if ev == "select" and choice == "farm":
            self._run_story(creds, incomplete=True)
        elif ev == "select" and choice == "link":
            self._flow_link_bnid(creds)

    def _flow_login_bnid(self) -> None:
        alias = self._prompt_text(
            "LOGIN WITH BANDAI ID (1/2)",
            "Choose a local nickname to save this account under (e.g. main1).",
            "Account Alias",
        )
        if not alias:
            return
        try:
            validate_account_name(alias)
            if account_exists(alias, accounts_dir=self.accounts_dir):
                self.toast = (f"Alias '{alias}' already exists. Pick a different name.", "error")
                return
        except ValueError as exc:
            self.toast = (str(exc), "error")
            return

        plat = self._pick_platform(
            "LOGIN WITH BANDAI ID (2/2)",
            "Select the OS this account is currently on (must match so Chrono Crystals aren't reset).",
        )
        if not plat:
            return

        plat_name = platform_label(plat)
        warn_txt = (
            f"Selected OS: {plat_name}. If this does not match your phone's OS, Chrono Crystals will reset to 0."
        )
        if plat == "ios":
            warn_txt += " Global iOS is in beta — test on a throwaway account first."

        if not self._confirm(
            f"TRANSFER EXISTING ACCOUNT · {alias}",
            "Logging in via Bandai Namco ID transfers your save to this PC — your phone will be logged out (CR901006) "
            "and Bandai's 24-hour transfer cooldown will start before you can transfer back.",
            warning=warn_txt,
            confirm_label="Continue",
            confirm_hint="Open official Bandai Namco ID login popup",
            subtitle=f"Account: {alias} · OS: {plat_name}",
            badge_text="HEADS UP",
        ):
            self.toast = ("Bandai Namco ID login cancelled.", "warning")
            return

        self._clear_and_header(
            f"BANDAI NAMCO ID LOGIN · {alias} ({plat_name})",
            "Sign in inside the popup — it closes automatically after redirect.",
            badge=("BNID POPUP", "primary"),
        )
        try:
            if not find_chromium_browser():
                raise BrowserAuthError("Edge/Chrome not found — run `frown login <alias> --no-window` for manual mode.")
            code = capture_bnid_code(build_bnid_login_url())
            with self.console.status("[cyan]Transferring account from Bandai Namco ID...[/cyan]", spinner="dots"):
                creds = import_bnid_account(alias, code, platform=plat, accounts_dir=self.accounts_dir)
            self._set_active(creds.name)
            st = self._refresh_status(creds, show_card=False)
            if st is not None:
                ign = f" ({creds.player_name})" if creds.player_name else ""
                self.toast = (f"Logged in & saved '{creds.name}'{ign} ({plat_name}).", "success")
        except BrowserAuthCancelled:
            self.toast = ("Bandai Namco ID login cancelled.", "warning")
        except Exception as exc:
            self.toast = (self._fmt_err(exc), "error")

    def _flow_import_ecd(self) -> None:
        alias = self._prompt_text("IMPORT SAVE FILE (1/2)", "Choose a local nickname for this save.", "Account Alias")
        if not alias:
            return
        try:
            validate_account_name(alias)
            if account_exists(alias, accounts_dir=self.accounts_dir):
                self.toast = (f"Alias '{alias}' already exists.", "error")
                return
        except ValueError as exc:
            self.toast = (str(exc), "error")
            return
        fpath = self._prompt_text("IMPORT SAVE FILE (2/2)", "Paste the full path to ecd1bb8b626d380e93748523485ef051.", "File Path")
        if not fpath:
            return
        p = Path(fpath.strip('"'))
        if not p.is_file():
            self.toast = (f"File not found: {p}", "error")
            return
        try:
            creds = import_ecd_file(alias, p, accounts_dir=self.accounts_dir)
            self._set_active(creds.name)
            self.toast = (f"Imported '{creds.name}' ({creds.player_name or 'no IGN'}).", "success")
        except Exception as exc:
            self.toast = (self._fmt_err(exc), "error")

    def _flow_link_bnid(self, creds: AccountCredentials) -> None:
        self._clear_and_header(
            f"LINK BANDAI ID · {creds.name}",
            "Sign in with the Bandai Namco ID to link — the window closes automatically.",
            badge=("BNID POPUP", "primary"),
        )
        try:
            if not find_chromium_browser():
                raise BrowserAuthError("Edge/Chrome not found — run `frown -a <alias> link --no-window`.")
            code = capture_bnid_code(build_bnid_login_url())
            with self.console.status(f"[cyan]Linking {creds.name} to Bandai Namco ID...[/cyan]", spinner="dots"):
                with HeadlessRunner(creds, accounts_dir=self.accounts_dir) as runner:
                    res = link_bnid_account(runner.api, code, rom_region=ROM_REGION_WW)
            if res.get("ok"):
                creds.bnid_linked = True
                save_account(creds, accounts_dir=self.accounts_dir)
                if creds.name in self.status_cache:
                    self.status_cache[creds.name]["bnidLinked"] = True
                self.toast = (f"Linked '{creds.name}' to Bandai Namco ID!", "success")
            else:
                self.toast = (f"Link failed: {res}", "error")
        except BrowserAuthCancelled:
            self.toast = ("Bandai Namco ID link cancelled.", "warning")
        except Exception as exc:
            self.toast = (self._fmt_err(exc), "error")

    def _flow_unlink_bnid(self, creds: AccountCredentials) -> None:
        if not self._confirm(
            f"UNLINK BANDAI ID · {creds.name}",
            f"Unlink Bandai Namco ID from '{creds.name}' ({creds.player_name or 'no IGN'})?",
            warning="Your local file in accounts/ stays intact, so you won't lose access here.",
        ):
            return
        self._clear_and_header(f"UNLINKING · {creds.name}", "Sending UnregisterBnId to Bandai servers...", badge=("WORKING", "primary"))
        try:
            with self.console.status("[cyan]Unlinking...[/cyan]", spinner="dots"):
                with HeadlessRunner(creds, accounts_dir=self.accounts_dir) as runner:
                    res = unlink_bnid_account(runner.api, rom_region=ROM_REGION_WW)
            if res.get("ok"):
                creds.bnid_linked = False
                save_account(creds, accounts_dir=self.accounts_dir)
                if creds.name in self.status_cache:
                    self.status_cache[creds.name]["bnidLinked"] = False
                self.toast = (f"Unlinked Bandai Namco ID from '{creds.name}'.", "success")
            else:
                self.toast = (f"Unlink failed: {res}", "error")
        except CodebookError as exc:
            if exc.status == 1003 and exc.cmd_id == CMD_UNREGISTER_BN_ID:
                creds.bnid_linked = False
                save_account(creds, accounts_dir=self.accounts_dir)
                if creds.name in self.status_cache:
                    self.status_cache[creds.name]["bnidLinked"] = False
                self.toast = (
                    f"No Bandai Namco ID link found on '{creds.name}' (already unlinked). Status set to Guest.",
                    "warning",
                )
            else:
                self.toast = (self._fmt_err(exc), "error")
        except Exception as exc:
            self.toast = (self._fmt_err(exc), "error")

    def _run_tutorial(self, creds: AccountCredentials) -> None:
        self._clear_and_header(f"TUTORIAL · {creds.name}", "Checking and completing tutorial steps (0 CC spent)...", badge=("WORKING", "primary"))
        try:
            with self.console.status("[cyan]Running tutorial...[/cyan]", spinner="dots"):
                with HeadlessRunner(creds, accounts_dir=self.accounts_dir) as runner:
                    res = complete_tutorial(runner.api, player_name=creds.player_name or "Frown")
                    home = res.get("home") or {}
                    if home:
                        creds.player_id = home.get("playerId") or creds.player_id
                        creds.player_name = home.get("playerName") or creds.player_name
                        save_account(creds, accounts_dir=self.accounts_dir)
            if res.get("status") == "already_complete":
                self.toast = (f"Tutorial is already complete on '{creds.name}'.", "success")
            else:
                self.toast = (f"Tutorial completed ({len(res.get('steps', []))} steps).", "success")
        except Exception as exc:
            self.toast = (self._fmt_err(exc), "error")

    def _prompt_equipment_full(self, progress: Progress, info: dict[str, Any]) -> bool:
        progress.stop()
        try:
            total_eq = int(info.get("totalEquips") or 0)
            junk_n = int(info.get("junkCount") or 0)
            sell_n = int(info.get("sellCount") or 0)
            return self._confirm(
                "EQUIPMENT BOX FULL",
                f"Your Equipment inventory is full ({total_eq} items), so Bandai paused battles (status=11150).\n"
                f"Sell {sell_n} untouched green-slot-1 junk equips (out of {junk_n} found) and continue farming?",
                warning=(
                    "Only unlocked, unequipped, un-upgraded green-slot-1 drops are sold — "
                    "locked, equipped, upgraded, yellow/red slot-1, and special equips are never touched. "
                    "(Enable 'Auto-Sell Junk Equip' in Settings to skip this prompt.)"
                ),
                confirm_label="Sell & Continue",
                confirm_hint=f"Sell {sell_n} junk equips and resume",
                subtitle="Bandai status=11150 · Equipment cap reached",
                badge_text="EQUIP FULL",
            )
        finally:
            progress.start()

    def _run_story(
        self,
        creds: AccountCredentials,
        *,
        incomplete: bool = True,
        mode: str = "all",
        parts: str | None = None,
    ) -> None:
        from frown.cli import _fmt_delta, _format_failed_summary, _parse_parts, format_stage_label

        try:
            part_set = _parse_parts(parts)
        except ValueError as exc:
            self.toast = (str(exc), "error")
            return

        inc_norm = mode in ("all", "normal")
        inc_hard = mode in ("all", "hard")
        scope_txt = "Resume Uncleared" if incomplete else "Full Story"

        self._clear_and_header(
            f"STORY FARMING · {creds.name}",
            f"{scope_txt} · Mode: {mode} · Speed: {self.prefs.speed} · Auto-Claim: {'ON' if self.prefs.auto_claim else 'OFF'} · Ctrl+C to stop",
            badge=("FARMING", "primary"),
        )
        try:
            with HeadlessRunner(creds, accounts_dir=self.accounts_dir) as runner:
                with self.console.status("[cyan]Loading account state...[/cyan]", spinner="dots"):
                    before = runner.get_status()
                try:
                    tf = int(str(before.get("tutorialFirst") or "0").strip())
                except ValueError:
                    tf = 0
                if tf < 18:
                    self.toast = (f"'{creds.name}' hasn't finished tutorial yet. Run Tutorial from Accounts first.", "warning")
                    return

                with Progress(
                    SpinnerColumn(),
                    TextColumn("[bold cyan]{task.fields[stage]:<22}"),
                    BarColumn(bar_width=24),
                    MofNCompleteColumn(),
                    TaskProgressColumn(),
                    TimeElapsedColumn(),
                    TextColumn("ETA"),
                    TimeRemainingColumn(),
                    TextColumn("[dim]{task.fields[meta]}[/dim]"),
                    console=self.console,
                ) as progress:
                    tid = progress.add_task("story", total=None, stage="Preparing...", meta="")

                    def _on_prog(ev: dict[str, Any]) -> None:
                        tot = int(ev.get("total") or 0)
                        idx = int(ev.get("idx") or 0)
                        sid = int(ev.get("id") or 0)
                        lbl = format_stage_label(sid, ev.get("part"), str(ev.get("mode") or "NORMAL"))
                        sw = int(ev.get("claim_sweeps") or 0)
                        fl = int(ev.get("failed") or 0)
                        meta = f"sweeps={sw}" + (f" · fail={fl}" if fl else "")
                        progress.update(tid, total=tot or None, completed=idx, stage=lbl, meta=meta)

                    res = runner.farm_story(
                        only_incomplete=incomplete,
                        parts=part_set,
                        include_normal=inc_norm,
                        include_hard=inc_hard,
                        speed=self.prefs.speed,
                        auto_claim=self.prefs.auto_claim,
                        auto_sell_junk_equip=self.prefs.auto_sell_junk_equip,
                        on_equipment_full=lambda info: self._prompt_equipment_full(progress, info),
                        on_progress=_on_prog,
                    )
                    if res.get("pending_count", 0) == 0:
                        progress.update(tid, total=1, completed=1, stage="Already 100% cleared!", meta="")

                after = runner.get_status()
                self.status_cache[creds.name] = after
        except KeyboardInterrupt:
            self.toast = ("Story farming stopped safely (Ctrl+C).", "warning")
            return
        except Exception as exc:
            self.toast = (self._fmt_err(exc), "error")
            return

        tbl = Table.grid(padding=(0, 2))
        tbl.add_column(style="bold cyan", justify="right")
        tbl.add_column()
        tbl.add_row(
            "Result",
            f"[bold]{res.get('status', 'ok')}[/bold] · {res.get('cleared', 0)}/{res.get('pending_count', 0)} cleared · {len(res.get('failed') or [])} failed",
        )
        if res.get("failed"):
            tbl.add_row("First Failure", f"[yellow]{_format_failed_summary(res['failed'])}[/yellow]")
        if res.get("equips_sold"):
            tbl.add_row("Equips Sold", f"{res['equips_sold']} junk (green slot-1)")
        if res.get("status") == "equipment_full":
            reason = res.get("equipment_full_reason")
            if reason == "no_safe_junk":
                note = "Stopped cleanly: Equipment box full (11150) — no safe green-slot-1 junk found. Free space in-game and resume."
            else:
                note = "Stopped cleanly: Equipment box full (11150) — no equipment sold."
            tbl.add_row("Note", f"[yellow]{note}[/yellow]")
        elif res.get("status") == "stamina_empty":
            tbl.add_row("Note", "[yellow]Stopped cleanly: Out of Energy (0 CC spent).[/yellow]")
        tbl.add_row("Elapsed", f"{res.get('elapsed_s', 0):.1f}s · auto-claim sweeps={res.get('claim_sweeps', 0)}")
        tbl.add_row("Z Level", _fmt_delta(before.get("zlv"), after.get("zlv")))
        tbl.add_row("Chrono Crystals", _fmt_delta(before.get("cc"), after.get("cc"), "CC"))
        tbl.add_row("Zeni", _fmt_delta(before.get("zeni"), after.get("zeni")))
        tbl.add_row("Skip Tickets", _fmt_delta(before.get("skipTickets"), after.get("skipTickets")))
        tot_m = int(after.get("storyTotalMainStages") or 0)
        pend_m = int(after.get("storyPendingStages") or 0)
        tbl.add_row("Story Total", f"{tot_m - pend_m:,}/{tot_m:,} [dim]({pend_m} pending)[/dim]")
        ok = not res.get("failed") and res.get("status") in ("ok", "up_to_date")
        self._show_message_screen(
            title=f"STORY RECEIPT · {creds.name}",
            subtitle="0 CC spent",
            badge=("COMPLETE" if ok else "FINISHED", "success" if ok else "warning"),
            extra=tbl,
            border_style="green" if ok else "yellow",
        )

    def _show_live_events(self, creds: AccountCredentials) -> None:
        self._clear_and_header(
            f"LIVE EVENTS · {creds.name}",
            "Fetching currently open events and checking Story prerequisites...",
            badge=("LOADING", "primary"),
        )
        try:
            with self.console.status("[cyan]Querying live events...[/cyan]", spinner="dots"):
                with HeadlessRunner(creds, accounts_dir=self.accounts_dir) as runner:
                    disc = runner.discover_live_events(only_incomplete=True)
        except Exception as exc:
            self.toast = (self._fmt_err(exc), "error")
            return

        tbl = Table.grid(padding=(0, 2), expand=True)
        tbl.add_column(style="white")
        tbl.add_column(justify="right", style="dim")
        tbl.add_column(justify="center", style="dim")
        tbl.add_column(justify="right")
        for g in disc["groups"][:14]:
            en_txt = "/".join(str(x) for x in g["stamina"]) + " EN"
            if not g["unlocked"]:
                st_txt = f"[yellow]{g['lockedReason']}[/yellow]"
            elif g["pending"] == 0:
                st_txt = "[green]Clear[/green]"
            elif g["hasRosterRestriction"]:
                st_txt = f"[cyan]{g['pending']} left (restricted)[/cyan]"
            else:
                st_txt = f"[green]{g['pending']} unlocked[/green]"
            tbl.add_row(g["label"], f"{g['cleared']}/{g['total']}", en_txt, st_txt)
        extra_note = f"Playable: {len(disc['playable'])} stages · Story-locked: {len(disc['lockedByStory'])}"
        if len(disc["groups"]) > 14:
            extra_note += f" (showing 14 of {len(disc['groups'])} groups)"
        self._show_message_screen(
            title=f"LIVE EVENTS · {creds.name}",
            subtitle=extra_note,
            badge=(f"{len(disc['groups'])} GROUPS", "primary"),
            extra=tbl,
            border_style="bright_blue",
        )

    def _run_events(self, creds: AccountCredentials, *, zero_en_only: bool = False) -> None:
        from frown.cli import _fmt_delta, _format_failed_summary

        mode_txt = "0-EN Events Only" if zero_en_only else "All Unlocked Events"
        self._clear_and_header(
            f"EVENT FARMING · {creds.name}",
            f"{mode_txt} · Speed: {self.prefs.speed} · Auto-Claim: {'ON' if self.prefs.auto_claim else 'OFF'} · Ctrl+C to stop",
            badge=("FARMING", "primary"),
        )
        try:
            with HeadlessRunner(creds, accounts_dir=self.accounts_dir) as runner:
                with self.console.status("[cyan]Loading account state...[/cyan]", spinner="dots"):
                    before = runner.get_status()
                try:
                    tf = int(str(before.get("tutorialFirst") or "0").strip())
                except ValueError:
                    tf = 0
                if tf < 18:
                    self.toast = (f"'{creds.name}' hasn't finished tutorial yet. Run Tutorial first.", "warning")
                    return

                with Progress(
                    SpinnerColumn(),
                    TextColumn("[bold cyan]{task.fields[stage]:<24}"),
                    BarColumn(bar_width=22),
                    MofNCompleteColumn(),
                    TaskProgressColumn(),
                    TimeElapsedColumn(),
                    TextColumn("[dim]{task.fields[meta]}[/dim]"),
                    console=self.console,
                ) as progress:
                    tid = progress.add_task("events", total=None, stage="Discovering live events...", meta="")

                    def _on_prog(ev: dict[str, Any]) -> None:
                        tot = int(ev.get("total") or 0)
                        idx = int(ev.get("idx") or 0)
                        lbl = str(ev.get("label") or f"Event {ev.get('group')}")[:24]
                        meta = f"ok={ev.get('cleared', 0)} · skip={ev.get('skipped_restricted', 0)} · sweeps={ev.get('claim_sweeps', 0)}"
                        progress.update(tid, total=tot or None, completed=idx, stage=lbl, meta=meta)

                    res = runner.farm_events(
                        only_incomplete=True,
                        zero_en_only=zero_en_only,
                        speed=self.prefs.speed,
                        auto_claim=self.prefs.auto_claim,
                        auto_sell_junk_equip=self.prefs.auto_sell_junk_equip,
                        on_equipment_full=lambda info: self._prompt_equipment_full(progress, info),
                        on_progress=_on_prog,
                    )
                    if res.get("pending_count", 0) == 0:
                        progress.update(tid, total=1, completed=1, stage="No unlocked events left!", meta="")

                after = runner.get_status()
                self.status_cache[creds.name] = after
        except KeyboardInterrupt:
            self.toast = ("Event farming stopped safely (Ctrl+C).", "warning")
            return
        except Exception as exc:
            self.toast = (self._fmt_err(exc), "error")
            return

        tbl = Table.grid(padding=(0, 2))
        tbl.add_column(style="bold cyan", justify="right")
        tbl.add_column()
        tbl.add_row(
            "Result",
            f"[bold]{res.get('status', 'ok')}[/bold] · {res.get('cleared', 0)} cleared · "
            f"{res.get('skipped_restricted', 0)} restricted/skipped · {len(res.get('failed') or [])} failed",
        )
        if res.get("failed"):
            tbl.add_row("First Failure", f"[yellow]{_format_failed_summary(res['failed'])}[/yellow]")
        if res.get("equips_sold"):
            tbl.add_row("Equips Sold", f"{res['equips_sold']} junk (green slot-1)")
        if res.get("status") == "equipment_full":
            reason = res.get("equipment_full_reason")
            if reason == "no_safe_junk":
                note = "Stopped cleanly: Equipment box full (11150) — no safe green-slot-1 junk found. Free space in-game and resume."
            else:
                note = "Stopped cleanly: Equipment box full (11150) — no equipment sold."
            tbl.add_row("Note", f"[yellow]{note}[/yellow]")
        elif res.get("status") == "stamina_empty":
            tbl.add_row("Note", "[yellow]Stopped cleanly: Out of Energy (0 CC spent).[/yellow]")
        if res.get("locked_by_story_count"):
            tbl.add_row("Story-Locked", f"[yellow]{res['locked_by_story_count']} stage(s) need more Main Story[/yellow]")
        tbl.add_row("Elapsed", f"{res.get('elapsed_s', 0):.1f}s · claim sweeps={res.get('claim_sweeps', 0)}")
        tbl.add_row("Z Level", _fmt_delta(before.get("zlv"), after.get("zlv")))
        tbl.add_row("Chrono Crystals", _fmt_delta(before.get("cc"), after.get("cc"), "CC"))
        tbl.add_row("Zeni", _fmt_delta(before.get("zeni"), after.get("zeni")))
        tbl.add_row("Skip Tickets", _fmt_delta(before.get("skipTickets"), after.get("skipTickets")))
        ok = not res.get("failed") and res.get("status") in ("ok", "up_to_date")
        self._show_message_screen(
            title=f"EVENT RECEIPT · {creds.name}",
            subtitle="0 CC spent · auto-skipped Story-locked & restricted groups",
            badge=("COMPLETE" if ok else "FINISHED", "success" if ok else "warning"),
            extra=tbl,
            border_style="green" if ok else "yellow",
        )

    def _run_claim(self, creds: AccountCredentials) -> None:
        from frown.cli import _fmt_delta

        self._clear_and_header(
            f"CLAIMING REWARDS · {creds.name}",
            "Sweeping all active missions (Story, Z, Events, Daily) and Present Box...",
            badge=("SWEEPING", "primary"),
        )
        try:
            with self.console.status("[cyan]Claiming rewards...[/cyan]", spinner="dots"):
                with HeadlessRunner(creds, accounts_dir=self.accounts_dir) as runner:
                    before = runner.get_status()
                    res = runner.claim_all_rewards(permanent_only=False)
                    after = runner.get_status()
            self.status_cache[creds.name] = after
        except Exception as exc:
            self.toast = (self._fmt_err(exc), "error")
            return

        pres = res.get("presents") or {}
        tbl = Table.grid(padding=(0, 2))
        tbl.add_column(style="bold cyan", justify="right")
        tbl.add_column()
        tbl.add_row("Z Level", _fmt_delta(before.get("zlv"), after.get("zlv")))
        tbl.add_row("Chrono Crystals", _fmt_delta(before.get("cc"), after.get("cc"), "CC"))
        tbl.add_row("Zeni", _fmt_delta(before.get("zeni"), after.get("zeni")))
        tbl.add_row("Skip Tickets", _fmt_delta(before.get("skipTickets"), after.get("skipTickets")))
        tbl.add_row("Present Box", f"received={pres.get('claimed', 0)} ({pres.get('batches', 0)} batches)")
        self._show_message_screen(
            title=f"REWARDS CLAIMED · {creds.name}",
            subtitle="Active missions & Present Box sweep complete.",
            badge=("DONE", "success"),
            extra=tbl,
            border_style="green",
        )

    def _run_daily(self, creds: AccountCredentials, *, with_skip: bool = False) -> None:
        from frown.cli import _fmt_delta

        self._clear_and_header(
            f"DAILY ROUTINE · {creds.name}",
            "Running CheckNewDay → Stamps → Adventures → Claims" + (" → Skip Farm" if with_skip else "") + "...",
            badge=("DAILY", "primary"),
        )
        try:
            with self.console.status("[cyan]Running daily routine...[/cyan]", spinner="dots"):
                with HeadlessRunner(creds, accounts_dir=self.accounts_dir) as runner:
                    res = runner.run_daily(
                        include_daily_missions=self.prefs.include_daily_missions,
                        skip_stage=self.prefs.skip_stage if with_skip else None,
                        max_runs=self.prefs.skip_runs,
                        skip_batch=self.prefs.skip_batch,
                        en_floor=self.prefs.en_floor,
                        ticket_floor=self.prefs.ticket_floor,
                    )
            self.status_cache[creds.name] = res["after"]
        except Exception as exc:
            self.toast = (self._fmt_err(exc), "error")
            return

        before, after = res["before"], res["after"]
        ck, stmp, adv = res["checkin"], res["stamps"], res["adventures"]
        pres = (res.get("claim") or {}).get("presents") or {}
        tbl = Table.grid(padding=(0, 2))
        tbl.add_column(style="bold cyan", justify="right")
        tbl.add_column()
        nd = "[green]New day![/green]" if ck.get("newDay") else "Already checked in"
        tbl.add_row("Daily Login", f"{nd} · total={ck.get('totalLoginCount', 0)} · streak={ck.get('continuousLoginCount', 0)}")
        tbl.add_row("Stamps", f"claimed={stmp.get('claimed', 0)} (active={stmp.get('groups', 0)})")
        tbl.add_row("Adventures", f"completed={adv.get('completed', 0)}/{adv.get('ready', 0)} ready")
        tbl.add_row("Present Box", f"received={pres.get('claimed', 0)}")
        if res.get("skipFarm"):
            sf = res["skipFarm"]
            tbl.add_row("Skip Farm", f"stage={sf['storyId']} · runs={sf['runs']} · stop={sf['stopReason']}")
        tbl.add_row("Z Level", _fmt_delta(before.get("zlv"), after.get("zlv")))
        tbl.add_row("Chrono Crystals", _fmt_delta(before.get("cc"), after.get("cc"), "CC"))
        tbl.add_row("Zeni", _fmt_delta(before.get("zeni"), after.get("zeni")))
        tbl.add_row("Elapsed", f"{res.get('elapsed_s', 0):.1f}s")
        self._show_message_screen(
            title=f"DAILY RECEIPT · {creds.name}",
            subtitle="Daily upkeep complete · 0 CC spent",
            badge=("DONE", "success"),
            extra=tbl,
            border_style="green",
        )

    def _run_check_update(self) -> bool:
        from frown.updater import check_and_apply_update

        self._clear_and_header(
            "CHECK FOR UPDATES",
            f"Current version: v{__version__} · checking GitHub Releases...",
            badge=("CHECKING", "primary"),
        )
        try:
            with self.console.status("[cyan]Checking for updates...[/cyan]", spinner="dots"):
                res = check_and_apply_update(force_check=True, accounts_dir=self.accounts_dir)
            if res.status == "updated":
                self.console.print(f"\n  [bold green]✓ {res.message} Restarting FROWN...[/bold green]")
                self._restart_requested = True
                return True
            if res.status == "up_to_date":
                self.toast = (res.message, "success")
            elif res.status in ("notice", "rolled_back"):
                self.toast = (res.message, "warning")
            else:
                self.toast = (res.message or "Update check failed (check internet connection).", "error")
        except Exception as exc:
            self.toast = (self._fmt_err(exc), "error")
        return False

    def _run_check_version(self) -> None:
        creds = self._active_creds()
        if not creds:
            self.toast = ("Add an account first to check API_VERSION against Bandai servers.", "warning")
            return
        cur = get_configured_api_version()
        self._clear_and_header(
            "CHECK GAME VERSION",
            f"Testing configured API_VERSION={cur} against Bandai LoginServer...",
            badge=("CHECKING", "primary"),
        )
        try:
            with self.console.status("[cyan]Probing LoginServer...[/cyan]", spinner="dots"):
                res = LoginApiClient.probe_api_version(
                    creds.guid,
                    creds.key,
                    region=creds.region,
                    lang=creds.lang,
                    start_version=cur,
                )
            if res.get("ok") and not res.get("changed"):
                self.toast = (f"API_VERSION={res['detected']} is current and accepted.", "success")
            elif res.get("ok") and res.get("changed"):
                save_api_version(int(res["detected"]))
                self.toast = (f"Updated API_VERSION: {cur} → {res['detected']} (saved automatically!).", "success")
            else:
                self.toast = (f"API_VERSION={cur} rejected; no match within +10.", "error")
        except Exception as exc:
            self.toast = (self._fmt_err(exc), "error")


def run_tui(*, accounts_dir: Path | None = None, initial_account: str | None = None) -> int:
    app = FrownTUI(accounts_dir=accounts_dir, initial_account=initial_account)
    rc = app.run()
    if app._restart_requested:
        from frown.updater import relaunch_self

        return relaunch_self()
    return rc
