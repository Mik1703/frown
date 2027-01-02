"""FROWN — Lightweight interactive terminal shell & one-liner CLI for Dragon Ball Legends.

Usage:
  frown                                  # Launch interactive keyboard TUI (`--shell` for command shell)
  frown accounts                         # List saved accounts
  frown new fresh1 --player-name Hero    # Create fresh account (Capy popup + auto tutorial)
  frown login main1                      # Import account via official Bandai Namco ID popup
  frown -a fresh1 link                   # Link current account to a Bandai Namco ID
  frown -a fresh1 status                 # Live account dashboard
  frown -a fresh1 story --speed fast     # Farm full story (NORMAL + Brutal + HARD)
  frown -a fresh1 story resume           # Farm only uncleared story stages
  frown -a fresh1 claim                  # Sweep all unlocked active missions + Present Box
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import sys
import webbrowser
from pathlib import Path
from typing import Any

from rich import box
from rich.console import Console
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
    validate_uuid_str,
)
from frown.headless.browser_auth import (
    BrowserAuthCancelled,
    BrowserAuthError,
    capture_bnid_code,
    capture_capy_payload,
    find_chromium_browser,
)
from frown.headless.protocol import (
    ApiVersionMismatchError,
    CMD_UNREGISTER_BN_ID,
    CodebookError,
    LoginApiClient,
    ROM_REGION_WW,
    TransferCooldownError,
    VALID_PLATFORMS,
    get_configured_api_version,
    normalize_platform,
    platform_label,
    save_api_version,
)
from frown.headless.runner import SPEED_PRESETS, HeadlessRunner
from frown.headless.tutorial import complete_tutorial

console = Console()


# --------------------------------------------------------------------------- formatting helpers


def format_stage_label(sid: int, part: int | None = None, mode: str = "NORMAL") -> str:
    """Format a numeric storyId into a compact human-readable label."""
    if sid >= 30000000:
        return f"Brutal #{sid % 100}"
    p = part if part is not None else ((sid // 10000) % 100)
    bk = (sid // 100) % 100
    ch = sid % 100
    suffix = " [HARD]" if mode == "HARD" else ""
    return f"Part {p} Bk{bk} Ch{ch}{suffix}"


def _parse_parts(spec: str | None) -> set[int] | None:
    if not spec:
        return None
    out: set[int] = set()
    for tok in spec.split(","):
        tok = tok.strip()
        if not tok:
            continue
        try:
            if "-" in tok:
                a_s, b_s = tok.split("-", 1)
                a, b = int(a_s), int(b_s)
                if a < 1 or b < a or b > 99:
                    raise ValueError(f"Invalid part range {tok!r} (expected e.g. 1-4)")
                out.update(range(a, b + 1))
            else:
                v = int(tok)
                if v < 1 or v > 99:
                    raise ValueError(f"Invalid part number {tok!r} (expected 1-99)")
                out.add(v)
        except ValueError as exc:
            raise ValueError(f"Invalid --parts value {spec!r}: {exc}") from exc
    if not out:
        raise ValueError(f"Empty --parts filter {spec!r}")
    return out


def _fmt_bnid_status(bnid_linked: bool | None, auth_source: str | None = None, *, compact: bool = False) -> str:
    if bnid_linked is True:
        return "[green]Linked[/green]" if compact else "[green]Linked (Bandai Namco ID)[/green]"
    if bnid_linked is False:
        return "[yellow]Guest[/yellow]" if compact else "[yellow]Not linked (Guest only)[/yellow]"
    src = f" ({auth_source})" if auth_source and not compact else ""
    return f"[dim]Unknown{src}[/dim]"


def _format_error(exc: Exception) -> str:
    if isinstance(exc, (ApiVersionMismatchError, TransferCooldownError)):
        return str(exc)
    if isinstance(exc, CodebookError):
        st = exc.status
        if st == 1003 and exc.cmd_id == CMD_UNREGISTER_BN_ID:
            return (
                "No Bandai Namco ID is currently linked to this account "
                "(already unlinked, guest account, or linked only to Google/Apple/Facebook). (status=1003)"
            )
        hints = {
            6: "This Bandai Namco ID is already linked to another DB Legends account.",
            7: "OAuth token expired — retry the login/link command.",
            8: "Another account is already linked to this Bandai Namco ID.",
            501: "Game update detected: API version is outdated. Run `check-version --save` or `set-version <N>`.",
            503: "Login authorization failed — verify your credentials or re-login with Bandai ID.",
            701: "This Bandai Namco ID is already linked to another DB Legends account.",
            702: "Bandai Namco ID authorization code expired or invalid — try again.",
            703: "This account is already linked to a Bandai Namco ID.",
            903: "Previous login session is still closing on Bandai's server — wait a few seconds and retry.",
            1001: "Player already exists for this identity.",
            1002: "Capy CAPTCHA token expired or already used — solve a fresh puzzle.",
            1003: (
                "No Global DB Legends account found for this Bandai Namco ID (or the login code expired) — "
                "make sure Data Transfer Setup is completed in-game for the Global version."
            ),
            1006: (
                "Session key invalidated — this account was transferred to another device. "
                "Import it again after Bandai's 24-hour transfer cooldown."
            ),
            7001: "In-game name rejected by Bandai's word filter — try a different IGN.",
            11150: "Equipment inventory is full — sell unused Equipment or allow junk-equip selling to continue.",
            11151: "Mission progress upload was interrupted or mismatched — retry the stage.",
            13001: "Out of Energy (stopped safely with 0 CC spent).",
            15014: "Party rejected for this stage (character/restriction mismatch).",
            15015: "Duplicate character in party preset.",
            15016: "Selected fighter is not in that party preset.",
            15024: "Stage is locked — clear prerequisite chapters first.",
            16003: "Party update rejected (invalid or unowned character slot).",
            16109: "Invalid or unequipped Supporter for the selected party.",
            16110: "Support leader mismatch for the selected party — retry or re-sync account state.",
            17001: "Party preset slot rejected by Bandai (e.g. expired Legends Pass slot) — switch to Party 1–7.",
            30101: "Out of Energy (stopped safely with 0 CC spent).",
            30102: "Out of Energy (stopped safely with 0 CC spent).",
            30103: "Out of Energy (stopped safely with 0 CC spent).",
            32752: "Account version out of sync with the latest game update — retry or run `checkin` to refresh.",
            32753: "Game data version out of sync — retry or run `checkin` to refresh.",
        }
        if st in hints:
            return f"{hints[st]} (status={st})"
    return str(exc)


def _format_failed_summary(failed: list[dict[str, Any]]) -> str:
    """Format the first failed stage entry concisely for CLI/TUI receipts."""
    if not failed:
        return ""
    first = failed[0]
    sid = first.get("id")
    part = first.get("part")
    mode = first.get("mode")
    step = first.get("stage") or first.get("kind") or "battle"
    status = first.get("status")
    if part is not None and mode:
        loc = f"Part {part} {mode} ({sid})"
    elif first.get("group") is not None:
        loc = f"Event {first['group']} ({sid})"
    else:
        loc = f"Stage {sid}"
    extra = f" (+{len(failed) - 1} more)" if len(failed) > 1 else ""
    return f"{loc} · step={step} · status={status}{extra}"


def _confirm(prompt_text: str, *, default_no: bool = True) -> bool:
    suffix = " [y/N]: " if default_no else " [Y/n]: "
    try:
        ans = input(prompt_text + suffix).strip().lower()
    except (EOFError, KeyboardInterrupt):
        return False
    if not ans:
        return not default_no
    return ans in ("y", "yes")


def _fmt_delta(before: int | None, after: int | None, label: str = "") -> str:
    if before is None or after is None:
        return "-"
    diff = after - before
    sign = "+" if diff > 0 else ""
    if diff == 0:
        return f"{after:,}"
    color = "green" if diff > 0 else "yellow"
    tail = f" {label}" if label else ""
    return f"{after:,} [{color}]({sign}{diff:,}{tail})[/{color}]"


def render_status_card(st: dict[str, Any], *, out: Console = console) -> None:
    """Render a compact, readable account status card."""
    acc = st.get("account") or "-"
    ign = st.get("playerName") or "-"
    pid = st.get("playerId") or "-"
    zlv = st.get("zlv", 0)
    cc = st.get("cc", 0)
    zeni = st.get("zeni", 0)
    en = st.get("stamina", 0)
    max_en = st.get("maxStamina", 10)
    sub = st.get("subtank", 0)
    tix = st.get("skipTickets", 0)
    total = st.get("storyTotalMainStages", 0)
    pending = st.get("storyPendingStages", 0)
    done = max(0, total - pending)
    pct = (100.0 * done / total) if total else 0.0
    chars = st.get("ownedCharCount", 0)
    tut = st.get("tutorialFirst") or "-"
    party = [x for x in (st.get("partyMembers") or []) if x is not None and x >= 0]

    grid = Table.grid(padding=(0, 2))
    grid.add_column(style="bold cyan", justify="right")
    grid.add_column()
    grid.add_column(style="bold cyan", justify="right")
    grid.add_column()

    grid.add_row(
        "Player",
        f"[bold white]{ign}[/bold white] [dim](ID {pid})[/dim]",
        "Z Level",
        f"[bold yellow]{zlv}[/bold yellow]",
    )
    grid.add_row(
        "Chrono Crystals",
        f"[bold magenta]{cc:,}[/bold magenta]",
        "Zeni",
        f"{zeni:,}",
    )
    grid.add_row(
        "Energy",
        f"{en}/{max_en} [dim](tank {sub:,})[/dim]",
        "Skip Tickets",
        f"{tix:,}",
    )
    story_color = "green" if pending == 0 and total > 0 else "yellow"
    grid.add_row(
        "Story",
        f"[{story_color}]{done:,}/{total:,} ({pct:.1f}%)[/{story_color}] [dim]({pending} left)[/dim]",
        "Roster",
        f"{chars} chars  [dim]tutorial={tut}[/dim]",
    )
    grid.add_row(
        "Party 1",
        f"[dim]{party or 'none'}[/dim]",
        "Bandai ID",
        _fmt_bnid_status(st.get("bnidLinked"), st.get("authSource")),
    )
    plat_txt = platform_label(st.get("platform"))
    out.print(
        Panel(
            grid,
            title=f"[bold]FROWN[/bold] · [cyan]{acc}[/cyan] [dim]({plat_txt})[/dim]",
            border_style="bright_blue",
            box=box.ROUNDED,
            expand=False,
        )
    )


def render_accounts_table(
    accounts: list[AccountCredentials],
    *,
    active_name: str | None = None,
    out: Console = console,
) -> None:
    if not accounts:
        out.print("[yellow]No accounts saved yet.[/yellow] Use [bold]new <name>[/bold] or [bold]login <name>[/bold].")
        return
    tbl = Table(title="Saved Accounts", box=box.ROUNDED, header_style="bold cyan")
    tbl.add_column("", width=2, justify="center")
    tbl.add_column("Alias", style="bold white")
    tbl.add_column("IGN")
    tbl.add_column("Player ID", style="dim")
    tbl.add_column("OS", justify="center")
    tbl.add_column("Bandai ID", justify="center")
    tbl.add_column("Region", justify="center")
    tbl.add_column("GUID", style="dim")

    for a in accounts:
        mark = "[green]●[/green]" if a.name == active_name else ""
        os_badge = "[bright_cyan]iOS[/bright_cyan]" if a.platform == "ios" else "Android"
        tbl.add_row(
            mark,
            a.name,
            a.player_name or "-",
            a.player_id or "-",
            os_badge,
            _fmt_bnid_status(a.bnid_linked, a.auth_source, compact=True),
            a.region,
            a.guid,
        )
    out.print(tbl)


def render_help(*, out: Console = console) -> None:
    tbl = Table(title=f"FROWN v{__version__} Commands", box=box.ROUNDED, header_style="bold cyan")
    tbl.add_column("Command", style="bold white", no_wrap=True)
    tbl.add_column("Description")

    rows = [
        ("accounts", "List all saved accounts & Bandai ID link status"),
        ("use <name>", "Switch active account in this terminal"),
        ("logout", "Deselect the active account in this terminal"),
        ("new <name> [--platform android|ios] [--player-name IGN] [--farm]", "Create a fresh account (official Capy popup + auto tutorial)"),
        ("login <name> [--platform android|ios]", "Import an existing account via official Bandai Namco ID"),
        ("link", "Link the active account to a Bandai Namco ID"),
        ("unlink [--yes]", "Unlink Bandai Namco ID from the active account"),
        ("delete <name> [--yes]", "Remove a saved local account file (does not delete server data)"),
        ("status", "Show live ZLv, CC, EN, Tickets, Bandai ID, and Story progress"),
        ("story [--speed safe|fast|turbo] [--parts 1-5]", "Farm the entire story (auto-claims missions & Present Box)"),
        ("story resume [--speed fast] [--mode all|normal|hard]", "Farm only uncleared stages from where you left off"),
        ("events [list] [--zero-en] [--groups IDs] [--speed fast]", "Farm unlocked live Events (auto-skips Story-locked/restricted)"),
        ("claim [--permanent-only]", "Sweep all active unlocked missions (Story, Z, Events, Daily) + Present Box"),
        ("daily [--skip-stage ID] [--max-runs N] [--receipt FILE]", "Daily login, Stamps, Adventures, Claims, optional skip-farm"),
        ("checkin", "Run CheckNewDay (daily login reset & login day count)"),
        ("update [--check]", "Check GitHub Releases and update FROWN automatically"),
        ("check-version [--save] / set-version <N>", "Check or update API_VERSION after a game update"),
        ("tutorial [--player-name IGN]", "Complete or resume the fresh-account tutorial (0 CC)"),
        ("import-ecd <name> <file>", "Import a local ecd1bb8b... save file"),
        ("help / clear / exit", "Show help, clear screen, or exit shell"),
    ]
    for cmd, desc in rows:
        tbl.add_row(cmd, desc)
    out.print(tbl)
    out.print("[dim]Tip: run multiple terminals in parallel with `frown -a <alias> story resume --speed fast`[/dim]")


# --------------------------------------------------------------------------- interactive auth flows


def _obtain_capy_payload(capy_url: str, *, no_window: bool = False, explicit: str | None = None) -> str:
    if explicit:
        return explicit
    if not no_window and find_chromium_browser():
        console.print("[cyan]Opening Bandai's official Capy CAPTCHA window...[/cyan]")
        console.print("[dim]Solve the puzzle yourself and tap OK. The window closes automatically.[/dim]")
        try:
            return capture_capy_payload(capy_url)
        except BrowserAuthCancelled:
            raise
        except BrowserAuthError as exc:
            console.print(f"[yellow]Popup unavailable ({exc}); falling back to manual browser flow.[/yellow]")

    console.print("\n[bold]Official Capy CAPTCHA (Manual Fallback)[/bold]")
    console.print(f"1. Open: [link={capy_url}]{capy_url}[/link]")
    console.print("2. Before clicking OK, run this in DevTools Console:")
    console.print("   [dim]window.Unity = { call: (m) => { console.log('CAPY_PAYLOAD:', m); prompt('Copy:', m); } };[/dim]")
    console.print("3. Solve the puzzle yourself, click OK, and paste the payload below:\n")
    if not no_window:
        webbrowser.open(capy_url)
    return input("Capy payload: ").strip()


def _obtain_bnid_code(*, no_window: bool = False, explicit: str | None = None, purpose: str = "login") -> str:
    if explicit:
        return explicit
    url = build_bnid_login_url()
    if not no_window and find_chromium_browser():
        label = "Bandai Namco ID Login" if purpose == "login" else "Bandai Namco ID Link"
        console.print(f"[cyan]Opening official {label} window...[/cyan]")
        console.print("[dim]Sign in to your Bandai Namco ID. The window closes automatically once redirected.[/dim]")
        try:
            return capture_bnid_code(url)
        except BrowserAuthCancelled:
            raise
        except BrowserAuthError as exc:
            console.print(f"[yellow]Popup unavailable ({exc}); falling back to manual browser flow.[/yellow]")

    console.print("\n[bold]Official Bandai Namco ID (Manual Fallback)[/bold]")
    console.print(f"1. Open: [link={url}]{url}[/link]")
    console.print("2. Sign in; your browser will redirect to `https://dble.bn-ent.net/?code=...`.")
    console.print("3. Copy the full redirected URL (or just the `code`) and paste it below:\n")
    if not no_window:
        webbrowser.open(url)
    return input("Redirect URL or code: ").strip()


# --------------------------------------------------------------------------- core actions


class FrownController:
    """Executes FROWN commands for both one-liner CLI and interactive shell."""

    def __init__(self, *, accounts_dir: Path | None = None, active_account: str | None = None):
        self.accounts_dir = accounts_dir
        self.active_account = active_account

    def resolve_account(self, explicit: str | None = None) -> AccountCredentials:
        name = explicit or self.active_account
        if not name:
            accs = list_accounts(accounts_dir=self.accounts_dir)
            if len(accs) == 1:
                name = accs[0].name
                self.active_account = name
            elif not accs:
                raise ValueError("No accounts saved yet. Run `new <name>` or `login <name>` first.")
            else:
                avail = ", ".join(a.name for a in accs)
                raise ValueError(
                    f"No account selected. Run `use <name>` (or pass `-a <name>`). Saved: {avail}"
                )
        try:
            return load_account(name, accounts_dir=self.accounts_dir)
        except FileNotFoundError as exc:
            accs = list_accounts(accounts_dir=self.accounts_dir)
            avail = ", ".join(a.name for a in accs) if accs else "none"
            raise ValueError(f"Account {name!r} does not exist. Saved accounts: {avail}") from exc

    def _guard_new_alias(self, name: str, *, overwrite: bool = False) -> None:
        validate_account_name(name)
        if not overwrite and account_exists(name, accounts_dir=self.accounts_dir):
            raise ValueError(
                f"Account alias {name!r} already exists. Pick a different name or pass `--overwrite`."
            )

    def do_accounts(self) -> int:
        accs = list_accounts(accounts_dir=self.accounts_dir)
        render_accounts_table(accs, active_name=self.active_account)
        return 0

    def do_use(self, name: str, *, show_status: bool = True) -> int:
        creds = self.resolve_account(name)
        self.active_account = creds.name
        console.print(f"[green]Active account set to [bold]{creds.name}[/bold].[/green]")
        if show_status:
            return self.do_status(creds.name)
        return 0

    def do_logout(self) -> int:
        if not self.active_account:
            raise ValueError("No account is currently selected. Nothing to log out of.")
        prev = self.active_account
        self.active_account = None
        console.print(f"[yellow]Deselected account [bold]{prev}[/bold].[/yellow]")
        return 0

    def do_delete(self, name: str, *, yes: bool = False) -> int:
        creds = self.resolve_account(name)
        if creds.bnid_linked is False:
            console.print(
                f"[bold yellow]Warning:[/bold yellow] [bold]{creds.name}[/bold] is a Guest account (not linked to Bandai Namco ID). "
                "Deleting its local file permanently loses access to it!"
            )
        if not yes:
            if not _confirm(f"Delete local credentials for '{creds.name}' ({creds.player_name or 'no IGN'})?"):
                console.print("[dim]Cancelled.[/dim]")
                return 0
        delete_account(creds.name, accounts_dir=self.accounts_dir)
        if self.active_account == creds.name:
            self.active_account = None
        console.print(f"[green]Removed local account file for [bold]{creds.name}[/bold].[/green]")
        return 0

    def do_status(self, account: str | None = None, *, as_json: bool = False) -> int:
        creds = self.resolve_account(account)
        with console.status(f"[cyan]Connecting to {creds.name}...[/cyan]", spinner="dots"):
            with HeadlessRunner(creds, accounts_dir=self.accounts_dir) as runner:
                st = runner.get_status()
        if as_json:
            print(json.dumps(st, indent=2))
        else:
            render_status_card(st)
        return 0

    def do_checkin(self, account: str | None = None, *, as_json: bool = False) -> int:
        creds = self.resolve_account(account)
        with console.status(f"[cyan]Checking daily login for {creds.name}...[/cyan]", spinner="dots"):
            with HeadlessRunner(creds, accounts_dir=self.accounts_dir) as runner:
                info = runner.api.check_new_day_info()
        if as_json:
            print(json.dumps(info, indent=2))
        else:
            nd = "[green]YES (daily reset triggered)[/green]" if info.get("newDay") else "[dim]Already checked in today[/dim]"
            console.print(
                Panel(
                    f"New Day: {nd}\n"
                    f"Total Logins: [bold]{info.get('totalLoginCount', 0)}[/bold]  ·  "
                    f"Streak: [bold]{info.get('continuousLoginCount', 0)}[/bold]",
                    title=f"Daily Login · {creds.name}",
                    border_style="cyan",
                    box=box.ROUNDED,
                    expand=False,
                )
            )
        return 0

    def do_new(
        self,
        name: str,
        *,
        player_name: str = "FrownBot",
        lang: str = "EN",
        platform: str = "android",
        skip_tutorial: bool = False,
        farm_after: bool = False,
        speed: str = "fast",
        no_window: bool = False,
        capy_payload: str | None = None,
        overwrite: bool = False,
    ) -> int:
        self._guard_new_alias(name, overwrite=overwrite)
        plat = normalize_platform(platform)
        clean_ign = (player_name or "FrownBot").strip()
        if not clean_ign:
            raise ValueError("--player-name cannot be empty.")
        if len(clean_ign) > 10:
            console.print(f"[yellow]Note: IGN truncated to 10 chars -> {clean_ign[:10]!r}[/yellow]")
            clean_ign = clean_ign[:10]
        if farm_after and skip_tutorial:
            raise ValueError("Cannot combine `--farm` with `--skip-tutorial` (tutorial must finish before Story Farm).")

        ident = generate_fresh_identity(name, lang=lang.lower(), platform=plat)
        console.print(f"[dim]Generated fresh GUID ({platform_label(plat)}): {ident['guid']}[/dim]")
        raw_capy = _obtain_capy_payload(ident["capy_url"], no_window=no_window, explicit=capy_payload)
        with console.status("[cyan]Creating account on Bandai servers...[/cyan]", spinner="dots"):
            creds, api = create_account_from_capy(
                name,
                ident["guid"],
                ident["key"],
                raw_capy,
                platform=plat,
                platform_user_id=ident["platform_user_id"],
                lang=lang.upper(),
                accounts_dir=self.accounts_dir,
            )
        self.active_account = creds.name
        console.print(
            f"[green]Account created![/green] alias=[bold]{creds.name}[/bold] "
            f"os={platform_label(creds.platform)} uid={creds.uid} region={creds.region}"
        )
        try:
            if not skip_tutorial:
                with console.status("[cyan]Completing tutorial headlessly (0 CC spent)...[/cyan]", spinner="dots"):
                    tut = complete_tutorial(api, player_name=clean_ign)
                home = tut.get("home") or {}
                if home:
                    creds.player_id = home.get("playerId") or creds.player_id
                    creds.player_name = home.get("playerName") or creds.player_name
                    save_account(creds, accounts_dir=self.accounts_dir)
                console.print(
                    f"[green]Tutorial complete![/green] IGN=[bold]{creds.player_name or clean_ign}[/bold] "
                    f"ID={creds.player_id} (steps: {len(tut.get('steps', []))})"
                )
        finally:
            api.close()

        if farm_after:
            return self.do_story(creds.name, incomplete=True, speed=speed)
        return self.do_status(creds.name)

    def do_login(
        self,
        name: str,
        *,
        platform: str = "android",
        no_window: bool = False,
        code: str | None = None,
        overwrite: bool = False,
        yes: bool = False,
    ) -> int:
        self._guard_new_alias(name, overwrite=overwrite)
        plat = normalize_platform(platform)
        plat_name = platform_label(plat)
        if not yes and not code:
            warn_lines = [
                f"[bold]Transferring an existing account ({plat_name})[/bold]",
                "• Logging in via Bandai Namco ID moves the save to this PC — your phone will be logged out (CR901006).",
                "• Bandai's 24-hour transfer cooldown will start before you can transfer back to your phone.",
                f"• Selected OS is [bold]{plat_name}[/bold]. If this does not match your phone's OS, your Chrono Crystals will reset to 0.",
            ]
            if plat == "ios":
                warn_lines.append("• [bold yellow]Global iOS support is in beta[/bold yellow] — test on a throwaway account first.")
            console.print(Panel("\n".join(warn_lines), border_style="yellow", box=box.ROUNDED, expand=False))
            if not _confirm("Continue to Bandai Namco ID login?"):
                console.print("[dim]Cancelled.[/dim]")
                return 0
        raw_code = _obtain_bnid_code(no_window=no_window, explicit=code, purpose="login")
        with console.status("[cyan]Transferring account via Bandai Namco ID...[/cyan]", spinner="dots"):
            creds = import_bnid_account(name, raw_code, platform=plat, accounts_dir=self.accounts_dir)
        self.active_account = creds.name
        console.print(
            f"[green]Logged in & saved[/green] [bold]{creds.name}[/bold] "
            f"(IGN={creds.player_name or '-'}, ID={creds.player_id or '-'}, "
            f"OS={platform_label(creds.platform)}, region={creds.region}, Bandai ID linked)"
        )
        return self.do_status(creds.name)

    def do_link(
        self,
        account: str | None = None,
        *,
        no_window: bool = False,
        code: str | None = None,
        rom_region: int = ROM_REGION_WW,
        force: bool = False,
    ) -> int:
        creds = self.resolve_account(account)
        if creds.bnid_linked is True and not force:
            raise ValueError(
                f"Account {creds.name!r} is already linked to a Bandai Namco ID. Run `unlink` first (or pass `--force`)."
            )
        raw_code = _obtain_bnid_code(no_window=no_window, explicit=code, purpose="link")
        with console.status(f"[cyan]Linking {creds.name} to Bandai Namco ID...[/cyan]", spinner="dots"):
            with HeadlessRunner(creds, accounts_dir=self.accounts_dir) as runner:
                res = link_bnid_account(runner.api, raw_code, rom_region=rom_region)
        if res.get("ok"):
            creds.bnid_linked = True
            save_account(creds, accounts_dir=self.accounts_dir)
            console.print(f"[green]Successfully linked [bold]{creds.name}[/bold] to Bandai Namco ID![/green]")
            return 0
        console.print(f"[red]Link failed: {res}[/red]")
        return 1

    def do_unlink(
        self,
        account: str | None = None,
        *,
        rom_region: int = ROM_REGION_WW,
        yes: bool = False,
        force: bool = False,
    ) -> int:
        creds = self.resolve_account(account)
        if creds.bnid_linked is False and not force:
            raise ValueError(
                f"Account {creds.name!r} is not linked to a Bandai Namco ID (nothing to unlink). Pass `--force` to send UnregisterBnId anyway."
            )
        if not yes:
            if not _confirm(
                f"Unlink Bandai Namco ID from '{creds.name}' ({creds.player_name or 'no IGN'})? "
                "Local credentials in accounts/ will remain."
            ):
                console.print("[dim]Cancelled.[/dim]")
                return 0
        with console.status(f"[cyan]Unlinking Bandai Namco ID from {creds.name}...[/cyan]", spinner="dots"):
            try:
                with HeadlessRunner(creds, accounts_dir=self.accounts_dir) as runner:
                    res = unlink_bnid_account(runner.api, rom_region=rom_region)
            except CodebookError as exc:
                if exc.status == 1003 and exc.cmd_id == CMD_UNREGISTER_BN_ID:
                    creds.bnid_linked = False
                    save_account(creds, accounts_dir=self.accounts_dir)
                    console.print(
                        f"[yellow]No Bandai Namco ID link found on [bold]{creds.name}[/bold] "
                        "(already unlinked or never linked). Updated local status to Guest.[/yellow]"
                    )
                    return 0
                raise
        if res.get("ok"):
            creds.bnid_linked = False
            save_account(creds, accounts_dir=self.accounts_dir)
            console.print(f"[green]Successfully unlinked Bandai Namco ID from [bold]{creds.name}[/bold].[/green]")
            return 0
        console.print(f"[red]Unlink failed: {res}[/red]")
        return 1

    def do_import_ecd(self, name: str, file_path: str, *, platform: str = "android", overwrite: bool = False) -> int:
        self._guard_new_alias(name, overwrite=overwrite)
        plat = normalize_platform(platform)
        p = Path(file_path)
        if not p.is_file():
            raise ValueError(f"Save file not found: {file_path}")
        creds = import_ecd_file(name, p, platform=plat, accounts_dir=self.accounts_dir)
        self.active_account = creds.name
        console.print(
            f"[green]Imported[/green] [bold]{creds.name}[/bold] "
            f"(IGN={creds.player_name or '-'}, ID={creds.player_id or '-'}, OS={platform_label(creds.platform)})"
        )
        return 0

    def do_add(
        self,
        name: str,
        guid: str,
        key: str,
        *,
        region: str = "EU",
        lang: str = "EN",
        platform: str = "android",
        player_name: str = "",
        overwrite: bool = False,
    ) -> int:
        self._guard_new_alias(name, overwrite=overwrite)
        plat = normalize_platform(platform)
        clean_guid = validate_uuid_str(guid, "guid")
        clean_key = validate_uuid_str(key, "key")
        creds = AccountCredentials(
            name=name,
            guid=clean_guid,
            key=clean_key,
            region=region,
            lang=lang,
            platform=plat,
            player_name=player_name,
            bnid_linked=None,
            auth_source="manual",
        )
        p = save_account(creds, accounts_dir=self.accounts_dir)
        self.active_account = creds.name
        console.print(f"[green]Saved[/green] [bold]{creds.name}[/bold] ({platform_label(plat)}) -> {p}")
        return 0

    def do_tutorial(self, account: str | None = None, *, player_name: str = "FrownBot") -> int:
        creds = self.resolve_account(account)
        with console.status(f"[cyan]Running tutorial on {creds.name} (0 CC)...[/cyan]", spinner="dots"):
            with HeadlessRunner(creds, accounts_dir=self.accounts_dir) as runner:
                res = complete_tutorial(runner.api, player_name=player_name)
                home = res.get("home") or {}
                if home:
                    creds.player_id = home.get("playerId") or creds.player_id
                    creds.player_name = home.get("playerName") or creds.player_name
                    save_account(creds, accounts_dir=self.accounts_dir)
        if res.get("status") == "already_complete":
            console.print(f"[dim]Tutorial is already complete on [bold]{creds.name}[/bold] (tutorial_first={res.get('tutorial_first')}).[/dim]")
        else:
            console.print(
                f"[green]Tutorial status: {res.get('status')}[/green] · steps={len(res.get('steps', []))} · "
                f"IGN=[bold]{creds.player_name or player_name}[/bold]"
            )
        return 0

    def do_claim(
        self,
        account: str | None = None,
        *,
        all_missions: bool = True,
        permanent_only: bool = False,
        as_json: bool = False,
    ) -> int:
        creds = self.resolve_account(account)
        perm = bool(permanent_only) or (not all_missions)
        with console.status(f"[cyan]Sweeping rewards on {creds.name}...[/cyan]", spinner="dots"):
            with HeadlessRunner(creds, accounts_dir=self.accounts_dir) as runner:
                before = runner.get_status()
                res = runner.claim_all_rewards(permanent_only=perm, include_daily=not perm, include_events=not perm)
                after = runner.get_status()

        if as_json:
            print(json.dumps({"claim": res, "before": before, "after": after}, indent=2))
            return 0

        tbl = Table.grid(padding=(0, 2))
        tbl.add_column(style="bold cyan", justify="right")
        tbl.add_column()
        tbl.add_row("Z Level", _fmt_delta(before.get("zlv"), after.get("zlv")))
        tbl.add_row("Chrono Crystals", _fmt_delta(before.get("cc"), after.get("cc"), "CC"))
        tbl.add_row("Zeni", _fmt_delta(before.get("zeni"), after.get("zeni")))
        tbl.add_row("Skip Tickets", _fmt_delta(before.get("skipTickets"), after.get("skipTickets")))
        missions_map = res.get("missions") or {}
        banners_map = res.get("event_banners") or res.get("permanent_event_banners") or {}
        m_hits = sum(1 for v in list(missions_map.values()) + list(banners_map.values()) if isinstance(v, int) and v > 85)
        pres = res.get("presents") or {}
        tbl.add_row(
            "Swept",
            f"mission buckets={m_hits} · "
            f"presents={pres.get('claimed', 0)} ({pres.get('batches', 0)} batches)",
        )
        console.print(
            Panel(
                tbl,
                title=f"[bold green]Rewards Claimed[/bold green] · {creds.name}",
                border_style="green",
                box=box.ROUNDED,
                expand=False,
            )
        )
        return 0

    def do_story(
        self,
        account: str | None = None,
        *,
        incomplete: bool = False,
        speed: str = "fast",
        parts: str | None = None,
        mode: str = "all",
        max_stages: int | None = None,
        auto_claim: bool = True,
        auto_sell_junk_equip: bool = False,
        as_json: bool = False,
    ) -> int:
        creds = self.resolve_account(account)
        part_set = _parse_parts(parts)
        if max_stages is not None and max_stages < 1:
            raise ValueError(f"--max-stages must be >= 1, got {max_stages}")
        inc_norm = mode in ("all", "normal")
        inc_hard = mode in ("all", "hard")

        with HeadlessRunner(creds, accounts_dir=self.accounts_dir) as runner:
            with console.status(f"[cyan]Loading live state for {creds.name}...[/cyan]", spinner="dots"):
                before = runner.get_status()
            try:
                tf = int(str(before.get("tutorialFirst") or "0").strip())
            except ValueError:
                tf = 0
            if tf < 18:
                raise ValueError(
                    f"Account {creds.name!r} hasn't completed the tutorial yet (tutorial_first={tf}). Run `tutorial` first."
                )

            if as_json:
                res = runner.farm_story(
                    only_incomplete=incomplete,
                    parts=part_set,
                    include_normal=inc_norm,
                    include_hard=inc_hard,
                    speed=speed,
                    auto_claim=auto_claim,
                    auto_sell_junk_equip=auto_sell_junk_equip,
                    max_stages=max_stages,
                )
                print(json.dumps(res, indent=2))
                return 0 if not res.get("failed") else 2

            label_mode = "incomplete only" if incomplete else "full story"
            console.print(
                f"[bold cyan]Starting Story Farm[/bold cyan] · account=[bold]{creds.name}[/bold] · "
                f"scope={label_mode} · speed=[yellow]{speed}[/yellow] · auto-claim={'on' if auto_claim else 'off'}"
            )

            with Progress(
                SpinnerColumn(),
                TextColumn("[bold blue]{task.fields[stage]:<22}"),
                BarColumn(bar_width=28),
                MofNCompleteColumn(),
                TaskProgressColumn(),
                TimeElapsedColumn(),
                TextColumn("ETA"),
                TimeRemainingColumn(),
                TextColumn("[dim]{task.fields[meta]}[/dim]"),
                console=console,
                transient=False,
            ) as progress:
                task_id = progress.add_task("story", total=None, stage="Preparing...", meta="")

                def _on_prog(ev: dict[str, Any]) -> None:
                    total = int(ev.get("total") or 0)
                    idx = int(ev.get("idx") or 0)
                    sid = int(ev.get("id") or 0)
                    stg_lbl = format_stage_label(sid, ev.get("part"), str(ev.get("mode") or "NORMAL"))
                    sweeps = int(ev.get("claim_sweeps") or 0)
                    fails = int(ev.get("failed") or 0)
                    spd_s = ev.get("elapsed_s")
                    spd_txt = f"{spd_s:.2f}s" if isinstance(spd_s, (int, float)) else ""
                    meta = f"{spd_txt} · sweeps={sweeps}" + (f" · fail={fails}" if fails else "")
                    progress.update(task_id, total=total or None, completed=idx, stage=stg_lbl, meta=meta)

                def _on_eq_full(info: dict[str, Any]) -> bool:
                    if not sys.stdin.isatty():
                        return False
                    progress.stop()
                    try:
                        console.print(
                            f"\n[bold yellow]Equipment inventory is full ({info['totalEquips']} items, status=11150).[/bold yellow]\n"
                            "[dim]Only unlocked, unequipped, un-upgraded green-slot-1 drops are sold — "
                            "locked, equipped, upgraded, yellow/red slot-1, and special equips are never touched.[/dim]"
                        )
                        return _confirm(
                            f"Sell {info['sellCount']} untouched green-slot-1 junk equips (of {info['junkCount']} found) and continue?"
                        )
                    finally:
                        progress.start()

                res = runner.farm_story(
                    only_incomplete=incomplete,
                    parts=part_set,
                    include_normal=inc_norm,
                    include_hard=inc_hard,
                    speed=speed,
                    auto_claim=auto_claim,
                    auto_sell_junk_equip=auto_sell_junk_equip,
                    on_equipment_full=_on_eq_full,
                    max_stages=max_stages,
                    on_progress=_on_prog,
                )
                if res.get("pending_count", 0) == 0:
                    progress.update(task_id, total=1, completed=1, stage="Already up to date!", meta="")

            after = runner.get_status()

        # Compact completion receipt
        st_name = res.get("status", "ok")
        border = "green" if st_name in ("ok", "up_to_date") and not res.get("failed") else "yellow"
        tbl = Table.grid(padding=(0, 2))
        tbl.add_column(style="bold cyan", justify="right")
        tbl.add_column()
        tbl.add_row("Result", f"[bold]{st_name}[/bold]  ({res.get('cleared', 0)}/{res.get('pending_count', 0)} cleared, {len(res.get('failed') or [])} failed)")
        if res.get("equips_sold"):
            tbl.add_row("Equips Sold", f"{res['equips_sold']} junk (green slot-1)")
        if st_name == "equipment_full":
            reason = res.get("equipment_full_reason")
            note = (
                "Stopped cleanly: Equipment box full (11150) — no safe green-slot-1 junk found. Free space in-game and resume."
                if reason == "no_safe_junk"
                else "Stopped cleanly: Equipment box full (11150) — no equipment sold."
            )
            tbl.add_row("Note", f"[yellow]{note}[/yellow]")
        elif st_name == "stamina_empty":
            tbl.add_row("Note", "[yellow]Stopped cleanly: Out of Energy (0 CC spent).[/yellow]")
        tbl.add_row("Elapsed", f"{res.get('elapsed_s', 0):.1f}s · auto-claim sweeps={res.get('claim_sweeps', 0)}")
        tbl.add_row("Z Level", _fmt_delta(before.get("zlv"), after.get("zlv")))
        tbl.add_row("Chrono Crystals", _fmt_delta(before.get("cc"), after.get("cc"), "CC"))
        tbl.add_row("Zeni", _fmt_delta(before.get("zeni"), after.get("zeni")))
        tbl.add_row("Skip Tickets", _fmt_delta(before.get("skipTickets"), after.get("skipTickets")))
        tbl.add_row(
            "Story Total",
            f"{after.get('storyTotalMainStages', 0) - after.get('storyPendingStages', 0)}/{after.get('storyTotalMainStages', 0)} "
            f"[dim]({after.get('storyPendingStages', 0)} pending)[/dim]",
        )
        console.print(
            Panel(
                tbl,
                title=f"[bold]Story Farm Receipt[/bold] · {creds.name}",
                border_style=border,
                box=box.ROUNDED,
                expand=False,
            )
        )
        if res.get("failed"):
            console.print(f"[yellow]Failed stages ({len(res['failed'])}):[/yellow] {res['failed'][:5]}")
        return 0 if not res.get("failed") else 2

    def do_events(
        self,
        account: str | None = None,
        *,
        action: str = "farm",
        only_incomplete: bool = True,
        zero_en_only: bool = False,
        groups: str | None = None,
        speed: str = "fast",
        max_stages: int | None = None,
        auto_claim: bool = True,
        auto_sell_junk_equip: bool = False,
        as_json: bool = False,
    ) -> int:
        creds = self.resolve_account(account)
        group_set: set[int] | None = None
        if groups:
            try:
                group_set = {int(x.strip()) for x in groups.split(",") if x.strip()}
            except ValueError as exc:
                raise ValueError(f"Invalid --groups list {groups!r}: expected comma-separated integers") from exc
        if max_stages is not None and max_stages < 1:
            raise ValueError(f"--max-stages must be >= 1, got {max_stages}")

        with HeadlessRunner(creds, accounts_dir=self.accounts_dir) as runner:
            with console.status(f"[cyan]Loading live events for {creds.name}...[/cyan]", spinner="dots"):
                before = runner.get_status()
                try:
                    tf = int(str(before.get("tutorialFirst") or "0").strip())
                except ValueError:
                    tf = 0
                if tf < 18:
                    raise ValueError(
                        f"Account {creds.name!r} hasn't completed the tutorial yet (tutorial_first={tf}). Run `tutorial` first."
                    )

                if action == "list":
                    disc = runner.discover_live_events(
                        only_incomplete=only_incomplete,
                        zero_en_only=zero_en_only,
                        group_ids=group_set,
                    )
                    if as_json:
                        print(json.dumps(disc, indent=2))
                        return 0
                    tbl = Table(title=f"Live Events · {creds.name}", box=box.ROUNDED, header_style="bold cyan")
                    tbl.add_column("Group", style="bold white")
                    tbl.add_column("Stages", justify="right")
                    tbl.add_column("EN", justify="center")
                    tbl.add_column("Status")
                    for g in disc["groups"]:
                        en_txt = "/".join(str(x) for x in g["stamina"]) if g["stamina"] else "0"
                        if not g["unlocked"]:
                            st_txt = f"[yellow]Locked ({g['lockedReason']})[/yellow]"
                        elif g["pending"] == 0:
                            st_txt = "[green]All Clear[/green]"
                        elif g["hasRosterRestriction"]:
                            st_txt = f"[cyan]{g['pending']} left (unit-restricted)[/cyan]"
                        else:
                            st_txt = f"[green]{g['pending']} unlocked[/green]"
                        tbl.add_row(g["label"], f"{g['cleared']}/{g['total']}", en_txt, st_txt)
                    console.print(tbl)
                    console.print(
                        f"[dim]Playable pending stages: {len(disc['playable'])} · "
                        f"Locked behind Main Story: {len(disc['lockedByStory'])}[/dim]"
                    )
                    return 0

            if as_json:
                res = runner.farm_events(
                    only_incomplete=only_incomplete,
                    zero_en_only=zero_en_only,
                    group_ids=group_set,
                    speed=speed,
                    auto_claim=auto_claim,
                    auto_sell_junk_equip=auto_sell_junk_equip,
                    max_stages=max_stages,
                )
                print(json.dumps(res, indent=2))
                return 0 if not res.get("failed") else 2

            console.print(
                f"[bold cyan]Starting Event Farm[/bold cyan] · account=[bold]{creds.name}[/bold] · "
                f"zero-EN={'yes' if zero_en_only else 'no'} · speed=[yellow]{speed}[/yellow]"
            )
            with Progress(
                SpinnerColumn(),
                TextColumn("[bold blue]{task.fields[stage]:<24}"),
                BarColumn(bar_width=24),
                MofNCompleteColumn(),
                TaskProgressColumn(),
                TimeElapsedColumn(),
                TextColumn("[dim]{task.fields[meta]}[/dim]"),
                console=console,
            ) as progress:
                tid = progress.add_task("events", total=None, stage="Discovering live events...", meta="")

                def _on_prog(ev: dict[str, Any]) -> None:
                    tot = int(ev.get("total") or 0)
                    idx = int(ev.get("idx") or 0)
                    lbl = str(ev.get("label") or f"Event {ev.get('group')}")
                    meta = f"cleared={ev.get('cleared', 0)} · skipped={ev.get('skipped_restricted', 0)} · sweeps={ev.get('claim_sweeps', 0)}"
                    progress.update(tid, total=tot or None, completed=idx, stage=lbl[:24], meta=meta)

                def _on_eq_full(info: dict[str, Any]) -> bool:
                    if not sys.stdin.isatty():
                        return False
                    progress.stop()
                    try:
                        console.print(
                            f"\n[bold yellow]Equipment inventory is full ({info['totalEquips']} items, status=11150).[/bold yellow]\n"
                            "[dim]Only unlocked, unequipped, un-upgraded green-slot-1 drops are sold — "
                            "locked, equipped, upgraded, yellow/red slot-1, and special equips are never touched.[/dim]"
                        )
                        return _confirm(
                            f"Sell {info['sellCount']} untouched green-slot-1 junk equips (of {info['junkCount']} found) and continue?"
                        )
                    finally:
                        progress.start()

                res = runner.farm_events(
                    only_incomplete=only_incomplete,
                    zero_en_only=zero_en_only,
                    group_ids=group_set,
                    speed=speed,
                    auto_claim=auto_claim,
                    auto_sell_junk_equip=auto_sell_junk_equip,
                    on_equipment_full=_on_eq_full,
                    max_stages=max_stages,
                    on_progress=_on_prog,
                )
                if res.get("pending_count", 0) == 0:
                    progress.update(tid, total=1, completed=1, stage="No unlocked events left!", meta="")

            after = runner.get_status()

        st_name = res.get("status", "ok")
        tbl = Table.grid(padding=(0, 2))
        tbl.add_column(style="bold cyan", justify="right")
        tbl.add_column()
        tbl.add_row(
            "Result",
            f"[bold]{st_name}[/bold]  ({res.get('cleared', 0)} cleared, "
            f"{res.get('skipped_restricted', 0)} restricted/skipped, {len(res.get('failed') or [])} failed)",
        )
        if res.get("failed"):
            tbl.add_row("First Failure", f"[yellow]{_format_failed_summary(res['failed'])}[/yellow]")
        if res.get("equips_sold"):
            tbl.add_row("Equips Sold", f"{res['equips_sold']} junk (green slot-1)")
        if st_name == "equipment_full":
            reason = res.get("equipment_full_reason")
            note = (
                "Stopped cleanly: Equipment box full (11150) — no safe green-slot-1 junk found. Free space in-game and resume."
                if reason == "no_safe_junk"
                else "Stopped cleanly: Equipment box full (11150) — no equipment sold."
            )
            tbl.add_row("Note", f"[yellow]{note}[/yellow]")
        elif st_name == "stamina_empty":
            tbl.add_row("Note", "[yellow]Stopped cleanly: Out of Energy (0 CC spent).[/yellow]")
        if res.get("locked_by_story_count"):
            tbl.add_row("Story-Locked", f"[yellow]{res['locked_by_story_count']} stage(s) need more Main Story progress[/yellow]")
        tbl.add_row("Elapsed", f"{res.get('elapsed_s', 0):.1f}s · claim sweeps={res.get('claim_sweeps', 0)}")
        tbl.add_row("Z Level", _fmt_delta(before.get("zlv"), after.get("zlv")))
        tbl.add_row("Chrono Crystals", _fmt_delta(before.get("cc"), after.get("cc"), "CC"))
        tbl.add_row("Zeni", _fmt_delta(before.get("zeni"), after.get("zeni")))
        tbl.add_row("Skip Tickets", _fmt_delta(before.get("skipTickets"), after.get("skipTickets")))
        ok = not res.get("failed") and st_name in ("ok", "up_to_date")
        console.print(
            Panel(
                tbl,
                title=f"[bold]Event Farm Receipt[/bold] · {creds.name}",
                border_style="green" if ok else "yellow",
                box=box.ROUNDED,
                expand=False,
            )
        )
        return 0 if not res.get("failed") else 2

    def do_daily(
        self,
        account: str | None = None,
        *,
        include_daily_missions: bool = True,
        skip_stage: int | None = None,
        max_runs: int = 10,
        skip_batch: int = 1,
        en_floor: int = 0,
        ticket_floor: int = 50,
        receipt_path: str | None = None,
        as_json: bool = False,
    ) -> int:
        creds = self.resolve_account(account)
        if skip_stage is not None and skip_stage < 1:
            raise ValueError(f"--skip-stage must be a positive storyId, got {skip_stage}")
        if max_runs < 1:
            raise ValueError(f"--max-runs must be >= 1, got {max_runs}")
        if skip_batch < 1 or skip_batch > 10:
            raise ValueError(f"--skip-batch must be 1..10, got {skip_batch}")
        if en_floor < 0 or ticket_floor < 0:
            raise ValueError("--en-floor and --ticket-floor must be >= 0")

        with HeadlessRunner(creds, accounts_dir=self.accounts_dir) as runner:
            with console.status(f"[cyan]Running daily routine on {creds.name}...[/cyan]", spinner="dots"):
                pre = runner.get_status()
                try:
                    tf = int(str(pre.get("tutorialFirst") or "0").strip())
                except ValueError:
                    tf = 0
                if tf < 18:
                    raise ValueError(
                        f"Account {creds.name!r} hasn't completed the tutorial yet (tutorial_first={tf}). Run `tutorial` first."
                    )
                res = runner.run_daily(
                    include_daily_missions=include_daily_missions,
                    skip_stage=skip_stage,
                    max_runs=max_runs,
                    skip_batch=skip_batch,
                    en_floor=en_floor,
                    ticket_floor=ticket_floor,
                )

        if receipt_path:
            rp = Path(receipt_path)
            rp.parent.mkdir(parents=True, exist_ok=True)
            rp.write_text(json.dumps(res, indent=2), encoding="utf-8")

        if as_json:
            print(json.dumps(res, indent=2))
            return 0

        before = res["before"]
        after = res["after"]
        ck = res["checkin"]
        stmp = res["stamps"]
        adv = res["adventures"]
        pres = (res.get("claim") or {}).get("presents") or {}

        tbl = Table.grid(padding=(0, 2))
        tbl.add_column(style="bold cyan", justify="right")
        tbl.add_column()
        nd_txt = "[green]New day![/green]" if ck.get("newDay") else "Already checked in"
        tbl.add_row(
            "Daily Login",
            f"{nd_txt} · total={ck.get('totalLoginCount', 0)} · streak={ck.get('continuousLoginCount', 0)}",
        )
        tbl.add_row("Stamps", f"claimed={stmp.get('claimed', 0)} (active groups={stmp.get('groups', 0)})")
        tbl.add_row("Adventures", f"completed={adv.get('completed', 0)}/{adv.get('ready', 0)} ready")
        tbl.add_row("Present Box", f"received={pres.get('claimed', 0)} ({pres.get('batches', 0)} batches)")
        if res.get("skipFarm"):
            sf = res["skipFarm"]
            tbl.add_row(
                "Skip Farm",
                f"stage={sf['storyId']} · runs={sf['runs']} · tickets={sf['ticketsUsed']} · stop={sf['stopReason']}",
            )
        tbl.add_row("Z Level", _fmt_delta(before.get("zlv"), after.get("zlv")))
        tbl.add_row("Chrono Crystals", _fmt_delta(before.get("cc"), after.get("cc"), "CC"))
        tbl.add_row("Zeni", _fmt_delta(before.get("zeni"), after.get("zeni")))
        tbl.add_row("Skip Tickets", _fmt_delta(before.get("skipTickets"), after.get("skipTickets")))
        tbl.add_row(
            "Energy",
            f"{after.get('stamina', 0)}/{after.get('maxStamina', 10)} [dim](tank {after.get('subtank', 0):,})[/dim]",
        )
        tbl.add_row("Elapsed", f"{res.get('elapsed_s', 0):.1f}s")
        console.print(
            Panel(
                tbl,
                title=f"[bold green]Daily Routine Complete[/bold green] · {creds.name}",
                border_style="green",
                box=box.ROUNDED,
                expand=False,
            )
        )
        if receipt_path:
            console.print(f"[dim]Receipt written -> {receipt_path}[/dim]")
        return 0

    def do_update(self, *, check_only: bool = False, as_json: bool = False) -> int:
        from frown.updater import check_and_apply_update

        if not as_json:
            with console.status(
                f"[cyan]Checking GitHub Releases (current: v{__version__})...[/cyan]",
                spinner="dots",
            ):
                res = check_and_apply_update(
                    force_check=True,
                    check_only=check_only,
                    accounts_dir=self.accounts_dir,
                )
        else:
            res = check_and_apply_update(
                force_check=True,
                check_only=check_only,
                accounts_dir=self.accounts_dir,
            )

        if as_json:
            print(
                json.dumps(
                    {
                        "status": res.status,
                        "currentVersion": res.current_version,
                        "targetVersion": res.target_version,
                        "mode": res.mode,
                        "message": res.message,
                    },
                    indent=2,
                )
            )
            return 0 if res.status in ("up_to_date", "updated", "notice", "skipped") else 1

        if res.status == "updated":
            console.print(f"[bold green]✓ {res.message}[/bold green]")
            return 0
        if res.status == "up_to_date":
            console.print(f"[green]{res.message}[/green]")
            return 0
        if res.status in ("notice", "rolled_back"):
            console.print(f"[yellow]{res.message}[/yellow]")
            return 0
        console.print(f"[red]Update check failed:[/red] {res.message}")
        return 1

    def do_check_version(
        self,
        account: str | None = None,
        *,
        save: bool = False,
        max_ahead: int = 10,
        as_json: bool = False,
    ) -> int:
        creds = self.resolve_account(account)
        cur = get_configured_api_version()
        with console.status(f"[cyan]Checking API_VERSION ({cur}) against Bandai LoginServer...[/cyan]", spinner="dots"):
            res = LoginApiClient.probe_api_version(
                creds.guid,
                creds.key,
                region=creds.region,
                lang=creds.lang,
                start_version=cur,
                max_ahead=max_ahead,
            )
        if res.get("ok") and res.get("changed") and save:
            p = save_api_version(int(res["detected"]))
            res["savedTo"] = str(p)

        if as_json:
            print(json.dumps(res, indent=2))
            return 0 if res.get("ok") else 1

        if res.get("ok") and not res.get("changed"):
            console.print(f"[green]API_VERSION={res['detected']} is current and accepted by Bandai servers.[/green]")
            return 0
        if res.get("ok") and res.get("changed"):
            msg = f"[yellow]Server updated! Detected new API_VERSION={res['detected']} (was {cur}).[/yellow]"
            if save:
                msg += f" [green]Saved to {res.get('savedTo')}.[/green]"
            else:
                msg += f" Run [bold]set-version {res['detected']}[/bold] (or `check-version --save`) to persist."
            console.print(msg)
            return 0
        console.print(
            f"[red]API_VERSION={cur} rejected and no match found up to {cur + max_ahead}.[/red] "
            "Check the new game update and set manually with `set-version <N>`."
        )
        return 1

    def do_set_version(self, version: int) -> int:
        if version < 1:
            raise ValueError(f"API version must be >= 1, got {version}")
        p = save_api_version(version)
        console.print(f"[green]Saved API_VERSION=[bold]{version}[/bold] -> {p}[/green]")
        return 0

    def do_sync_masters(
        self,
        account: str | None = None,
        *,
        force: bool = False,
        as_json: bool = False,
    ) -> int:
        creds = self.resolve_account(account)
        with console.status("[cyan]Syncing live master tables from Bandai CDN...[/cyan]", spinner="dots"):
            with HeadlessRunner(creds, accounts_dir=self.accounts_dir) as runner:
                res = runner.sync_master_data(force=force)
        if as_json:
            print(json.dumps(res, indent=2))
            return 0 if res.get("ok") else 1
        if res.get("ok"):
            if res.get("updated"):
                grps = ", ".join(res.get("updatedGroups") or [])
                cnts = res.get("counts") or {}
                console.print(
                    f"[green]Synced master v{res.get('masterVersion')}[/green] ({grps}) · "
                    f"stories={cnts.get('story_master', '-')} · events={cnts.get('story_event', '-')} · "
                    f"chars={cnts.get('characters', '-')}"
                )
            else:
                console.print(f"[green]Master data is already up to date[/green] (v{res.get('masterVersion')}).")
            return 0
        console.print(f"[red]Master sync failed: {res}[/red]")
        return 1


# --------------------------------------------------------------------------- argument parsing


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="frown",
        description="FROWN — Pure-Python headless CLI & interactive shell for Dragon Ball Legends",
    )
    ap.add_argument("-a", "--account", help="Account alias to target (from accounts/<alias>.json)")
    ap.add_argument("--accounts-dir", help="Custom accounts directory (defaults to ./accounts)")
    ap.add_argument("--shell", action="store_true", help="Use classic text prompt instead of arrow-key TUI")
    ap.add_argument("--json", action="store_true", help="Output raw JSON where supported")
    ap.add_argument("-V", "--version", action="store_true", help="Print FROWN version and exit")
    ap.add_argument("--no-update", action="store_true", help="Skip automatic startup update check")
    ap.add_argument("--self-check", action="store_true", help=argparse.SUPPRESS)

    sub = ap.add_subparsers(dest="cmd")

    # accounts
    sub.add_parser("accounts", aliases=["ls"], help="List all saved accounts")

    # use / logout / delete
    u = sub.add_parser("use", help="Select active account (interactive shell)")
    u.add_argument("name", help="Account alias")

    sub.add_parser("logout", help="Deselect the currently active account")

    dl = sub.add_parser("delete", aliases=["rm", "remove"], help="Remove a saved local account file")
    dl.add_argument("name", help="Account alias to remove locally")
    dl.add_argument("-y", "--yes", action="store_true", help="Skip confirmation prompt")

    # new
    nw = sub.add_parser("new", help="Create a brand-new account (official Capy popup + auto tutorial)")
    nw.add_argument("name", help="Alias for the new account")
    nw.add_argument("--player-name", default="FrownBot", help="In-game name (max 10 chars)")
    nw.add_argument("--lang", default="EN")
    nw.add_argument("--platform", choices=list(VALID_PLATFORMS), default="android", help="Target OS profile: android (default) or ios (beta)")
    nw.add_argument("--skip-tutorial", action="store_true", help="Stop after CreateUser without running tutorial")
    nw.add_argument("--farm", action="store_true", help="Immediately farm story after tutorial completes")
    nw.add_argument("--speed", choices=sorted(SPEED_PRESETS.keys()), default="fast")
    nw.add_argument("--no-window", action="store_true", help="Use manual browser + console fallback instead of popup")
    nw.add_argument("--capy-payload", help="Optional pre-captured Capy payload (base64 or JSON)")
    nw.add_argument("--overwrite", action="store_true", help="Overwrite an existing alias if present")

    # login (Bandai Namco ID)
    lg = sub.add_parser("login", help="Import an existing account via official Bandai Namco ID")
    lg.add_argument("name", help="Alias to save the account under")
    lg.add_argument("--platform", choices=list(VALID_PLATFORMS), default="android", help="Account OS: android (default) or ios (beta — must match phone OS)")
    lg.add_argument("--no-window", action="store_true", help="Print official URL and prompt for paste")
    lg.add_argument("--code", help="Optional redirected URL or OAuth code")
    lg.add_argument("-y", "--yes", action="store_true", help="Skip the existing-account transfer warning prompt")
    lg.add_argument("--overwrite", action="store_true", help="Overwrite an existing alias if present")

    # link / unlink (Bandai Namco ID)
    lk = sub.add_parser("link", help="Link the active account to a Bandai Namco ID")
    lk.add_argument("-a", "--account", dest="cmd_account", help="Account alias")
    lk.add_argument("--no-window", action="store_true", help="Print official URL and prompt for paste")
    lk.add_argument("--code", help="Optional redirected URL or OAuth code")
    lk.add_argument("--rom-region", type=int, default=ROM_REGION_WW, help="ROM region byte (default: 0 = WW)")
    lk.add_argument("--force", action="store_true", help="Link even if local state already marks account linked")

    ul = sub.add_parser("unlink", help="Unlink Bandai Namco ID from the active account")
    ul.add_argument("-a", "--account", dest="cmd_account", help="Account alias")
    ul.add_argument("--rom-region", type=int, default=ROM_REGION_WW, help="ROM region byte (default: 0 = WW)")
    ul.add_argument("-y", "--yes", action="store_true", help="Skip confirmation prompt")
    ul.add_argument("--force", action="store_true", help="Send UnregisterBnId even if local state says unlinked")

    # import-ecd
    ie = sub.add_parser("import-ecd", help="Import a local ecd1bb8b... save file")
    ie.add_argument("name", help="Alias to save under")
    ie.add_argument("file", help="Path to ecd1bb8b626d380e93748523485ef051")
    ie.add_argument("--platform", choices=list(VALID_PLATFORMS), default="android")
    ie.add_argument("--overwrite", action="store_true", help="Overwrite an existing alias if present")

    # add
    ad = sub.add_parser("add", help="Register raw guid/key credentials")
    ad.add_argument("name")
    ad.add_argument("--guid", required=True)
    ad.add_argument("--key", required=True)
    ad.add_argument("--region", default="EU")
    ad.add_argument("--lang", default="EN")
    ad.add_argument("--platform", choices=list(VALID_PLATFORMS), default="android")
    ad.add_argument("--player-name", default="")
    ad.add_argument("--overwrite", action="store_true", help="Overwrite an existing alias if present")

    # status
    st = sub.add_parser("status", help="Show live account status dashboard")
    st.add_argument("-a", "--account", dest="cmd_account", help="Account alias")

    # checkin / daily / check-version / set-version
    ck = sub.add_parser("checkin", aliases=["daily-check"], help="Run CheckNewDay (daily login reset & login count)")
    ck.add_argument("-a", "--account", dest="cmd_account", help="Account alias")

    dl_cmd = sub.add_parser("daily", help="Daily upkeep: login, Stamps, Adventures, Claims, optional skip-farm")
    dl_cmd.add_argument("-a", "--account", dest="cmd_account", help="Account alias")
    dl_cmd.add_argument("--no-daily-missions", action="store_true", help="Skip Daily (type=3) mission claims")
    dl_cmd.add_argument("--skip-stage", type=int, help="Optional cleared storyId to skip-ticket farm")
    dl_cmd.add_argument("--max-runs", type=int, default=10, help="Max skip-farm batches (default: 10)")
    dl_cmd.add_argument("--skip-batch", type=int, default=1, help="Skip tickets per batch 1..10 (default: 1)")
    dl_cmd.add_argument("--en-floor", type=int, default=0, help="Stop skip-farm if EN+tank would drop below this")
    dl_cmd.add_argument("--ticket-floor", type=int, default=50, help="Stop skip-farm if skip tickets would drop below this")
    dl_cmd.add_argument("--receipt", help="Optional path to write JSON daily receipt")

    up_cmd = sub.add_parser("update", help="Check GitHub Releases and update FROWN automatically")
    up_cmd.add_argument("--check", action="store_true", help="Only check for updates without installing")

    cv = sub.add_parser("check-version", help="Verify or auto-detect Bandai API_VERSION after a game update")
    cv.add_argument("-a", "--account", dest="cmd_account", help="Account alias")
    cv.add_argument("--save", action="store_true", help="Persist newly detected API_VERSION to data/api/version.json")
    cv.add_argument("--max-ahead", type=int, default=10, help="Max version increments to probe on status=501")

    sv = sub.add_parser("set-version", help="Manually set Bandai API_VERSION in data/api/version.json")
    sv.add_argument("version", type=int, help="Numeric API_VERSION (e.g. 277)")

    sm_cmd = sub.add_parser("sync-masters", help="Sync latest story/event/character masters directly from Bandai CDN")
    sm_cmd.add_argument("-a", "--account", dest="cmd_account", help="Account alias")
    sm_cmd.add_argument("--force", action="store_true", help="Force re-download even if master version matches")

    # tutorial
    tu = sub.add_parser("tutorial", help="Complete or resume fresh-account tutorial (0 CC spent)")
    tu.add_argument("-a", "--account", dest="cmd_account", help="Account alias")
    tu.add_argument("--player-name", default="FrownBot", help="In-game name (max 10 chars)")

    # claim / claim-rewards
    cl = sub.add_parser("claim", aliases=["claim-rewards"], help="Sweep all active unlocked missions (Story, Z, Events, Daily) & Present Box")
    cl.add_argument("-a", "--account", dest="cmd_account", help="Account alias")
    cl.add_argument("--permanent-only", dest="permanent_only", action="store_true", help="Only sweep permanent missions & Z Missions (skip temporary Event & Daily missions)")
    cl.add_argument("--all", dest="all_missions", action="store_true", help=argparse.SUPPRESS)

    # story / storyfarm
    sf = sub.add_parser("story", aliases=["storyfarm"], help="Farm story (full story by default; `story resume` for uncleared)")
    sf.add_argument("scope", nargs="?", choices=["all", "resume", "incomplete"], default="all", help="'all' (default) or 'resume' for uncleared only")
    sf.add_argument("-a", "--account", dest="cmd_account", help="Account alias")
    sf.add_argument("--incomplete", "--resume", dest="incomplete_flag", action="store_true", help="Farm only uncleared stages")
    sf.add_argument("--speed", choices=sorted(SPEED_PRESETS.keys()), default="fast")
    sf.add_argument("--parts", help="Optional part filter, e.g. 1-4 or 1,2,19")
    sf.add_argument("--mode", choices=["all", "normal", "hard"], default="all")
    sf.add_argument("--max-stages", type=int, help="Optional cap on stages to run")
    sf.add_argument("--no-claim", action="store_true", help="Disable automatic reward sweeps during farming")
    sf.add_argument("--auto-sell-junk", action="store_true", help="Auto-sell untouched green-slot-1 junk equips if box is full (status=11150)")

    # events
    ev_cmd = sub.add_parser("events", help="Discover and farm unlocked live Event Story stages")
    ev_cmd.add_argument("action", nargs="?", choices=["farm", "list"], default="farm", help="'farm' (default) or 'list'")
    ev_cmd.add_argument("-a", "--account", dest="cmd_account", help="Account alias")
    ev_cmd.add_argument("--all", dest="replay_all", action="store_true", help="Include already-cleared event stages")
    ev_cmd.add_argument("--zero-en", action="store_true", help="Farm only 0-EN events")
    ev_cmd.add_argument("--groups", help="Optional comma-separated event group IDs (e.g. 8002,580001)")
    ev_cmd.add_argument("--speed", choices=sorted(SPEED_PRESETS.keys()), default="fast")
    ev_cmd.add_argument("--max-stages", type=int, help="Optional cap on event stages to run")
    ev_cmd.add_argument("--no-claim", action="store_true", help="Disable automatic reward sweeps")
    ev_cmd.add_argument("--auto-sell-junk", action="store_true", help="Auto-sell untouched green-slot-1 junk equips if box is full (status=11150)")

    # legacy `account <subcmd>` compatibility
    acc = sub.add_parser("account", help="Legacy account management subgroup")
    acc_sub = acc.add_subparsers(dest="account_cmd", required=True)
    acc_sub.add_parser("list")
    a_create = acc_sub.add_parser("create")
    a_create.add_argument("--name", required=True)
    a_create.add_argument("--player-name", default="FrownBot")
    a_create.add_argument("--lang", default="EN")
    a_create.add_argument("--skip-tutorial", action="store_true")
    a_create.add_argument("--open-browser", action="store_true")
    a_create.add_argument("--no-window", action="store_true")
    a_create.add_argument("--capy-payload")
    a_login = acc_sub.add_parser("login-bnid")
    a_login.add_argument("--name", required=True)
    a_login.add_argument("--open-browser", action="store_true")
    a_login.add_argument("--no-window", action="store_true")
    a_login.add_argument("--code")
    a_imp = acc_sub.add_parser("import-ecd")
    a_imp.add_argument("--name", required=True)
    a_imp.add_argument("--file", required=True)
    a_add = acc_sub.add_parser("add")
    a_add.add_argument("--name", required=True)
    a_add.add_argument("--guid", required=True)
    a_add.add_argument("--key", required=True)
    a_add.add_argument("--region", default="EU")
    a_add.add_argument("--lang", default="EN")
    a_add.add_argument("--player-name", default="")

    # shell utility commands
    sub.add_parser("help", help="Show command cheat-sheet")
    sub.add_parser("clear", aliases=["cls"], help="Clear terminal screen")
    sub.add_parser("exit", aliases=["quit", "q"], help="Exit interactive shell")

    return ap


def dispatch(controller: FrownController, args: argparse.Namespace) -> int:
    cmd = args.cmd
    acc = getattr(args, "cmd_account", None) or getattr(args, "account", None)
    as_json = bool(getattr(args, "json", False))

    if cmd in ("accounts", "ls"):
        return controller.do_accounts()
    if cmd == "use":
        return controller.do_use(args.name)
    if cmd == "logout":
        return controller.do_logout()
    if cmd in ("delete", "rm", "remove"):
        return controller.do_delete(args.name, yes=args.yes)
    if cmd == "new":
        return controller.do_new(
            args.name,
            player_name=args.player_name,
            lang=args.lang,
            platform=args.platform,
            skip_tutorial=args.skip_tutorial,
            farm_after=args.farm,
            speed=args.speed,
            no_window=args.no_window,
            capy_payload=args.capy_payload,
            overwrite=args.overwrite,
        )
    if cmd == "login":
        return controller.do_login(
            args.name,
            platform=args.platform,
            no_window=args.no_window,
            code=args.code,
            overwrite=args.overwrite,
            yes=args.yes,
        )
    if cmd == "link":
        return controller.do_link(
            acc, no_window=args.no_window, code=args.code, rom_region=args.rom_region, force=args.force
        )
    if cmd == "unlink":
        return controller.do_unlink(acc, rom_region=args.rom_region, yes=args.yes, force=args.force)
    if cmd == "import-ecd":
        return controller.do_import_ecd(args.name, args.file, platform=args.platform, overwrite=args.overwrite)
    if cmd == "add":
        return controller.do_add(
            args.name,
            args.guid,
            args.key,
            region=args.region,
            lang=args.lang,
            platform=args.platform,
            player_name=args.player_name,
            overwrite=args.overwrite,
        )
    if cmd == "status":
        return controller.do_status(acc, as_json=as_json)
    if cmd in ("checkin", "daily-check"):
        return controller.do_checkin(acc, as_json=as_json)
    if cmd == "daily":
        return controller.do_daily(
            acc,
            include_daily_missions=not args.no_daily_missions,
            skip_stage=args.skip_stage,
            max_runs=args.max_runs,
            skip_batch=args.skip_batch,
            en_floor=args.en_floor,
            ticket_floor=args.ticket_floor,
            receipt_path=args.receipt,
            as_json=as_json,
        )
    if cmd == "update":
        return controller.do_update(check_only=bool(args.check), as_json=as_json)
    if cmd == "check-version":
        return controller.do_check_version(acc, save=args.save, max_ahead=args.max_ahead, as_json=as_json)
    if cmd == "set-version":
        return controller.do_set_version(args.version)
    if cmd == "sync-masters":
        return controller.do_sync_masters(acc, force=args.force, as_json=as_json)
    if cmd == "tutorial":
        return controller.do_tutorial(acc, player_name=args.player_name)
    if cmd in ("claim", "claim-rewards"):
        return controller.do_claim(
            acc,
            all_missions=not getattr(args, "permanent_only", False),
            permanent_only=bool(getattr(args, "permanent_only", False)),
            as_json=as_json,
        )
    if cmd in ("story", "storyfarm"):
        incomplete = bool(args.incomplete_flag) or args.scope in ("resume", "incomplete")
        return controller.do_story(
            acc,
            incomplete=incomplete,
            speed=args.speed,
            parts=args.parts,
            mode=args.mode,
            max_stages=args.max_stages,
            auto_claim=not args.no_claim,
            auto_sell_junk_equip=bool(getattr(args, "auto_sell_junk", False)),
            as_json=as_json,
        )
    if cmd == "events":
        return controller.do_events(
            acc,
            action=args.action,
            only_incomplete=not args.replay_all,
            zero_en_only=args.zero_en,
            groups=args.groups,
            speed=args.speed,
            max_stages=args.max_stages,
            auto_claim=not args.no_claim,
            auto_sell_junk_equip=bool(getattr(args, "auto_sell_junk", False)),
            as_json=as_json,
        )
    if cmd == "account":
        sub = args.account_cmd
        if sub == "list":
            return controller.do_accounts()
        if sub == "create":
            return controller.do_new(
                args.name,
                player_name=args.player_name,
                lang=args.lang,
                skip_tutorial=args.skip_tutorial,
                no_window=args.no_window,
                capy_payload=args.capy_payload,
            )
        if sub == "login-bnid":
            return controller.do_login(args.name, no_window=args.no_window, code=args.code)
        if sub == "import-ecd":
            return controller.do_import_ecd(args.name, args.file)
        if sub == "add":
            return controller.do_add(
                args.name,
                args.guid,
                args.key,
                region=args.region,
                lang=args.lang,
                player_name=args.player_name,
            )
    if cmd == "help":
        render_help()
        return 0
    if cmd in ("clear", "cls"):
        os.system("cls" if os.name == "nt" else "clear")
        return 0
    return 0


# --------------------------------------------------------------------------- interactive shell


def _make_prompt_session(controller: FrownController):
    try:
        from prompt_toolkit import PromptSession
        from prompt_toolkit.completion import WordCompleter

        def _completer() -> WordCompleter:
            words = [
                "accounts",
                "use",
                "logout",
                "delete",
                "new",
                "login",
                "link",
                "unlink",
                "status",
                "story",
                "story resume",
                "events",
                "events list",
                "claim",
                "daily",
                "checkin",
                "update",
                "check-version",
                "set-version",
                "tutorial",
                "import-ecd",
                "help",
                "clear",
                "exit",
                "--speed",
                "safe",
                "fast",
                "turbo",
                "--platform",
                "android",
                "ios",
                "--farm",
                "--auto-sell-junk",
                "--parts",
                "--mode",
                "--yes",
                "--overwrite",
                "--force",
            ]
            for a in list_accounts(accounts_dir=controller.accounts_dir):
                words.append(a.name)
            return WordCompleter(words, ignore_case=True)

        return PromptSession(), _completer
    except Exception:
        return None, None


def run_shell(controller: FrownController) -> int:
    accs = list_accounts(accounts_dir=controller.accounts_dir)
    if not controller.active_account and len(accs) == 1:
        controller.active_account = accs[0].name

    banner = Text()
    banner.append(f"FROWN v{__version__}", style="bold bright_blue")
    banner.append("  ·  Dragon Ball Legends Headless Terminal\n", style="white")
    if accs:
        names = ", ".join(a.name for a in accs)
        banner.append(f"Saved accounts ({len(accs)}): ", style="dim")
        banner.append(names + "\n", style="cyan")
    else:
        banner.append("No accounts saved yet — run `new <alias>` or `login <alias>`.\n", style="yellow")
    banner.append("Type ", style="dim")
    banner.append("help", style="bold white")
    banner.append(" for commands, ", style="dim")
    banner.append("use <alias>", style="bold white")
    banner.append(" to select an account, or ", style="dim")
    banner.append("exit", style="bold white")
    banner.append(" to quit.", style="dim")
    console.print(Panel(banner, border_style="bright_blue", box=box.ROUNDED, expand=False))

    parser = build_parser()
    session, completer_fn = _make_prompt_session(controller)
    interactive_tty = sys.stdin.isatty() and session is not None

    while True:
        label = controller.active_account or "no-account"
        prompt_str = f"frown ({label})> "
        try:
            if interactive_tty:
                line = session.prompt(prompt_str, completer=completer_fn()).strip()
            else:
                line = input(prompt_str).strip()
        except KeyboardInterrupt:
            console.print("[dim](Ctrl+C — type 'exit' to quit)[/dim]")
            continue
        except EOFError:
            console.print("[dim]Bye.[/dim]")
            return 0

        if not line:
            continue
        try:
            tokens = shlex.split(line)
        except ValueError as exc:
            console.print(f"[red]Parse error:[/red] {exc}")
            continue

        if tokens[0].lower() in ("exit", "quit", "q"):
            console.print("[dim]Bye.[/dim]")
            return 0

        try:
            args = parser.parse_args(tokens)
        except SystemExit:
            continue

        try:
            dispatch(controller, args)
        except KeyboardInterrupt:
            console.print("\n[yellow]Interrupted.[/yellow]")
        except BrowserAuthCancelled as exc:
            console.print(f"[yellow]{exc}[/yellow]")
        except Exception as exc:
            console.print(f"[red]Error:[/red] {_format_error(exc)}")


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    raw_argv = list(sys.argv[1:] if argv is None else argv)

    # Check if user invoked with no subcommand (e.g. `frown` or `frown -a mik`) -> interactive shell
    args = parser.parse_args(raw_argv)

    if getattr(args, "self_check", False):
        from frown.updater import perform_self_check

        return perform_self_check()
    if getattr(args, "version", False):
        print(f"frown {__version__}")
        return 0

    accounts_dir = Path(args.accounts_dir) if args.accounts_dir else None

    # Automatic startup update check (fast, cached, fail-open; skipped in --json / --no-update / `update`)
    if not getattr(args, "no_update", False) and not getattr(args, "json", False) and args.cmd != "update":
        try:
            from frown.prefs import load_prefs
            from frown.updater import check_and_apply_update, relaunch_self

            if load_prefs(accounts_dir=accounts_dir).auto_update:
                upd = check_and_apply_update(
                    accounts_dir=accounts_dir,
                    on_status=lambda msg: console.print(f"[cyan]{msg}[/cyan]"),
                )
                if upd.status == "updated":
                    console.print(f"[green]✓ {upd.message} Restarting...[/green]")
                    return relaunch_self(raw_argv)
                if upd.status in ("notice", "rolled_back") and upd.message:
                    console.print(f"[yellow]{upd.message}[/yellow]")
        except Exception:
            pass

    controller = FrownController(accounts_dir=accounts_dir, active_account=args.account)

    if not args.cmd:
        if (not args.shell) and sys.stdin.isatty() and sys.stdout.isatty():
            from frown.tui import run_tui

            return run_tui(accounts_dir=accounts_dir, initial_account=args.account)
        return run_shell(controller)

    try:
        return dispatch(controller, args)
    except KeyboardInterrupt:
        console.print("\n[yellow]Interrupted.[/yellow]")
        return 130
    except BrowserAuthCancelled as exc:
        console.print(f"[yellow]{exc}[/yellow]")
        return 1
    except Exception as exc:
        console.print(f"[red]Error:[/red] {_format_error(exc)}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
