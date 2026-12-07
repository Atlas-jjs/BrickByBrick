"""
coc_bot.py - BrickByBrick: Automated Clash of Clans Farming Bot for Google Play Games on PC.

Features:
  1. Filters bases for BOTH Gold >= 1,000,000 AND Elixir >= 1,000,000.
  2. Selects single troop M.O.M.M.A (Slot 1 / Key '1') and deploys all units
     evenly around the hexagonal map perimeter.
  3. Monitors remaining Available Gold & Elixir during battle and ends the battle
     once both hit 0, OR if loot stops changing for 3 seconds (all troops died),
     or when the battle ends naturally.
  4. Checks storage fill level at Home Village and upgrades Walls via the
     Builder / Suggested Upgrades menu when Gold or Elixir is nearly full.

Usage:
  python coc_bot.py
      Launch the BrickByBrick GUI.

  python coc_bot.py run "Clash of Clans"
      Start the automated farming loop (Press F8 to pause/resume, F9 to quit).

  python coc_bot.py test-ocr <image_path_or_window_title>
      Test the built-in loot & storage number OCR on a saved screenshot or live window.

  python coc_bot.py calibrate "Clash of Clans"
      Interactive coordinate finder: hover mouse over any in-game button and
      press F7 to print its normalized (nx, ny) coordinate and RGB color.
"""

import ctypes
import json
import warnings
warnings.filterwarnings("ignore", category=DeprecationWarning)
import math
import pathlib
import queue
import random
import re
import sys
import threading
import time
import tkinter as tk
from tkinter import ttk, scrolledtext

import mss
import win32api
import win32con
import win32gui
from PIL import Image

# Ensure stdout and stderr are not None when running as a windowed .exe
if sys.stdout is None:
    class _DummyStream:
        def write(self, *args, **kwargs): pass
        def flush(self, *args, **kwargs): pass
    sys.stdout = _DummyStream()
if sys.stderr is None:
    sys.stderr = _DummyStream()

# Make coordinates match real screen pixels even with Windows display scaling.
try:
    ctypes.windll.shcore.SetProcessDpiAwareness(2)
except Exception:
    pass

# Hotkeys
VK_F7 = 0x76  # Sample coordinate in calibrate mode
VK_F8 = 0x77  # Pause / Resume bot
VK_F9 = 0x78  # Emergency Quit

# ==============================================================================
# CONFIGURATION
# ==============================================================================
MIN_GOLD = 1_000_000
MIN_ELIXIR = 1_000_000

# Number of M.O.M.M.A troops to deploy around the perimeter (plus a safety sweep)
TROOP_COUNT = 105

# Stop battle early if Available Gold + Elixir hasn't decreased for this many seconds
STAGNANT_LOOT_TIMEOUT_SEC = 3.0
MAX_BATTLE_DURATION_SEC = 185.0

# Storage threshold to trigger Wall Upgrades before starting next attack.
STORAGE_OCR_THRESHOLD = 10_000_000

# Mouse-wheel notches used to fully zoom out before deploying.
ZOOM_OUT_NOTCHES = 15

# Hexagonal perimeter path calibrated to encompass base outside HUD & troop cards
DEPLOY_HEXAGON = [
    (0.358, 0.063),  # 0: Top-left of flat top edge
    (0.634, 0.063),  # 1: Top-right of flat top edge
    (0.880, 0.465),  # 2: Far-right tip
    (0.644, 0.838),  # 3: Bottom-right of flat bottom edge
    (0.343, 0.838),  # 4: Bottom-left of flat bottom edge
    (0.111, 0.463),  # 5: Far-left tip
]

# Deployment rings: 1.00 = outer hexagon. If troops remain after a ring
# (taps landed on trees/obstacles), the next smaller scaled ring is tried.
DEPLOY_RING_SCALES = (1.00, 0.95, 0.90, 0.85, 0.80)

# Deploy path and runtime files anchored to script directory:
BASE_DIR = pathlib.Path(__file__).resolve().parent
DEPLOY_FILE = BASE_DIR / "deploy_diamond.json"
CONFIG_FILE = BASE_DIR / "config.json"
DEBUG_LOG_FILE = BASE_DIR / "debug_log.txt"
DEBUG_STARTUP_FILE = BASE_DIR / "debug_startup.png"


def load_user_config() -> dict:
    if CONFIG_FILE.exists():
        try:
            return json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {}


def save_user_config(cfg: dict):
    try:
        CONFIG_FILE.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    except Exception:
        pass


# ==============================================================================
# BOT RUNTIME STATE & CONFIG HELPERS
# ==============================================================================
class BotState:
    running: bool = False
    paused: bool = False
    stop_requested: bool = False
    worker_thread: threading.Thread | None = None
    log_queue: queue.Queue = queue.Queue()
    current_status: str = "IDLE"

    @classmethod
    def request_stop(cls):
        cls.stop_requested = True
        cls.running = False
        cls.paused = False
        cls.current_status = "STOPPED"

    @classmethod
    def should_stop(cls) -> bool:
        return cls.stop_requested or not cls.running


def parse_number(val, default: int) -> int:
    """Parses numbers from strings like '1,000,000', '15M', '1.5m', '750k'."""
    if val is None:
        return default
    s = str(val).strip().replace(",", "").replace(" ", "").lower()
    if not s:
        return default
    try:
        if s.endswith("m"):
            return int(float(s[:-1]) * 1_000_000)
        if s.endswith("k"):
            return int(float(s[:-1]) * 1_000)
        return int(float(s))
    except Exception:
        return default


def apply_config(min_gold: int, min_elixir: int, storage_threshold: int, troop_count: int = 105, stagnant_timeout: float = 3.0):
    global MIN_GOLD, MIN_ELIXIR, STORAGE_OCR_THRESHOLD, TROOP_COUNT, STAGNANT_LOOT_TIMEOUT_SEC
    MIN_GOLD = int(min_gold)
    MIN_ELIXIR = int(min_elixir)
    STORAGE_OCR_THRESHOLD = int(storage_threshold)
    TROOP_COUNT = int(troop_count)
    STAGNANT_LOOT_TIMEOUT_SEC = float(stagnant_timeout)

# Normalized (x / width, y / height) coordinates calibrated from 1024x575 GPG client:
COORDS = {
    # Home Village & Matchmaking
    "home_battle_btn": (0.055, 0.885),       # Bottom-left "Battle" sword button
    "find_a_match_btn": (0.137, 0.695),      # "Find a Match" button on Battle card
    "army_attack_btn": (0.840, 0.860),       # Green "Attack!" button in Army popup

    # Scouting & Battle UI
    "next_btn": (0.918, 0.757),              # Orange "Next" button (bottom-right)
    "end_battle_btn": (0.059, 0.791),        # Red "End Battle" / "Surrender" button
    "surrender_okay_btn": (0.585, 0.600),    # "Okay" button on Surrender confirmation popup
    "return_home_btn": (0.500, 0.880),       # "Return Home" button on post-battle screen
    "troop_slot_1": (0.171, 0.913),          # First troop card (M.O.M.M.A, hotkey '1')

    # Map Perimeter Diamond Vertices AFTER FULL ZOOM-OUT (outer deployable grass edge).
    # Defaults are estimates - overridden by deploy_diamond.json from calibrate-deploy.
    "diamond_top": (0.500, 0.060),
    "diamond_right": (0.860, 0.470),
    "diamond_bottom": (0.500, 0.820),
    "diamond_left": (0.140, 0.470),

    # Builder Menu (Home Village)
    "builder_icon": (0.925, 0.795),          # "1/6" Builder icon above bottom-right Build button
    "builder_panel_close": (0.980, 0.032),   # Red 'X' button on Buildings & Heroes right panel

    # Wall bottom bar (after clicking a Wall). Same 6 slots in both bar layouts:
    #   normal bar:        Info | Select Row | Upgrade More | Upgrade(Gold) | Upgrade(Elixir) | Ring
    #   'Upgrade More' bar: Remove Wall | Add Wall +10 | Add Wall +1 | Upgrade(Gold) | Upgrade(Elixir) | Ring
    "wall_upgrade_more_btn": (0.459, 0.809),
    "wall_remove_btn": (0.300, 0.809),
    "wall_add10_btn": (0.381, 0.809),
    "wall_upgrade_gold_btn": (0.540, 0.809),
    "wall_upgrade_elix_btn": (0.621, 0.809),
}

# Price text boxes above the two Upgrade buttons (red text = can't afford, white = affordable)
WALL_GOLD_PRICE_BOX = (0.498, 0.748, 0.566, 0.772)
WALL_ELIX_PRICE_BOX = (0.578, 0.748, 0.646, 0.772)

# ==============================================================================
# BUILT-IN FAST DIGIT OCR (8x10 templates extracted directly from CoC font)
# ==============================================================================
DIGIT_TEMPLATES = {
    "0": [
        "01111110111111111110001111000011110000111100001111000011110000111110011101111111",
        "01111110011111111110011111100111111001111110011111100111111001110111111101111110",
        "01111110111111111110011111000111110001111100011111000111111011111111111000111000",
        "00011100011111101111111011100111111001111110011111100111111001111111111001111110",
        "00111110011111111111011111100111111001111110011111100111011111110111111000011000",
        "00111100011111101111111111100111111001111110011111100111111001110111111101111110",
        "00111100011111101111111111100111111001111110011111100111111001111111111001111110",
        "00111100011111101111111011100111111001111110011111100111111001111111111001111110",
    ],
    "1": [
        "11111111000111110001111100011111000111110001111100011111000111110001111100011111",
        "11111111111111110000111100001111000011110000111100001111000011110000111100001111",
        "00111100111111110011111100111100001111000011110000111100001111000011110000111100",
        "11111111111111111111111111111111111111111111111111111111000111110001111100011111",
        "11111111111111110001111100011111000111110001111100011111000111110001111100011111",
        "11111111111111111111111111111111111111111111111100011111000111110001111100011111",
        "11111111111111111111111111111111111111111111111111111111111111110001111100011111",
    ],
    "2": [
        "00011110011111110000011100000011000111110011111001111000111000001111111111111111",
        "11111110111111100000011000000111001111100111110011100000111000001111111011111110",
        "01111110111111110000011100000111001111100111110011100000111000001111111101111000",
        "11111111111111110000011100001111000111111111100011110000111100001111111101111110",
    ],
    "3": [
        "01110000111111100000111100000110000110000111111000000111000001110001111111111110",
        "01110000111111100000111100001110011110000111111000000111000001110001111111111110",
        "01111000111111100001111000000110000111000011111000000111000001110011111011111110",
        "01111000111111100000011000000110001111000011111000000111000001110011111011111100",
    ],
    "4": [
        "00011110001101100110011001000110010001100100011011111111111111110000011000000110",
        "00111110011001100110001111000011110000101100001011111111111111110000011000000110",
        "00011110001111100110011001100110111001101110011011111111111111110000011000000110",
    ],
    "5": [
        "01111110111000001110000011111000111111111111111100000111000001110011111001111000",
        "11111111111100001110000011110000111111110000111100001111011111111111111010000000",
        "01111110111111111110000011100000111111001111111100000111000001111111111011111000",
    ],
    "6": [
        "00011100111111101110000011000000111110001111111111000110110001101111111001111110",
        "00011110111111101100000011000000111111101111111110000011110000111110011101111110",
        "00011110011111100111000001100000111111001111111111100111111000110111111101111110",
        "00011110011111101111000011100000111111001111111111100111111001101111111001111110",
    ],
    "7": [
        "01111111111111110000011100011110000111100011110000111100001110000111100001100000",
        "11111111111111110000111100001111000011100001111000011000011110000111000001110000",
        "11111111111111110000111100011110000111100111100001111000111100001111000001100000",
        "11111111111111110001111100011110000111100111100001111000011100001111000001100000",
        "11111111111111110000111100011110000111100111100001111000011100001111000001100000",
    ],
    "8": [
        "01111110110001101100011001111100011111100111111011000111110001111100011001111110",
        "01111110011001101110011001111100001111100011111011000011110000111110011101111110",
        "01111110111111111110011011101110011111101111111111000111110001111111111101111100",
        "01111110011111100110111001101100001111000111111011100111011001110111111000111100",
        "00011100011111101110011111100110011111000111111011100111111001111110011101111110",
    ],
    "9": [
        "01111111111111111100001111100111111111111111111100000111000000110011111101111100",
        "01111110111111111110001111100011111111111111111100000011000001110111111101100000",
    ],
}


def is_bright_text(r, g, b):
    # Matches bright white text, pale-yellow Gold text (R>210, G>210, B~175..215),
    # and pale-lavender Elixir text (R>210, G~200..235, B>210).
    return r > 205 and g > 195 and b > 165


