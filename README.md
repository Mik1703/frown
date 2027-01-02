# FROWN

A pure-Python headless farm bot for Dragon Ball Legends. It talks directly to the game servers from your terminal — no emulator, no root, no Frida — and runs on Windows, macOS, and Linux.

[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/downloads/)
[![Target: Global Android & iOS (Beta)](https://img.shields.io/badge/target-Global%20Android%20%26%20iOS%20(Beta)-green.svg)](#android-ios--transfer-notes)
[![License: PolyForm Noncommercial 1.0.0](https://img.shields.io/badge/license-PolyForm%20Noncommercial%201.0.0-orange.svg)](LICENSE)
[![Discord](https://img.shields.io/badge/Discord-Join-5865F2.svg)](https://discord.gg/RrGzuTaXaw)
[![YouTube Tutorial](https://img.shields.io/badge/YouTube-Setup%20Guide-FF0000.svg)](https://youtu.be/OxCMlXVGwQk)

<p align="center">
  <img src="assets/preview.webp" alt="FROWN terminal UI demo" width="100%" />
</p>

## Install

Requires **Python 3.11+** and a local Chromium browser (**Edge**, **Chrome**, or **Brave**) for Bandai's official CAPTCHA and Bandai Namco ID popups. A manual browser fallback (`--no-window`) is included if you don't have one installed.

Prefer a walkthrough? Watch the [YouTube setup guide](https://youtu.be/OxCMlXVGwQk) or drop by the [Discord server](https://discord.gg/RrGzuTaXaw) if you run into anything.

```bash
git clone https://github.com/Mik1703/frown.git
cd frown
python -m pip install -e .
```

Start the interactive menu:

```bash
frown
```

- **Windows:** if `python` opens the Microsoft Store, use `py -m pip install -e .` instead. If `frown` isn't on your `PATH`, run `.\frown.cmd` or `.\frown.ps1` from inside the `frown` folder (or `py -m frown.cli`).
- **Linux / macOS:** on systems that block global `pip` installs (Ubuntu 24+, Debian 12+, Homebrew Python), use a virtual environment:

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e .
```

## Usage

Running `frown` with no arguments opens a keyboard-driven menu (`↑` / `↓` to move, `Enter` to select, `Esc` to go back). From there you can create a new account (official Capy CAPTCHA popup + automatic tutorial), import an existing Bandai Namco ID account, switch accounts, or start farming.

Every action also works directly from the command line:

```bash
# Accounts
frown accounts
frown new fresh1 --player-name Hero              # New Global Android account (0 CC tutorial)
frown new fresh_ios --platform ios               # New Global iOS account (beta)
frown login main1                                # Import existing Android account via Bandai ID
frown login main_ios --platform ios              # Import existing iOS account via Bandai ID (beta)
frown -a fresh1 link                             # Link to a Bandai Namco ID
frown -a fresh1 unlink                           # Unlink Bandai Namco ID
frown -a fresh1 status                           # Live ZLv, CC, Energy, Skip Tickets & Story %

# Farming & claims
frown -a fresh1 story resume --speed fast        # Clear all remaining Normal + Hard Story stages
frown -a fresh1 story --speed turbo              # Replay full Story from the beginning
frown -a fresh1 events --speed fast              # Clear unlocked live solo Events
frown -a fresh1 events list                      # Show live Events and Story unlock requirements
frown -a fresh1 claim                            # Claim all unlocked missions & Present Box
frown -a fresh1 daily                            # Daily login, Stamp Rally, finished Adventures & claims

# Maintenance
frown update                                     # Check GitHub Releases & self-update (automatic on startup; --no-update to skip)
frown -a fresh1 sync-masters                     # Manually refresh game data from CDN (normally automatic)
frown -a fresh1 check-version --save             # Check/update API version after a game patch
```

Pass `--json` before the subcommand (e.g. `frown --json -a fresh1 status`) for JSON output.

To run multiple accounts at the same time, open separate terminals and target each alias with `-a`:

```bash
# Terminal 1
frown -a acc1 story resume --speed fast

# Terminal 2
frown -a acc2 events --speed fast
```

Each account is stored in its own `accounts/<alias>.json` file with a lock file in `accounts/.locks/` so two terminals won't touch the same account at once.

## What it handles

- **Story:** clears all Normal and Hard parts with per-stage challenge stars, either resuming uncleared stages or replaying from the start, at `safe`, `fast`, or `turbo` speed.
- **Events:** discovers open solo Event stages across Recommended, Original Series, Upgrade, and Special tabs, automatically stages owned characters into a spare party slot when a stage requires specific tags/units, and skips Story-locked or restricted stages without stopping.
- **Rewards & daily upkeep:** sweeps unlocked Story, Z, Daily, and active permanent/temporary Event mission banners plus the Present Box automatically during farming or on demand (`claim`). `daily` handles daily check-in, Stamp Rally rewards, completed Adventures, claims, and optional skip-ticket runs.
- **Automatic self-updates & game data sync:** checks GitHub Releases on startup (SHA-256 verified, with automatic rollback on startup errors; toggleable in Settings or via `--no-update`), downloads updated stage/event/character catalogs from the game's CDN automatically, and recovers from version-bump responses (`501`, `32752`, `32753`).
- **0 CC spend guard:** Chrono Crystal summons, shop purchases, and stamina refills are disabled by default (only the free tutorial summon runs on brand-new accounts).

## Android, iOS & Transfer Notes

- **Global Android** is tested end-to-end. **Global iOS** is available in **beta** (`--platform ios` in CLI or **iOS (Beta)** in the menu). Since I don't own an iOS device to test transfers on, please test iOS on a **throwaway account first** and open an issue if you hit anything unexpected.
- **One device at a time:** DB Legends only allows one active login per account. Importing an existing phone account into FROWN via Bandai Namco ID moves the save to your PC — your phone will show `CR901006` and Bandai's **24-hour transfer cooldown** starts. You can keep farming on PC while you wait, then move it back on your phone via **Title Screen → Support → Data Transfer → Bandai Namco ID**. The same 24-hour rule applies when moving a newly farmed PC account onto a phone.
- **Match your device OS:** always choose the same OS as the phone you're moving to/from (Android ↔ Android or iOS ↔ iOS). Transferring between Android and iOS resets Chrono Crystals to `0` per Dragon Ball Legends rules.
- **Unlinking:** run `frown -a <alias> unlink` *before* transferring to a phone if you want to detach a Bandai Namco ID right away.

## Planned

- Automatic Adventures re-dispatch loop
- Equipment auto-upgrade / compose (`0 CC` guard)
- Additional solo modes (Ultra Space-Time Rush, Total Battle)
- Japan (`_jp`) client support

## Tests

```bash
python -m pip install -e ".[dev]"
python -m pytest -q
```

## Disclaimer & License

Unofficial, personal/educational project — not affiliated with or endorsed by Bandai Namco Entertainment Inc., Bird Studio, Shueisha, or Toei Animation. Automating the game may violate its Terms of Service; use throwaway or secondary accounts at your own risk, and never share your `accounts/` folder.

Licensed under the **PolyForm Noncommercial License 1.0.0** — free for personal and non-commercial use; commercial use, resale, and paid redistribution are prohibited without permission. See [LICENSE](LICENSE).
