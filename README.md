# FROWN

**A pure-Python, zero-emulator headless farm bot for Dragon Ball Legends.**

[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/downloads/)
[![Platform: Global Android](https://img.shields.io/badge/target-Global%20Android-green.svg)](#platform--transfer-notes)
[![License: PolyForm Noncommercial 1.0.0](https://img.shields.io/badge/license-PolyForm%20Noncommercial%201.0.0-orange.svg)](LICENSE)

> **The first actively maintained, publicly available headless protocol farm bot for Dragon Ball Legends.**
> Unlike screen-clicker or OpenCV macro tools that require BlueStacks, rooted emulators, or Frida, FROWN talks directly to the game servers from your terminal in pure Python — lightweight, fast, and capable of running multiple accounts in parallel.

<p align="center">
  <img src="assets/preview.webp" alt="FROWN demo — install, account creation, Bandai Namco ID link, and headless farming" width="100%" />
</p>

---

## Key Features

- **Zero Emulator / Zero Root / Zero Frida** — Runs natively from any terminal on Windows, macOS, or Linux using ~15 MB of RAM.
- **Interactive Terminal UI & Scriptable CLI** — Launch `frown` for a clean arrow-key menu (`↑↓`, `Enter`, `Esc`), or script any action directly with CLI flags and `--json` receipts.
- **Account Creation & Official Bandai Namco ID Support** — Create brand-new accounts (via Bandai's official Capy CAPTCHA popup — never bypassed), auto-complete the tutorial (`0 CC` spent), and import, link, or unlink accounts through Bandai Namco ID OAuth.
- **Automated Farming Modules** *(actively expanding)*:
  - **Story Farming** — Clears all Normal and Hard Story Parts (including raid-sync stages) with exact per-stage challenge stars, full replay or resume-uncleared modes, and `safe` / `fast` / `turbo` speed presets.
  - **Live Event Farming** — Farms unlocked permanent and temporary stages across Recommended, Original Series, Upgrade, and Special tabs; automatically stages compliant teams into a spare party slot and cleanly skips story-locked, key-gated, or roster-restricted stages.
  - **Auto Rewards & Present Box Sweeps** — Automatically sweeps all unlocked active missions (Story, Z Missions, Daily, and permanent + active temporary Event mission banners) and Present Box gifts during farming or on demand (`claim`).
  - **Daily Routine (`daily`)** — Runs daily login check-in, Stamp Rally claims, finished Adventures collection, rewards sweep, and optional skip-ticket farming with structured JSON receipts.
- **Automatic Game Data & API Version Sync** — Automatically downloads updated stage, event, character, and active mission-banner catalogs from the game's CDN whenever new content drops, and auto-detects `API_VERSION` bumps after game updates. No manual stage or event ID edits required.
- **Multi-Account Parallel Farming** — Isolated credential files (`accounts/`) with per-account process locks so you can safely farm multiple accounts simultaneously across separate terminals.
- **Hard `0 CC` Spend Guard** — Paid summons, shop purchases, and Chrono Crystal stamina refills are disabled by default (only the free tutorial summon is permitted).

---

## Requirements

- **Python 3.11+** (tested on Python 3.12)
- **Microsoft Edge**, **Google Chrome**, or **Brave** installed locally *(used only to display Bandai's official Capy CAPTCHA and Bandai Namco ID login popups; a manual browser fallback is also built in)*

---

## Installation

```bash
git clone https://github.com/Mik1703/frown.git
cd frown
python -m pip install -e .
```

Launch the interactive TUI:

```bash
frown
```

*(On Windows without global `Scripts/` on `PATH`, you can also run `.\frown.cmd` or `.\frown.ps1` directly from the repository folder.)*

---

## Quick Start

### 1. Interactive TUI (Recommended)

Simply run `frown` and navigate with `↑` / `↓`, `Enter`, and `Esc`:

- **Create a fresh account:** Select **Accounts → Create New Account** → solve Bandai's official Capy popup → FROWN automatically finishes the tutorial (`0 CC` spent).
- **Import an existing account:** Select **Accounts → Login with Bandai Namco ID** → sign in through Bandai's official popup *(transfers the save to your PC — logs your phone out for 24 hours until you transfer back)*.
- **Start farming:** Select **Start Farming → Story Farming / Event Farming / Daily Routine / Claim Rewards** from the main menu.

### 2. CLI Commands

Run one-shot commands directly from any terminal (ideal for scripting or running multiple accounts side-by-side):

```bash
# Account management
frown accounts
frown new myacc --player-name MyIGN       # Official Capy popup + automatic tutorial (0 CC)
frown login myacc                         # Import existing account via Bandai Namco ID
frown -a myacc link                       # Link account to Bandai Namco ID
frown -a myacc unlink                     # Unlink Bandai Namco ID (see transfer notes below)
frown -a myacc status                     # Live ZLv, CC, EN, Skip Tickets, Party & Story %

# Farming & daily automation
frown -a myacc story resume --speed fast  # Farm all uncleared Normal + Hard Story stages
frown -a myacc story --speed turbo        # Full Story replay (auto-claims missions & Present Box)
frown -a myacc events --speed fast        # Farm all unlocked live Event stages (permanent & temporary)
frown -a myacc events list                # Inspect live Event tabs and unlock status
frown -a myacc claim                      # Claim all active unlocked missions + Present Box
frown -a myacc claim --permanent-only     # Optional: permanent missions & Z Missions only
frown -a myacc daily                      # Daily check-in, Stamps, finished Adventures & claims

# Maintenance
frown -a myacc sync-masters               # Force-check CDN master data (normally automatic)
frown -a myacc check-version --save       # Check & save updated API version after maintenance
```

Add `--json` before the subcommand (for example `frown --json -a myacc status`) for machine-readable output.

---

## Multi-Account Usage

Open one terminal per account and target each alias with `-a`:

```bash
# Terminal 1
frown -a acc1 story resume --speed fast

# Terminal 2
frown -a acc2 events --speed fast
```

Each account is stored independently in `accounts/<alias>.json` and guarded by a lock file in `accounts/.locks/` so two terminals never collide on the same account.

---

## Platform & Transfer Notes

- **Target Client:** Currently targets **Dragon Ball Legends Global (Android)** (`com.bandainamcoent.dblegends_ww`).
- **Transferring to Your Android Phone:** Link your farmed account with `frown -a <alias> link`, then use **Support → Transfer Data → Bandai Namco ID** in Dragon Ball Legends on any Android device worldwide. Your Chrono Crystals transfer intact (Android → Android).
- **Cross-OS Warning (iOS):** Per Dragon Ball Legends rules, transferring an Android account to an iPhone/iPad resets Chrono Crystals to `0`. Global iOS support is on the roadmap.
- **Bandai Server Transfer Rules:** DB Legends only allows one active device per account. Transferring in **either direction** (phone → PC via `login`, or PC → phone) rotates the active login key — logging the previous device out (`CR901006`) — and starts Bandai's **24-hour transfer cooldown**. Wait 24 hours, then transfer back via **Support → Transfer Data → Bandai Namco ID**. *(iOS warning: importing an iOS account into FROWN's Android client resets Chrono Crystals to `0`.)* Run `frown -a <alias> unlink` *before* transferring to a device if you want to detach a Bandai Namco ID immediately.

---

## Roadmap

FROWN is actively being expanded into a comprehensive farm bot. Planned additions include:

- [ ] **Adventures Auto-Loop** — Automatic adventure re-dispatching alongside completion collection
- [ ] **Equipment Auto-Upgrade / Compose** — Automated equipment management with a strict `0 CC` guard
- [ ] **Additional Game Modes** — Co-Op, Ultra Space-Time Rush, Total Battle / Tower, and more
- [ ] **Global iOS Support** — Optional iOS `platform_id` creation so iPhone/iPad transfers preserve Chrono Crystals
- [ ] **Japan (`_jp`) Client Support** — Regional profile support for the Japanese build

---

## Development & Tests

```bash
python -m pip install -e ".[dev]"
python -m pytest -q
```

---

## Disclaimer

This project is an independent, unofficial tool created for personal and educational use. It is not affiliated with, endorsed by, or connected to Bandai Namco Entertainment Inc., Bird Studio, Shueisha, or Toei Animation.

Automating gameplay may violate the Dragon Ball Legends Terms of Service. **Use throwaway or secondary accounts at your own risk.** Never commit or share your `accounts/` folder — it contains your private session credentials.

## License

This project is licensed under the
PolyForm Noncommercial License 1.0.0.

Free for personal and non-commercial use.
Commercial use, resale and paid redistribution
are prohibited without permission.

See [LICENSE](LICENSE).