def read_number_from_box(img: Image.Image, norm_box: tuple, allow_red: bool = False) -> int:
    """
    Reads an integer from a normalized bounding box (nx1, ny1, nx2, ny2)
    using column-projection segmentation and 8x10 template matching.
    Returns -1 if no digits are found.
    """
    W, H = img.size
    x1 = max(0, int(round(norm_box[0] * W)))
    y1 = max(0, int(round(norm_box[1] * H)))
    x2 = min(W - 1, int(round(norm_box[2] * W)))
    y2 = min(H - 1, int(round(norm_box[3] * H)))

    px = img.load()

    def is_digit_pixel(r, g, b):
        if is_bright_text(r, g, b):
            return True
        if allow_red and r > 175 and (r - g) > 55 and (r - b) > 55:
            return True
        return False

    # 1. Find vertical columns containing digit pixels
    cols = []
    for x in range(x1, x2 + 1):
        has_digit = False
        for y in range(y1, y2 + 1):
            r, g, b = px[x, y][:3]
            if is_digit_pixel(r, g, b):
                has_digit = True
                break
        cols.append(has_digit)

    # 2. Group contiguous columns into character segments
    segs = []
    in_seg = False
    start = 0
    min_char_w = max(2, int(round(1.5 * W / 1024.0)))
    for i, c in enumerate(cols):
        if c and not in_seg:
            in_seg = True
            start = x1 + i
        elif not c and in_seg:
            in_seg = False
            end = x1 + i - 1
            if (end - start + 1) >= min_char_w:
                segs.append((start, end))
    if in_seg:
        end = x2
        if (end - start + 1) >= min_char_w:
            segs.append((start, end))

    if not segs:
        return -1

    digits_out = []
    for sx1, sx2 in segs:
        # Tight vertical bounds
        sy1, sy2 = y2, y1
        for y in range(y1, y2 + 1):
            for x in range(sx1, sx2 + 1):
                r, g, b = px[x, y][:3]
                if is_digit_pixel(r, g, b):
                    if y < sy1:
                        sy1 = y
                    if y > sy2:
                        sy2 = y
        cw = max(1, sx2 - sx1 + 1)
        ch = max(1, sy2 - sy1 + 1)

        # Ignore tiny noise specks (must have reasonable digit height)
        if ch < max(5, int(round(7 * H / 575.0))):
            continue

        # Fast path: '1' is uniquely narrow compared to all other digits
        if cw / float(ch) <= 0.42:
            digits_out.append("1")
            continue

        # Resample character box into an 8x10 binary string
        bits = []
        for ry in range(10):
            py_c = min(sy2, sy1 + int(math.floor((ry + 0.5) * ch / 10.0)))
            for rx in range(8):
                px_c = min(sx2, sx1 + int(math.floor((rx + 0.5) * cw / 8.0)))
                r, g, b = px[px_c, py_c][:3]
                bits.append("1" if is_digit_pixel(r, g, b) else "0")
        bit_str = "".join(bits)

        # Nearest-neighbor Hamming distance match across DIGIT_TEMPLATES
        best_digit = "0"
        best_dist = 999
        dist_6 = 999
        dist_8 = 999
        for d, tmpl_list in DIGIT_TEMPLATES.items():
            for tmpl in tmpl_list:
                dist = sum(1 for a, b_ch in zip(bit_str, tmpl) if a != b_ch)
                if dist < best_dist:
                    best_dist = dist
                    best_digit = d
                if d == "6" and dist < dist_6:
                    dist_6 = dist
                if d == "8" and dist < dist_8:
                    dist_8 = dist

        # Disambiguate 6 vs 8: an 8 has a closed upper-right loop wall (ry=2..3, rx=5..6),
        # whereas a 6 curves left and is completely open on the upper-right.
        if best_digit in ("6", "8"):
            upper_right = sum(1 for ry in (2, 3) for rx in (5, 6) if bit_str[ry * 8 + rx] == "1")
            if upper_right >= 2:
                best_digit = "8"
            elif upper_right == 0:
                best_digit = "6"

        digits_out.append(best_digit)

    if not digits_out:
        return -1
    return int("".join(digits_out))


def _to_ref_img(img: Image.Image) -> Image.Image:
    """Normalizes any screenshot (e.g. 1920x1080) to the 1024x575 reference resolution."""
    if img.size != (1024, 575):
        return img.resize((1024, 575), Image.BILINEAR)
    return img


def read_available_loot(img: Image.Image) -> tuple[int, int]:
    """
    Reads Available Gold and Available Elixir from top-left scouting/battle panel.
    Dynamically locates the Gold Coin and Elixir Drop icons along nx=0.027 so it works
    even when an enemy has no clan (which shifts the loot panel up).
    """
    img = _to_ref_img(img)
    W, H = img.size
    px = img.load()
    icon_x = max(0, min(W - 1, int(round(0.0273 * W))))
    y_start = int(round(0.055 * H))
    y_end = int(round(0.220 * H))

    gold_ys = []
    elix_ys = []
    for y in range(y_start, y_end):
        r, g, b = px[icon_x, y][:3]
        # Gold coin icon: bright yellow/gold (high R & G, low B)
        if r > 220 and g > 175 and b < 105:
            gold_ys.append(y)
        # Elixir drop icon: bright magenta/purple (high R & B, low G)
        elif r > 185 and b > 195 and g < 105:
            elix_ys.append(y)

    if gold_ys:
        g_cy = (min(gold_ys) + max(gold_ys)) / (2.0 * H)
        gold_box = (0.041, g_cy - 0.015, 0.145, g_cy + 0.015)
    else:
        gold_box = (0.041, 0.104, 0.145, 0.130)

    if elix_ys:
        e_cy = (min(elix_ys) + max(elix_ys)) / (2.0 * H)
        elix_box = (0.041, e_cy - 0.015, 0.145, e_cy + 0.015)
    else:
        elix_box = (0.041, 0.149, 0.145, 0.175)

    gold = read_number_from_box(img, gold_box)
    elix = read_number_from_box(img, elix_box)
    return gold, elix


def read_storage_resources(img: Image.Image) -> tuple[int, int, bool, bool]:
    """
    Reads player's own Gold and Elixir from top-right storage bars.
    Supports both normal Home Village view and shifted view when 'Buildings & Heroes' panel is open.
    Triggers wall upgrade when Gold or Elixir >= STORAGE_OCR_THRESHOLD.
    Returns: (gold_amount, elixir_amount, gold_nearly_full, elixir_nearly_full)
    """
    img = _to_ref_img(img)
    if is_builder_panel_open(img):
        gold_box = (0.547, 0.026, 0.692, 0.057)
        elix_box = (0.547, 0.085, 0.692, 0.116)
    else:
        gold_box = (0.815, 0.026, 0.960, 0.057)
        elix_box = (0.815, 0.085, 0.960, 0.116)
    gold = read_number_from_box(img, gold_box)
    elix = read_number_from_box(img, elix_box)

    gold_full = gold >= STORAGE_OCR_THRESHOLD
    elix_full = elix >= STORAGE_OCR_THRESHOLD

    return gold, elix, gold_full, elix_full


# ==============================================================================
# WINDOW & INPUT HELPERS
# ==============================================================================
def visible_windows():
    found = []
    console_hwnd = ctypes.windll.kernel32.GetConsoleWindow()
    ignore_terms = (
        "command prompt",
        "powershell",
        "cmd.exe",
        "coc_bot.py",
        "coc_helper.py",
        "brickbybrick",
        "antigravity",
        "farming bot",
        "bot setup",
        "cocbot",
        "visual studio",
        "chrome",
        "edge",
        "firefox",
        "brave",
    )

    def cb(hwnd, _):
        if hwnd == console_hwnd:
            return
        if win32gui.IsWindowVisible(hwnd):
            title = win32gui.GetWindowText(hwnd)
            if title and not any(t in title.lower() for t in ignore_terms):
                found.append((hwnd, title))

    win32gui.EnumWindows(cb, None)
    return found


def find_window(part: str):
    part_low = part.lower()
    for hwnd, title in visible_windows():
        if part_low in title.lower():
            return hwnd
    raise RuntimeError(f'No visible window with "{part}" in its title.')


def client_rect(hwnd):
    left, top = win32gui.ClientToScreen(hwnd, (0, 0))
    _, _, w, h = win32gui.GetClientRect(hwnd)
    return {"left": left, "top": top, "width": w, "height": h}


def snap_window_16_9(hwnd, target_w: int = 1024, target_h: int = 575) -> tuple[int, int]:
    """Resizes a windowed game client area to an exact 16:9 resolution (default 1024x575)."""
    try:
        # Restore window if maximized so SetWindowPos can adjust dimensions
        placement = win32gui.GetWindowPlacement(hwnd)
        if placement[1] == win32con.SW_SHOWMAXIMIZED:
            win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
            time.sleep(0.15)
        left, top, _, _ = win32gui.GetWindowRect(hwnd)
        flags = win32con.SWP_NOZORDER | win32con.SWP_NOACTIVATE
        win32gui.SetWindowPos(hwnd, None, left, top, target_w + 40, target_h + 60, flags)
        c = client_rect(hwnd)
        dw = (target_w + 40) - c["width"]
        dh = (target_h + 60) - c["height"]
        win32gui.SetWindowPos(hwnd, None, left, top, target_w + dw, target_h + dh, flags)
        c = client_rect(hwnd)
        return c["width"], c["height"]
    except Exception:
        c = client_rect(hwnd)
        return c["width"], c["height"]


def grab(hwnd) -> Image.Image:
    with mss.mss() as sct:
        shot = sct.grab(client_rect(hwnd))
    return Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")


def pressed(vk: int) -> bool:
    return (win32api.GetAsyncKeyState(vk) & 0x8000) != 0


def sample_rgb(img: Image.Image, nx: float, ny: float) -> tuple[int, int, int]:
    W, H = img.size
    x = max(0, min(W - 1, int(round(nx * W))))
    y = max(0, min(H - 1, int(round(ny * H))))
    return img.getpixel((x, y))[:3]


