# BrickByBrick — Clash of Clans Auto Farmer

**BrickByBrick** is a fast, zero-dependency OCR farming and wall-upgrading bot for **Clash of Clans** on **Google Play Games on PC** (Windows 10/11).

## Features
- **Built-in Fast OCR:** Reads Available Gold, Available Elixir, and Home Village storage bars directly from the game window using custom 8×10 bitmap templates (no Tesseract installation required).
- **Smart Base Filtering:** Automatically clicks **Next** until a base meets both your **Min Gold** and **Min Elixir** thresholds.
- **Hexagonal Perimeter Deployment:** Zooms out and deploys Troop Slot 1 (calibrated for mass perimeter troops like `M.O.M.M.A`) evenly around the 6-sided map perimeter.
- **Auto Battle Termination:** Ends the battle immediately once available Gold and Elixir reach `0`, or when loot stops decreasing for the configured stagnant timeout.
- **Automated Wall Upgrader:** Checks your Home Village storages before each match; when Gold or Elixir reaches your **Wall Threshold**, opens the Builder panel, locates the lowest-level walls, batches them with `+10` / `+1` / `-1` up to your affordable budget (or upgrades single remaining walls directly), and confirms automatically.
- **1080p & Multi-Resolution Support:** Works out-of-the-box on fullscreen `1920×1080` (or any `16:9` resolution such as `1280×720` or `2560×1440`, regardless of Windows 100% / 125% / 150% display scaling) and automatically snaps non-`16:9` windows to `1024×575`.

---

## Required In-Game & Display Settings
Before starting the bot, make sure these match on your PC:
1. **Platform:** **Google Play Games on PC** running on Windows 10 or 11.
2. **Administrator Privileges:** The bot **must** run as Administrator (`Start Bot.bat` handles this automatically) because Google Play Games blocks mouse/keyboard input from non-elevated apps.
3. **In-Game Language:** **English** (required so the Builder panel scanner can recognize `"Wall"` rows).
4. **Deployment Bar & Army:**
   - Keep Clash of Clans' standard **single-row** deployment bar (`Settings -> More Settings -> Deployment Bar Size`).
   - Place your farming troop in **Slot 1** (leftmost card) and bring a full bar of army/spell/hero slots so the deployment bar is left-aligned rather than centered.
5. **Turn Off Screen Color Filters:** Disable Windows **Night Light**, **Auto-HDR**, or third-party screen tinting (e.g. f.lux) so RGB button and red/white price checks stay accurate.

---

## Quick Start (Recommended — Avoids Windows Smart App Control Blocks)

1. Install **Python 3.10+** for Windows from https://www.python.org/downloads/ (keep **tcl/tk** enabled and check **"Add python.exe to PATH"**).
2. Download or clone this repository:
   ```powershell
   git clone https://github.com/Atlas-jjs/BrickByBrick.git
   cd BrickByBrick
   ```
3. Double-click **`Start Bot.bat`**:
   - Automatically requests **Administrator** privileges.
   - Automatically installs `mss`, `Pillow`, and `pywin32` from `requirements.txt` on first run if missing.
   - Opens the **BrickByBrick GUI** and auto-detects your `Clash of Clans` window.
4. Set your **Min Gold**, **Min Elixir**, **Wall Threshold**, and **Troop Count**, then click **START BOT**.

> **Note on `.exe` builds:** Running via Python / `Start Bot.bat` is strongly recommended on Windows 11, because unsigned PyInstaller `.exe` binaries downloaded from the internet are blocked by Windows Smart App Control / SmartScreen.

---

## Global Hotkeys
- **`F8`** — Pause / Resume the bot at any time.
- **`F9`** — Emergency Stop (works globally even while the game window is focused).