def click_norm(hwnd, nx: float, ny: float, jitter_px: int = 3, delay: float = 0.04):
    """Clicks a normalized (0.0..1.0) coordinate inside the game window's client area."""
    rect = client_rect(hwnd)
    if rect["width"] <= 0 or rect["height"] <= 0:
        return

    # Ensure the game window is focused so fullscreen Google Play Games accepts input
    try:
        if win32gui.GetForegroundWindow() != hwnd:
            win32gui.SetForegroundWindow(hwnd)
            time.sleep(0.08)
    except Exception:
        pass

    jx = random.randint(-jitter_px, jitter_px) if jitter_px > 0 else 0
    jy = random.randint(-jitter_px, jitter_px) if jitter_px > 0 else 0
    sx = rect["left"] + int(round(nx * rect["width"])) + jx
    sy = rect["top"] + int(round(ny * rect["height"])) + jy

    win32api.SetCursorPos((sx, sy))
    time.sleep(0.010)
    win32api.mouse_event(win32con.MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
    time.sleep(random.uniform(0.012, 0.022))
    win32api.mouse_event(win32con.MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)
    if delay > 0:
        time.sleep(delay)


def press_key(vk_char: str, delay: float = 0.04):
    """Sends a key press (e.g. '1' for troop slot 1 in Google Play Games PC)."""
    vk = ord(vk_char.upper())
    win32api.keybd_event(vk, 0, 0, 0)
    time.sleep(0.020)
    win32api.keybd_event(vk, 0, win32con.KEYEVENTF_KEYUP, 0)
    if delay > 0:
        time.sleep(delay)


# ==============================================================================
# SCREEN STATE DETECTION
# ==============================================================================
def is_next_button_visible(img: Image.Image) -> bool:
    """Checks for the bright orange 'Next' button at bottom-right during scouting."""
    r, g, b = sample_rgb(img, 0.918, 0.757)
    return r > 220 and 150 < g < 225 and b < 115


def is_find_match_visible(img: Image.Image) -> bool:
    """Checks for the orange/yellow 'Find a Match' button on the Battle tab."""
    r, g, b = sample_rgb(img, 0.137, 0.695)
    return r > 215 and 140 < g < 215 and b < 100


def is_army_attack_modal_visible(img: Image.Image) -> bool:
    """Checks for the bright lime-green 'Attack!' button in the pre-battle army popup."""
    r, g, b = sample_rgb(img, 0.820, 0.838)
    return g > 210 and g > r + 25 and b < 190


def is_end_or_surrender_visible(img: Image.Image) -> bool:
    """Checks if the red 'End Battle' / 'Surrender' button is present at bottom-left."""
    r, g, b = sample_rgb(img, 0.059, 0.772)
    return r > 210 and g < 130 and b < 135


def is_home_village_visible(img: Image.Image) -> bool:
    """Checks for the bright yellow/gold 'Build' button (bottom-right) or open Builder panel on the Home Village."""
    r, g, b = sample_rgb(img, 0.962, 0.870)
    if r > 180 and g > 130 and b < 80:
        return True
    return is_builder_panel_open(img)


def is_return_home_visible(img: Image.Image) -> bool:
    """Checks if the green 'Return Home' button is visible on the victory/defeat screen."""
    # Cannot be on Return Home if we are already at Home Village
    if is_home_village_visible(img):
        return False

    def _is_rh_green(rgb):
        r, g, b = rgb
        return g >= 150 and (g - r) > 35 and (g - b) > 75

    if not (_is_rh_green(sample_rgb(img, 0.480, 0.890)) and _is_rh_green(sample_rgb(img, 0.520, 0.890))):
        return False

    # The button has a dark shadow border below it (ny=0.920)
    r_s, g_s, b_s = sample_rgb(img, 0.500, 0.920)
    return max(r_s, g_s, b_s) < 65


# ==============================================================================
# BOT ACTIONS
# ==============================================================================
def load_deploy_diamond():
    """Loads calibrated zoomed-out deployment polygon from deploy_diamond.json (if present)."""
    global DEPLOY_HEXAGON
    if DEPLOY_FILE.exists():
        try:
            data = json.loads(DEPLOY_FILE.read_text())
            if "deploy_hexagon" in data and isinstance(data["deploy_hexagon"], list) and len(data["deploy_hexagon"]) >= 4:
                DEPLOY_HEXAGON = [tuple(p) for p in data["deploy_hexagon"]]
                log_msg(f"[Deploy] Loaded {len(DEPLOY_HEXAGON)}-point hexagon from {DEPLOY_FILE}")
            elif "diamond_top" in data:
                # Legacy 4-point format
                for k in ("diamond_top", "diamond_right", "diamond_bottom", "diamond_left"):
                    COORDS[k] = tuple(data[k])
                DEPLOY_HEXAGON = [
                    COORDS["diamond_top"],
                    COORDS["diamond_right"],
                    COORDS["diamond_bottom"],
                    COORDS["diamond_left"],
                ]
                log_msg(f"[Deploy] Loaded legacy 4-point diamond from {DEPLOY_FILE}")
        except Exception as e:
            log_msg(f"[Deploy] Could not read {DEPLOY_FILE}: {e} (using default hexagon)")
    else:
        log_msg("[Deploy] Using calibrated hexagon deployment path.")


def zoom_out_fully(hwnd):
    """Scrolls the mouse wheel down over the map to fully zoom out."""
    rect = client_rect(hwnd)
    try:
        if win32gui.GetForegroundWindow() != hwnd:
            win32gui.SetForegroundWindow(hwnd)
            time.sleep(0.15)
    except Exception:
        pass
    cx = rect["left"] + int(0.50 * rect["width"])
    cy = rect["top"] + int(0.45 * rect["height"])
    win32api.SetCursorPos((cx, cy))
    time.sleep(0.02)
    for _ in range(ZOOM_OUT_NOTCHES):
        win32api.mouse_event(win32con.MOUSEEVENTF_WHEEL, 0, 0, -120, 0)
        time.sleep(0.015)
    time.sleep(0.25)  # let the camera settle


def troop_slot1_has_troops(img: Image.Image) -> bool:
    """Slot 1 card is colorful while troops remain and turns grayscale at x0."""
    for nx, ny in ((0.156, 0.896), (0.171, 0.913), (0.181, 0.939)):
        r, g, b = sample_rgb(img, nx, ny)
        if max(r, g, b) - min(r, g, b) > 35:
            return True
    return False


def generate_perimeter_points(count: int, scale: float = 1.0) -> list[tuple[float, float]]:
    """
    Generates `count` points evenly spaced along the 6 edges of the deploy
    hexagon, scaled inward/outward around its centroid.
    Points that fall on HUD/buttons or off-screen are safely excluded.
    """
    vertices = list(DEPLOY_HEXAGON)
    n_v = len(vertices)
    cx = sum(v[0] for v in vertices) / float(n_v)
    cy = sum(v[1] for v in vertices) / float(n_v)
    vertices = [(cx + (x - cx) * scale, cy + (y - cy) * scale) for x, y in vertices]

    edge_lengths = []
    for i in range(n_v):
        x1, y1 = vertices[i]
        x2, y2 = vertices[(i + 1) % n_v]
        edge_lengths.append(math.hypot(x2 - x1, y2 - y1))
    total_len = sum(edge_lengths)

    pts = []
    for i in range(count):
        target_dist = (i / float(count)) * total_len
        curr_dist = 0.0
        for edge_idx, elen in enumerate(edge_lengths):
            if curr_dist + elen >= target_dist or edge_idx == n_v - 1:
                t = (target_dist - curr_dist) / elen if elen > 0 else 0.0
                x1, y1 = vertices[edge_idx]
                x2, y2 = vertices[(edge_idx + 1) % n_v]
                x = x1 + t * (x2 - x1)
                y = y1 + t * (y2 - y1)
                break
            curr_dist += elen

        # Skip top HUD corners, troop bar (bottom), and Surrender/Next buttons
        if not (0.02 <= x <= 0.98 and 0.035 <= y <= 0.865):
            continue
        if x < 0.13 and y > 0.72:
            continue
        if x > 0.87 and y > 0.72:
            continue
        pts.append((round(x, 4), round(y, 4)))
    return pts


def deploy_momma_all_around(hwnd):
    """
    1. Fully zooms out.
    2. Selects M.O.M.M.A (Slot 1).
    3. Taps evenly along the hexagonal perimeter path. If troops remain (taps landed
       on obstacles/no-deploy zone), retries on progressively smaller scaled rings.
    4. Stops the moment Slot 1 reaches x0, so heroes/spells are never deployed.
    """
    log_msg("[Attack] Zooming out fully...")
    zoom_out_fully(hwnd)

    log_msg("[Attack] Selecting M.O.M.M.A (Slot 1)...")
    click_norm(hwnd, *COORDS["troop_slot_1"], jitter_px=2, delay=0.08)

    for scale in DEPLOY_RING_SCALES:
        pts = generate_perimeter_points(TROOP_COUNT, scale)
        log_msg(f"[Attack] Deploying along hexagon scale={scale:.2f} ({len(pts)} taps)...")
        for nx, ny in pts:
            if pressed(VK_F9) or BotState.should_stop():
                return
            click_norm(hwnd, nx, ny, jitter_px=2, delay=0.015)
            if not troop_slot1_has_troops(grab(hwnd)):
                log_msg("[Attack] All M.O.M.M.As deployed.")
                return
        # Re-select slot 1 before next ring (in case selection was lost)
        click_norm(hwnd, *COORDS["troop_slot_1"], jitter_px=2, delay=0.08)

    log_msg("[Attack] Hexagon deployment completed.")


def drag_norm(hwnd, nx1: float, ny1: float, nx2: float, ny2: float, steps: int = 28, duration: float = 0.40):
    """Smoothly drags from (nx1, ny1) to (nx2, ny2) inside the window without inertial momentum."""
    rect = client_rect(hwnd)
    if rect["width"] <= 0 or rect["height"] <= 0:
        return
    sx1 = rect["left"] + int(round(nx1 * rect["width"]))
    sy1 = rect["top"] + int(round(ny1 * rect["height"]))
    sx2 = rect["left"] + int(round(nx2 * rect["width"]))
    sy2 = rect["top"] + int(round(ny2 * rect["height"]))

    win32api.SetCursorPos((sx1, sy1))
    time.sleep(0.02)
    win32api.mouse_event(win32con.MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
    time.sleep(0.02)
    for i in range(1, steps + 1):
        if pressed(VK_F9) or BotState.should_stop():
            win32api.mouse_event(win32con.MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)
            return
        t = i / float(steps)
        cx = int(round(sx1 + t * (sx2 - sx1)))
        cy = int(round(sy1 + t * (sy2 - sy1)))
        win32api.SetCursorPos((cx, cy))
        time.sleep(duration / float(steps))
    # CRITICAL: Pause at end position before releasing mouse to cancel kinetic momentum scroll
    time.sleep(0.12)
    win32api.mouse_event(win32con.MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)
    # Give the list time to come to a complete dead stop
    time.sleep(0.35)


def read_panel_row_price(img: Image.Image, by1: int, by2: int) -> int:
    """
    Reads the upgrade price for a suggestion row in the right panel.
    Uses the fixed vertical offset below the row title where the price digits sit.
    """
    img = _to_ref_img(img)
    W, H = img.size
    box = (0.880, (by1 + 13) / float(H), 0.975, (by1 + 23) / float(H))
    return read_number_from_box(img, box, allow_red=True)


def find_all_wall_rows_in_builder_panel(img: Image.Image) -> list[dict]:
    """
    Scans the right-side 'Buildings & Heroes' panel (nx=0.772..0.850, ny=0.08..0.90)
    for all 'Wall' rows by matching the 4-character width signature of 'W-a-l-l'.
    Returns a list of rows sorted by upgrade price ascending (lowest level wall first).
    """
    img = _to_ref_img(img)
    W, H = img.size
    px = img.load()
    x1 = int(round(0.772 * W))
    x2 = int(round(0.850 * W))
    y_start = int(round(0.070 * H))
    y_end = int(round(0.90 * H))
    min_bh = max(5, int(round(5 * H / 575.0)))

    row_has_white = []
    for y in range(y_start, y_end + 1):
        has = any(px[x, y][0] > 200 and px[x, y][1] > 200 and px[x, y][2] > 200 for x in range(x1, x2 + 1))
        row_has_white.append(has)

    bands = []
    in_b = False
    bs = 0
    for i, has in enumerate(row_has_white):
        if has and not in_b:
            in_b = True
            bs = y_start + i
        elif not has and in_b:
            in_b = False
            be = y_start + i - 1
            if (be - bs + 1) >= min_bh:
                bands.append((bs, be))

    wall_rows = []
    for by1, by2 in bands:
        bh = by2 - by1 + 1
        cols = [
            any(px[x, y][0] > 200 and px[x, y][1] > 200 and px[x, y][2] > 200 for y in range(by1, by2 + 1))
            for x in range(x1, x2 + 1)
        ]
        segs = []
        in_s = False
        ss = 0
        for i, has in enumerate(cols):
            if has and not in_s:
                in_s = True
                ss = x1 + i
            elif not has and in_s:
                in_s = False
                segs.append((ss, x1 + i - 1))
        if in_s:
            segs.append((ss, x2))

        # 'Wall' must be the FIRST word on the row (s_idx in 0, 1)
        for s_idx in range(min(2, max(0, len(segs) - 3))):
            w0 = segs[s_idx][1] - segs[s_idx][0] + 1
            w1 = segs[s_idx+1][1] - segs[s_idx+1][0] + 1
            w2 = segs[s_idx+2][1] - segs[s_idx+2][0] + 1
            w3 = segs[s_idx+3][1] - segs[s_idx+3][0] + 1
            w4 = segs[s_idx+4][1] - segs[s_idx+4][0] + 1 if len(segs) > s_idx + 4 else 0

            # W is very wide (>= 1.05 * bh), a is medium, l is narrow, l is narrow, followed by 'x' or end of row
            if (w0 >= bh * 1.05 and
                bh * 0.45 <= w1 <= bh * 0.85 and
                w2 <= bh * 0.40 and
                w3 <= bh * 0.40 and
                (len(segs) == s_idx + 4 or w4 >= bh * 0.35)):

                # Verify that 'W' has a center peak (not hollow like 'H')
                w_x1, w_x2 = segs[s_idx]
                w_mid_x = (w_x1 + w_x2) // 2
                top_y = by1 + int(round(bh * 0.25))
                has_w_center = any(px[x, top_y][0] > 180 and px[x, top_y][1] > 180 and px[x, top_y][2] > 180
                                  for x in range(w_mid_x - 1, w_mid_x + 2))
                if has_w_center:
                    ny = (by1 + by2) / (2.0 * H)
                    price = read_panel_row_price(img, by1, by2)
                    wall_rows.append({
                        "ny": ny,
                        "by1": by1,
                        "by2": by2,
                        "bh": bh,
                        "price": price if price > 0 else 999_999_999,
                    })
                    break

    # Sort lowest price (lowest level) first; break ties by bottom-most row first
    wall_rows.sort(key=lambda r: (r["price"], -r["by1"]))
    return wall_rows


def find_wall_row_in_builder_panel(img: Image.Image) -> float | None:
    """Returns the normalized Y of the lowest level 'Wall' row in the Builder panel, or None."""
    rows = find_all_wall_rows_in_builder_panel(img)
    return rows[0]["ny"] if rows else None


def is_builder_panel_open(img: Image.Image) -> bool:
    """Checks for the red X close button at top-right (nx ~ 0.965..0.992, ny ~ 0.018..0.048)."""
    img = _to_ref_img(img)
    W, H = img.size
    px = img.load()
    cx1, cx2 = int(0.965 * W), int(0.992 * W)
    cy1, cy2 = int(0.018 * H), int(0.048 * H)
    red_pts = sum(
        1 for y in range(cy1, cy2 + 1)
        for x in range(cx1, cx2 + 1)
        if px[x, y][0] > 160 and px[x, y][1] < 70 and px[x, y][2] < 70
    )
    return red_pts >= 12


def open_builder_panel(hwnd) -> bool:
    """Safely opens the Builder suggestions panel (verifies red X close button appears)."""
    img = grab(hwnd)
    if is_builder_panel_open(img):
        return True

    # Try bottom-right builder icon (0.925, 0.785)
    click_norm(hwnd, 0.925, 0.785, delay=0.50)
    img = grab(hwnd)
    if is_builder_panel_open(img):
        return True

    # Try top builder bar (0.870, 0.210)
    click_norm(hwnd, 0.870, 0.210, delay=0.50)
    img = grab(hwnd)
    if is_builder_panel_open(img):
        return True

    return False


def scroll_builder_panel_down(hwnd):
    """
    Scrolls down the Builder suggestions panel using mouse wheel.
    Positions cursor at panel center (0.860, 0.500) and wheels down 6 notches.
    Waits for momentum scrolling to come to a complete dead stop.
    """
    rect = client_rect(hwnd)
    if rect["width"] <= 0 or rect["height"] <= 0:
        return

    cx = rect["left"] + int(round(0.860 * rect["width"]))
    cy = rect["top"] + int(round(0.500 * rect["height"]))
    win32api.SetCursorPos((cx, cy))
    time.sleep(0.04)
    for _ in range(6):
        win32api.mouse_event(win32con.MOUSEEVENTF_WHEEL, 0, 0, -120, 0)
        time.sleep(0.025)
    time.sleep(0.65)


def hover_and_click_wall_row(hwnd, target_ny: float) -> bool:
    """
    Moves cursor directly over target wall row label (nx=0.800), hovers briefly to ensure list is stationary,
    clicks the row, and waits for village camera to focus on the wall.
    """
    rect = client_rect(hwnd)
    if rect["width"] <= 0 or rect["height"] <= 0:
        return False
    hx = rect["left"] + int(round(0.800 * rect["width"]))
    hy = rect["top"] + int(round(target_ny * rect["height"]))

    win32api.SetCursorPos((hx, hy))
    time.sleep(0.20)

    win32api.mouse_event(win32con.MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
    time.sleep(0.035)
    win32api.mouse_event(win32con.MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)
    time.sleep(0.50)  # Wait for village camera to center on wall
    return True


STANDARD_WALL_BAR = {
    "gold_icon_nx": 0.569,
    "elix_icon_nx": 0.649,
    "step_nx": 0.080,
    "btn_ny": 0.820,
    "gold_btn_nx": 0.541,
    "elix_btn_nx": 0.621,
    "upgrade_more_nx": 0.460,
    "add1_nx": 0.460,
    "add10_nx": 0.380,
    "remove_nx": 0.300,
    "gold_price_box": (0.501, 0.748, 0.563, 0.772),
    "elix_price_box": (0.581, 0.748, 0.643, 0.772),
}


def locate_wall_bar(img: Image.Image) -> dict:
    """
    Dynamically locates the bottom Wall action bar anchored by the unique Cyan Ring Button
    and locally validates the magenta Elixir drop icon and yellow Gold coin icon.
    Works seamlessly across all resolutions (1024x575, 1920x1080, etc.), whether the
    'Buildings & Heroes' panel is open or closed, and whether >= 10 walls or < 10 walls exist.
    """
    img = _to_ref_img(img)
    W, H = img.size
    px = img.load()

    # 1. Locate the Cyan Ring Button cluster (0.30..0.85 W, 0.75..0.88 H)
    cyan_pts = [
        (x, y) for x in range(int(0.30 * W), int(0.85 * W))
        for y in range(int(0.75 * H), int(0.88 * H))
        if px[x, y][0] < 55 and 125 < px[x, y][1] < 220 and px[x, y][2] > 185
    ]
    if not cyan_pts:
        return {"found": False}

    xs = sorted(p[0] for p in cyan_pts)
    med_x = xs[len(xs) // 2]
    cluster = [p for p in cyan_pts if abs(p[0] - med_x) < 0.045 * W]
    if len(cluster) < 80:
        return {"found": False}

    ring_x = sum(p[0] for p in cluster) / float(len(cluster))
    ring_y1 = min(p[1] for p in cluster)

    # 2. Locate the magenta Elixir drop icon STRICTLY INSIDE the Upgrade button card
    # (y in ring_y1 + 2 .. ring_y1 + 14 so map buildings like Elixir Storages above the card never interfere)
    elix_pts = [
        (x, y) for x in range(max(0, int(ring_x - 62)), min(W, int(ring_x - 42)))
        for y in range(max(0, ring_y1 + 2), min(H, ring_y1 + 14))
        if px[x, y][0] > 180 and px[x, y][2] > 180 and px[x, y][1] < 115 and (px[x, y][0] - px[x, y][1]) > 75
    ]
    if len(elix_pts) < 8:
        return {"found": False}
    elix_x = sum(p[0] for p in elix_pts) / float(len(elix_pts))
    elix_y = sum(p[1] for p in elix_pts) / float(len(elix_pts))

    # 3. Validate the yellow Gold coin icon on the same horizontal line (elix_y) one button to the left
    gold_pts = [
        (x, y) for x in range(max(0, int(elix_x - 90)), min(W, int(elix_x - 74)))
        for y in range(max(0, int(elix_y - 5)), min(H, int(elix_y + 6)))
        if px[x, y][0] > 180 and px[x, y][1] > 140 and px[x, y][2] < 100
    ]
    if len(gold_pts) < 5:
        return {"found": False}

    # Invariant Clash of Clans button pitch across all 5/6/7-button layouts
    step = 0.0804
    ex = elix_x / float(W)
    ey = elix_y / float(H)
    gx = ex - step
    btn_ny = 0.820

    elix_btn_nx = ex - 0.0275
    gold_btn_nx = elix_btn_nx - 1.0 * step
    ug_more_nx = elix_btn_nx - 2.0 * step
    slot3_nx = elix_btn_nx - 3.0 * step
    slot4_nx = elix_btn_nx - 4.0 * step

    # Check for the bright blue 'Info' ('i') icon at slot4 (present ONLY in Single-Wall Mode)
    ix1, ix2 = max(0, int((slot4_nx - 0.018) * W)), min(W, int((slot4_nx + 0.018) * W))
    iy1, iy2 = max(0, int(0.775 * H)), min(H, int(0.825 * H))
    info_area = max(1, (ix2 - ix1) * (iy2 - iy1))
    info_blue = sum(
        1 for y in range(iy1, iy2)
        for x in range(ix1, ix2)
        if px[x, y][0] < 95 and 115 < px[x, y][1] < 195 and px[x, y][2] > 170 and (px[x, y][2] - px[x, y][0]) > 85
    )
    info_ratio = info_blue / float(info_area)

    # Check for the bright white '+' badge on the right side of 'Upgrade More' (present ONLY in Single-Wall Mode)
    plus_white = sum(
        1 for y in range(int(0.775 * H), int(0.812 * H))
        for x in range(int((ug_more_nx + 0.008) * W), int((ug_more_nx + 0.026) * W))
        if px[x, y][0] > 230 and px[x, y][1] > 230 and px[x, y][2] > 230
    )

    # Check if a 4th button card to the left of Gold ('slot4') exists.
    # When < 10 walls of this level exist in the village (e.g. 'Wall x 2'), Clash of Clans omits
    # the 'Add Wall +10' button, leaving only [Remove Wall -1] at slot3 and [Add Wall +1] at slot2.
    top_y = int(round(elix_y)) - 6
    cx4 = int(round(slot4_nx * W))
    slot4_bevel = sum(
        1 for x in range(max(0, cx4 - 22), min(W, cx4 + 23))
        if any(px[x, y][0] > 210 and px[x, y][1] > 205 and px[x, y][2] > 190
               for y in range(max(0, top_y - 2), min(H, top_y + 3)))
    )
    has_add10 = slot4_bevel >= 35
    remove_nx = slot4_nx if has_add10 else slot3_nx

    return {
        "gold_icon_nx": gx,
        "elix_icon_nx": ex,
        "elix_icon_ny": ey,
        "step_nx": step,
        "btn_ny": btn_ny,
        "gold_btn_nx": gold_btn_nx,
        "elix_btn_nx": elix_btn_nx,
        "upgrade_more_nx": ug_more_nx,
        "add1_nx": ug_more_nx,
        "add10_nx": slot3_nx,
        "remove_nx": remove_nx,
        "has_add10": has_add10,
        "gold_price_box": (gx - 0.054, ey - 0.006, gx - 0.008, ey + 0.006),
        "elix_price_box": (ex - 0.054, ey - 0.006, ex - 0.008, ey + 0.006),
        "is_single_mode": (info_ratio >= 0.15) or (plus_white >= 35),
        "is_multi_mode": (info_ratio < 0.05) and (plus_white < 25),
        "found": True,
    }


def is_wall_selected(img: Image.Image) -> bool:
    """
    Checks if a Wall is currently selected on the map.
    Only walls have the Cyan Wall Ring button and Gold/Elixir upgrade buttons aligned.
    Non-wall buildings (e.g. Elixir Collector) NEVER have this layout and return False.
    """
    bar = locate_wall_bar(img)
    return bar.get("found", False)


def check_btn_label_color(img: Image.Image, bx_nx: float, by_ny: float) -> tuple[bool, bool]:
    """
    Checks if a button's bottom label ('Remove Wall', 'Add Wall') or badge (+10, +1, -1)
    is RED (disabled) vs WHITE/GREEN (enabled).
    Returns (is_red, is_white).
    """
    img = _to_ref_img(img)
    W, H = img.size
    px = img.load()
    bx = int(round(bx_nx * W))
    by = int(round(by_ny * H))
    rw = int(round(0.025 * W))
    y1 = int(round(by + 0.005 * H))
    y2 = int(round(by + 0.038 * H))
    red_pts = white_pts = 0
    for y in range(max(0, y1), min(H, y2)):
        for x in range(max(0, bx - rw), min(W, bx + rw)):
            r, g, b = px[x, y][:3]
            if r > 180 and r - g > 50 and r - b > 50:
                red_pts += 1
            elif r > 200 and g > 200 and b > 200:
                white_pts += 1

    # Check for green badge number (+10 / +1)
    badge_green = 0
    for y in range(int(by - 0.030 * H), int(by + 0.005 * H)):
        for x in range(bx, int(bx + 0.030 * W)):
            r, g, b = px[x, y][:3]
            if g > 170 and g - r > 40 and g - b > 70:
                badge_green += 1

    is_white = (white_pts > red_pts and white_pts >= 12) or (badge_green >= 10)
    is_red = (red_pts > white_pts and red_pts >= 12) and (badge_green < 10)
    return is_red, is_white


def price_box_signature(img: Image.Image, bar: dict) -> tuple[int, int, int, int]:
    """Returns (gold_red, gold_white, elix_red, elix_white) pixel counts to detect price changes."""
    img = _to_ref_img(img)
    def counts(box):
        W, H = img.size
        px = img.load()
        x1, y1 = max(0, int(box[0] * W)), max(0, int(box[1] * H))
        x2, y2 = min(W - 1, int(box[2] * W)), min(H - 1, int(box[3] * H))
        red = white = 0
        for y in range(y1, y2 + 1):
            for x in range(x1, x2 + 1):
                r, g, b = px[x, y][:3]
                if r > 175 and r - g > 55 and r - b > 55:
                    red += 1
                elif r > 205 and g > 205 and b > 200:
                    white += 1
        return red, white

    gr, gw = counts(bar["gold_price_box"])
    er, ew = counts(bar["elix_price_box"])
    return (gr, gw, er, ew)


def wall_prices_affordable(img: Image.Image, bar: dict | None = None) -> tuple[bool, bool]:
    """Returns (gold_affordable, elixir_affordable) from the price text color."""
    if bar is None or not bar.get("found", False):
        bar = locate_wall_bar(img)
    if not bar.get("found", False):
        return False, False
    gr, gw, er, ew = price_box_signature(img, bar)
    return (gw > gr and gw >= 5), (ew > er and ew >= 5)


def close_builder_panel_if_open(hwnd):
    """Closes the Builder suggestions panel if currently open."""
    img = grab(hwnd)
    if is_builder_panel_open(img):
        click_norm(hwnd, *COORDS["builder_panel_close"], delay=0.30)


def deselect_all(hwnd):
    """Cleanly deselects any selected building/wall without closing the Builder panel."""
    click_norm(hwnd, 0.040, 0.350, delay=0.25)


def find_wall_confirm_button(img: Image.Image) -> tuple[float, float, str] | None:
    """
    Locates the confirm button for wall upgrades:
    1. Multi-wall popup: Dialog card in center with orange 'Cancel' on left
       and lime-green 'Okay' on right. Returns (nx, ny, 'multi').
    2. Single-wall popup: Green 'Confirm' button at bottom-right. Returns (nx, ny, 'single').
    Returns (nx, ny, kind) or None.
    """
    img = _to_ref_img(img)
    W, H = img.size
    px = img.load()

    # Check 1: Multi-wall popup dialog ('Upgrade Walls')
    # Check dialog center background (light card at nx=0.50, ny=0.45)
    cr, cg, cb = px[int(0.50 * W), int(0.45 * H)][:3]
    has_dialog = (cr > 180 and cg > 180 and cb > 170 and abs(cr - cg) < 30 and abs(cg - cb) < 30)
    if has_dialog:
        green_pts = []
        for y in range(int(0.55 * H), int(0.70 * H), 2):
            for x in range(int(0.50 * W), int(0.70 * W), 2):
                r, g, b = px[x, y][:3]
                if g > 150 and g >= r + 15 and g >= b + 40:
                    green_pts.append((x, y))

        orange_pts = []
        for y in range(int(0.55 * H), int(0.70 * H), 2):
            for x in range(int(0.30 * W), int(0.50 * W), 2):
                r, g, b = px[x, y][:3]
                if r > 170 and 70 < g < 210 and b < 130 and r >= g + 20:
                    orange_pts.append((x, y))

        if len(green_pts) >= 20 and len(orange_pts) >= 20:
            gx = sum(p[0] for p in green_pts) / float(len(green_pts))
            gy = sum(p[1] for p in green_pts) / float(len(green_pts))
            return (gx / W, gy / H, "multi")

    # Check 2: Single-wall confirm popup (bottom-right green button inside 'Upgrade Wall to Level X?' dialog)
    dr, dg, db = px[int(0.65 * W), int(0.35 * H)][:3]
    has_single_dialog = (dr > 195 and dg > 195 and db > 195 and abs(dr - dg) < 20 and abs(dg - db) < 20)
    sr, sg, sb = px[int(0.705 * W), int(0.862 * H)][:3]
    if has_single_dialog and sg > 140 and sg - sr > 35 and sg - sb > 45:
        return (0.705, 0.862, "single")

    return None


def is_no_more_walls_banner_visible(img: Image.Image) -> bool:
    """
    Detects the red floating banner 'No more walls at that level to add to your selection.'
    across the upper-middle screen (nx=0.25..0.75, ny=0.268..0.302).
    """
    img = _to_ref_img(img)
    W, H = img.size
    px = img.load()
    banner_red = sum(
        1 for y in range(int(0.268 * H), int(0.302 * H))
        for x in range(int(0.25 * W), int(0.75 * W))
        if px[x, y][0] > 190 and px[x, y][1] < 45 and px[x, y][2] < 45
    )
    return banner_red >= 250


def detect_wall_confirm_popup(img: Image.Image):
    """Backwards compatibility helper."""
    target = find_wall_confirm_button(img)
    return target[2] if target else None


def upgrade_walls_if_needed(hwnd, img: Image.Image):
    """
    Checks if Gold or Elixir >= STORAGE_OCR_THRESHOLD at Home Village.
    If so, repeatedly upgrades walls following the user's exact flow:
    - Rule 1: If text is red for both Gold and Elixir on a single wall -> do NOT upgrade (start farming).
    - Rule 2: If text is white for either Gold or Elixir on a single wall -> click 'Upgrade More' (Button 3).
              NEVER click 'Info' or 'Select Row'!
    - Rule 3: In Multi-Wall Mode:
              * If Add Wall +10 is white, click '+10'.
              * If Add Wall +10 is red, click 'Add Wall +1'.
              * If both Gold and Elixir are red, click 'Remove Wall -1' until affordable.
              * Upgrade with the affordable resource.
    - Leaves Builder panel open between batches to maximize speed.
    """
    gold, elix, gold_full, elix_full = read_storage_resources(img)
    log_msg(
        f"[Home] Storage reading -> Gold: {gold:,} (upgrade={gold_full}) | "
        f"Elixir: {elix:,} (upgrade={elix_full})"
    )

    if not (gold_full or elix_full):
        return

    # Determine initial preference based on which storage is nearly full
    preferred_resource = "elixir" if (elix_full and not gold_full) else "gold"
    log_msg(f"[Walls] Storage nearly full (Gold={gold_full}, Elixir={elix_full}, Preferred={preferred_resource.upper()})! Starting wall upgrade loop...")

    upgrades_done = 0
    for upgrade_cycle in range(50):
        if pressed(VK_F9) or BotState.should_stop():
            return

        # 1. Open the Builder suggestions panel if not already open
        if not is_builder_panel_open(grab(hwnd)):
            if not open_builder_panel(hwnd):
                log_msg("[Walls] Could not open Builder suggestions panel. Skipping wall upgrades.")
                break

        # 2. Search for Wall rows in the Builder panel, scrolling down if needed
        wall_target = None
        for scroll_attempt in range(7):
            if pressed(VK_F9) or BotState.should_stop():
                return
            panel_img = grab(hwnd)
            wall_rows = find_all_wall_rows_in_builder_panel(panel_img)
            if wall_rows:
                if scroll_attempt > 0:
                    # Ensure list momentum has completely stopped and re-read stationary coordinate
                    time.sleep(0.25)
                    settled_rows = find_all_wall_rows_in_builder_panel(grab(hwnd))
                    if settled_rows:
                        wall_rows = settled_rows
                wall_target = wall_rows[0]  # Lowest price / lowest level wall row
                log_msg(
                    f"[Walls] Found {len(wall_rows)} Wall row(s). Selecting lowest level "
                    f"(price={wall_target['price']:,}) at ny={wall_target['ny']:.3f} "
                    f"(after {scroll_attempt} scrolls)"
                )
                break
            log_msg(f"[Walls] 'Wall' not visible yet -> scrolling down panel (attempt {scroll_attempt + 1}/6)...")
            scroll_builder_panel_down(hwnd)

        if wall_target is None:
            log_msg("[Walls] No more 'Wall' rows found in Builder panel. Closing panel...")
            close_builder_panel_if_open(hwnd)
            deselect_all(hwnd)
            break

        # 3. Click directly on the wall row
        log_msg(f"[Walls] Clicking wall row (ny={wall_target['ny']:.3f})...")
        hover_and_click_wall_row(hwnd, wall_target["ny"])

        # Wait briefly for village camera to focus on wall
        time.sleep(0.40)
        selected_img = grab(hwnd)

        # 4. Validate that a Wall was actually selected
        if not is_wall_selected(selected_img):
            log_msg("[Walls] Misclick detected: non-wall selected! Deselecting and retrying...")
            deselect_all(hwnd)
            continue

        bar = locate_wall_bar(selected_img)

        # 5. Rule 1: 'If the text is red for Gold and Elixir then do not upgrade'
        g_ok, e_ok = wall_prices_affordable(selected_img, bar)
        if not g_ok and not e_ok:
            log_msg("[Walls] Rule 1: Single wall prices are RED for both Gold and Elixir! Starting farming.")
            close_builder_panel_if_open(hwnd)
            deselect_all(hwnd)
            break

        # 6. Rule 2: 'If the text is white for either Gold or Elixir then click Upgrade More'
        #    Unless 'Upgrade More' is RED/disabled or 'No more walls at that level' is shown -> upgrade directly!
        # FORBIDDEN: NEVER click Info or Select Row!
        single_wall_direct = False
        if bar.get("is_single_mode", True):
            ug_more_red, ug_more_wh = check_btn_label_color(selected_img, bar["upgrade_more_nx"], bar["btn_ny"])
            if ug_more_red or not ug_more_wh or is_no_more_walls_banner_visible(selected_img):
                log_msg("[Walls] 'Upgrade More' is disabled/RED ('No more walls at that level') -> Upgrading single wall directly with Gold/Elixir!")
                single_wall_direct = True
            else:
                log_msg(f"[Walls] Rule 2: Single wall is affordable -> Clicking 'Upgrade More' at nx={bar['upgrade_more_nx']:.3f}...")
                click_norm(hwnd, bar["upgrade_more_nx"], bar["btn_ny"], jitter_px=1, delay=0.25)

                # Wait for Single-Wall '+' badge to disappear and Multi-Wall bar to settle
                multi_ready = False
                for wait_i in range(25):  # poll up to 2.5s
                    time.sleep(0.10)
                    cur_img = grab(hwnd)
                    if is_no_more_walls_banner_visible(cur_img):
                        log_msg("[Walls] 'No more walls at that level to add to your selection.' detected -> Upgrading single wall directly!")
                        single_wall_direct = True
                        break
                    b = locate_wall_bar(cur_img)
                    if not b.get("found", False) or not b.get("is_multi_mode", False):
                        continue
                    # Let the slide animation come to a complete stop
                    time.sleep(0.20)
                    cur_img = grab(hwnd)
                    b = locate_wall_bar(cur_img)
                    if b.get("found", False) and b.get("is_multi_mode", False):
                        bar = b
                        g_ok, e_ok = wall_prices_affordable(cur_img, bar)
                        has_a10 = bar.get("has_add10", True)
                        a10_wh = check_btn_label_color(cur_img, bar["add10_nx"], bar["btn_ny"])[1] if has_a10 else False
                        _, a1_wh = check_btn_label_color(cur_img, bar["add1_nx"], bar["btn_ny"])
                        multi_ready = True
                        log_msg(f"[Walls] Multi-wall mode active after {(wait_i + 1) * 0.10 + 0.20:.2f}s (GoldOk={g_ok}, ElixirOk={e_ok}, HasAdd10={has_a10}, Add10={a10_wh}, Add1={a1_wh})")
                        break

                if not multi_ready and not single_wall_direct:
                    cur_img = grab(hwnd)
                    b = locate_wall_bar(cur_img)
                    if b.get("found", False) and b.get("is_single_mode", False):
                        log_msg("[Walls] Still in single-wall mode (only 1 wall available) -> Upgrading single wall directly!")
                        bar = b
                        single_wall_direct = True
                    else:
                        log_msg("[Walls] Could not confirm multi-wall mode activation. Retrying...")
                        deselect_all(hwnd)
                        continue

        # 7. Rule 3: Adding walls (only when in Multi-Wall Mode, skipped when upgrading a single wall directly):
        # - Add Wall +10 while affordable and enabled (only if has_add10 is True; omitted when < 10 walls exist).
        # - If Add Wall +10 is disabled/red or omitted, add Wall +1 while affordable and enabled.
        # - If both Gold and Elixir turn red, click 'Remove Wall -1' until affordable.
        if not single_wall_direct:
            log_msg("[Walls] Rule 3: Adding walls up to budget...")
            added_count = 0

            # Phase A: Add +10 while affordable and enabled
            for _ in range(25):
                if pressed(VK_F9) or BotState.should_stop():
                    return
                cur_img = grab(hwnd)
                b = locate_wall_bar(cur_img)
                if b.get("found", False):
                    bar = b
                if not bar.get("has_add10", True):
                    # < 10 walls exist in village -> 'Add Wall +10' button is omitted! Proceed directly to '+1'.
                    break
                g_ok, e_ok = wall_prices_affordable(cur_img, bar)
                if not (g_ok or e_ok):
                    # Exceeded budget! Stop adding +10
                    break
                a10_red, a10_wh = check_btn_label_color(cur_img, bar["add10_nx"], bar["btn_ny"])
                if not a10_wh:
                    # Add Wall +10 is disabled / red
                    break
                log_msg(f"[Walls] Clicking 'Add Wall +10' at nx={bar['add10_nx']:.3f} (currently added ~{added_count} walls)...")
                click_norm(hwnd, bar["add10_nx"], bar["btn_ny"], jitter_px=1, delay=0.30)
                added_count += 10
                time.sleep(0.18)  # Wait for price counter to roll

            # Phase B: Add +1 while affordable and enabled (if +10 disabled but resources remain)
            cur_img = grab(hwnd)
            b = locate_wall_bar(cur_img)
            if b.get("found", False):
                bar = b
            g_ok, e_ok = wall_prices_affordable(cur_img, bar)
            if g_ok or e_ok:
                for _ in range(15):
                    if pressed(VK_F9) or BotState.should_stop():
                        return
                    cur_img = grab(hwnd)
                    b = locate_wall_bar(cur_img)
                    if b.get("found", False):
                        bar = b
                    g_ok, e_ok = wall_prices_affordable(cur_img, bar)
                    if not (g_ok or e_ok):
                        # Exceeded budget! Stop adding +1
                        break
                    a1_red, a1_wh = check_btn_label_color(cur_img, bar["add1_nx"], bar["btn_ny"])
                    if not a1_wh:
                        # No more walls available in this segment
                        break
                    log_msg(f"[Walls] Clicking 'Add Wall +1' at nx={bar['add1_nx']:.3f} (currently added ~{added_count} walls)...")
                    click_norm(hwnd, bar["add1_nx"], bar["btn_ny"], jitter_px=1, delay=0.25)
                    added_count += 1
                    time.sleep(0.15)  # Wait for price counter to roll

            # Phase C: If both Gold and Elixir turned RED -> click 'Remove Wall -1' until affordable
            cur_img = grab(hwnd)
            b = locate_wall_bar(cur_img)
            if b.get("found", False):
                bar = b
            g_ok, e_ok = wall_prices_affordable(cur_img, bar)
            if not (g_ok or e_ok):
                log_msg(f"[Walls] Both Gold and Elixir are RED -> Clicking 'Remove Wall -1' at nx={bar['remove_nx']:.3f} until affordable...")
                for rem_i in range(30):
                    if pressed(VK_F9) or BotState.should_stop():
                        return
                    rem_red, rem_wh = check_btn_label_color(cur_img, bar["remove_nx"], bar["btn_ny"])
                    if rem_red and not rem_wh:
                        log_msg("[Walls] 'Remove Wall -1' is RED (already at 1 wall). Cannot reduce further.")
                        break
                    click_norm(hwnd, bar["remove_nx"], bar["btn_ny"], jitter_px=1, delay=0.25)
                    time.sleep(0.15)  # Wait for price counter to roll
                    cur_img = grab(hwnd)
                    b = locate_wall_bar(cur_img)
                    if b.get("found", False):
                        bar = b
                    g_ok, e_ok = wall_prices_affordable(cur_img, bar)
                    if g_ok or e_ok:
                        log_msg(f"[Walls] Affordable wall count reached after {rem_i + 1} removals! (GoldOk={g_ok}, ElixirOk={e_ok})")
                        break

        # Phase D: Final affordability check
        cur_img = grab(hwnd)
        g_ok, e_ok = wall_prices_affordable(cur_img, bar)
        if not (g_ok or e_ok):
            log_msg("[Walls] Both resources remain RED even at minimum count. Starting farming.")
            close_builder_panel_if_open(hwnd)
            deselect_all(hwnd)
            break

        # Phase E: Upgrade with the affordable resource!
        if g_ok and not e_ok:
            chosen_res = "gold"
        elif e_ok and not g_ok:
            chosen_res = "elixir"
        else:
            # Both white: follow preferred resource from home storage reading
            chosen_res = preferred_resource

        target_btn_nx = bar["gold_btn_nx"] if chosen_res == "gold" else bar["elix_btn_nx"]
        log_msg(f"[Walls] Upgrading wall batch with {chosen_res.upper()} (GoldOk={g_ok}, ElixirOk={e_ok}) at nx={target_btn_nx:.3f}")
        click_norm(hwnd, target_btn_nx, bar["btn_ny"], jitter_px=1, delay=0.45)

        # Phase F: Confirm popup (multi = 'Okay', single = 'Confirm')
        confirmed = False
        for confirm_attempt in range(25):  # Poll up to 3.0s
            if pressed(VK_F9) or BotState.should_stop():
                return
            time.sleep(0.12)
            img2 = grab(hwnd)
            target = find_wall_confirm_button(img2)
            if target:
                bx, by, kind = target
                btn_name = "Okay" if kind == "multi" else "Confirm"
                log_msg(f"[Walls] Confirm popup detected ({kind}) -> clicking '{btn_name}' at ({bx:.3f}, {by:.3f})")
                click_norm(hwnd, bx, by, jitter_px=1, delay=0.45)
                confirmed = True
                break

        if not confirmed:
            log_msg("[Walls] Warning: No confirm popup detected. Finishing wall upgrades.")
            close_builder_panel_if_open(hwnd)
            deselect_all(hwnd)
            break

        upgrades_done += 1
        log_msg(f"[Walls] Wall batch #{upgrades_done} upgraded successfully with {chosen_res.upper()}!")
        time.sleep(0.40)

    close_builder_panel_if_open(hwnd)
    deselect_all(hwnd)
    log_msg(f"[Walls] Finished wall upgrades (total batches upgraded: {upgrades_done}). Starting farming!")


def surrender_and_return_home(hwnd):
    """Ends the battle (Surrender -> Okay -> Return Home). Only clicks what it sees."""
    img = grab(hwnd)
    if is_return_home_visible(img):
        log_msg("[Battle] Victory/Defeat screen already visible -> clicking Return Home...")
        click_norm(hwnd, *COORDS["return_home_btn"], delay=1.0)
        return

    log_msg("[Battle] Ending battle -> clicking Surrender / End Battle...")
    click_norm(hwnd, *COORDS["end_battle_btn"], delay=0.40)
    click_norm(hwnd, *COORDS["surrender_okay_btn"], delay=0.80)

    # Wait up to 10 seconds for Return Home button and click it
    for _ in range(25):
        if pressed(VK_F9) or BotState.should_stop():
            return
        img = grab(hwnd)
        if is_return_home_visible(img):
            log_msg("[Battle] Clicking Return Home...")
            click_norm(hwnd, *COORDS["return_home_btn"], delay=1.0)
            return
        time.sleep(0.25)


def monitor_battle_until_loot_zero(hwnd):
    """
    Watches Available Gold & Elixir during the attack.
    Ends battle when:
      1. Both Gold == 0 AND Elixir == 0, OR
      2. Available loot stops changing for STAGNANT_LOOT_TIMEOUT_SEC, OR
      3. Battle ends naturally (100% destruction / timer expires).
    """
    start_time = time.time()
    last_change_time = time.time()
    last_total_loot = None

    log_msg("[Battle] Monitoring remaining Available Gold & Elixir...")
    while not (pressed(VK_F9) or BotState.should_stop()):
        while BotState.paused and not BotState.should_stop():
            time.sleep(0.1)

        img = grab(hwnd)

        # Check if battle already ended naturally (100% destruction or time up)
        if is_return_home_visible(img):
            log_msg("[Battle] Battle ended naturally! Returning home...")
            click_norm(hwnd, *COORDS["return_home_btn"], delay=1.0)
            return

        gold, elix = read_available_loot(img)
        elapsed = time.time() - start_time

        if gold >= 0 and elix >= 0:
            total = gold + elix
            if last_total_loot is None:
                last_total_loot = total
                last_change_time = time.time()
            elif (last_total_loot - total) >= 20:
                # Real loot decrease: troops are actively farming resources
                last_total_loot = total
                last_change_time = time.time()
            elif total < last_total_loot:
                # Minor decrease (< 20): update reading without resetting stagnant timer
                last_total_loot = total

            stagnant_sec = time.time() - last_change_time
            log_msg(
                f"  [Loot Remaining] Gold: {gold:>9,} | Elixir: {elix:>9,} "
                f"(unchanged for {stagnant_sec:.1f}s)"
            )

            if gold == 0 and elix == 0:
                log_msg("[Battle] Both Gold and Elixir hit 0! Ending battle now.")
                surrender_and_return_home(hwnd)
                return

            if stagnant_sec >= STAGNANT_LOOT_TIMEOUT_SEC:
                log_msg(
                    f"[Battle] Loot unchanged for {STAGNANT_LOOT_TIMEOUT_SEC:.1f}s "
                    "(all M.O.M.M.As likely died). Ending battle now."
                )
                surrender_and_return_home(hwnd)
                return

        if elapsed >= MAX_BATTLE_DURATION_SEC:
            log_msg("[Battle] Max battle duration reached. Returning home...")
            surrender_and_return_home(hwnd)
            return

        time.sleep(0.40)


# ==============================================================================
# MAIN BOT LOOP & CLI COMMANDS
# ==============================================================================
def is_admin() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def log_msg(msg: str):
    print(msg)
    try:
        BotState.log_queue.put(msg)
    except Exception:
        pass
    try:
        with open(DEBUG_LOG_FILE, "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%H:%M:%S')} {msg}\n")
    except Exception:
        pass


def cmd_run(window_part: str):
    try:
        DEBUG_LOG_FILE.write_text("", encoding="utf-8")
    except Exception:
        pass

    if not is_admin():
        log_msg(
            "WARNING: This app is NOT running as Administrator!\n"
            "Google Play Games runs with elevated privileges and will block mouse clicks\n"
            "and key presses unless you run as Administrator.\n"
        )

    BotState.running = True
    BotState.stop_requested = False
    BotState.current_status = "RUNNING"

    hwnd = find_window(window_part)
    win_title = win32gui.GetWindowText(hwnd)
    win_class = win32gui.GetClassName(hwnd)
    rect = client_rect(hwnd)
    if rect["height"] > 0 and abs((rect["width"] / float(rect["height"])) - (16.0 / 9.0)) > 0.04:
        log_msg(f"[Window] Non-16:9 aspect ratio ({rect['width']}x{rect['height']}) detected -> auto-snapping to 1024x575 (16:9)...")
        snap_window_16_9(hwnd, 1024, 575)
        rect = client_rect(hwnd)
    log_msg(
        f'Attached to window ({hwnd}): "{win_title}" [class={win_class}] '
        f'{rect["width"]}x{rect["height"]} at ({rect["left"]}, {rect["top"]})'
    )
    log_msg(f"Filter: Gold >= {MIN_GOLD:,} AND Elixir >= {MIN_ELIXIR:,}")
    log_msg(f"Wall upgrade threshold: {STORAGE_OCR_THRESHOLD:,}")
    load_deploy_diamond()
    log_msg("Starting in 1.5 seconds... Focus Clash of Clans now.")
    log_msg("Controls: [F8] Pause/Resume   [F9] Stop & Quit\n")
    time.sleep(1.5)

    # Save one diagnostic snapshot at startup so we can verify screen capture
    try:
        grab(hwnd).save(DEBUG_STARTUP_FILE)
    except Exception as e:
        log_msg(f"[Debug] Could not save debug_startup.png: {e}")

    was_f8 = False
    tick = 0

    try:
        while not (pressed(VK_F9) or BotState.should_stop()):
            f8_down = pressed(VK_F8)
            if f8_down and not was_f8:
                BotState.paused = not BotState.paused
                log_msg("\n=== BOT PAUSED (Press F8 to resume) ===" if BotState.paused else "\n=== BOT RESUMED ===")
            was_f8 = f8_down

            if BotState.paused:
                BotState.current_status = "PAUSED"
                time.sleep(0.1)
                continue
            else:
                if BotState.current_status != "RUNNING":
                    BotState.current_status = "RUNNING"

            img = grab(hwnd)
            tick += 1
            if tick % 8 == 1:
                log_msg(
                    f"[StateSample] home={sample_rgb(img, 0.962, 0.870)} "
                    f"find={sample_rgb(img, 0.137, 0.695)} "
                    f"army={sample_rgb(img, 0.820, 0.838)} "
                    f"next={sample_rgb(img, 0.918, 0.757)} "
                    f"end={sample_rgb(img, 0.059, 0.772)}"
                )

            # State 1: Scouting an enemy base ("Next" button is visible)
            if is_next_button_visible(img):
                # Brief wait for loot numbers to settle
                time.sleep(0.20)
                img = grab(hwnd)
                gold, elix = read_available_loot(img)
                log_msg(f"[Scout] Available Gold: {gold:>9,} | Elixir: {elix:>9,}")

                if gold >= MIN_GOLD and elix >= MIN_ELIXIR:
                    log_msg(
                        f"[Scout] MATCH FOUND! (Gold {gold:,} >= {MIN_GOLD:,} "
                        f"and Elixir {elix:,} >= {MIN_ELIXIR:,})"
                    )
                    deploy_momma_all_around(hwnd)
                    monitor_battle_until_loot_zero(hwnd)
                else:
                    log_msg(f"[Scout] Below threshold ({MIN_GOLD:,}/{MIN_ELIXIR:,}) -> clicking Next...")
                    click_norm(hwnd, *COORDS["next_btn"], delay=1.0)
                continue

            # State 2: Pre-battle Army overview popup ("Attack!" button visible)
            if is_army_attack_modal_visible(img):
                log_msg("[Menu] Clicking 'Attack!' in Army overview...")
                click_norm(hwnd, *COORDS["army_attack_btn"], delay=0.80)
                continue

            # State 3: Multiplayer Attack menu ("Find a Match" button visible)
            if is_find_match_visible(img):
                log_msg("[Menu] Clicking 'Find a Match'...")
                click_norm(hwnd, *COORDS["find_a_match_btn"], delay=0.70)
                continue

            # State 4: Home Village (check if storages are nearly full -> upgrade walls -> click Battle)
            if is_home_village_visible(img) and not is_end_or_surrender_visible(img):
                upgrade_walls_if_needed(hwnd, img)
                log_msg("[Home] Opening Battle menu...")
                click_norm(hwnd, *COORDS["home_battle_btn"], delay=0.60)
                # Responsive wait for battle menu / attack modal to open so we don't spam click home_battle_btn!
                for _ in range(25):
                    time.sleep(0.08)
                    check_img = grab(hwnd)
                    if is_find_match_visible(check_img) or is_army_attack_modal_visible(check_img):
                        break
                continue

            # State 5: Post-battle Return Home screen
            if is_return_home_visible(img):
                log_msg("[Results] Clicking 'Return Home'...")
                click_norm(hwnd, *COORDS["return_home_btn"], delay=1.0)
                continue

            time.sleep(0.25)
    finally:
        BotState.running = False
        BotState.paused = False
        BotState.stop_requested = False
        BotState.current_status = "STOPPED"
        log_msg("\n[Bot] Stopped.")


def cmd_test_ocr(target: str):
    path = pathlib.Path(target)
    if path.exists():
        img = Image.open(path).convert("RGB")
        print(f"Loaded image: {path} ({img.size[0]}x{img.size[1]})")
    else:
        hwnd = find_window(target)
        img = grab(hwnd)
        print(f"Captured window '{target}' ({img.size[0]}x{img.size[1]})")

    avail_gold, avail_elix = read_available_loot(img)
    stor_gold, stor_elix, g_full, e_full = read_storage_resources(img)
    print(f"Available Loot  -> Gold: {avail_gold:,} | Elixir: {avail_elix:,}")
    print(
        f"Player Storages -> Gold: {stor_gold:,} (nearly_full={g_full}) | "
        f"Elixir: {stor_elix:,} (nearly_full={e_full})"
    )


def cmd_calibrate(window_part: str):
    hwnd = find_window(window_part)
    print("Hover mouse over the game window and press [F7] to sample coordinates, [F9] to quit.")
    was_down = False
    while not pressed(VK_F9):
        down = pressed(VK_F7)
        if down and not was_down:
            rect = client_rect(hwnd)
            cx, cy = win32api.GetCursorPos()
            nx = (cx - rect["left"]) / float(max(1, rect["width"]))
            ny = (cy - rect["top"]) / float(max(1, rect["height"]))
            img = grab(hwnd)
            rgb = sample_rgb(img, nx, ny)
            print(f"Normalized: ({nx:.3f}, {ny:.3f})  |  Pixel: ({cx - rect['left']}, {cy - rect['top']})  |  RGB: {rgb}")
        was_down = down
        time.sleep(0.03)


RECORD_STEPS = [
    ("01_home_battle_btn", "HOME VILLAGE: Hover mouse over the bottom-left 'Battle' button"),
    ("02_builder_icon", "HOME VILLAGE: Hover mouse over the Builder / Suggested Upgrades icon"),
    ("03_builder_wall_row", "BUILDER MENU OPEN: Click Builder icon, then hover over 'Wall' in the list"),
    ("04_wall_upgrade_btn", "WALL SELECTED: Hover over the 'Upgrade' (Gold/Elixir) button at bottom"),
    ("05_find_a_match_btn", "ATTACK MENU: Open Battle menu and hover over orange 'Find a Match' button"),
    ("06_army_attack_btn", "ARMY POPUP: If the Army popup appears, hover over green 'Attack!' button (or press F7 on Scouting screen if it skips)"),
    ("07_scouting_next_btn", "SCOUTING BASE: Hover over the orange 'Next' button at bottom-right"),
    ("08_troop_slot_1", "BATTLE / SCOUTING: Hover over Troop Slot 1 (M.O.M.M.A card) at bottom"),
    ("09_perimeter_top", "MAP PERIMETER: Hover over the TOP corner of the outer grass border"),
    ("10_perimeter_right", "MAP PERIMETER: Hover over the RIGHT corner of the outer grass border"),
    ("11_perimeter_bottom", "MAP PERIMETER: Hover over the BOTTOM corner of the outer grass border"),
    ("12_perimeter_left", "MAP PERIMETER: Hover over the LEFT corner of the outer grass border"),
    ("13_surrender_btn", "BATTLE ACTIVE: Hover over the red 'End Battle' / 'Surrender' button at bottom-left"),
    ("14_surrender_okay_btn", "SURRENDER POPUP: Click Surrender, then hover over 'Okay' in the confirmation popup"),
    ("15_return_home_btn", "RESULTS SCREEN: Hover over the green 'Return Home' button"),
]


def cmd_record(window_part: str):
    hwnd = find_window(window_part)
    rect = client_rect(hwnd)
    out_dir = BASE_DIR / "shots" / "1080p"
    out_dir.mkdir(parents=True, exist_ok=True)

    print(f'Attached to GAME window ({hwnd}): "{win32gui.GetWindowText(hwnd)}"')
    print(f'Client resolution: {rect["width"]}x{rect["height"]} at ({rect["left"]}, {rect["top"]})')
    print("\nGuided Recorder: For each prompt below, hover your cursor over the target")
    print("and press [F7] to save the screenshot + exact coordinate. Press [F9] anytime to finish early.\n")

    recorded = {}
    idx = 0
    was_down = False
    print(f"Step 1/{len(RECORD_STEPS)} -> {RECORD_STEPS[0][1]}  (Press F7)")

    while not pressed(VK_F9) and idx < len(RECORD_STEPS):
        down = pressed(VK_F7)
        if down and not was_down:
            key, desc = RECORD_STEPS[idx]
            rect = client_rect(hwnd)
            cx, cy = win32api.GetCursorPos()
            px_x = cx - rect["left"]
            px_y = cy - rect["top"]
            nx = round(px_x / float(max(1, rect["width"])), 4)
            ny = round(px_y / float(max(1, rect["height"])), 4)

            img = grab(hwnd)
            img_path = out_dir / f"{key}.png"
            img.save(img_path)
            rgb = sample_rgb(img, nx, ny)

            recorded[key] = {
                "description": desc,
                "norm": [nx, ny],
                "pixel": [px_x, px_y],
                "client_size": [rect["width"], rect["height"]],
                "rgb": list(rgb),
            }
            (out_dir / "recorded_steps.json").write_text(json.dumps(recorded, indent=2))
            print(f"  [Saved {key}.png] norm=({nx}, {ny}) px=({px_x}, {px_y}) rgb={rgb}")

            idx += 1
            if idx < len(RECORD_STEPS):
                print(f"\nStep {idx + 1}/{len(RECORD_STEPS)} -> {RECORD_STEPS[idx][1]}  (Press F7)")
            else:
                print(f"\nAll steps recorded! Saved to {out_dir.resolve()}")
        was_down = down
        time.sleep(0.03)


def cmd_calibrate_deploy(window_part: str):
    """
    Open a SCOUTING screen first (any enemy base with the Next button).
    The bot zooms out fully, then you hover the 4 outer corners of the
    deployable grass (just outside the base, NOT on buildings) and press F7.
    """
    hwnd = find_window(window_part)
    print("Make sure you are on a SCOUTING screen. Zooming out in 3 seconds...")
    time.sleep(3.0)
    zoom_out_fully(hwnd)
    grab(hwnd).save(BASE_DIR / "debug_zoomed_out.png")

    names = ["diamond_top", "diamond_right", "diamond_bottom", "diamond_left"]
    result = {}
    was_down = False
    i = 0
    print(f"Hover the {names[i].split('_')[1].upper()} corner of the outer deployable grass and press F7 (F9 = cancel)")
    while i < 4 and not pressed(VK_F9):
        down = pressed(VK_F7)
        if down and not was_down:
            rect = client_rect(hwnd)
            cx, cy = win32api.GetCursorPos()
            nx = round((cx - rect["left"]) / float(rect["width"]), 4)
            ny = round((cy - rect["top"]) / float(rect["height"]), 4)
            result[names[i]] = [nx, ny]
            print(f"  {names[i]} = ({nx}, {ny})")
            i += 1
            if i < 4:
                print(f"Hover the {names[i].split('_')[1].upper()} corner and press F7")
        was_down = down
        time.sleep(0.03)

    if len(result) == 4:
        DEPLOY_FILE.write_text(json.dumps(result, indent=2))
        print(f"Saved {DEPLOY_FILE.resolve()}")
    else:
        print("Cancelled - nothing saved.")


def launch_gui(default_window: str = "Clash of Clans"):
    saved_cfg = load_user_config()
    root = tk.Tk()
    root.title("BrickByBrick — Clash of Clans Auto Farmer")
    root.geometry("680x690")
    root.minsize(600, 580)
    root.configure(bg="#18181b")

    # Header
    header = tk.Frame(root, bg="#18181b")
    header.pack(fill="x", padx=16, pady=(14, 8))

    title_frame = tk.Frame(header, bg="#18181b")
    title_frame.pack(side="left")

    title_lbl = tk.Label(
        title_frame, text="BrickByBrick",
        font=("Segoe UI", 14, "bold"), fg="#facc15", bg="#18181b"
    )
    title_lbl.pack(anchor="w")

    sub_lbl = tk.Label(
        title_frame, text="Clash of Clans Auto Farmer • Google Play Games on PC",
        font=("Segoe UI", 8), fg="#a1a1aa", bg="#18181b"
    )
    sub_lbl.pack(anchor="w")

    status_var = tk.StringVar(value="● IDLE")
    status_lbl = tk.Label(
        header, textvariable=status_var, font=("Segoe UI", 10, "bold"),
        fg="#a1a1aa", bg="#27272a", padx=10, pady=4, relief="flat"
    )
    status_lbl.pack(side="right")

    # Config Card
    card = tk.LabelFrame(
        root, text=" Bot Configuration ", font=("Segoe UI", 10, "bold"),
        fg="#e4e4e7", bg="#27272a", bd=1, relief="solid", padx=14, pady=10
    )
    card.pack(fill="x", padx=16, pady=6)

    # Window
    row0 = tk.Frame(card, bg="#27272a")
    row0.pack(fill="x", pady=4)
    tk.Label(row0, text="Target Window:", font=("Segoe UI", 9, "bold"), fg="#d4d4d8", bg="#27272a", width=14, anchor="w").pack(side="left")
    win_var = tk.StringVar(value=saved_cfg.get("target_window", default_window))
    win_entry = tk.Entry(row0, textvariable=win_var, font=("Segoe UI", 9), bg="#18181b", fg="#ffffff", insertbackground="#ffffff", bd=1, relief="solid")
    win_entry.pack(side="left", fill="x", expand=True, padx=(0, 8))

    def detect_windows():
        try:
            wins = visible_windows()
            titles = [t for _, t in wins if t.strip()]
            if titles:
                match = next((t for t in titles if "clash" in t.lower()), titles[0])
                win_var.set(match)
                log_msg(f"[GUI] Detected active game window: {match}")
            else:
                log_msg("[GUI] No visible game windows detected.")
        except Exception as e:
            log_msg(f"[GUI] Window detection error: {e}")

    def snap_16_9_action():
        target = win_var.get().strip() or default_window
        try:
            hwnd = find_window(target)
            w, h = snap_window_16_9(hwnd, 1024, 575)
            log_msg(f"[GUI] Snapped '{target}' client area to {w}x{h} (16:9).")
        except Exception as e:
            log_msg(f"[GUI] Could not resize window: {e}")

    snap_btn = tk.Button(
        row0, text="Snap 16:9", font=("Segoe UI", 8, "bold"),
        fg="#facc15", bg="#3f3f46", activebackground="#52525b", activeforeground="#ffffff",
        bd=0, padx=8, pady=2, cursor="hand2", command=snap_16_9_action
    )
    snap_btn.pack(side="right", padx=(4, 0))

    detect_btn = tk.Button(
        row0, text="Detect", font=("Segoe UI", 8, "bold"),
        fg="#d4d4d8", bg="#3f3f46", activebackground="#52525b", activeforeground="#ffffff",
        bd=0, padx=8, pady=2, cursor="hand2", command=detect_windows
    )
    detect_btn.pack(side="right")

    # Matchmaking Thresholds
    row1 = tk.Frame(card, bg="#27272a")
    row1.pack(fill="x", pady=4)
    tk.Label(row1, text="Min Gold:", font=("Segoe UI", 9, "bold"), fg="#eab308", bg="#27272a", width=14, anchor="w").pack(side="left")
    gold_var = tk.StringVar(value=saved_cfg.get("min_gold", "1,000,000"))
    gold_entry = tk.Entry(row1, textvariable=gold_var, font=("Segoe UI", 9), bg="#18181b", fg="#ffffff", insertbackground="#ffffff", bd=1, relief="solid", width=14)
    gold_entry.pack(side="left", padx=(0, 16))

    tk.Label(row1, text="Min Elixir:", font=("Segoe UI", 9, "bold"), fg="#d946ef", bg="#27272a", width=12, anchor="w").pack(side="left")
    elix_var = tk.StringVar(value=saved_cfg.get("min_elixir", "1,000,000"))
    elix_entry = tk.Entry(row1, textvariable=elix_var, font=("Segoe UI", 9), bg="#18181b", fg="#ffffff", insertbackground="#ffffff", bd=1, relief="solid", width=14)
    elix_entry.pack(side="left")

    # Wall Upgrade Threshold
    row2 = tk.Frame(card, bg="#27272a")
    row2.pack(fill="x", pady=4)
    tk.Label(row2, text="Wall Threshold:", font=("Segoe UI", 9, "bold"), fg="#38bdf8", bg="#27272a", width=14, anchor="w").pack(side="left")
    wall_var = tk.StringVar(value=saved_cfg.get("wall_threshold", "10,000,000"))
    wall_entry = tk.Entry(row2, textvariable=wall_var, font=("Segoe UI", 9), bg="#18181b", fg="#ffffff", insertbackground="#ffffff", bd=1, relief="solid", width=14)
    wall_entry.pack(side="left", padx=(0, 8))
    tk.Label(row2, text="(Triggers wall upgrade loop when storage >= this)", font=("Segoe UI", 8), fg="#71717a", bg="#27272a").pack(side="left")

    # Advanced Row (Troops & Stagnant timeout)
    row3 = tk.Frame(card, bg="#27272a")
    row3.pack(fill="x", pady=4)
    tk.Label(row3, text="Troop Count:", font=("Segoe UI", 9, "bold"), fg="#d4d4d8", bg="#27272a", width=14, anchor="w").pack(side="left")
    troops_var = tk.StringVar(value=str(saved_cfg.get("troop_count", TROOP_COUNT)))
    troops_entry = tk.Entry(row3, textvariable=troops_var, font=("Segoe UI", 9), bg="#18181b", fg="#ffffff", insertbackground="#ffffff", bd=1, relief="solid", width=14)
    troops_entry.pack(side="left", padx=(0, 16))

    tk.Label(row3, text="Stagnant (s):", font=("Segoe UI", 9, "bold"), fg="#d4d4d8", bg="#27272a", width=12, anchor="w").pack(side="left")
    stagnant_var = tk.StringVar(value=str(saved_cfg.get("stagnant_sec", STAGNANT_LOOT_TIMEOUT_SEC)))
    stagnant_entry = tk.Entry(row3, textvariable=stagnant_var, font=("Segoe UI", 9), bg="#18181b", fg="#ffffff", insertbackground="#ffffff", bd=1, relief="solid", width=14)
    stagnant_entry.pack(side="left")

    # Control Buttons Panel
    btn_bar = tk.Frame(root, bg="#18181b")
    btn_bar.pack(fill="x", padx=16, pady=8)

    start_btn = tk.Button(
        btn_bar, text="▶  START BOT", font=("Segoe UI", 10, "bold"),
        fg="#ffffff", bg="#16a34a", activebackground="#15803d", activeforeground="#ffffff",
        bd=0, padx=16, pady=8, cursor="hand2"
    )
    start_btn.pack(side="left", fill="x", expand=True, padx=(0, 6))

    pause_btn = tk.Button(
        btn_bar, text="⏸  PAUSE", font=("Segoe UI", 10, "bold"),
        fg="#ffffff", bg="#d97706", activebackground="#b45309", activeforeground="#ffffff",
        bd=0, padx=16, pady=8, cursor="hand2", state="disabled"
    )
    pause_btn.pack(side="left", fill="x", expand=True, padx=3)

    stop_btn = tk.Button(
        btn_bar, text="⏹  STOP BOT", font=("Segoe UI", 10, "bold"),
        fg="#ffffff", bg="#dc2626", activebackground="#b91c1c", activeforeground="#ffffff",
        bd=0, padx=16, pady=8, cursor="hand2", state="disabled"
    )
    stop_btn.pack(side="left", fill="x", expand=True, padx=(6, 0))

    # Hotkey hint
    hint_lbl = tk.Label(
        root, text="Global Hotkeys: [F8] Pause / Resume   •   [F9] Stop Bot (Works anywhere, even inside game)",
        font=("Segoe UI", 8), fg="#71717a", bg="#18181b"
    )
    hint_lbl.pack(pady=(0, 6))

    # Live Log Area
    log_top = tk.Frame(root, bg="#18181b")
    log_top.pack(fill="x", padx=16, pady=(4, 2))
    tk.Label(log_top, text="Activity Logs", font=("Segoe UI", 9, "bold"), fg="#e4e4e7", bg="#18181b").pack(side="left")

    autoscroll_var = tk.BooleanVar(value=True)
    auto_cb = tk.Checkbutton(
        log_top, text="Auto-scroll", variable=autoscroll_var,
        font=("Segoe UI", 8), fg="#a1a1aa", bg="#18181b", selectcolor="#27272a",
        activebackground="#18181b", activeforeground="#ffffff"
    )
    auto_cb.pack(side="right")

    clear_btn = tk.Button(
        log_top, text="Clear", font=("Segoe UI", 8),
        fg="#d4d4d8", bg="#27272a", activebackground="#3f3f46", activeforeground="#ffffff",
        bd=0, padx=8, pady=1, cursor="hand2"
    )
    clear_btn.pack(side="right", padx=6)

    # Scrolled Text
    log_box = scrolledtext.ScrolledText(
        root, font=("Consolas", 9), bg="#09090b", fg="#e4e4e7",
        insertbackground="#ffffff", bd=1, relief="solid", wrap="word"
    )
    log_box.pack(fill="both", expand=True, padx=16, pady=(0, 14))

    # Syntax tags
    log_box.tag_config("gold", foreground="#facc15")
    log_box.tag_config("match", foreground="#4ade80", font=("Consolas", 9, "bold"))
    log_box.tag_config("attack", foreground="#a3e635")
    log_box.tag_config("battle", foreground="#22d3ee")
    log_box.tag_config("wall", foreground="#c084fc")
    log_box.tag_config("scout", foreground="#38bdf8")
    log_box.tag_config("menu", foreground="#818cf8")
    log_box.tag_config("warn", foreground="#fbbf24")
    log_box.tag_config("error", foreground="#f87171", font=("Consolas", 9, "bold"))
    log_box.tag_config("sample", foreground="#52525b")
    log_box.tag_config("default", foreground="#d4d4d8")

    def insert_log_line(msg: str):
        ts = time.strftime("[%H:%M:%S] ")
        tag = "default"
        low = msg.lower()
        if "match found" in low:
            tag = "match"
        elif "[scout]" in low or "next" in low:
            tag = "scout"
        elif "[attack]" in low or "deploy" in low:
            tag = "attack"
        elif "[battle]" in low or "loot remaining" in low:
            tag = "battle"
        elif "[walls]" in low or "wall" in low:
            tag = "wall"
        elif "[menu]" in low or "[home]" in low or "[results]" in low:
            tag = "menu"
        elif "warn" in low:
            tag = "warn"
        elif "error" in low or "stopped" in low:
            tag = "error"
        elif "[statesample]" in low:
            tag = "sample"

        log_box.config(state="normal")
        log_box.insert("end", ts, "sample")
        log_box.insert("end", msg + "\n", tag)
        if autoscroll_var.get():
            log_box.see("end")
        log_box.config(state="disabled")

    def clear_logs():
        log_box.config(state="normal")
        log_box.delete("1.0", "end")
        log_box.config(state="disabled")

    clear_btn.config(command=clear_logs)

    def update_ui_controls():
        if BotState.running:
            start_btn.config(state="disabled", bg="#27272a", fg="#71717a")
            stop_btn.config(state="normal", bg="#dc2626", fg="#ffffff")
            pause_btn.config(state="normal")
            if BotState.paused:
                status_var.set("● PAUSED")
                status_lbl.config(fg="#fde68a", bg="#78350f")
                pause_btn.config(text="▶  RESUME", bg="#16a34a", activebackground="#15803d")
            else:
                status_var.set("● RUNNING")
                status_lbl.config(fg="#86efac", bg="#14532d")
                pause_btn.config(text="⏸  PAUSE", bg="#d97706", activebackground="#b45309")
        else:
            start_btn.config(state="normal", bg="#16a34a", fg="#ffffff")
            pause_btn.config(state="disabled", text="⏸  PAUSE", bg="#27272a", fg="#71717a")
            stop_btn.config(state="disabled", bg="#27272a", fg="#71717a")
            if BotState.current_status == "STOPPED":
                status_var.set("● STOPPED")
                status_lbl.config(fg="#fca5a5", bg="#7f1d1d")
            else:
                status_var.set("● IDLE")
                status_lbl.config(fg="#a1a1aa", bg="#27272a")

    def on_start():
        if BotState.running:
            return
        target_win = win_var.get().strip() or default_window
        min_g = parse_number(gold_var.get(), 1_000_000)
        min_e = parse_number(elix_var.get(), 1_000_000)
        wall_thresh = parse_number(wall_var.get(), 10_000_000)
        troops = parse_number(troops_var.get(), 105)
        stagnant = float(stagnant_var.get().strip() or 3.0)

        save_user_config({
            "target_window": target_win,
            "min_gold": gold_var.get().strip(),
            "min_elixir": elix_var.get().strip(),
            "wall_threshold": wall_var.get().strip(),
            "troop_count": troops,
            "stagnant_sec": stagnant,
        })
        apply_config(min_g, min_e, wall_thresh, troops, stagnant)

        log_msg(f"[GUI] Starting BrickByBrick for target window '{target_win}'...")
        log_msg(f"[GUI] Config applied -> Min Gold: {min_g:,} | Min Elixir: {min_e:,} | Wall Trigger: {wall_thresh:,}")

        BotState.running = True
        BotState.paused = False
        BotState.stop_requested = False
        BotState.current_status = "RUNNING"
        update_ui_controls()

        def worker():
            try:
                cmd_run(target_win)
            except Exception as e:
                log_msg(f"[Error] Bot execution error: {e}")
            finally:
                BotState.running = False
                BotState.paused = False
                BotState.stop_requested = False
                BotState.current_status = "STOPPED"
                root.after(0, update_ui_controls)

        BotState.worker_thread = threading.Thread(target=worker, daemon=True)
        BotState.worker_thread.start()

    def on_pause():
        if not BotState.running:
            return
        BotState.paused = not BotState.paused
        if BotState.paused:
            log_msg("[Control] Bot paused via GUI.")
        else:
            log_msg("[Control] Bot resumed via GUI.")
        update_ui_controls()

    def on_stop():
        if not BotState.running:
            return
        log_msg("[Control] Stop requested via GUI...")
        BotState.request_stop()
        update_ui_controls()

    start_btn.config(command=on_start)
    pause_btn.config(command=on_pause)
    stop_btn.config(command=on_stop)

    # Periodic polling loop
    was_f8 = False
    was_f9 = False

    def poll_cycle():
        nonlocal was_f8, was_f9
        # Drain log queue
        while not BotState.log_queue.empty():
            try:
                msg = BotState.log_queue.get_nowait()
                insert_log_line(msg)
            except queue.Empty:
                break

        # Check physical hotkeys globally
        f8_down = pressed(VK_F8)
        if f8_down and not was_f8:
            if BotState.running:
                BotState.paused = not BotState.paused
                update_ui_controls()
        was_f8 = f8_down

        f9_down = pressed(VK_F9)
        if f9_down and not was_f9:
            if BotState.running:
                BotState.request_stop()
                update_ui_controls()
        was_f9 = f9_down

        update_ui_controls()
        root.after(80, poll_cycle)

    root.after(80, poll_cycle)

    def on_closing():
        if BotState.running:
            BotState.request_stop()
        root.destroy()

    root.protocol("WM_DELETE_WINDOW", on_closing)
    insert_log_line("BrickByBrick initialized. Adjust parameters and click START.")
    if not saved_cfg.get("target_window"):
        root.after(150, detect_windows)
    root.mainloop()


if __name__ == "__main__":
    args = sys.argv[1:]
    if len(args) == 0 or (len(args) == 1 and args[0] == "gui"):
        launch_gui("Clash of Clans")
    elif len(args) == 2 and args[0] == "run":
        cmd_run(args[1])
    elif len(args) == 1 and args[0] == "run":
        cmd_run("Clash of Clans")
    elif len(args) == 2 and args[0] == "test-ocr":
        cmd_test_ocr(args[1])
    elif len(args) == 2 and args[0] == "calibrate":
        cmd_calibrate(args[1])
    elif len(args) == 2 and args[0] == "calibrate-deploy":
        cmd_calibrate_deploy(args[1])
    elif len(args) == 2 and args[0] == "record":
        cmd_record(args[1])
    else:
        print(__doc__)
